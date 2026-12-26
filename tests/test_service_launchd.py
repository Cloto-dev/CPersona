"""Starting the local services through launchd (cpersona/launchd.py).

bug-1084: on macOS the services were ended with the desktop app whose relay had started
them, while other clients used them.

Most tests here use a stand-in for ``launchctl``, a script that starts what it is given
as launchd does (in ``/``, with launchd's own variables and its low limit on open
files), so they run on Linux too. The ones at the end use the real launchd.
"""

import errno
import json
import logging
import os
import plistlib
import shutil
import signal
import struct
import subprocess
import sys
import time
import types

import pytest

from cpersona import admin_handlers, ai_apps, config, embedding_service, launchd, service
from tests.test_local_service import _STAND_IN

if os.name == "nt":
    pytest.skip("launchd's launcher is a POSIX process", allow_module_level=True)

import resource  # noqa: E402 - there is none on Windows

#: What a setting holds here that nobody may find anywhere.
MARKER = "marker-that-stays-in-the-environment"
#: The rule itself; the tests of the rest put it aside.
WHY_NOT = launchd.why_not
#: A service that writes what it was given.
REPORT = """
import fcntl, json, os, resource, sys
print(json.dumps({
    "pid": os.getpid(), "argv": sys.argv, "env": dict(os.environ), "cwd": os.getcwd(), "stdin": sys.stdin.read(),
    "umask": os.umask(0), "files": resource.getrlimit(resource.RLIMIT_NOFILE), "safe_path": sys.flags.safe_path,
    "log": fcntl.fcntl(1, fcntl.F_GETFL) & (os.O_APPEND | os.O_NONBLOCK | os.O_ASYNC),
}), flush=True)
print("and to stderr", file=sys.stderr, flush=True)
"""
#: One that says it runs, and runs on until it is told to end.
STAYS = "import os, time; print('started', os.getpid(), flush=True); time.sleep(60)"

# A launchctl as far as launchd.py can tell. `how.json` beside it says how it behaves:
# `refuses` (the exit code of bootstrap), `hangs` (seconds before it does anything),
# `comes_up_after` (seconds before the job runs), `dies` (the job ends at once) and
# `deaf` (bootout does nothing). Each call is a line of `calls`, with what a bootstrap
# was given and who could read it.
LAUNCHCTL = """\
#!{python}
import json, os, plistlib, resource, signal, stat, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "how.json")) as fh:
    how = json.load(fh)
command, target = sys.argv[1], sys.argv[-1]
call = {{"argv": sys.argv[1:]}}
if command == "bootstrap":
    folder = os.path.dirname(target)
    with open(target, "rb") as fh:
        raw = fh.read()
    call["plist"] = raw.decode()
    call["modes"] = {{name: stat.S_IMODE(os.stat(os.path.join(folder, name)).st_mode) for name in (".", *os.listdir(folder))}}
with open(os.path.join(here, "calls"), "a") as fh:
    fh.write(json.dumps(call) + "\\n")
if command == "bootstrap":
    time.sleep(how.get("hangs", 0))
    if how.get("refuses"):
        sys.exit(how["refuses"])
    plist = plistlib.loads(raw)
    argv = ["/bin/sh", "-c", "exit 1"] if how.get("dies") else plist["ProgramArguments"]
    if how.get("comes_up_after"):
        argv = ["/bin/sh", "-c", 'sleep "$0"; exec "$@"', str(how["comes_up_after"]), *argv]

    def as_launchd_does():
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
        os.umask(0o022)

    env = {{"PATH": "/usr/bin:/bin", "HOME": "/nowhere", "XPC_SERVICE_NAME": plist["Label"], "XPC_FLAGS": "0x0"}}
    none = subprocess.DEVNULL
    child = subprocess.Popen(
        argv, cwd="/", env=env, stdin=none, stdout=none, stderr=none, start_new_session=True, preexec_fn=as_launchd_does
    )
    with open(os.path.join(here, plist["Label"]), "w") as fh:
        fh.write(str(child.pid))
    sys.exit(0)
try:
    with open(os.path.join(here, target.rpartition("/")[2])) as fh:
        pid = int(fh.read())
    os.kill(pid, 0)
except (OSError, ValueError):
    sys.exit(113)
if command == "kill":
    os.kill(pid, getattr(signal, sys.argv[2]))
if command == "bootout" and not how.get("deaf"):
    os.kill(pid, signal.SIGKILL)
"""


class Launchctl:
    """The stand-in, and what it was asked."""

    def __init__(self, folder):
        self.folder = folder
        folder.mkdir()
        self.path = folder / "launchctl"
        self.path.write_text(LAUNCHCTL.format(python=sys.executable))
        self.path.chmod(0o755)
        self.behave()

    def behave(self, **how) -> None:
        (self.folder / "how.json").write_text(json.dumps(how))

    def calls(self, command: str | None = None) -> list[dict]:
        path = self.folder / "calls"
        calls = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [call for call in calls if command in (None, call["argv"][0])]

    def pids(self) -> list[int]:
        return [int(path.read_text()) for path in self.folder.glob(launchd.LABEL + "*")]

    def none_runs(self) -> bool:
        return not any(map(service._alive, self.pids()))


@pytest.fixture
def launchctl(tmp_path, monkeypatch):
    """The stand-in, in use as on a Mac where nothing keeps the service from launchd."""
    stand_in = Launchctl(tmp_path / "launchd")
    monkeypatch.setattr(launchd, "LAUNCHCTL", str(stand_in.path))
    monkeypatch.setattr(launchd, "why_not", lambda *_: None)
    monkeypatch.setattr(service, "MACOS", True)
    yield stand_in
    for pid in stand_in.pids():
        if service._alive(pid):
            os.kill(pid, signal.SIGKILL)


@pytest.fixture
def folder(tmp_path):
    """The service folder of one test."""
    path = tmp_path / "services"
    path.mkdir()
    return path


@pytest.fixture
def start(folder):
    """Start code as a service; each is ended with the test."""
    children = []

    def use(code, env=None):
        log = str(folder / "k.log")
        children.append(service.launch([sys.executable, "-P", "-c", code], str(folder), env or {}, log))
        return children[-1]

    yield use
    for child in children:
        if child.alive():
            os.kill(child.pid, signal.SIGKILL)
            until(lambda child=child: not child.alive(), "a service to be gone")


def until(done, what: str, seconds: float = 15.0):
    give_up = time.monotonic() + seconds
    while not (value := done()):
        assert time.monotonic() < give_up, f"waited {seconds} s for {what}"
        time.sleep(0.02)
    return value


def lines(folder) -> list[str]:
    return (folder / "k.log").read_text().splitlines()


@pytest.fixture
def clock(monkeypatch):
    """The time as launchd.py sees it, which goes on only while it sleeps."""
    clock = types.SimpleNamespace(now=0.0)

    def sleep(seconds):
        assert seconds >= 0, "sleep() takes no negative number"
        clock.now += seconds

    monkeypatch.setattr(launchd, "time", types.SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    return clock


def report(folder, child) -> dict:
    until(lambda: not child.alive(), "the service to have ended")
    said = lines(folder)
    assert said[-1] == "and to stderr", said
    return json.loads(said[-2])


# --- what the service gets -----------------------------------------------------------


def test_the_service_gets_what_one_started_directly_gets(launchctl, folder, start, monkeypatch):
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONSAFEPATH": "1",
        "CPERSONA_A": "two\nlines, 'quotes' and \"more\"",
        "CPERSONA_B": "\u00e9 and a byte that is no text: \udcff",
        "CPERSONA_EMPTY": "",
    }
    before = os.umask(0o027)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (1000, hard))
    try:
        through = start(REPORT, env)
        got = report(folder, through)
        monkeypatch.setattr(service, "MACOS", False)
        directly = start(REPORT, env)
        same = report(folder, directly)
        assert os.umask(0o027) == 0o027, "the umask of the client itself was changed"
    finally:
        os.umask(before)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert through.job is not None and through.proc is None
    assert directly.job is None and directly.proc is not None
    # The process that was handed over became the service.
    assert got.pop("pid") == through.pid and same.pop("pid") == directly.pid
    assert got == same
    assert env.items() <= got["env"].items() and "XPC_SERVICE_NAME" not in got["env"]
    assert (got["umask"], got["files"][0], got["stdin"]) == (0o027, 1000, "")
    assert os.path.realpath(got["cwd"]) == os.path.realpath(folder)


def test_the_log_is_added_to(launchctl, folder, start):
    (folder / "k.log").write_text("of an earlier service\n")
    report(folder, start(REPORT))
    assert lines(folder)[0] == "of an earlier service" and len(lines(folder)) == 3


def test_launchd_is_given_a_job_that_lasts_as_long_as_the_process(launchctl, folder, start):
    for _ in range(2):
        start(STAYS)
    first, second = launchctl.calls("bootstrap")
    assert first["argv"][:2] == ["bootstrap", f"gui/{os.getuid()}"]
    plist = plistlib.loads(first["plist"].encode())
    label, argv = plist.pop("Label"), plist.pop("ProgramArguments")
    # Nothing keeps it alive, starts it at another time or gives it an environment.
    assert plist == {"RunAtLoad": True, "LaunchOnlyOnce": True, "ProcessType": "Interactive", "AbandonProcessGroup": True}
    assert label.startswith("dev.cloto.cpersona.service.")
    assert label != plistlib.loads(second["plist"].encode())["Label"], "launchd refuses a name in use"
    assert argv == [sys.executable, "-I", "-S", launchd.__file__, os.path.dirname(first["argv"][2])]
    # Only the owner may look into the folder, or read what is in it.
    assert first["modes"] == {".": 0o700, "start.json": 0o600, "job.plist": 0o600}
    assert os.path.dirname(argv[-1]) == str(folder)


# --- where it is started directly all the same --------------------------------------------

NO_LAUNCHCTL = "no launchctl"
WAYS = {
    NO_LAUNCHCTL: ({}, "could not be run, or did not answer in time"),
    "it refuses": ({"refuses": 125}, "did not take it (launchctl ended with 125)"),
    "it does not answer": ({"hangs": 30}, "could not be run, or did not answer in time"),
    "the launcher does not come up": ({"comes_up_after": 30}, "did not come up in time"),
    "the launcher comes up late": ({"comes_up_after": 1.2, "deaf": True}, "did not come up in time"),
    "the launcher ends": ({"dies": True}, "ended before it did anything"),
}


@pytest.fixture(params=WAYS)
def fails(request, launchctl, monkeypatch):
    """Each way in which launchd does not start the service; what is said about it."""
    how, said = WAYS[request.param]
    launchctl.behave(**how)
    if request.param == NO_LAUNCHCTL:
        monkeypatch.setattr(launchd, "LAUNCHCTL", str(launchctl.folder / "none"))
    if "hangs" in how:
        monkeypatch.setattr(launchd, "LAUNCHCTL_SECS", 1.0)
    if "comes_up_after" in how:
        monkeypatch.setattr(launchd, "ANSWER_SECS", 0.6)
    return said


def test_without_launchd_the_service_is_started_directly_and_once(launchctl, folder, start, fails, caplog):
    with caplog.at_level(logging.INFO, logger="cpersona-relay"):
        child = start(STAYS)
    assert child.proc is not None and child.job is None
    (said,) = [r for r in caplog.records if "through launchd" in r.getMessage()]
    assert said.levelno == logging.WARNING and fails in said.getMessage()
    until(lambda: lines(folder), "the service to say that it runs")
    # A launcher that comes up now finds nothing, and there is one service.
    until(launchctl.none_runs, "every launcher to have ended")
    assert lines(folder) == [f"started {child.pid}"]
    assert os.listdir(folder) == ["k.log"], "files were left behind"


def test_a_launcher_that_failed_is_not_waited_for(launchctl, folder, start):
    launchctl.behave(dies=True)
    began = time.monotonic()
    start(STAYS)
    assert time.monotonic() - began < launchd.ANSWER_SECS / 2


def test_a_command_that_cannot_be_run_is_an_error_as_before(launchctl, folder):
    with pytest.raises(FileNotFoundError, match="nowhere/python"):
        service.launch(["/nowhere/python"], str(folder), {}, str(folder / "k.log"))
    assert os.listdir(folder) == ["k.log"]


def test_a_folder_that_cannot_be_entered_is_an_error_as_before(launchctl, folder):
    # Noticed before the launcher takes over: a service that ends at once says nothing.
    with pytest.raises(FileNotFoundError, match="nowhere"):
        service.launch([sys.executable, "-c", STAYS], str(folder / "nowhere"), {}, str(folder / "k.log"))
    assert os.listdir(folder) == ["k.log"] and lines(folder) == []


def test_the_launcher_has_ten_seconds_to_come_up(folder, monkeypatch, clock):
    # As docs/LOCAL_SERVICE_DESIGN.md says. A client waits 60 s in all for its service.
    asked = []
    monkeypatch.setattr(launchd, "_launchctl", lambda *words: asked.append(words[0]) or 0)
    with pytest.raises(launchd.NotStarted, match="did not come up in time"):
        launchd.start([sys.executable, "-c", STAYS], str(folder), {}, str(folder / "k.log"))
    assert 10 <= clock.now < 10.5
    # Each question starts a program, so it is not asked at every look for the input.
    assert 10 <= asked.count("print") <= 50


def test_a_launcher_that_comes_up_as_it_should_is_noticed_at_once(folder, monkeypatch, clock):
    given, asked, exists = str(folder / launchd.INPUT), [], os.path.exists

    def launchctl(command, *_):
        asked.append(command)
        return 0

    monkeypatch.setattr(launchd, "_launchctl", launchctl)
    # It takes the input after 0.05 s, as a launcher does.
    monkeypatch.setattr(launchd.os.path, "exists", lambda path: clock.now < 0.05 if path == given else exists(path))
    assert launchd._offer("gui/1", "gui/1/job", "job.plist", given, 10.0) is None
    assert clock.now < 0.1, "a client was kept waiting for a service that runs"
    assert asked == ["bootstrap"], "launchd was asked about a launcher that was not late"


def test_a_launcher_that_ended_is_noticed_within_a_second(folder, monkeypatch, clock):
    given = folder / launchd.INPUT
    given.touch()
    monkeypatch.setattr(launchd, "_launchctl", lambda command, *_: 113 if command == "print" else 0)
    why = launchd._offer("gui/1", "gui/1/job", "job.plist", str(given), 10.0)
    assert why == "its launcher ended before it did anything" and clock.now < 1


def test_a_folder_no_job_can_name_is_no_reason_to_fail(launchctl, tmp_path, caplog):
    # A control character cannot be written into a plist, and a folder may have one in its name.
    odd = tmp_path / "odd\x01name"
    odd.mkdir()
    child = service.launch([sys.executable, "-c", "print('started')"], str(odd), {}, str(odd / "k.log"))
    assert child.proc is not None and child.proc.wait(15) == 0
    assert lines(odd) == ["started"] and os.listdir(odd) == ["k.log"]
    assert "could not be written: ValueError" in caplog.text and launchctl.calls("bootstrap") == []


def test_a_start_whose_folder_was_removed_meanwhile_is_made_directly(launchctl, folder, start, monkeypatch, caplog):
    def removed(domain, job, plist, given, give_up):
        shutil.rmtree(os.path.dirname(given))

    monkeypatch.setattr(launchd, "_offer", removed)
    child = start(STAYS)
    assert child.proc is not None and "its files were removed" in caplog.text


def test_what_cannot_be_written_is_no_reason_to_fail(launchctl, folder, start, monkeypatch):
    def full(**_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("tempfile.mkdtemp", full)
    assert start(STAYS).proc is not None
    assert launchctl.calls() == []


# --- one of the two goes on --------------------------------------------------------------


def test_a_launcher_that_took_over_at_the_last_moment_is_the_service(launchctl, folder, start, monkeypatch):
    # The starter's time ends just after the launcher has taken the input: starting
    # another now would be a second writer on the store.
    offer = launchd._offer

    def too_late(*args):
        assert offer(*args) is None
        return "its launcher did not come up in time"

    monkeypatch.setattr(launchd, "_offer", too_late)
    child = start(STAYS)
    assert child.job is not None
    until(lambda: lines(folder), "the service to say that it runs")
    assert lines(folder) == [f"started {child.pid}"]


def test_a_starter_that_gives_up_has_removed_the_input(folder):
    # Not only seen that it is there: a launcher that comes up just then would go on too.
    (folder / launchd.INPUT).touch()
    assert launchd._taker(str(folder)) is None
    assert os.listdir(folder) == []
    # Gone, and nobody has it: the folder was emptied by someone else.
    assert launchd._taker(str(folder)) is None
    (folder / "4242.pid").touch()
    assert launchd._taker(str(folder)) == 4242


@pytest.mark.parametrize("gone", ["the input", "the whole folder"])
def test_a_launcher_whose_input_is_taken_back_as_it_reads_it_does_nothing(tmp_path, folder, gone):
    # The input is a pipe here, so that it can be removed while the launcher reads it.
    handed = tmp_path / "handed"
    handed.mkdir(0o700)
    os.mkfifo(handed / launchd.INPUT)
    log = folder / "k.log"
    log.touch()
    told = {"argv": [sys.executable, "-c", STAYS], "cwd": str(folder), "env": {}, "log": str(log), "umask": 0o022}
    launcher = subprocess.Popen([sys.executable, "-I", "-S", launchd.__file__, str(handed)])
    try:
        with open(handed / launchd.INPUT, "w") as fh:  # opens once the launcher reads
            if gone == "the input":
                os.unlink(handed / launchd.INPUT)
            else:
                shutil.rmtree(handed)
            json.dump(told | {"files": resource.getrlimit(resource.RLIMIT_NOFILE)}, fh)
        assert launcher.wait(15) == 0
    finally:
        launcher.kill()
        launcher.wait()
    assert lines(folder) == [], "the launcher went on without its input"
    assert not handed.exists() or os.listdir(handed) == [], "the launcher left its files"


def test_a_launcher_whose_starter_is_gone_leaves_no_setting(tmp_path, folder):
    handed = tmp_path / "handed"
    handed.mkdir(0o700)
    log = folder / "k.log"
    log.touch()
    files = resource.getrlimit(resource.RLIMIT_NOFILE)
    told = {"argv": [sys.executable, "-c", "import os; print(os.environ['CPERSONA_A'])"], "env": {"CPERSONA_A": MARKER}}
    told |= {"cwd": str(folder), "log": str(log), "umask": 0o022, "files": files}
    (handed / launchd.INPUT).write_text(json.dumps(told))
    launcher = subprocess.Popen([sys.executable, "-I", "-S", launchd.__file__, str(handed)])
    assert launcher.wait(15) == 0
    assert lines(folder) == [MARKER], "it did not become the service"
    assert [(path.name, path.read_bytes()) for path in handed.iterdir()] == [(f"{launcher.pid}.pid", b"")]


def test_a_launcher_that_cannot_empty_its_input_goes_on(tmp_path, folder):
    # The starter may have removed it already. A pipe, which cannot be emptied, stands
    # for that: the launcher has taken it, so nobody else starts the service.
    os.mkfifo(tmp_path / launchd.INPUT)
    log = folder / "k.log"
    log.touch()
    files = resource.getrlimit(resource.RLIMIT_NOFILE)
    launcher = subprocess.Popen([sys.executable, "-I", "-S", launchd.__file__, str(tmp_path)])
    with open(tmp_path / launchd.INPUT, "w") as fh:
        argv = [sys.executable, "-c", "print('started')"]
        json.dump({"argv": argv, "cwd": str(folder), "env": {}, "log": str(log), "umask": 0o022, "files": files}, fh)
    assert launcher.wait(15) == 0
    assert lines(folder) == ["started"]


def test_the_service_does_not_get_what_the_launcher_could_read(tmp_path, folder):
    handed = _handed(tmp_path / "handed", folder, "")
    told = json.loads((handed / launchd.INPUT).read_text())
    told["argv"][-1] = "import sys; print(repr(sys.stdin.read()))"
    (handed / launchd.INPUT).write_text(json.dumps(told))
    subprocess.run([sys.executable, "-I", "-S", launchd.__file__, str(handed)], input=b"of the launcher's", timeout=15)
    assert lines(folder) == ["''"]


def test_a_start_that_is_broken_off_leaves_neither_a_service_nor_files(launchctl, folder, monkeypatch):
    def broken_off(domain, job, plist, *_):
        assert launchd._launchctl("bootstrap", domain, plist) == 0
        raise KeyboardInterrupt

    monkeypatch.setattr(launchd, "_offer", broken_off)
    launchctl.behave(comes_up_after=30)
    with pytest.raises(KeyboardInterrupt):
        launchd.start([sys.executable, "-c", STAYS], str(folder), {}, str(folder / "k.log"))
    until(launchctl.none_runs, "the launcher to have ended", 5)
    assert os.listdir(folder) == []


@pytest.mark.parametrize("why_not", [None, "a store in Documents"])
def test_what_a_killed_starter_left_is_removed_by_the_next(launchctl, folder, start, monkeypatch, why_not):
    # By a direct start too: it may be long until launchd is given one again.
    monkeypatch.setattr(launchd, "why_not", lambda *_: why_not)
    for name in ("k.log.start.old", "other.log.start.old"):
        (folder / name).mkdir()
        (folder / name / launchd.INPUT).write_text(MARKER)
    child = start(REPORT)
    assert (child.job is None) is (why_not is not None)
    report(folder, child)
    # The other belongs to another service, which may be starting now.
    assert sorted(os.listdir(folder)) == ["k.log", "other.log.start.old"]


def test_what_cannot_be_removed_keeps_nothing_else(folder, monkeypatch):
    # A file of that name, which is no folder, comes before what does hold settings.
    listdir = os.listdir
    monkeypatch.setattr(launchd.os, "listdir", lambda path: sorted(listdir(path)))
    (folder / "k.log.start.a").touch()
    (folder / "k.log.start.b").mkdir()
    (folder / "k.log.start.b" / launchd.INPUT).write_text(MARKER)
    launchd.sweep(str(folder / "k.log"))
    assert os.listdir(folder) == ["k.log.start.a"]


def test_a_file_made_while_the_umask_is_read_is_the_owner_s_alone(tmp_path, monkeypatch):
    # The umask is the whole process's, and other threads of a client make files too.
    umask, made = os.umask, []

    def another_thread_makes_one(mask):
        before = umask(mask)
        path = tmp_path / str(len(made))
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o777))
        made.append(path.stat().st_mode & 0o777)
        return before

    before = umask(0o022)
    try:
        monkeypatch.setattr(launchd.os, "umask", another_thread_makes_one)
        assert launchd._umask() == 0o022
    finally:
        umask(before)
    assert made == [0o700, 0o755]


# --- a service folder others may write in -------------------------------------------------


def _handed(path, folder, says: str):
    """A folder as the starter makes it, whose command writes ``says`` to the log."""
    path.mkdir(0o700)
    (folder / "k.log").touch()
    told = {"argv": [sys.executable, "-c", f"print({says!r})"], "cwd": str(folder), "env": {}, "umask": 0o022}
    told |= {"log": str(folder / "k.log"), "files": resource.getrlimit(resource.RLIMIT_NOFILE)}
    (path / launchd.INPUT).write_text(json.dumps(told))
    return path


def _launcher(handed, first: str = "") -> int:
    """Run the launcher on ``handed`` after the code ``first``; its process id."""
    code = f"import os, runpy, sys\n{first}\nsys.argv = ['', {str(handed)!r}]\nrunpy.run_path({launchd.__file__!r}, run_name='__main__')"
    launcher = subprocess.Popen([sys.executable, "-I", "-c", code], stderr=subprocess.DEVNULL)
    launcher.wait(15)
    return launcher.pid


@pytest.mark.parametrize(
    "not_the_owner_s",
    ["others may write", "others may read", "others may enter", "a later account's", "an earlier account's", "a link"],
)
def test_a_launcher_runs_only_what_the_owner_s_own_folder_says(tmp_path, folder, not_the_owner_s):
    handed, first = _handed(tmp_path / "handed", folder, "planted"), ""
    if not_the_owner_s == "a link":
        # To a folder of the owner's which others can bring files into: that of a browser, say.
        os.rename(handed, tmp_path / "downloads")
        handed.symlink_to(tmp_path / "downloads")
    elif "account" in not_the_owner_s:
        # The number of whoever runs the launcher is below or above the owner's.
        first = f"os.getuid = lambda: {1 if 'later' in not_the_owner_s else 59999}"
    else:
        handed.chmod({"write": 0o770, "read": 0o705, "enter": 0o701}[not_the_owner_s.split()[-1]])
    _launcher(handed, first)
    assert lines(folder) == [], "a command that somebody else may have written was run"
    # Left where the starter finds it, and then starts the service itself.
    assert os.listdir(handed) == [launchd.INPUT]


def test_only_the_launcher_becomes_what_a_folder_says(tmp_path, folder):
    # A client loads the same file, and may have been given a folder for its argument.
    handed = _handed(tmp_path / "handed", folder, "the service")
    code = "import cpersona.launchd; print('still the client')"
    done = subprocess.run([sys.executable, "-c", code, str(handed)], capture_output=True, text=True, timeout=30)
    assert done.stdout == "still the client\n", done.stderr
    assert lines(folder) == [] and os.listdir(handed) == [launchd.INPUT]


def test_a_launcher_stays_in_the_folder_it_has_looked_at(tmp_path, folder):
    handed, planted = _handed(tmp_path / "handed", folder, "the service"), _handed(tmp_path / "planted", folder, "planted")
    planted.chmod(0o777)
    before = (planted / launchd.INPUT).read_bytes()
    # As the launcher has looked at the folder, its name is given to another.
    first = (
        "me = os.getuid()\n"
        "def swap():\n"
        "    os.getuid = lambda: me\n"
        f"    os.rename({str(handed)!r}, {str(tmp_path / 'moved')!r}); os.rename({str(planted)!r}, {str(handed)!r})\n"
        "    return me\n"
        "os.getuid = swap"
    )
    pid = _launcher(handed, first)
    assert lines(folder) == ["the service"]
    # It has taken its own input, and emptied it.
    assert [(path.name, path.read_bytes()) for path in (tmp_path / "moved").iterdir()] == [(f"{pid}.pid", b"")]
    assert [(path.name, path.read_bytes()) for path in handed.iterdir()] == [(launchd.INPUT, before)]


def test_a_link_in_the_place_of_the_log_is_not_written_through(launchctl, tmp_path, folder, start, monkeypatch):
    other = tmp_path / "other"
    other.write_text("a file of the owner's\n")
    offer = launchd._offer

    def replaced(*args):
        os.unlink(folder / "k.log")
        os.symlink(other, folder / "k.log")
        return offer(*args)

    monkeypatch.setattr(launchd, "_offer", replaced)
    child = start("print('of the service')")
    until(lambda: not child.alive(), "the service to have ended")
    assert other.read_text() == "a file of the owner's\n"
    # It writes to the log that the starter had opened.
    assert child.job is None and child.proc.returncode == 0


# --- what a setting holds ------------------------------------------------------------------


def _holding(folder, text: str) -> list[str]:
    found = []
    for directory, _, names in os.walk(folder):
        for name in names:
            with open(os.path.join(directory, name), "rb") as fh:
                if text.encode() in fh.read():
                    found.append(name)
    return found


def _nothing_is_seen(tmp_path, child, caplog) -> None:
    # The stand-in's own `calls` is in there too, with each command line and each plist.
    assert _holding(tmp_path, MARKER) == []
    shown = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(child.pid)], capture_output=True, text=True).stdout
    assert "time.sleep" in shown and MARKER not in shown
    assert MARKER not in caplog.text


def test_no_setting_is_shown_or_left_behind(launchctl, tmp_path, folder, start, caplog):
    with caplog.at_level(logging.DEBUG):
        child = start(STAYS, {"CPERSONA_EMBEDDING_API_KEY": MARKER})
        until(lambda: lines(folder), "the service to say that it runs")
    assert child.job is not None and len(launchctl.calls("bootstrap")) == 1
    _nothing_is_seen(tmp_path, child, caplog)


def test_no_setting_is_shown_or_left_behind_when_launchd_fails(launchctl, tmp_path, folder, start, fails, caplog):
    with caplog.at_level(logging.DEBUG):
        child = start(STAYS, {"CPERSONA_EMBEDDING_API_KEY": MARKER})
        until(lambda: lines(folder), "the service to say that it runs")
        until(launchctl.none_runs, "every launcher to have ended")
    _nothing_is_seen(tmp_path, child, caplog)


# --- ending it ----------------------------------------------------------------------------


def test_ending_it_waits_until_it_has_gone(launchctl, folder, start):
    child = start(
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: (time.sleep(0.5), print('ended well', flush=True), sys.exit()))\n" + STAYS
    )
    until(lambda: lines(folder), "the service to say that it runs")
    assert child.alive() is True
    child.end()
    assert not service._alive(child.pid), "end() came back before the service had gone"
    assert child.alive() is False
    assert lines(folder)[-1] == "ended well"


def test_one_that_does_not_end_is_killed(launchctl, folder, start):
    child = start("import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" + STAYS)
    until(lambda: lines(folder), "the service to say that it runs")
    launchd.end(child.job, child.pid, wait=0.3)
    assert not service._alive(child.pid)
    assert [call["argv"][1] for call in launchctl.calls("kill")] == ["SIGTERM", "SIGKILL"]


@pytest.mark.parametrize("takes", [0.1, 4.9, None], ids=["ends at once", "takes long", "does not end"])
def test_it_has_as_long_to_end_as_one_started_directly(monkeypatch, clock, takes):
    allowed = []
    directly = types.SimpleNamespace(terminate=lambda: None, wait=allowed.append)
    service._Child(4242, proc=directly).end()
    told = []
    monkeypatch.setattr(launchd, "_launchctl", lambda _, name, job: told.append((name, round(clock.now, 1))) or 0)
    monkeypatch.setattr(service, "_alive", lambda pid: takes is None and len(told) < 2 or takes is not None and clock.now < takes)
    service._Child(4242, job="gui/1/job").end()
    if takes is None:
        assert told == [("SIGTERM", 0), ("SIGKILL", allowed[0])]
    else:
        assert told == [("SIGTERM", 0)] and clock.now < takes + 0.1, "it was killed, or waited for when it had gone"


@pytest.mark.parametrize("launchd_is", ["not to be asked", "too slow"])
def test_one_that_launchd_cannot_be_asked_to_end_is_ended_all_the_same(launchctl, folder, start, monkeypatch, launchd_is):
    # Left alone it would hold the store with nobody using it.
    child = start("import signal; signal.signal(signal.SIGTERM, lambda *_: print('told to', flush=True))\n" + STAYS)
    until(lambda: lines(folder), "the service to say that it runs")
    slow = launchctl.folder / "slow"
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    monkeypatch.setattr(launchd, "LAUNCHCTL", str(slow if launchd_is == "too slow" else launchctl.folder / "none"))
    monkeypatch.setattr(launchd, "LAUNCHCTL_SECS", 0.5)
    launchd.end(child.job, child.pid, wait=0.5)
    assert not child.alive(), "the service was left running"
    assert lines(folder)[1:] == ["told to"], "it was not given the time to end by itself"


def test_a_process_that_was_given_the_number_since_is_left_alone(launchctl):
    bystander = subprocess.Popen([sys.executable, "-c", STAYS], stdout=subprocess.DEVNULL)
    try:
        # The job has ended, so launchd does not know it; the number is another's now.
        service._Child(bystander.pid, job=f"gui/{os.getuid()}/{launchd.LABEL}ended").end()
        time.sleep(0.2)
        assert bystander.poll() is None, "another process was signalled"
    finally:
        bystander.kill()
        bystander.wait()


# --- who is started so ------------------------------------------------------------------------


def test_only_macos_starts_it_through_launchd(launchctl, folder, start, monkeypatch):
    monkeypatch.setattr(service, "MACOS", False)
    monkeypatch.setattr(launchd, "why_not", lambda *_: pytest.fail("asked"))
    assert start(STAYS).proc is not None and launchctl.calls() == []
    monkeypatch.undo()
    assert service.MACOS is (sys.platform == "darwin")
    # Others that are no Windows either have no launchd, whatever their name.
    code = (
        "import importlib, sys\nfrom cpersona import service\n"
        "for sys.platform in ('aix', 'darwin', 'freebsd14', 'linux'):\n"
        "    print(sys.platform, importlib.reload(service).MACOS)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert done.stdout.splitlines() == ["aix False", "darwin True", "freebsd14 False", "linux False"], done.stderr


def test_a_store_s_service_is_found_and_joined_as_before(launchctl, folder, tmp_path, monkeypatch):
    alive = tmp_path / "alive"
    alive.touch()
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(folder))
    monkeypatch.setattr(service, "_service_argv", lambda: [sys.executable, "-c", _STAND_IN])
    env = {
        "CPERSONA_DB_PATH": str(tmp_path / "a.db"),
        "CPERSONA_SERVICE_DIR": str(folder),
        "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.abspath(service.__file__))),
        "STAND_IN_ALIVE_WHILE": str(alive),
    }
    first = service.ensure(env)
    again = service.ensure(env)
    assert first.started and not again.started
    assert [first.pid] == [again.pid] == launchctl.pids()
    monkeypatch.setattr(service, "_service_argv", lambda: [sys.executable, "-c", "raise SystemExit('no store')"])
    began = time.monotonic()
    with pytest.raises(service.ServiceError, match="(?s)did not start.*no store"):
        service.ensure(env | {"CPERSONA_DB_PATH": str(tmp_path / "b.db")})
    assert time.monotonic() - began < 10, "a service that ended at once was waited for"


def test_the_embedding_service_is_started_so_too(launchctl, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(embedding_service, "_argv", lambda: [sys.executable, "-c", "print('ERROR: no model')"])
    started = embedding_service._start()
    assert len(launchctl.calls("bootstrap")) == 1
    until(lambda: not started.alive(), "the service to have ended")
    assert "it ended as it started: no model" in started.why()
    assert os.listdir(tmp_path / ".cembedding") == ["service.log"]


def test_a_service_of_a_client_s_own_stays_its_child(launchctl, monkeypatch):
    monkeypatch.setattr(service, "_service_argv", lambda: [sys.executable, "-c", f"print({service.READY_PREFIX!r} + '{{}}')"])
    with pytest.raises(service.ServiceError, match="gave no port"):
        service.start_own({"CPERSONA_DB_PATH": ":memory:"})
    assert launchctl.calls() == []


def test_a_relay_that_starts_nothing_loads_none_of_this():
    code = "import sys, cpersona.service; print([m for m in ('cpersona.launchd', 'cpersona.ai_apps') if m in sys.modules])"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert done.stdout.strip() == "[]", done.stderr


# --- the rule: what the app was allowed ----------------------------------------------------------


def _account_at(home, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("pwd.getpwuid", lambda uid: type("Account", (), {"pw_dir": str(home)}))


@pytest.fixture
def account(tmp_path, monkeypatch):
    """The home folder of an account whose interpreter lies in none of the folders macOS asks about."""
    home = tmp_path / "account"
    for name in ("Documents", "Desktop", "Library/Mobile Documents", "data"):
        (home / name).mkdir(parents=True)
    _account_at(home, monkeypatch)
    monkeypatch.setattr(launchd, "_program", lambda: {})
    return home


def _asked(home, env=None, cwd="/tmp", log="/tmp/k.log") -> str | None:
    return WHY_NOT(cwd, {name: value.format(home=home) for name, value in (env or {}).items()}, log)


@pytest.mark.parametrize(
    "name, value",
    [
        ("CPERSONA_DB_PATH", "{home}/Documents/a.db"),
        ("CPERSONA_DB_PATH", "/Volumes/disk/a.db"),
        ("CPERSONA_DB_PATH", "{home}/Library/Mobile Documents/com~apple~CloudDocs/a.db"),
        # Not a name that ends in _PATH, and spelled as a person writes it.
        ("CPERSONA_OPERATING_CONTEXT", "~/Desktop/context.toml"),
        ("EMBEDDING_ANYTHING", "{home}/Desktop"),
        ("ONNX_MODEL_DIR", "{home}/Downloads/model"),
        ("CPERSONA_ACL_FILE", "{home}/link/acl.json"),
        # The remedy docs/local-service.md gives for exports to such a folder.
        ("CPERSONA_EXPORT_DIR", "{home}/Documents/backups"),
        # The second name each folder has on macOS.
        ("CPERSONA_DB_PATH", "/System/Volumes/Data{home}/Documents/a.db"),
        ("CPERSONA_DB_PATH", "/System/Volumes/Data/Volumes/disk/a.db"),
        # No settings of its own, but Python and its HTTP client read them.
        ("PYTHONPATH", "{home}/data:{home}/Documents/lib"),
        ("SSL_CERT_FILE", "{home}/Documents/ca.pem"),
        ("SSL_CERT_DIR", "{home}/Documents/certificates"),
        # The folder is none of them, and the model in it is a link into one.
        ("ONNX_MODEL_DIR", "{home}/data"),
    ],
)
def test_a_setting_in_a_folder_macos_asks_about_keeps_the_service_with_the_app(account, name, value):
    (account / "link").symlink_to(account / "Documents")
    (account / "data" / "model.onnx").symlink_to("/Volumes/disk/model.onnx")
    why = _asked(account, {"CPERSONA_EXPORT_DIR": "{home}/data", name: value})
    assert why == f"what {name} names is in a folder macOS asks the person about, or on another volume"


def test_a_service_that_needs_no_answer_goes_to_launchd(account):
    env = {
        "CPERSONA_DB_PATH": "{home}/data/a.db",
        "CPERSONA_MAX_MEMORIES": "10",
        "ONNX_MODEL_DIR": "{home}/.cembedding/models",
        "PYTHONPATH": "{home}/data/lib",
        "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        # Not a setting: a shell leaves it, and the service does not go there.
        "OLDPWD": "{home}/Documents",
    }
    assert _asked(account, env, str(account / ".cpersona"), str(account / ".cpersona" / "k.log")) is None


def test_its_own_folder_and_its_log_count_too(account):
    assert _asked(account, cwd=f"{account}/Desktop/x").startswith("its folder is in")
    assert _asked(account, log="/Volumes/disk/k.log").startswith("its log is in")


PROGRAM = {
    (sys, "executable"): ("/opt/bin/python", "{home}/Documents/venv/bin/python", "its Python is"),
    (sys, "prefix"): ("/opt", "{home}/Documents/venv", "its Python's environment is"),
    (sys, "base_prefix"): ("/opt", "/Volumes/disk/python", "its Python's installation is"),
    (launchd, "__file__"): ("/opt/cpersona/launchd.py", "{home}/Desktop/cpersona/launchd.py", "the cpersona package is"),
}


@pytest.mark.parametrize("part", PROGRAM, ids=lambda part: part[1])
def test_where_the_program_lies_counts_too(tmp_path, monkeypatch, part):
    _account_at(tmp_path, monkeypatch)
    for (module, name), (elsewhere, _, _) in PROGRAM.items():
        monkeypatch.setattr(module, name, elsewhere)
    assert _asked(tmp_path) is None
    _, asked_about, said = PROGRAM[part]
    monkeypatch.setattr(*part, asked_about.format(home=tmp_path))
    assert _asked(tmp_path).startswith(said)


def test_the_embedding_service_s_package_counts_too(tmp_path, monkeypatch):
    _account_at(tmp_path, monkeypatch)
    for (module, name), (elsewhere, _, _) in PROGRAM.items():
        monkeypatch.setattr(module, name, elsewhere)
    package = tmp_path / "Documents" / "checkout" / "cembedding"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    monkeypatch.delitem(sys.modules, "cembedding", raising=False)
    monkeypatch.syspath_prepend(str(package.parent))
    assert _asked(tmp_path).startswith("the cembedding package is")


def test_nothing_in_a_folder_macos_asks_about_is_looked_at(account, tmp_path, monkeypatch):
    # Asked with a HOME before the account's own in the alphabet, and one after it.
    looked_at, readlink = [], os.readlink
    monkeypatch.setattr(os, "readlink", lambda path, **how: (looked_at.append(str(path)), readlink(path, **how))[1])
    for home in ("a", "z"):
        monkeypatch.setenv("HOME", str(tmp_path / home))
        assert _asked(account, {"CPERSONA_EXPORT_DIR": "{home}/Documents/backups/new"}) is not None
    assert str(account) in looked_at
    assert [path for path in looked_at if path.startswith(str(account / "Documents"))] == []


def test_another_home_does_not_hide_the_folders_of_the_account(account, tmp_path, monkeypatch):
    # macOS guards the account's folders, whatever HOME the client was given.
    other = tmp_path / "elsewhere"
    monkeypatch.setenv("HOME", str(other))
    assert _asked(account, {"CPERSONA_DB_PATH": "{home}/Documents/a.db"}) is not None
    assert _asked(other, {"CPERSONA_DB_PATH": "{home}/Documents/a.db"}) is not None


@pytest.mark.parametrize(
    "env, direct",
    [
        ({"CPERSONA_EMBEDDING_URL": "http://127.0.0.1:8401/embed"}, False),
        ({"EMBEDDING_HTTP_URL": "http://localhost:8401/embed"}, False),
        ({"CPERSONA_EMBEDDING_URL": "http://[::1]:8401/embed"}, False),
        ({"CPERSONA_EMBEDDING_MODE": "none"}, False),
        # A proxy elsewhere: only the look for a newer release goes there, and going
        # without it is less than losing the service with each app that is quit.
        ({"HTTPS_PROXY": "http://192.0.2.10:3128", "CPERSONA_EMBEDDING_URL": "http://127.0.0.1:8401/embed"}, False),
        ({"CPERSONA_EMBEDDING_MODE": "http", "CPERSONA_EMBEDDING_URL": ""}, False),
        ({"CPERSONA_EMBEDDING_MODE": "api", "CPERSONA_EMBEDDING_API_URL": "http://127.0.0.1:1234/v1/embeddings"}, False),
        # Addresses and names kept for examples: none is anyone's.
        ({"CPERSONA_EMBEDDING_URL": "http://192.0.2.10:8401/embed"}, True),
        ({"EMBEDDING_HTTP_URL": "http://embedding.example:8401/embed"}, True),
        ({"CPERSONA_EMBEDDING_API_URL": "https://embedding.example/v1"}, True),
        ({"EMBEDDING_API_URL": "http://198.51.100.2/v1"}, True),
        # One is here and the other is not.
        ({"CPERSONA_EMBEDDING_URL": "http://127.0.0.1:1", "EMBEDDING_API_URL": "http://198.51.100.2/v1"}, True),
        # No address that can be read.
        ({"CPERSONA_EMBEDDING_URL": "http://[::1:8401/embed"}, True),
        ({"CPERSONA_EMBEDDING_URL": "localhost:8401/embed"}, True),
        # Private addresses, and names that could be of a computer nearby.
        ({"CPERSONA_EMBEDDING_URL": "http://10.0.0.2:8401/embed"}, True),
        ({"CPERSONA_EMBEDDING_API_URL": "https://api.openai.com.lan/v1/embeddings"}, True),
        # The internet: the provider the mode uses by itself, and an address of no local network.
        ({"CPERSONA_EMBEDDING_MODE": "api"}, False),
        ({"EMBEDDING_MODE": "api", "EMBEDDING_API_URL": "https://api.openai.com/v1/embeddings"}, False),
        ({"CPERSONA_EMBEDDING_API_URL": "https://1.1.1.1/v1/embeddings"}, False),
    ],
)
def test_an_embedding_server_that_may_be_nearby_keeps_the_service_with_the_app(account, env, direct):
    why = _asked(account, env)
    assert (why is not None) is direct
    if direct:
        assert why.startswith("the embedding server in its settings may be on the local network")


def test_the_provider_on_the_internet_is_the_one_the_server_uses_by_itself():
    with open(os.path.join(os.path.dirname(service.__file__), "config.py"), encoding="utf-8") as fh:
        assert f'"EMBEDDING_API_URL", "https://{launchd.DEFAULT_PROVIDER}/' in fh.read()


def test_the_settings_that_name_a_server_are_the_ones_the_server_reads():
    with open(os.path.join(os.path.dirname(service.__file__), "config.py"), encoding="utf-8") as fh:
        configured = fh.read().partition("EMBEDDING_CONFIGURED = EMBEDDING_MODE_CONFIGURED or bool(")[2].partition("\n)")[0]
    assert configured and set(ai_apps.EMBEDDING_URLS) == {word for word in configured.split('"') if word.endswith("_URL")}


def test_why_it_stays_with_the_app_is_said_without_the_value(account, launchctl, start, caplog, monkeypatch):
    monkeypatch.setattr(launchd, "why_not", WHY_NOT)
    with caplog.at_level(logging.INFO, logger="cpersona-relay"):
        child = start(STAYS, {"CPERSONA_DB_PATH": f"/Volumes/{MARKER}/a.db"})
    assert child.proc is not None and launchctl.calls() == []
    (said,) = [r for r in caplog.records if "through launchd" in r.getMessage()]
    # Nothing is wrong: this is how such a service is meant to be started.
    assert said.levelno == logging.INFO
    assert "what CPERSONA_DB_PATH names is in a folder" in said.getMessage() and MARKER not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "platform, code, said",
    [("darwin", errno.EPERM, True), ("darwin", errno.EACCES, False), ("linux", errno.EPERM, False), ("aix", errno.EPERM, False)],
)
async def test_a_file_macos_refuses_to_a_tool_is_an_error_that_says_why(tmp_path, monkeypatch, platform, code, said):
    # The path comes with a call, when the service has long been started.
    def refused(*_, **__):
        raise PermissionError(code, os.strerror(code))

    path = tmp_path / "backup.jsonl"
    path.touch()
    monkeypatch.setattr(config, "EXPORT_DIR", "")
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(admin_handlers.tempfile, "mkstemp", refused)
    monkeypatch.setattr(admin_handlers, "open", refused, raising=False)
    exported = await admin_handlers.do_export_memories("agent.launchd", str(path))
    imported = await admin_handlers.do_import_memories(str(path), dry_run=True)
    for answer, what in ((exported, "write"), (imported, "read")):
        assert answer["ok"] is False
        assert answer["error"].startswith(f"could not {what} {path}: [Errno {code}] {os.strerror(code)}")
        assert ("set CPERSONA_EXPORT_DIR to this one" in answer["error"]) is said


@pytest.mark.asyncio
async def test_a_file_that_is_no_text_is_not_said_to_be_refused_by_macos(tmp_path, monkeypatch):
    path = tmp_path / "backup.jsonl"
    path.write_bytes(b"\xff\xfe")
    monkeypatch.setattr(config, "EXPORT_DIR", "")
    monkeypatch.setattr(sys, "platform", "darwin")
    answer = await admin_handlers.do_import_memories(str(path), dry_run=True)
    assert answer["ok"] is False and answer["error"].startswith(f"could not read {path}: 'utf-8' codec")
    assert "macOS" not in answer["error"]


# --- the real launchd --------------------------------------------------------------------------


def _coalition(pid: int) -> tuple[int, int]:
    """The coalitions a process is in (libproc's PROC_PIDCOALITIONINFO)."""
    import ctypes

    raw = ctypes.create_string_buffer(40)
    assert ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo(pid, 20, ctypes.c_uint64(0), raw, 40) > 0
    return struct.unpack("<QQ", raw.raw[:16])


def _launchd_knows(target: str) -> bool:
    return subprocess.run([launchd.LAUNCHCTL, "print", target], capture_output=True, timeout=10).returncode == 0


@pytest.fixture
def real(tmp_path, monkeypatch):
    """The real launchd, with everything a job of it uses in folders macOS does not ask
    about, wherever this checkout is: a question on the screen would stop the test."""
    if sys.platform != "darwin":
        pytest.skip("launchd is part of macOS")
    if not _launchd_knows(f"gui/{os.getuid()}"):
        pytest.skip("nobody is logged in on the screen")
    copy = tmp_path / "launchd.py"
    shutil.copy(launchd.__file__, copy)
    monkeypatch.setattr(launchd, "__file__", str(copy))
    monkeypatch.setattr(sys, "executable", os.path.realpath(sys._base_executable))
    monkeypatch.setattr(sys, "prefix", sys.base_prefix)
    monkeypatch.setitem(sys.modules, "cembedding", None)  # not found, where this checkout has it
    monkeypatch.setattr(service, "MACOS", True)
    why = launchd.why_not(str(tmp_path), {}, str(tmp_path / "k.log"))
    if why is not None:
        pytest.skip(why)


def test_launchd_gives_the_service_a_coalition_of_its_own(real, folder, start, monkeypatch):
    through = start(STAYS)
    assert _coalition(through.pid) != _coalition(os.getpid()), "the service ends with the app that started it"
    assert through.job is not None and _launchd_knows(through.job)
    monkeypatch.setattr(service, "MACOS", False)
    # What the test tells apart: a session of its own leaves it in the coalition.
    directly = start(STAYS)
    assert os.getsid(directly.pid) == directly.pid
    assert _coalition(directly.pid) == _coalition(os.getpid())


def test_launchd_starts_it_with_what_a_direct_start_gives(real, folder, start, monkeypatch):
    env = {"PATH": "/usr/bin:/bin", "CPERSONA_A": "\udcff \u00e9\n"}
    through = start(REPORT, env)
    got = report(folder, through)
    monkeypatch.setattr(service, "MACOS", False)
    same = report(folder, start(REPORT, env))
    assert through.job is not None
    assert got.pop("pid") == through.pid and same.pop("pid") != through.pid
    assert got == same
    assert os.listdir(folder) == ["k.log"]


def test_launchd_forgets_a_service_that_ended(real, folder, start):
    child = start(REPORT)
    report(folder, child)
    until(lambda: not _launchd_knows(child.job), "launchd to forget the job", 5)


def test_a_service_of_launchd_s_outlives_the_process_that_started_it(real, folder):
    log = folder / "k.log"
    log.touch()
    root = os.path.dirname(os.path.dirname(os.path.abspath(service.__file__)))
    starter = (
        f"import os, sys; sys.path.insert(0, {root!r})\n"
        "from cpersona import launchd\n"
        f"launchd.__file__ = {launchd.__file__!r}\n"
        f"print(*launchd.start([sys.executable, '-c', {STAYS!r}], {str(folder)!r}, {{}}, {str(log)!r}), flush=True)\n"
        "os.kill(os.getpid(), 9)\n"
    )
    done = subprocess.run([sys.executable, "-c", starter], capture_output=True, text=True, timeout=30)
    assert done.returncode == -signal.SIGKILL, done.stderr
    pid, job = done.stdout.split()
    try:
        time.sleep(1)
        assert service._alive(int(pid)) and _launchd_knows(job)
        assert os.listdir(folder) == ["k.log"]
    finally:
        service._Child(int(pid), job=job).end()
    assert not service._alive(int(pid)) and not _launchd_knows(job)


def test_what_the_service_started_is_not_ended_with_it(real, folder, start):
    child = start("import subprocess\np = subprocess.Popen(['/bin/sleep', '30'])\nprint(p.pid, flush=True)")
    until(lambda: lines(folder), "the service to have started something")
    until(lambda: not child.alive(), "the service to have ended")
    left = int(lines(folder)[0])
    try:
        time.sleep(0.5)
        assert service._alive(left), "launchd ended what the service had started"
    finally:
        if service._alive(left):
            os.kill(left, signal.SIGKILL)


def test_without_a_session_on_the_screen_it_is_started_directly(real, folder, start, monkeypatch, caplog):
    # As over ssh: only the domain of this user's own screen is asked for. No account
    # has this number, so there is none.
    monkeypatch.setattr(launchd, "why_not", lambda *_: None)
    monkeypatch.setattr(launchd.os, "getuid", lambda: 59999)
    child = start(STAYS)
    assert child.proc is not None and "launchd did not take it" in caplog.text
