"""The files through which processes find a local service that one user shares.

A resident service is a long-lived process that serves loopback HTTP to every
client of one user on one machine; clients that find none start it. CPersona's
local service (cpersona/service.py) is one. These are the parts of finding and
running one that do not depend on what it serves, kept here so that another
server can copy them.

Files
-----
All in a directory only this user can enter (``fileperms.makedirs_private``):

``<name>.json``   the record: at least the port the service bound, its process id
                  and the token clients send. The service writes it once it is
                  listening (:func:`write_record`) and removes it as it ends
                  (:func:`withdraw_record`).
``<name>.lock``   held while a client finds or starts the service
                  (:func:`start_lock`), so two clients do not start two services.
``<name>.alive``  held by the service for as long as it runs
                  (:func:`hold_liveness`).
``<name>.hold``   there while the user keeps the service stopped (:func:`is_held`).

Whether a service is running is asked of ``<name>.alive``, never of the record:
the system drops the lock when the process ends, however it ends, while a
recorded process id and port outlive it (after a restart of the machine they can
belong to anything).
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import tempfile
import time

from cpersona._vendored_mcp_common import fileperms


class UnusableRecord(Exception):
    """The record exists but cannot be used; the message says why."""


def load_record(path: str) -> dict | None:
    """The record at ``path``; None when there is none.

    The record carries the token a client sends its requests with, so it is used
    only when it is this user's own private regular file
    (``fileperms.read_private``): one that is not would choose for whoever placed
    it where the requests go. Such a record, or one that is not a record, raises
    :class:`UnusableRecord`.
    """
    try:
        info = json.loads(fileperms.read_private(path))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise UnusableRecord(str(e)) from None
    # bug-1033: the port, process id and token, checked as their readers use
    # them. A bool passes isinstance(_, int): a port of True made the relay and
    # `cpersona service list` and `stop` fail with an invalid URL.
    if not (
        isinstance(info, dict)
        and type(info.get("port")) is int
        and 1 <= info["port"] <= 65535
        and type(info.get("pid")) is int
        and isinstance(info.get("token"), str)
    ):
        raise UnusableRecord(f"{path} does not hold a service record")
    return info


def write_record(path: str, info: dict) -> None:
    """Write ``info`` as the record at ``path``, replacing any record there at once."""
    # bug-1004: written through a file this call creates (mkstemp: O_EXCL, owner-only,
    # a name no one can know in advance), never one that already exists, so a file
    # placed in the directory beforehand cannot receive the token.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=os.path.basename(path) + ".tmp.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(info, fh)
        replace_file(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise



def withdraw_record(path: str, token: str) -> None:
    """Remove the record at ``path`` if it is the one holding ``token``.

    Called by a service as it ends, with the token it wrote. No other service can
    have written the record since, as none starts while this one holds the
    liveness lock; a record holding another token is still not this service's to
    remove. Raises :class:`UnusableRecord` or ``OSError`` when the record cannot be
    read or removed. A record left behind is no harm, since clients ask the
    liveness lock before they follow one, so a caller logs this and ends anyway.
    """
    info = load_record(path)
    if info is not None and hmac.compare_digest(info["token"].encode("utf-8"), token.encode("utf-8")):
        os.remove(path)


def replace_file(src: str, dst: str, wait: float = 1.0) -> None:
    """``os.replace``, tried again for up to ``wait`` seconds while it is refused.

    On Windows a file that another process has open cannot be replaced, and the
    service writes its record while the client that started it reads the directory
    every 50 ms for it: a refusal there would end the service it was waiting for.
    """
    give_up = time.monotonic() + wait
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() > give_up:
                raise
            time.sleep(0.02)


@contextlib.contextmanager
def start_lock(path: str, timeout: float):
    """Hold the lock file at ``path``, waiting up to ``timeout`` seconds for it.

    Raises :class:`TimeoutError`, an ``OSError``, when another process holds it for
    longer. Asked again and again rather than waited for in the system call, which
    has no limit on macOS and Linux and one of its own on Windows. It blocks the
    thread that calls it: an asyncio caller takes it on another thread.
    """
    fileperms.makedirs_private(os.path.dirname(path))
    fd = fileperms.open_lock(path)
    try:
        deadline = time.monotonic() + timeout
        while not fileperms.try_lock_file(fd):
            if time.monotonic() > deadline:
                raise TimeoutError(f"{path} was still locked by another process after {timeout:g} seconds")
            time.sleep(0.05)
        try:
            yield
        finally:
            fileperms.unlock_file(fd)
    finally:
        os.close(fd)


def hold_liveness(path: str) -> int | None:
    """Take the liveness lock at ``path`` for this process; None when another
    process holds it.

    The service calls this at startup and keeps the descriptor open for as long
    as it runs; the system releases the lock when the process ends.
    """
    fileperms.makedirs_private(os.path.dirname(path))
    fd = fileperms.open_lock(path)
    if fileperms.try_lock_file(fd):
        return fd
    os.close(fd)
    return None


def is_held(path: str) -> bool:
    """Whether the user keeps the service whose hold is at ``path`` stopped.

    Asked of the file's presence alone: an empty, damaged or widened file still keeps
    the service stopped, so a doubt about it never starts one the user stopped. What
    stops a service writes the hold first and looks at the liveness lock after, and a
    service looks for the hold only once it holds that lock: so one that is starting
    either sees the hold and exits, or is found holding the lock and asked to stop.
    """
    return os.path.lexists(path)


def liveness_held(path: str) -> bool:
    """Whether a running service holds the liveness lock at ``path``.

    Asked by taking the lock and letting it go at once, so only under the start
    lock, where no client is starting a service at the same time.
    """
    fd = hold_liveness(path)
    if fd is None:
        return True
    try:
        fileperms.unlock_file(fd)
    finally:
        os.close(fd)
    return False
