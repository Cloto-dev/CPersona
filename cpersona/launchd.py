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
itself. Two services must not come of it, so whichever of the two takes the input goes
on, and the system lets only one: the launcher renames it to its own process id, which
also tells the starter who has it, and a starter that gives up removes it. A launcher
that comes up later finds nothing and ends.

Only the standard library is imported at the top: the launcher runs without the package
on its path.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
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


def sweep(log: str) -> None:
    """Remove what a starter that was killed has left beside the file ``log``: the input
    of its launcher, with the settings in it perhaps.

    For every start of the service of ``log``, a direct one too: it may be long until
    launchd is given one again. The caller holds the lock of :func:`start`.
    """
    import shutil

    directory, prefix = os.path.dirname(log), os.path.basename(log) + FOLDER_MARK
    with contextlib.suppress(OSError):
        for name in os.listdir(directory):
            if name.startswith(prefix):
                shutil.rmtree(os.path.join(directory, name), ignore_errors=True)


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
    label = LABEL + secrets.token_hex(8)
    domain = f"gui/{os.getuid()}"
    job = f"{domain}/{label}"
    folder = plist = None
    try:
        try:
            folder = tempfile.mkdtemp(prefix=os.path.basename(log) + FOLDER_MARK, dir=os.path.dirname(log))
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
        except (OSError, ValueError) as e:  # ValueError: a path no plist can hold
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


def end(job: str, pid: int, wait: float = 5.0) -> None:
    """End the process ``pid`` of ``job`` and wait until it has gone; one that has not
    gone within ``wait`` seconds is killed.

    launchd is asked to, by the job and not by the process id: it forgets the job as the
    process ends, so another process that was given the number since is not signalled.
    Only where launchd cannot be asked, on a machine too busy to run launchctl say, is
    the process signalled by its number: left alone it would hold the store with nobody
    using it.
    """
    from cpersona import service

    for name in ("SIGTERM", "SIGKILL"):
        refused = _launchctl("kill", name, job)
        if refused:
            return  # there is no such job any more
        if refused is None:
            with contextlib.suppress(OSError):
                os.kill(pid, getattr(signal, name))
        give_up = time.monotonic() + wait
        while time.monotonic() < give_up:
            if not service._alive(pid):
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

#: The provider that mode ``api`` uses unless it is given another (cpersona/config.py).
DEFAULT_PROVIDER = "api.openai.com"
#: The variables beside the settings that name what the service reads; each may name
#: more than one path.
ALSO_READ = ("PYTHONPATH", "SSL_CERT_DIR", "SSL_CERT_FILE")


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

    from cpersona import ai_apps, embedding_model, service

    places = dataclasses.replace(ai_apps.Places.here(), platform="darwin")
    with contextlib.suppress(KeyError):
        # Whatever HOME says, macOS guards the folders of the account's own.
        places = dataclasses.replace(places, account=pwd.getpwuid(os.getuid()).pw_dir)
    # ONNX_: where the embedding service finds its model (cpersona/embedding_service.py).
    prefixes = (*service.SETTING_PREFIXES, "ONNX_")
    named = [(name, env[name]) for name in sorted(env) if name.startswith(prefixes)]
    if env.get("ONNX_MODEL_DIR"):  # its files may be links to where there is more room
        named += [("ONNX_MODEL_DIR", os.path.join(env["ONNX_MODEL_DIR"], file.name)) for file in embedding_model.FILES]
    # No settings of CPersona's, but Python and its HTTP client read what they name.
    named += [(name, path) for name in ALSO_READ for path in env.get(name, "").split(os.pathsep)]
    paths = [(f"what {name} names", os.path.expanduser(path)) for name, path in named]
    for what, path in [*paths, ("its folder", cwd), ("its log", log), *_program().items()]:
        if os.path.isabs(path) and places.asks_first(path):
            return f"{what} is in a folder macOS asks the person about, or on another volume"
    if _asks_elsewhere(env, ai_apps.EMBEDDING_URLS):
        return "the embedding server in its settings may be on the local network, which macOS asks the person about"
    return None


def _program() -> dict[str, str]:
    """Where what the service runs lies: the interpreter, its libraries, this package and
    the embedding service's, which may be a checkout elsewhere."""
    import importlib.util

    embedding = importlib.util.find_spec("cembedding")
    return {
        "its Python": sys.executable or "",
        "its Python's environment": sys.prefix,
        "its Python's installation": sys.base_prefix,
        "the cpersona package": os.path.dirname(os.path.abspath(__file__)),
        "the cembedding package": embedding.origin or "" if embedding else "",
    }


def _asks_elsewhere(env: dict[str, str], names: tuple[str, ...]) -> bool:
    """Whether the settings name an embedding server that may be on the local network;
    ``names`` are the settings that hold one. With mode ``api`` and no address the
    provider's is used (config.EMBEDDING_API_URL), which is on the internet.

    A proxy on another computer does not count. With an embedding server on this one,
    only the look for a newer release goes through it, and to go without that is less
    than to lose the service with every app that is quit.
    """
    return not all(_needs_no_answer(env[name]) for name in names if env.get(name))


def _needs_no_answer(url: str) -> bool:
    """Whether ``url`` is on this computer or, for certain, on the internet: macOS asks
    about neither. Most names could be of a computer nearby, and none is looked up."""
    import ipaddress
    from urllib.parse import urlsplit

    try:
        host = urlsplit(url).hostname or ""
        if host in ("localhost", DEFAULT_PROVIDER):
            return True
        address = ipaddress.ip_address(host)
        return address.is_loopback or address.is_global
    except ValueError:  # no address, but the name of a computer; or no URL
        return False


# --- the launcher ------------------------------------------------------------------


def _become(folder: str) -> None:
    """Become the process that :func:`start` wrote down in ``folder``; return when the
    starter has taken it back.

    What can fail is done, or asked, before the input is taken. The starter then finds
    this launcher ended and the input still there, and starts the process itself.

    What the input says is run, so it has to be the starter's: where others may write in
    the service's folder, they can put a folder of theirs, or a link, in the place of
    this one. Only the owner's own private folder is read, and it is worked in until the
    input is taken, so that every step is in the folder that was looked at, wherever its
    name leads to by then.
    """
    import fcntl
    import resource

    taken = f"{os.getpid()}{TAKEN_SUFFIX}"
    try:
        os.chdir(folder)
        its = os.stat(os.curdir)
        if not os.path.samestat(its, os.lstat(folder)) or its.st_uid != os.getuid() or its.st_mode & 0o077:
            return
        with open(INPUT, encoding="utf-8") as fh:
            told = json.load(fh)
        if not (os.access(told["argv"][0], os.X_OK) and os.access(told["cwd"], os.X_OK)):
            return
        os.umask(told["umask"])
        with contextlib.suppress(OSError, ValueError):
            resource.setrlimit(resource.RLIMIT_NOFILE, told["files"])
        # The starter has made the log; nothing is created here.
        with open(os.devnull) as nothing, open(told["log"], "r+b") as log:
            if not os.path.samestat(os.fstat(log.fileno()), os.lstat(told["log"])):
                return  # a link in its place, which the starter would not follow either
            fcntl.fcntl(log, fcntl.F_SETFL, fcntl.fcntl(log, fcntl.F_GETFL) | os.O_APPEND)
            os.dup2(nothing.fileno(), 0)
            os.dup2(log.fileno(), 1)
            os.dup2(log.fileno(), 2)
        os.rename(INPUT, taken)
    except FileNotFoundError:
        # Taken back; or the service's own folder is gone, which the starter finds out.
        return
    # The starter removes it as soon as it has read the name. If the starter is gone,
    # only the name is left.
    with contextlib.suppress(OSError):
        os.truncate(taken, 0)
    os.chdir(told["cwd"])
    os.execve(told["argv"][0], told["argv"], told["env"])


if __name__ == "__main__":
    _become(sys.argv[1])
