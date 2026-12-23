"""Starting a process that outlives the macOS app it is started from, by handing it to
launchd.

macOS keeps the processes an app starts in the app's coalition, whatever their session,
and ends what is left of a coalition a few seconds after the person quits its app from
the Dock. A service started by a client's relay was ended that way while other clients
used it (measured on macOS 27 in December 2026). A job of launchd's runs in a coalition
of its own.

The job is there only while its process is: nothing is written to
``~/Library/LaunchAgents``, nothing starts at login, and launchd forgets the job as the
process ends.

The launcher
------------
What a job is started with can be read by any program of the person (``launchctl
print``), and some settings are secrets. So the job is this file, run as a script, and
is given the name of a folder only the owner can enter. There it reads the command, the
environment and the rest from a file (:data:`INPUT`), and becomes the service with
``execve``, which keeps its process id. launchd's own variables do not reach the service.

Which of the two goes on
------------------------
The starter gives up on a launcher that does not come up in time, and starts the service
itself. Two services must not come of it, so whichever of the two removes the input goes
on, and the system lets only one remove it: a launcher that comes up later finds nothing
and ends. The launcher leaves its process id in the name of an empty file before it
removes the input, so a starter that finds the input gone knows who has it.

Only the standard library is imported at the top: the launcher runs without the package
on its path.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time

LAUNCHCTL = "/bin/launchctl"
#: The start of each job's name; the rest is new for every start, as launchd refuses a
#: name in use.
LABEL = "dev.cloto.cpersona.service."
#: How long the launcher may take to come up, which it does in about 0.05 s.
ANSWER_SECS = 10.0
#: How often launchd is asked whether a launcher that has not answered still runs.
ASK_SECS = 0.25
#: How long one question to launchd may take, which takes about 0.005 s.
LAUNCHCTL_SECS = 5.0

#: Between the log's name and the rest of the name of a start's folder.
FOLDER_MARK = ".start."
INPUT = "start.json"
TAKEN_SUFFIX = ".pid"


class NotStarted(Exception):
    """launchd has not started the process, and will not; the message says why, without
    the value of any setting."""


# --- the starter -------------------------------------------------------------------


def start(argv: list[str], cwd: str, env: dict[str, str], log: str) -> tuple[int, str]:
    """Start ``argv`` in ``cwd`` with ``env`` as a job of launchd's, its output added to
    the file ``log``; return its process id and what launchd calls the job.

    Raises :class:`NotStarted` when it has not come up within :data:`ANSWER_SECS`. The
    caller holds the lock under which the service of ``log`` is started.
    """
    import plistlib
    import secrets
    import shutil
    import tempfile

    from cpersona._vendored_mcp_common import fileperms

    give_up = time.monotonic() + ANSWER_SECS
    directory, prefix = os.path.dirname(log), os.path.basename(log) + FOLDER_MARK
    label = LABEL + secrets.token_hex(8)
    domain = f"gui/{os.getuid()}"
    job = f"{domain}/{label}"
    folder = plist = None
    try:
        try:
            # Left by a starter that was killed, with the settings in it perhaps.
            for name in os.listdir(directory):
                if name.startswith(prefix):
                    shutil.rmtree(os.path.join(directory, name), ignore_errors=True)
            folder = tempfile.mkdtemp(prefix=prefix, dir=directory)
            with fileperms.open_private(os.path.join(folder, INPUT)) as fh:
                told = {"argv": argv, "cwd": cwd, "env": env, "log": log, "umask": _umask(), "files": _open_files()}
                json.dump(told, fh)
            plist = os.path.join(folder, "job.plist")
            with fileperms.open_private(plist, "wb") as fh:
                plistlib.dump(
                    {
                        "Label": label,
                        "ProgramArguments": [sys.executable, "-I", "-S", os.path.abspath(__file__), folder],
                        "RunAtLoad": True,
                        "LaunchOnlyOnce": True,
                        # Not held back as background work is: a client waits for it.
                        "ProcessType": "Interactive",
                        # What the service starts is not ended with it, as it is not
                        # when the service is started directly.
                        "AbandonProcessGroup": True,
                    },
                    fh,
                )
        except OSError as e:
            raise NotStarted(f"what launchd needs could not be written: {type(e).__name__}") from None
        why = _offer(domain, job, plist, os.path.join(folder, INPUT), give_up)
        pid = _taker(folder)
        if pid is None:
            raise NotStarted(why or "its files were removed")
        return pid, job
    except BaseException:
        # A launcher that hangs, or a service whose starter is being stopped.
        if plist is not None:
            _launchctl("bootout", job)
        raise
    finally:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)


def _offer(domain: str, job: str, plist: str, given: str, give_up: float) -> str | None:
    """Hand the job to launchd and wait until its launcher has taken the input
    ``given``; return why it did not, or None."""
    refused = _launchctl("bootstrap", domain, plist)
    if refused is None:
        return "launchctl could not be run, or did not answer in time"
    if refused:
        # Over ssh, say, where the person has no session on the screen; or in a sandbox.
        return f"launchd did not take it (launchctl ended with {refused})"
    ask = time.monotonic() + ASK_SECS
    while os.path.exists(given):
        now = time.monotonic()
        if now >= give_up:
            return "its launcher did not come up in time"
        if now >= ask:
            if _launchctl("print", job):
                return "its launcher ended before it did anything"
            ask = now + ASK_SECS
        time.sleep(0.01)
    return None


def _taker(folder: str) -> int | None:
    """The process id of the launcher that has taken the input in ``folder``. None when
    none has, and then none will: the input is removed here."""
    try:
        os.unlink(os.path.join(folder, INPUT))
        return None
    except FileNotFoundError:
        pass
    with contextlib.suppress(FileNotFoundError):  # the whole folder, removed by someone
        for name in os.listdir(folder):
            if name.endswith(TAKEN_SUFFIX):
                return int(name.removesuffix(TAKEN_SUFFIX))
    return None


def end(job: str, wait: float = 5.0) -> None:
    """End the process of ``job`` and wait until it has gone; one that has not gone
    within ``wait`` seconds is killed.

    launchd is asked to, by the job and not by the process id: it forgets the job as the
    process ends, so another process that was given the number since is never signalled.
    """
    for name in ("SIGTERM", "SIGKILL"):
        if _launchctl("kill", name, job):
            return  # there is no such job any more
        give_up = time.monotonic() + wait
        while time.monotonic() < give_up:
            if _launchctl("print", job):
                return
            time.sleep(0.02)


def _launchctl(*words: str) -> int | None:
    """What ``launchctl`` ends with: 0, or another number when it refused, or when it
    was asked about a job there is not. None when it could not be run or did not end in
    time. What it writes is meant for a person, and is not read."""
    try:
        return subprocess.run(
            [LAUNCHCTL, *words],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=LAUNCHCTL_SECS,
            check=False,
        ).returncode
    except (OSError, subprocess.TimeoutExpired):
        return None


def _umask() -> int:
    # It can be read only by setting it. Set to the narrowest meanwhile, so that a file
    # another thread makes just then is not one others can read.
    mask = os.umask(0o077)
    os.umask(mask)
    return mask


def _open_files() -> tuple[int, int]:
    """How many files this process may have open, and how far it may raise that. launchd
    gives a job 256; a service started directly has what its client has."""
    import resource

    return resource.getrlimit(resource.RLIMIT_NOFILE)


# --- when it may not be launchd's --------------------------------------------------


def why_not(cwd: str, env: dict[str, str], log: str) -> str | None:
    """Why a service with these settings is to be started directly, or None.

    macOS asks the person whether an app may read some folders and reach the local
    network, and a service started directly goes by the answer the app has. A job of
    launchd's stands for itself: the person would be asked again, by the name of a
    Python, or the service refused without a word. So one that may need such an answer
    stays the app's. The reason names a setting and never its value.
    """
    import dataclasses
    import pwd

    from cpersona import ai_apps, service

    here = dataclasses.replace(ai_apps.Places.here(), platform="darwin")
    homes = {here.home}
    with contextlib.suppress(KeyError):
        # Whatever HOME says, macOS guards the folders of the account's own.
        homes.add(pwd.getpwuid(os.getuid()).pw_dir)
    places = [dataclasses.replace(here, home=home) for home in sorted(homes)]
    # ONNX_: where the embedding service finds its model (cpersona/embedding_service.py).
    prefixes = (*service.SETTING_PREFIXES, "ONNX_")
    paths = {f"what {name} names": os.path.expanduser(env[name]) for name in sorted(env) if name.startswith(prefixes)}
    paths |= {"its folder": cwd, "its log": log, **_program()}
    for what, path in paths.items():
        if os.path.isabs(path) and any(place.asks_first(path) for place in places):
            return f"{what} is in a folder macOS asks the person about, or on another volume"
    if _asks_elsewhere(env, ai_apps.EMBEDDING_URLS):
        return "the embedding server in its settings is not on this computer, and macOS asks about the local network"
    return None


def _program() -> dict[str, str]:
    """Where what the service runs lies: the interpreter, its libraries and this package."""
    return {
        "its Python": sys.executable or "",
        "its Python's environment": sys.prefix,
        "its Python's installation": sys.base_prefix,
        "the cpersona package": os.path.dirname(os.path.abspath(__file__)),
    }


def _asks_elsewhere(env: dict[str, str], names: tuple[str, ...]) -> bool:
    """Whether the settings name an embedding server on another computer, or one whose
    address cannot be read; ``names`` are the settings that hold one."""
    mode = env.get("CPERSONA_EMBEDDING_MODE") or env.get("EMBEDDING_MODE")
    if mode == "api" and not any(env.get(name) for name in names if name.endswith("_API_URL")):
        return True  # the default is a provider's (config.EMBEDDING_API_URL)
    return not all(_on_this_computer(env[name]) for name in names if env.get(name))


def _on_this_computer(url: str) -> bool:
    import ipaddress
    from urllib.parse import urlsplit

    try:
        host = urlsplit(url).hostname or ""
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:  # no address, but the name of a computer; or no URL
        return False


# --- the launcher ------------------------------------------------------------------


def _become(folder: str) -> None:
    """Become the process that :func:`start` wrote down in ``folder``; return when the
    starter has taken it back.

    Everything that can fail comes before the input is removed. The starter then finds
    this launcher ended and the input still there, and starts the process itself.
    """
    import resource

    given = os.path.join(folder, INPUT)
    taken = os.path.join(folder, f"{os.getpid()}{TAKEN_SUFFIX}")
    try:
        with open(given, encoding="utf-8") as fh:
            told = json.load(fh)
        if not os.access(told["argv"][0], os.X_OK):
            return
        os.chdir(told["cwd"])
        os.umask(told["umask"])
        with contextlib.suppress(OSError, ValueError):
            resource.setrlimit(resource.RLIMIT_NOFILE, told["files"])
        os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
        log = os.open(told["log"], os.O_WRONLY | os.O_APPEND)
        os.dup2(log, 1)
        os.dup2(log, 2)
        os.close(os.open(taken, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        os.unlink(given)
    except FileNotFoundError:
        # Taken back, and the folder may be gone with it; or the service's own folder is,
        # which the starter then finds out itself. What was made here is removed here, for
        # a starter that had already listed what it removes.
        with contextlib.suppress(OSError):
            os.unlink(taken)
        with contextlib.suppress(OSError):
            os.rmdir(folder)
        return
    os.execve(told["argv"][0], told["argv"], told["env"])


if __name__ == "__main__":
    _become(sys.argv[1])
