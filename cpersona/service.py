"""The local service: one long-lived server per store, which stdio clients relay to.

An MCP client launches ``cpersona`` over stdio. Up to 2.6 that process opened the
database and served the client itself, so every open client was another process
writing the same file, each with its own process-wide state. From 2.7 the stdio
process is a relay: it finds the service for its store, starts one if there is
none, and forwards the client's messages to it over loopback HTTP. Clients of the
same store share one service, and so one writer.

Design: ``docs/LOCAL_SERVICE_DESIGN.md``.

What decides which service a client uses
----------------------------------------
The service is keyed by the store alone, so one service runs for a store whatever
the versions of the clients that use it. The store is the database file, however a
client spells its path (:func:`canonical_store`): through a link, or in another case
on a file system that ignores case, two spellings of one file are one store. A relay
that finds the service of an older version asks it to stop and starts its own once
it has let go of the store; one that finds a newer version's service uses it. Two
versions writing one store at the same time is what the key keeps from happening:
when the key named the version too, a client left open on the older version kept
its service from ever being idle, and both versions wrote the store
(:data:`LEGACY_KEYED_VERSIONS`).

The settings a client launches with travel too. Every ``CPERSONA_*`` and
``EMBEDDING_*`` variable except the few that describe one connection
(:data:`CONNECTION_SETTINGS`) is part of the store's configuration, and a client
whose settings differ from those of the running service is refused with the names
of the settings that differ, never their values. Serving it from a service
configured differently would be the silent loss of a setting the client asked
for; starting a second service on the same store would bring back the second
writer the service exists to remove.

Files
-----
``~/.cpersona/services/`` (``CPERSONA_SERVICE_DIR`` moves it), owner-only:
``<key>.json`` (port, process id, version, the settings digest and the access
token), ``<key>.lock`` (held while a service is found or started),
``<key>.alive`` (held by the service for as long as it runs), ``<key>.log``
(the service's output) and ``<key>.hold`` (there while the user keeps the store's
service stopped).

The service writes its own record, once it is listening on a port it bound itself,
and removes it when it ends. Such a record says so (``"proof"``); a record without
it was written by the relay of an earlier version, for a service that cannot prove
itself and is only ever asked to stop (:func:`_replace`). A relay never picks the port: a port picked by one
process and bound by another is free in between for any program to take, and the
relay, waiting for the service to answer there, sent its token to whatever did.
Everything that reaches the service proves each new connection first
(cpersona/_vendored_mcp_common/service_proof.py), so a program that takes the port after the service
has stopped receives neither the token nor a message.

Whether a service is running for a store is asked of ``<key>.alive``, never of
the record: the system drops the lock when the process ends, however it ends,
while a recorded process id and port outlive it (after a restart of the machine
they can belong to anything). A relay never starts a service while that lock is
held, and a service that finds it held exits rather than serve.

Kept stopped
------------
A service that was asked to stop is started again by the next request of any
client of its store. ``cpersona service hold`` stops it and keeps it stopped
(:func:`hold`): until ``cpersona service start`` lifts the hold, no relay of this
version starts it, and each request of a client is answered with why
(:class:`ServiceHeld`) rather than served. The hold is ``<key>.hold``, a file whose
presence alone is the state, written and removed only under the store's start
lock. A service checks for it once it holds its liveness lock, and the hold is
written before the liveness lock is looked at: whichever comes second sees the
other, so a service that was starting as the store was held either exits or is
asked to stop.

A service of a relay's own
--------------------------
A client whose store is not named by a path cannot share a service
(:func:`own_service`). Its relay starts a service for itself alone
(:func:`start_own`), as its child, and stops it before it exits. That service is
the same server on the same loopback HTTP; it only records itself nowhere, tells
its relay its port on its output, and stops when its input closes. There is no
second way of serving a client: up to 2.7.0a2 such clients were served in the
client's own process.

The first process of a container
--------------------------------
When the first process of a process namespace exits, the system kills every
other process in it at once. A relay that is that process (``docker run -i`` with
no init process) uses its store's service like any other, and stops it before it
exits -- when its client closes, and when it is told to stop -- so the service is
not killed in the middle of a write (:func:`_stop_on_exit`).
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import queue
import secrets
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from cpersona import __version__, detach
from cpersona._vendored_mcp_common import fileperms, resident, service_proof

logger = logging.getLogger("cpersona-relay")

DEFAULT_DIR = "~/.cpersona/services"

#: Settings that describe one connection rather than the store, so clients of one
#: service may differ in them. Everything else under the two prefixes is the
#: store's configuration and has to match.
CONNECTION_SETTINGS = frozenset(
    {
        "CPERSONA_TRANSPORT",
        "CPERSONA_REMOTE_URL",
        "CPERSONA_AUTH_TOKEN",
        "CPERSONA_PROXY_MAX_INFLIGHT",
        "CPERSONA_HTTP_HOST",
        "CPERSONA_HTTP_PORT",
        # Read up to 2.7.0a2, to serve a client in its own process instead. Still
        # a connection setting: a client whose configuration keeps it shares the
        # service of one whose configuration does not.
        "CPERSONA_LOCAL_SERVICE",
        "CPERSONA_SERVICE_DIR",
        "CPERSONA_SERVICE_TOKEN",
        "CPERSONA_SERVICE_KEY",
        "CPERSONA_SERVICE_SETTINGS",
        "CPERSONA_SERVICE_SALT",
        "CPERSONA_SERVICE_OWN",
        # Which tools the client is shown (cpersona/tool_surface.py): a view of
        # the store, so clients of one service may differ in it.
        "CPERSONA_TOOL_SURFACE",
        # The agent a client calls as by default (the agent plugin's hooks and
        # `cpersona <tool>` read it, the server never does). A terminal or a host
        # that sets it is one client among others that do not.
        "CPERSONA_AGENT_ID",
    }
)
SETTING_PREFIXES = ("CPERSONA_", "EMBEDDING_")

#: The header a relay names its connection with. The service uses it as the bucket
#: of a caller that declares no session key, which is what the stdio process was.
CONNECTION_HEADER = "X-CPersona-Connection"

#: The client's choice of tool list (cpersona/tool_surface.py), which a relay
#: sends with each request under this header. Named here, with the relay, so that
#: starting one does not load the server's configuration.
TOOL_SURFACE_SETTING = "CPERSONA_TOOL_SURFACE"
TOOL_SURFACE_HEADER = "X-CPersona-Tool-Surface"
TOOL_SURFACES = ("default", "full")


def tool_surface_headers(environ=None) -> dict[str, str]:
    """The header for the choice in this process's environment, if it made one."""
    value = (os.environ if environ is None else environ).get(TOOL_SURFACE_SETTING, "").strip().lower()
    return {TOOL_SURFACE_HEADER: value} if value in TOOL_SURFACES else {}


#: How long a relay waits for a service it started to answer.
START_TIMEOUT_SECS = 60.0
#: How long one look at a recorded service, or one request that it stop, waits for
#: its answer; and how long a relay that may only look once waits for the start lock,
#: which another client's start usually holds for less.
PROBE_TIMEOUT_SECS = 2.0
#: How long after a request to stop that got no answer the service is asked again.
ASK_AGAIN_SECS = 1.0
#: How long a relay waits for a recorded service that is running but slow to answer
#: before it gives up, rather than start a second service on the same store.
BUSY_WAIT_SECS = 30.0
#: How long a relay waits for a running service that its record does not lead to
#: -- most often one that is stopping -- to end before it reports it.
END_WAIT_SECS = 10.0
#: How long a relay waits for the service of an older version, asked to stop so
#: that this version can start its own, to let go of the store.
REPLACE_WAIT_SECS = 60.0
#: The longest a relay waits between telling the service its client is still there.
HEARTBEAT_SECS = 300.0
#: A log larger than this is started afresh when a service starts.
LOG_MAX_BYTES = 5 * 1024 * 1024

#: Whether the service is started through launchd, as the apps of macOS take what they
#: started with them (cpersona/launchd.py).
MACOS = sys.platform == "darwin"

# Windows: start the service detached, in a group of its own and outside the job
# the client runs in (cpersona/detach.py, which also covers a job that does not let
# a process leave). Breaking away from the job alone was not enough: a client that
# ends its process tree reaches the service through the parent link, so the service
# is started by an intermediate process that exits at once.


class ServiceError(RuntimeError):
    """The service could not be found or started; the message says why."""


class SettingsMismatch(ServiceError):
    """The running service for this store was started with other settings."""


class ServiceHeld(ServiceError):
    """The user keeps the store's service stopped (:func:`hold`); the message is
    what the client is told, for an AI assistant to pass on to the user."""


def service_dir() -> str:
    return os.path.expanduser(os.environ.get("CPERSONA_SERVICE_DIR") or DEFAULT_DIR)


def _not_a_path(value: str) -> bool:
    # ":memory:" names no file, and what a "file:" name names depends on how the
    # SQLite library was built: a URI where it reads names as URIs, a file of that
    # very name where it does not. Neither is the absolute path of one file.
    return value == ":memory:" or value.startswith("file:")


#: Set in the environment of a service a relay started for itself (:func:`start_own`).
OWN_SETTING = "CPERSONA_SERVICE_OWN"


def is_own(environ: dict[str, str] | None = None) -> bool:
    """Whether this process is a service a relay started for itself alone."""
    return (os.environ if environ is None else environ).get(OWN_SETTING, "") == "1"


def _first_process() -> bool:
    """Whether this process is the first of its process namespace: the command of a
    container run without an init process (``docker run -i``)."""
    return os.name != "nt" and os.getpid() == 1


class ToldToStop(SystemExit):
    """The exit of a relay told to stop by SIGTERM (:func:`_exit_when_told`).

    The process is ended with ``os._exit`` once the relay's cleanup has run, not
    through Python's shutdown: the client has not closed the relay's input, and
    the thread that reads it waits for a line holding the lock of
    ``sys.stdin.buffer``. The shutdown closes stdin, waits a second for that lock,
    and then aborts the process ("could not acquire lock ... at interpreter
    shutdown"): `docker stop` ended with 133 although the service had stopped.
    Nothing is lost by it: the relay writes its output and its log as it goes.
    """


def _exit_when_told(signum, _frame) -> None:
    # The first process of a namespace receives SIGTERM only through a handler:
    # without one, `docker stop` is ignored until its SIGKILL. Exiting runs the
    # relay's cleanup, which stops the service first.
    raise ToldToStop(128 + signum)


@contextlib.contextmanager
def _stop_on_exit(target, key: str):
    """For a relay that is the first process of its namespace (:func:`_first_process`),
    stop the service ``target`` points at, and wait for it, before the relay exits:
    when its client closes, and when it is told to stop (SIGTERM). Otherwise the
    system kills that service with the relay, wherever it is in a write. Other
    relays may use it (``docker exec``); they end with the namespace anyway."""
    if not _first_process():
        yield
        return
    with _exit_on_sigterm():
        try:
            yield
        finally:
            if target.url:
                logger.info("stopping the CPersona service before this relay, the first process here, exits")
                _ask_to_stop(httpx.URL(target.url).port, target.token)
                if key and not _ended(key, END_WAIT_SECS):
                    logger.warning("the CPersona service has not stopped within %.0f s", END_WAIT_SECS)


@contextlib.contextmanager
def _exit_on_sigterm():
    """Exit on SIGTERM while this runs, so the cleanup around it runs; then put back
    what was there."""
    before = signal.signal(signal.SIGTERM, _exit_when_told)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)


def own_service(environ: dict[str, str] | None = None) -> bool:
    """Whether a relay starts a service of its own instead of using its store's.

    For a store that is not named by a path. ``:memory:`` is a store private to its
    client that ends with it; one service shared by every such client would show
    each the others' memories and keep them after the clients close. A ``file:``
    name cannot be made absolute without deciding what it names, so two clients
    that open different stores with it could not be told apart.
    """
    env = os.environ if environ is None else environ
    return _not_a_path(env.get("CPERSONA_DB_PATH") or "")


def _absolute(name: str, value: str) -> str:
    # A relative path means a different file from a different working directory,
    # so the same text in two clients' settings is not the same setting.
    if value and name.endswith(("_PATH", "_FILE", "_DIR")) and not _not_a_path(value):
        return os.path.abspath(os.path.expanduser(value))
    return value


def store_path(environ: dict[str, str] | None = None) -> str:
    """The absolute path of the database a client with ``environ`` opens, as the
    client spells it (``:memory:`` and a ``file:`` name as given)."""
    env = os.environ if environ is None else environ
    path = env.get("CPERSONA_DB_PATH") or "data/cpersona.db"
    return path if _not_a_path(path) else os.path.abspath(path)


def canonical_store(store: str) -> str:
    """The one spelling of the database file ``store`` (an absolute path) names,
    which every client that names that file computes alike: links resolved, each part
    that exists spelled as its folder lists it, and in the case the system folds to
    where it ignores case (Windows). A part that does not exist yet stays as given.

    Without it two clients that named one file differently (``/var`` and
    ``/private/var`` on macOS, ``Data`` and ``data`` on a file system that ignores
    case) got two keys, two services and two writers on one database.
    """
    if _not_a_path(store):
        return store
    return os.path.normcase(_as_listed(os.path.realpath(store)))


def _as_listed(path: str) -> str:
    """``path`` with each part that exists spelled as its folder lists it; a part
    that does not exist, or whose folder cannot be listed, as given."""
    drive, rest = os.path.splitdrive(path)
    found = drive + os.sep
    for part in (part for part in rest.split(os.sep) if part):
        try:
            names = os.listdir(found)
        except OSError:
            names = []
        if part not in names:
            # Another case, or another Unicode form (macOS keeps either), of a name
            # the folder lists, if it is the same file: not another name for it.
            here = os.path.join(found, part)
            same = (n for n in names if _folded(n) == _folded(part) and _same_file(os.path.join(found, n), here))
            part = next(same, part)
        found = os.path.join(found, part)
    return found


def _folded(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


#: Settings read with a default that is not empty, so that set to "" they are not
#: the same as unset (config.py). Every other setting reads "" as unset.
EMPTY_IS_A_VALUE = frozenset({"EMBEDDING_API_URL", "EMBEDDING_MODEL"})


def settings_beside_store(environ: dict[str, str] | None = None) -> dict[str, str]:
    """The settings that belong to the store, by name, with paths made absolute, and
    without the store's own path: nothing is looked at on the disk.

    A setting set to "" is left out, as config.py reads it as unset: a client that
    names a setting with no value and one that does not name it are configured
    alike and use the same service.
    """
    env = os.environ if environ is None else environ
    return {
        name: _absolute(name, value)
        for name, value in env.items()
        if name.startswith(SETTING_PREFIXES)
        and name not in CONNECTION_SETTINGS
        and name != "CPERSONA_DB_PATH"
        and (value != "" or name in EMPTY_IS_A_VALUE)
    }


def store_settings(environ: dict[str, str] | None = None) -> dict[str, str]:
    """:func:`settings_beside_store`, with the store itself: the settings every client
    of it has to share."""
    env = os.environ if environ is None else environ
    settings = settings_beside_store(env)
    # The file, not its spelling: clients that name one file differently share it.
    settings["CPERSONA_DB_PATH"] = canonical_store(store_path(env))
    return settings


def settings_digest(settings: dict[str, str], salt: str) -> dict[str, str]:
    """One keyed hash per setting, so a mismatch can be named without carrying a value.

    Keyed with the service's own random salt: some settings are secrets (an
    embedding API key), and an unkeyed hash of a short one could be reversed by
    anyone who reads the service's answer.
    """
    return {
        name: hmac.new(salt.encode(), value.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
        for name, value in sorted(settings.items())
    }


def differing_settings(mine: dict[str, str], theirs: dict[str, str]) -> list[str]:
    return sorted(name for name in set(mine) | set(theirs) if mine.get(name) != theirs.get(name))


def refused_settings(key: str, environ: dict[str, str]) -> list[str]:
    """The names of the settings for which the service recorded for ``key`` refuses a
    client of its store with ``environ``; none when it has no usable record. Compared
    as :func:`_running` compares them, by the record's own digests, so nothing is
    asked of the service. The store's path is left out: ``key`` says it is the same
    file, and spelling it as the service does would list the folders it is in."""
    info = _read_info(key)
    theirs = info.get("settings") if info is not None else None
    if not isinstance(theirs, dict):
        return []
    mine = settings_digest(settings_beside_store(environ), str(info.get("salt", "")))
    return differing_settings(mine, {name: digest for name, digest in theirs.items() if name != "CPERSONA_DB_PATH"})


def service_key(store: str) -> str:
    return _hash(canonical_store(store))


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


#: The released versions whose services were keyed by the store and the version, so
#: that each version's service held a liveness lock of its own. A relay of this
#: version stops such a service before it starts one, and a service of this version
#: also holds their locks for its store, so that a client still on one of them is
#: refused rather than starting a second writer beside it.
LEGACY_KEYED_VERSIONS = ("2.7.0a1",)


#: The released version whose services were keyed by the store as their client
#: spelled it, not by the file (:func:`canonical_store`). Where the two differ, a
#: relay of this version stops that service and a service of this version holds its
#: lock, as for :data:`LEGACY_KEYED_VERSIONS`.
SPELLING_KEYED_VERSION = "2.7.0a2"


def _legacy(store: str) -> list[tuple[str, str, bool]]:
    """The keys earlier versions' services had for ``store`` as this client spells
    it, each with that version and whether its service can prove itself.

    2.7.0a2's comes first: a 2.7.0a2 service also holds the lock 2.7.0a1 had for its
    spelling, with no record under it, so the 2.7.0a1 key looked at first is held with
    nothing to ask. Stopping the 2.7.0a2 service through its own record lets go of both.
    """
    keys = [(_hash(f"{store}\0{version}"), version, False) for version in LEGACY_KEYED_VERSIONS]
    spelled = _hash(store)
    if spelled != service_key(store):
        keys.insert(0, (spelled, SPELLING_KEYED_VERSION, True))
    return keys


def legacy_keys(store: str) -> list[str]:
    """The keys the services of earlier versions had for ``store``
    (:data:`LEGACY_KEYED_VERSIONS`, :data:`SPELLING_KEYED_VERSION`)."""
    return [key for key, _, _ in _legacy(store)]


def _older(theirs: object, mine: str = __version__) -> bool:
    """Whether version ``theirs`` comes before ``mine``. False when either cannot be
    read: a service whose version is not understood is used, not replaced.

    The parser is the update check's, imported here and only here: the relay does
    not load the server's modules on its common path.
    """
    from cpersona.update_check import _parse_version

    a, b = _parse_version(theirs), _parse_version(mine)
    return a is not None and b is not None and a.key < b.key


@dataclass(frozen=True)
class Service:
    key: str
    url: str
    token: str
    pid: int
    started: bool  # True when this call started it
    idle_minutes: int | None = None  # what the service said; None when it did not


def _info_path(key: str) -> str:
    return os.path.join(service_dir(), f"{key}.json")


def log_path(key: str) -> str:
    return os.path.join(service_dir(), f"{key}.log")


def alive_path(key: str) -> str:
    return os.path.join(service_dir(), f"{key}.alive")


#: The last release that does not know a hold (:func:`hold`): its relay starts a held
#: store's service on its next request.
LAST_WITHOUT_HOLD = "2.7.0b1"

#: Not ``.json``: every version lists each ``*.json`` in the directory as a record.
HOLD_SUFFIX = ".hold"


def hold_path(key: str) -> str:
    return os.path.join(service_dir(), f"{key}{HOLD_SUFFIX}")


_UnusableRecord = resident.UnusableRecord


def _load_info(key: str) -> dict | None:
    """The record of the service for ``key``; None when there is none.

    Read as :func:`resident.load_record` reads any record, which raises
    :class:`_UnusableRecord` for one that is not this user's private file or not a
    record; one written for another key is not this service's record either.
    """
    path = _info_path(key)
    info = resident.load_record(path)
    if info is not None and info.get("key") != key:
        raise _UnusableRecord(f"{path} does not hold a service record")
    return info


def _read_info(key: str) -> dict | None:
    """The record of the service for ``key``, or None when there is none to use."""
    try:
        return _load_info(key)
    except _UnusableRecord as e:
        logger.warning("not using the service record %s: %s", _info_path(key), e)
        return None


def _write_info(key: str, info: dict) -> None:
    resident.write_record(_info_path(key), info)


#: What :func:`_probe` found on a port.
ANSWERED, ABSENT, BUSY = "answered", "absent", "busy"


def _send(method: str, port: int, route: str, token: str, *, proven: bool = True, **kwargs) -> httpx.Response:
    """One request to the service on ``port``, never through a proxy.

    On a proven connection (cpersona/_vendored_mcp_common/service_proof.py), unless ``proven`` is False:
    only to ask a service of an earlier version to stop, as such a service cannot
    prove itself (:func:`_replace`).
    """
    url = f"http://127.0.0.1:{port}/api/v1/{route}"
    if proven:
        return service_proof.request(method, url, token, **kwargs)
    headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {token}"}
    return httpx.request(method, url, headers=headers, trust_env=False, **kwargs)


def _probe(
    port: int, token: str, connection: str | None = None, timeout: float | None = None, proven: bool = True
) -> tuple[str, dict | None]:
    """What is on ``port``: ``(ANSWERED, body)`` for a CPersona service that answered,
    ``(BUSY, None)`` when the connection was not answered in time, and
    ``(ABSENT, None)`` for anything else -- nothing listening, something that does
    not prove it holds ``token`` (it is sent nothing else), or an answer that is not
    that of a running CPersona service. ``proven`` as for :func:`_send`.
    """
    headers = {CONNECTION_HEADER: connection} if connection else {}
    try:
        response = _send(
            "GET",
            port,
            "instance",
            token,
            proven=proven,
            headers=headers,
            timeout=PROBE_TIMEOUT_SECS if timeout is None else timeout,
        )
    except httpx.TimeoutException:
        return BUSY, None
    except httpx.HTTPError:
        return ABSENT, None
    if response.status_code != 200:
        return ABSENT, None
    try:
        body = response.json()
    except ValueError:
        return ABSENT, None
    return (ANSWERED, body) if isinstance(body, dict) and body.get("service") == "cpersona" else (ABSENT, None)


def instance(port: int, token: str, connection: str | None = None, timeout: float | None = None) -> dict | None:
    """What the service on ``port`` says it is, or None when nothing answers as one.

    A process id alone is not trusted: after a restart of the machine the same
    number can belong to anything, and a port can be taken by another program.
    """
    return _probe(port, token, connection, timeout)[1]


def advertise(key: str, port: int, token: str, salt: str, settings: dict) -> None:
    """Write the record of the service for ``key``: called by the service itself,
    once it listens on ``port`` and holds the store's liveness lock."""
    _write_info(
        key,
        {
            "key": key,
            "store": store_path(),
            "port": port,
            "pid": os.getpid(),
            "token": token,
            "salt": salt,
            "settings": settings,
            "version": __version__,
            "started_at": time.time(),
            "proof": service_proof.VERSION,
        },
    )


def _proves(info: dict) -> bool:
    """Whether the service ``info`` records answers proofs: one that recorded itself.

    Any version of the proof counts: a later one keeps answering this version's
    question at its route, so a client of this version proves it. Taking a later
    mark for an earlier version's would have this client stop a newer service.
    """
    mark = info.get("proof")
    return isinstance(mark, int) and not isinstance(mark, bool) and mark >= service_proof.VERSION


def withdraw(key: str, token: str) -> None:
    """Remove the record of the service for ``key`` if it is the one holding ``token``:
    called by the service as it ends. No other service can have written the record
    since, as none starts while this one holds the store's liveness lock."""
    # A record left behind is no harm: a relay asks the liveness lock before it
    # follows one. So nothing here keeps the service from ending.
    try:
        resident.withdraw_record(_info_path(key), token)
    except (_UnusableRecord, OSError) as e:
        logger.warning("the service record %s was not removed: %s", _info_path(key), e)


def _locked(key: str, patient: bool = True):
    """Held while a relay finds or starts the service for ``key``. While another holds
    it, it is waited for: as long as a start queued behind another may take, or
    :data:`PROBE_TIMEOUT_SECS` with ``patient`` False."""
    wait = START_TIMEOUT_SECS * 2 if patient else PROBE_TIMEOUT_SECS
    return resident.start_lock(os.path.join(service_dir(), f"{key}.lock"), wait)


def hold_liveness(key: str) -> int | None:
    """Take the liveness lock of ``key``'s store for this process; None when another
    process holds it. The service holds it for as long as it runs."""
    return resident.hold_liveness(alive_path(key))


def _liveness_held(key: str) -> bool:
    """Whether a running service holds the liveness lock of ``key``'s store. Only
    under ``_locked``, where no relay is starting a service for this store."""
    return resident.liveness_held(alive_path(key))


def _ended(key: str, wait: float) -> bool:
    """Whether no service holds ``key``'s store, waiting up to ``wait`` seconds for
    the one that holds it to end."""
    deadline = time.monotonic() + wait
    while _liveness_held(key):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _ask_to_stop(port: int, token: str, proven: bool = True) -> bool:
    """Ask the service on ``port`` to stop; return whether it answered."""
    try:
        _send("POST", port, "stop", token, proven=proven, timeout=PROBE_TIMEOUT_SECS)
    except httpx.HTTPError:
        return False
    return True


def _replace(key: str, store: str, port: int, token: str, version: object, wait: float, proven: bool = True) -> None:
    """Ask the older version's service for ``key`` to stop, and wait for it to let go
    of the store; raise :class:`ServiceError` when it has not within ``wait``.

    ``proven=False`` for a service of a version that cannot prove itself: it is
    sent the request to stop, with its own token, on a connection that is not
    proven, while it holds the store's liveness lock and so its port. That token
    reaches nothing once the service has stopped, as every service draws its own.
    """
    logger.info("asking the CPersona service of version %s for %s to stop for version %s", version, store, __version__)
    _ask_to_stop(port, token, proven)
    if not _ended(key, wait):
        raise ServiceError(
            f"the CPersona service of version {version} for {store} was asked to stop so that version "
            f"{__version__} could start its own, and has not stopped yet (it finishes the requests it is "
            "running first). Another was not started beside it: two versions would both write the store. "
            f"This client tries again with its next request; if it never stops, {_how_to_end(key)}."
        )


@contextlib.contextmanager
def _legacy_locked(store: str, patient: bool = True):
    """Hold the start locks the relays of :data:`LEGACY_KEYED_VERSIONS` take, so none
    of them starts its service while this relay stops one or starts its own."""
    with contextlib.ExitStack() as stack:
        for key in legacy_keys(store):
            stack.enter_context(_locked(key, patient))
        yield


def _stop_legacy(key: str, store: str, patient: bool) -> None:
    """Stop the services earlier versions run for ``store`` under keys this version
    no longer uses (:func:`legacy_keys`), under :func:`_legacy_locked`, and remove
    their records.

    A legacy lock held while ``key``'s is held is this scheme's service's own: it
    holds the legacy locks of its store, so none of those services runs.
    """
    for legacy, version, proves in _legacy(store):
        if _liveness_held(legacy):
            if _liveness_held(key):
                return
            info = _read_info(legacy)
            if info is not None:
                # 2.7.0a1 cannot prove itself (_replace, proven=False); 2.7.0a2 can.
                _ask_to_stop(info["port"], info["token"], proven=proves)
            if not _ended(legacy, REPLACE_WAIT_SECS if patient else 0.0):
                raise ServiceError(
                    f"a CPersona service of an earlier version ({version}) is running for {store} (it holds "
                    f"{alive_path(legacy)}) and has not stopped, so this version did not start its own: two "
                    f"would both write the store. Update every client of the store; to stop it now, "
                    f"{_how_to_end(legacy)}."
                )
        # Its service has ended; no relay of this version reads the record.
        with contextlib.suppress(FileNotFoundError):
            os.remove(_info_path(legacy))


def _how_to_end(key: str) -> str:
    return how_to_end(alive_path(key))


def how_to_end(alive: str) -> str:
    """How to end the running service that holds the liveness lock ``alive`` when its
    record does not lead to it.

    Not ``cpersona service stop``: that reaches a service through its record, and
    lists none whose record is missing or refused, or does not answer.
    """
    return (
        f"end the process that has {alive} open (`lsof {alive}` names it on macOS and Linux; "
        "on Windows, search for the file under Associated Handles in Resource Monitor)"
    )


def _held_but_unreachable(key: str, store: str, why: str) -> ServiceError:
    return ServiceError(
        f"a CPersona service for {store} is running (it holds {alive_path(key)}) but {why}, so another "
        "was not started: two would both write the store. It stops by itself once the clients still "
        "connected to it close and its idle period (CPERSONA_SERVICE_IDLE_MINUTES) passes; this client "
        "tries again with its next request. A `cpersona` command that serves the store itself holds it the "
        f"same way until it ends. To stop it now, {_how_to_end(key)}."
    )


def is_held(key: str) -> bool:
    """Whether the user keeps the service for ``key``'s store stopped (:func:`hold`)."""
    return resident.is_held(hold_path(key))


def held_message(store: str, key: str) -> str:
    """What a client of a store kept stopped is told, in place of an answer."""
    return (
        f"CPersona is stopped for {store}: the user stopped it, and it stays stopped until they start it "
        f"again. Nothing was read or saved. `cpersona service start {key}` starts it. An AI assistant "
        "should tell the user and not run that command unless they ask."
    )


def _hold_info(key: str) -> dict:
    """What the hold for ``key`` says (``store``, ``held_at``), with its store only
    when that store's key is ``key``; {} when it cannot be read as a hold. Only for
    showing it: whether the store is held is :func:`is_held`."""
    try:
        info = json.loads(fileperms.read_private(hold_path(key)))
    except (OSError, ValueError):
        return {}
    if not isinstance(info, dict):
        return {}
    store = info.get("store")
    if not (isinstance(store, str) and not _not_a_path(store) and service_key(store) == key):
        info.pop("store", None)
    return info


def store_of(key: str) -> str | None:
    """The store whose service ``key`` names, as its record or its hold names it;
    None when neither does. A name is taken only when ``key`` is a key that store
    has (:func:`service_key`, :func:`legacy_keys`): a record or a hold whose store
    does not lead back to ``key`` names nothing this command could act on."""
    try:
        info = _load_info(key) or {}
    except _UnusableRecord:
        info = {}
    store = info.get("store")
    if isinstance(store, str) and not _not_a_path(store) and key in (service_key(store), *legacy_keys(store)):
        return store
    return _hold_info(key).get("store")


def _remove_hold(key: str) -> None:
    """Remove the hold for ``key``, if there is one."""
    remove_hold(hold_path(key))


def remove_hold(path: str, wait: float = 1.0) -> None:
    """Remove the hold at ``path``, if there is one. Tried again for up to ``wait``
    seconds while it is refused: on Windows a file another process is reading (the
    service list reads a hold's store) cannot be removed, as :func:`resident.replace_file`
    finds for a record."""
    give_up = time.monotonic() + wait
    while True:
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if time.monotonic() > give_up:
                raise
            time.sleep(0.02)


def release(key: str) -> bool:
    """Lift the hold on ``key``'s store without starting its service; return whether
    it was held. Under the store's start lock, so a hold or a start under way
    finishes first and the two never interleave. :func:`ensure` with
    ``release=True`` lifts it and starts the service under one lock."""
    with _locked(key):
        held = is_held(key)
        _remove_hold(key)
    return held


def _stop_holder(key: str, store: str, deadline: float) -> bool:
    """Ask the service holding ``key``'s liveness lock to stop, and wait until
    ``deadline`` for it to let go; return whether one was asked. Raises
    :class:`ServiceError` when it has not let go by then."""
    asked, ended = stop_and_wait(lambda: _liveness_held(key), lambda: _load_info(key), deadline)
    if not ended:
        why = "was asked to stop and" if asked else "has no record it can be asked through, and"
        raise ServiceError(
            f"CPersona for {store} is kept stopped, but the service running for it (it holds "
            f"{alive_path(key)}) {why} has not stopped within {REPLACE_WAIT_SECS:g} seconds (a service "
            "finishes the requests it is running first). No client of this version starts it again; if "
            f"it never stops, {_how_to_end(key)}."
        )
    return asked


def stop_and_wait(runs, load, deadline: float) -> tuple[bool, bool]:
    """Ask a service to stop while ``runs()`` says that one holds its liveness lock, and
    wait until ``deadline`` for it to let go; return whether one was asked, and whether
    none runs. ``load()`` reads its record. For this store's service, and for the local
    embedding service (cpersona/embedding_service.py), which is asked at the same route.

    A service records itself only once it listens, so one that holds the lock may
    have no record yet; it is asked as soon as it writes one, and again if a record
    with another token appears. One that answered is not asked again: it finishes the
    requests it is running first. One that did not may never have had the request (a
    busy or swapped-out process takes longer than the request waits), so it is asked
    again every :data:`ASK_AGAIN_SECS`. Asked only while the lock is held, so a record a
    service left behind sends nothing to the port it named.
    """
    again_at = math.inf
    asked = None
    while runs():
        try:
            info = load()
        except _UnusableRecord:
            info = None
        if info is not None and (info["token"] != asked or time.monotonic() >= again_at):
            answered = _ask_to_stop(info["port"], info["token"], _proves(info))
            asked = info["token"]
            again_at = time.monotonic() + ASK_AGAIN_SECS if answered is False else math.inf
        if time.monotonic() >= deadline:
            return asked is not None, False
        time.sleep(0.05)
    return asked is not None, True


def hold(store: str) -> bool:
    """Stop the service for ``store`` and keep it stopped until the user starts it
    (:func:`ensure` with ``release=True``); return whether a running service was
    asked to stop.

    The hold is written first and the liveness lock looked at after, under the
    store's start locks: a service looks for the hold only once it holds that
    lock, so one starting now either sees the hold and exits, or holds the lock and
    is asked to stop here. The services earlier versions run for the store under
    other keys are asked too. Raises :class:`ServiceError` when one has not stopped
    within :data:`REPLACE_WAIT_SECS`; the store stays held, so no client of this
    version starts another once it has.

    A service a relay starts for itself alone (:func:`start_own`) is not held: it
    serves that client only, is recorded nowhere, and its store is not named by a
    path a hold could be kept for.
    """
    key = service_key(store)
    with _locked(key), _legacy_locked(store):
        resident.write_record(hold_path(key), {"key": key, "store": store, "held_at": time.time()})
        deadline = time.monotonic() + REPLACE_WAIT_SECS
        asked = False
        for each in (key, *legacy_keys(store)):
            asked = _stop_holder(each, store, deadline) or asked
    return asked


def _service_argv() -> list[str]:
    """The command a service runs. Tests replace it with a stand-in."""
    # bug-951: -P keeps the working directory off the import path, which -m would
    # otherwise search first for cpersona and every module it imports.
    return [sys.executable, "-P", "-m", "cpersona"]


@dataclass(frozen=True)
class _Child:
    """A service process this relay started."""

    pid: int
    # POSIX: the process itself. Windows starts it through a launcher that exits
    # at once, so there is only the number.
    proc: subprocess.Popen | None = None
    # macOS: the job of launchd's that the process is, unless it was started directly.
    job: str | None = None

    def alive(self) -> bool:
        if self.proc is not None:
            # Asked of the process, not of the number: one that exited stays a
            # zombie until it is reaped, and os.kill(pid, 0) succeeds on a zombie,
            # so a service that failed to start looked alive until the deadline.
            return self.proc.poll() is None
        # A process that launchd started is reaped by launchd, so it is no zombie.
        return _alive(self.pid)

    def end(self) -> None:
        """Stop it. For a service that was never recorded, which no relay could
        find or stop and which would hold the store with nobody using it."""
        if self.proc is not None:
            with contextlib.suppress(OSError):
                self.proc.terminate()  # does nothing once it has exited and been reaped
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    self.proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.proc.wait(5)
        elif self.job is not None:
            from cpersona import launchd

            launchd.end(self.job, self.pid)
        elif _alive(self.pid):
            with contextlib.suppress(OSError):
                os.kill(self.pid, signal.SIGTERM)  # TerminateProcess on Windows


def _spawn(env: dict[str, str], log: str) -> _Child:
    """Start the service (``python -m cpersona``) detached from the client."""
    # bug-951: absolute, as the Windows launcher opens it from the directory below.
    log = os.path.abspath(log)
    # bug-951: not in the client's working directory, which may be a project nobody
    # vetted: the service runs in its own directory (that of its log), with
    # PYTHONSAFEPATH as a second guard beside -P. Every relative path setting is
    # passed as the absolute path it names here, connection settings included: a
    # store setting is compared as that path, and CPERSONA_SERVICE_DIR is where the
    # service holds the liveness lock and reads the record its relays use.
    cwd = os.path.dirname(log)
    env = {name: _absolute(name, value) if name.startswith(SETTING_PREFIXES) else value for name, value in env.items()}
    env["PYTHONSAFEPATH"] = "1"
    return launch(_service_argv(), cwd, env, log)


def launch(argv: list[str], cwd: str, env: dict[str, str], log: str) -> _Child:
    """Start ``argv`` in ``cwd`` with ``env``, detached from this process and its
    client, its output added to the file ``log`` (an absolute path).

    For a process that outlives the one that starts it: this store's service, and the
    local embedding service (cpersona/embedding_service.py). On macOS it is handed to
    launchd (:func:`_through_launchd`), and started from here where it cannot be."""
    with contextlib.suppress(OSError):
        if os.path.getsize(log) > LOG_MAX_BYTES:
            os.remove(log)
    out = fileperms.open_private(log, "a", encoding="utf-8")
    try:
        if os.name != "nt":
            child = _through_launchd(argv, cwd, env, log) if MACOS else None
            if child is not None:
                return child
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            return _Child(proc.pid, proc)
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        # The launcher leaves the job the same way the relay does: when the relay
        # could not leave, the launcher is in the same job and is refused too.
        launcher = (
            "import subprocess\n"
            "from cpersona.detach import start_outside_job\n"
            f"p,_=start_outside_job(lambda f:subprocess.Popen({argv!r},stdin=subprocess.DEVNULL,"
            f"stdout=open({log!r},'a',encoding='utf-8'),stderr=subprocess.STDOUT,creationflags=f),{flags})\n"
            "print(p.pid)"
        )

        def launch(creationflags: int) -> subprocess.CompletedProcess:
            return subprocess.run(
                # bug-951: -c, like -m, puts the working directory first on the path.
                [sys.executable, "-P", "-c", launcher],
                cwd=cwd,
                env=env,
                # Not the relay's stdin: when a relay starts a service again, its
                # reader thread is blocked reading that pipe, and on Windows a new
                # process that inherits a synchronous pipe with a read pending waits
                # on it at startup -- the launcher never ran.
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                creationflags=creationflags,
                timeout=START_TIMEOUT_SECS,
                check=False,
            )

        try:
            done, left_job = detach.start_outside_job(launch, subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as e:
            raise ServiceError(f"the service launcher failed: {type(e).__name__}: {e}") from None
        if not left_job:
            logger.warning(
                "this client's job does not let a process leave it, so the service "
                "was started inside it and stops when the job closes; the next use starts it again"
            )
        try:
            return _Child(int(done.stdout.strip()))
        except ValueError:
            raise ServiceError(f"the service launcher failed: {done.stderr.strip()[-300:]}") from None
    finally:
        out.close()


def _through_launchd(argv: list[str], cwd: str, env: dict[str, str], log: str) -> _Child | None:
    """:func:`launch` by way of launchd, or None, with why in the log, when the process
    has to be started directly: nothing here keeps a client from its service."""
    from cpersona import launchd  # not loaded by a relay that starts nothing

    launchd.sweep(log)
    why, level = launchd.why_not(cwd, env, log), logging.INFO
    if why is None:
        try:
            pid, job = launchd.start(argv, cwd, env, log)
            return _Child(pid, job=job)
        except launchd.NotStarted as e:
            why, level = str(e), logging.WARNING
    logger.log(
        level,
        "starting the service directly and not through launchd (%s); if this was started by an app, macOS ends the "
        "service a few seconds after the person quits that app, and the next use starts it again",
        why,
    )
    return None


def _alive(pid: int) -> bool:
    """Whether the process with this number is still there to wait for."""
    if pid <= 0:
        # 0 and negative numbers name process groups to os.kill, which would answer
        # for this process's own group.
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited_information, still_active = 0x1000, 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _log_tail(key: str, lines: int = 8) -> str:
    try:
        with open(log_path(key), encoding="utf-8", errors="replace") as fh:
            return "".join(fh.readlines()[-lines:]).strip()
    except OSError:
        return ""


def _idle_minutes(seen: dict) -> int | None:
    value = seen.get("idle_minutes")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def ensure(
    environ: dict[str, str] | None = None,
    *,
    connection: str | None = None,
    patient: bool = True,
    any_settings: bool = False,
    start: bool = True,
    release: bool = False,
    run_here: Callable[[dict[str, str]], bool] | None = None,
) -> Service | None:
    """Find the service for this client's store, starting one if none is running.

    Raises :class:`SettingsMismatch` when the running service has other settings,
    :class:`ServiceHeld` when the user keeps the store stopped (:func:`hold`), and
    :class:`ServiceError` when one cannot be found or started, the service
    directory included. ``patient=False`` looks once instead of waiting for a
    running service that is slow to answer or about to end, and waits only
    :data:`PROBE_TIMEOUT_SECS` for a start lock another client holds: for a relay
    that asks again with every request after its first attempt failed.

    ``any_settings=True`` takes the running service whatever its settings: for a
    client that only reads what the store holds (the dashboard), which the
    settings do not change. A service it starts still gets ``environ``'s settings.

    ``start=False`` only finds one, for a command that does not know the settings
    to start it with, and returns None when there is none it can use. It stops
    none either: a service of an earlier version, which is otherwise stopped to
    start this version's, is used as it is, as nothing would take its place. A
    store kept stopped is refused to it as to any client.

    ``release=True`` lifts the hold first, under the same lock: for the start the
    user asks for (``cpersona service start``), the one way a held store starts.
    It is lifted before the service is started, which looks for it.

    ``run_here`` is asked where no service runs, with the environment one would be
    started in and under the same locks. When it returns True it serves the store in
    this process (cpersona/in_process.py), and None is returned. It is not asked where
    an earlier version's service runs: ended for one command, that service would leave
    its clients without the state it kept for them, and start again with their next
    request. This version's takes its place, as for any client; with ``start=False``,
    which ends none, that is refused.
    """
    env = dict(os.environ if environ is None else environ)
    store = env.get("CPERSONA_DB_PATH") or "data/cpersona.db"
    try:
        # Inside the try: resolving a relative path reads the working directory,
        # which raises when that directory has been removed.
        store = store_path(env)
        key = service_key(store)
        settings = store_settings(env)
        with _locked(key, patient), _legacy_locked(store, patient):
            # Before anything else: a store the user keeps stopped has no service of
            # this version started, nor another version's stopped for one.
            if release:
                _remove_hold(key)
            elif is_held(key):
                raise ServiceHeld(held_message(store, key))
            served = run_here is not None and _served_by_another_version(key, store)
            if start:
                _stop_legacy(key, store, patient)
            running = _running(key, store, None if any_settings else settings, connection, patient, replace=start)
            if running is not None or not (start or run_here):
                return running
            if not start and _served_by_another_version(key, store):
                raise ServiceError(
                    f"an earlier version's CPersona service is running for {store}, and two programs must not "
                    "write one store. Leave out --no-service, and this version's service takes its place."
                )
            if run_here is not None and not served:
                # What a service that has ended left would send the store's clients to
                # its port while this process holds the store and records nothing.
                for each in (key, *legacy_keys(store)):
                    with contextlib.suppress(OSError):
                        os.unlink(_info_path(each))
                if run_here(_service_environ(key, store, settings, env)[0]) or not start:
                    return None
            return _start(key, store, settings, env, connection)
    except OSError as e:
        if isinstance(e, TimeoutError) and e.errno is None:
            # start_lock's own, which carries no system error: the directory is
            # usable, and other clients held the lock for the whole wait, one that
            # hangs or several in turn, each waiting for a service that does not answer.
            raise ServiceError(
                f"the CPersona service for {store} was not looked for, because other clients of this store "
                f"were finding or starting it the whole time this one waited ({e}). This client tries again "
                "with its next request. If this goes on, the service may be running without answering any of "
                f"them: {_how_to_end(key)}. Or one of the processes that have that lock file open hangs: "
                "close the AI apps that use this store and open them again."
            ) from None
        # An unwritable or missing directory, or a record that cannot be written: the
        # relay reports these to its client as it reports a service that would not start.
        raise ServiceError(
            f"the CPersona service for {store} could not use its directory {service_dir()}: {e}{_shut_out(e)}"
        ) from None


def _served_by_another_version(key: str, store: str) -> bool:
    """Whether a service of another version runs for the store: one that holds a liveness
    lock and has recorded itself, which a command that serves the store itself does not.
    One of this version is used, or waited for while it stops. What holds ``key``'s lock
    holds the legacy ones as well (:func:`_stop_legacy`), so only one of them is asked."""
    if _liveness_held(key):
        info = _read_info(key)
        return info is not None and info.get("version") != __version__
    return any(_liveness_held(each) and os.path.exists(_info_path(each)) for each in legacy_keys(store))


def _shut_out(e: OSError) -> str:
    """What to do about a folder an earlier version made as administrator, or nothing."""
    if not isinstance(e, PermissionError):
        return ""
    directory = service_dir()
    if directory == os.path.expanduser(DEFAULT_DIR):
        directory = os.path.dirname(directory)
    command = fileperms.giving_back(os.path.normpath(directory))
    if command is None:
        return ""
    return (
        ". A CPersona that once ran as administrator may have made the folder for administrators alone; "
        f"this command, in a terminal opened as administrator, gives it back to you: {command}"
    )


def _running(
    key: str,
    store: str,
    settings: dict[str, str] | None,
    connection: str | None,
    patient: bool,
    replace: bool = True,
) -> Service | None:
    """The running service for ``key``; None when no service is running for the store,
    so one may be started. ``settings`` None takes it whatever its settings.
    ``replace=False`` stops no service of an earlier version: it returns the
    running one, or None when that one cannot prove itself and so cannot be used.

    Raises :class:`ServiceError` when a service holds the store's liveness lock but
    cannot be used: none is started while it runs. Where it is about to end, or
    busy, it is waited for first, unless ``patient`` is False.
    """
    if not _liveness_held(key):
        # bug-1003: no service runs for the store, so whatever its record names is
        # not one -- after the service ended, its port is free for any program to
        # take. Asked before the record is read, so that nothing is sent there and
        # no answer from there can refuse this client its store.
        return None
    end_wait = END_WAIT_SECS if patient else 0.0
    path = _info_path(key)
    try:
        info = _load_info(key)
    except _UnusableRecord as e:
        if _ended(key, end_wait):
            return None  # left by a service that has ended; the next start replaces it
        raise ServiceError(
            f"the CPersona service for {store} is running (it holds {alive_path(key)}) but its record "
            f"{path} cannot be used: {e}. A record that is not this user's own private file could send "
            "this client's messages anywhere, so it is not read, and another service was not started: "
            "two would both write the store. If the record is this user's own and only its permissions "
            f"were widened, `chmod 600 {path}` makes it usable again. Otherwise {_how_to_end(key)}; the "
            "next start replaces the record."
        ) from None
    if info is None:
        if _ended(key, end_wait):
            return None
        raise _held_but_unreachable(key, store, f"it has no record ({path} is missing)")
    port, token, pid = info["port"], str(info.get("token", "")), info.get("pid")
    if not _proves(info):
        if not replace:
            return None
        # Recorded by the relay of an earlier version, whose service cannot prove
        # itself: replaced, as an older version's service is, without a probe.
        _replace(key, store, port, token, info.get("version"), REPLACE_WAIT_SECS if patient else 0.0, proven=False)
        return None
    state, seen = _probe(port, token, connection)
    if state == BUSY:
        if not _liveness_held(key):
            # Something holds the recorded port without answering, and no service
            # runs for this store: the record outlived its service (a restart of
            # the machine, say), and the port and the process id are another
            # program's now.
            return None
        # The service, busy or on a machine that is. A second service started now
        # would be a second writer on the store.
        waited = PROBE_TIMEOUT_SECS
        if patient:
            state, seen = _probe(port, token, connection, timeout=BUSY_WAIT_SECS)
            waited += BUSY_WAIT_SECS
        if state == BUSY:
            raise ServiceError(
                f"the CPersona service for {store} is running (it holds {alive_path(key)}; recorded "
                f"process {pid}, port {port}) but did not answer within {waited:g} seconds, so another "
                "was not started: two would both write the store. Try again once it answers; if it never "
                f"does, {_how_to_end(key)}."
            )
    # What answered proved it holds the record's token (cpersona/_vendored_mcp_common/service_proof.py).
    if state != ANSWERED or seen is None or seen.get("key") != key:
        if _ended(key, end_wait):
            return None
        raise _held_but_unreachable(
            key, store, f"does not answer as this store's service on port {port}, the port its record names"
        )
    if replace and _older(seen.get("version")):
        # Replaced rather than joined, whatever its settings: the store has one
        # writer, and it is the newest version that is asked for it.
        _replace(key, store, port, token, seen.get("version"), REPLACE_WAIT_SECS if patient else 0.0)
        return None
    different = (
        []
        if settings is None
        else differing_settings(settings_digest(settings, str(info.get("salt", ""))), seen.get("settings") or {})
    )
    if different:
        raise SettingsMismatch(
            f"the CPersona service for {store} is running with other settings: "
            f"{', '.join(different)} differ. Give this client the same settings as the "
            "others that use this store, or close those clients and let the service stop "
            "(it stops when it has been idle; `cpersona service stop` stops it now)."
        )
    return Service(key, f"http://127.0.0.1:{port}/mcp/", token, pid, False, _idle_minutes(seen))


def _service_environ(
    key: str, store: str, settings: dict[str, str], env: dict[str, str]
) -> tuple[dict[str, str], str, dict[str, str]]:
    """The environment the service for ``key`` runs in, for a client with ``env``, and
    the token and the digest of the settings it holds."""
    token, salt = secrets.token_urlsafe(32), secrets.token_hex(16)
    digest = settings_digest(settings, salt)
    child = absolute_environ(env)
    # The store's service is never one of a relay's own, whatever the relay inherited:
    # one that took itself for that would record nothing and stop at once.
    child.pop(OWN_SETTING, None)
    child.update(
        {
            "CPERSONA_TRANSPORT": "local-service",
            "CPERSONA_SERVICE_TOKEN": token,
            "CPERSONA_SERVICE_SALT": salt,
            "CPERSONA_SERVICE_KEY": key,
            "CPERSONA_SERVICE_SETTINGS": json.dumps(digest, sort_keys=True),
            "CPERSONA_DB_PATH": store,
        }
    )
    # The service picks its own address; these describe the client's HTTP server.
    for name in ("CPERSONA_AUTH_TOKEN", "CPERSONA_HTTP_HOST", "CPERSONA_HTTP_PORT"):
        child.pop(name, None)
    # The client's choice of tool list goes with its requests; left in the
    # service's environment it would be the answer for every other client.
    child.pop(TOOL_SURFACE_SETTING, None)
    return child, token, digest


def _start(key: str, store: str, settings: dict[str, str], env: dict[str, str], connection: str | None) -> Service:
    """Start the service for ``key`` and wait for it to record itself and answer.

    The service binds its own port and writes its own record once it listens there
    (:func:`advertise`); this waits for a record carrying the token it was given,
    and talks to the port only then, proving the connection first.
    """
    child, token, digest = _service_environ(key, store, settings, env)
    try:
        started = _spawn(child, log_path(key))
    except OSError as e:
        raise ServiceError(f"the CPersona service for {store} could not be started: {e}") from None
    try:
        deadline = time.monotonic() + START_TIMEOUT_SECS
        while True:
            # bug-964: nothing is sent to any port until the service has recorded
            # the port it listens on; a record with another token is the one a
            # service that has ended left.
            info = _read_info(key)
            if info is not None and hmac.compare_digest(info["token"].encode("utf-8"), token.encode("utf-8")):
                state, seen = _probe(info["port"], token, connection, timeout=1.0)
                if state == ANSWERED and seen is not None and seen.get("key") == key and seen.get("settings") == digest:
                    break
            if not started.alive() or time.monotonic() > deadline:
                tail = _log_tail(key)
                raise ServiceError(
                    f"the CPersona service for {store} did not start (log: {log_path(key)})"
                    + (f"; last lines:\n{tail}" if tail else "")
                )
            time.sleep(0.05)
    except BaseException:
        # Given up on: it may still record itself, and a service no relay uses
        # would hold the store with nobody using it.
        started.end()
        raise
    # The process id is the one the service recorded, its own: on Windows the
    # process this relay started is a launcher (and with a virtual environment the
    # service is the child of another).
    return Service(key, f"http://127.0.0.1:{info['port']}/mcp/", token, info["pid"], True, _idle_minutes(seen))


#: What a service of a relay's own writes on its output once it listens, followed by
#: its port as JSON: it has no record to name the port in.
READY_PREFIX = "cpersona-service-ready "


@dataclass(frozen=True)
class Own:
    """A service a relay started for itself alone (:func:`start_own`)."""

    service: Service
    proc: subprocess.Popen

    def end(self, wait: float = END_WAIT_SECS) -> None:
        """Stop it and wait for it to exit: closing its input asks it to stop, as a
        relay that exited would; one that has not stopped within ``wait`` seconds
        is ended."""
        with contextlib.suppress(OSError, ValueError):
            self.proc.stdin.close()
        try:
            self.proc.wait(wait)
        except subprocess.TimeoutExpired:
            _Child(self.proc.pid, self.proc).end()


def absolute_environ(environ: dict[str, str]) -> dict[str, str]:
    """``environ`` with every path a setting names made absolute, the store's included."""
    named = {name: _absolute(name, value) if name.startswith(SETTING_PREFIXES) else value for name, value in environ.items()}
    return named | {"CPERSONA_DB_PATH": store_path(environ)}


def own_environ(environ: dict[str, str]) -> dict[str, str]:
    """The environment of a service that serves one client alone (:func:`own_service`)."""
    child = absolute_environ(environ)
    child.update(
        {
            "CPERSONA_TRANSPORT": "local-service",
            "CPERSONA_SERVICE_TOKEN": secrets.token_urlsafe(32),
            "CPERSONA_SERVICE_KEY": secrets.token_hex(8),
            OWN_SETTING: "1",
            # It ends with its relay and never before: a store held in memory
            # would be lost under a client that is still open.
            "CPERSONA_SERVICE_IDLE_MINUTES": "0",
            # bug-951: -P keeps the working directory off the import path; this
            # keeps it off for any Python the service starts in turn.
            "PYTHONSAFEPATH": "1",
        }
    )
    for name in ("CPERSONA_AUTH_TOKEN", "CPERSONA_HTTP_HOST", "CPERSONA_HTTP_PORT", TOOL_SURFACE_SETTING):
        child.pop(name, None)
    return child


def start_own(environ: dict[str, str] | None = None, *, connection: str | None = None) -> Own:
    """Start a service for this relay alone and wait for it to answer.

    It is the relay's child, not detached from it, and it stops when its input
    closes: when the relay closes it, or exits however it exits, as the system
    closes the pipe then. It records itself nowhere -- no record, no lock, no note
    in the list of stores -- as no other client may use it, so it needs no
    writable directory either. It runs in the relay's working directory, where
    the client's own process served the client before 2.7: a relative ``file:``
    name names the same file there.

    Raises :class:`ServiceError` when it does not start; its messages went to the
    relay's error output, which is the client's log.
    """
    env = dict(os.environ if environ is None else environ)
    store = env.get("CPERSONA_DB_PATH") or "data/cpersona.db"
    try:
        store = store_path(env)
        cwd = os.getcwd()
        child = own_environ(env)
    except OSError as e:
        # A working directory that has been removed.
        raise ServiceError(f"a CPersona service for {store} could not be started: {e}") from None
    token, key = child["CPERSONA_SERVICE_TOKEN"], child["CPERSONA_SERVICE_KEY"]
    try:
        proc = subprocess.Popen(
            _service_argv(),
            cwd=cwd,
            env=child,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            # Its messages go where the relay's go: to the client's log.
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except OSError as e:
        raise ServiceError(f"a CPersona service for {store} could not be started: {e}") from None
    ports: queue.Queue = queue.Queue()

    def read() -> None:
        # Its output carries the ready line; anything else written there is a
        # message, passed on to the client's log rather than left to fill the pipe.
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace")
            if line.startswith(READY_PREFIX):
                ports.put(line[len(READY_PREFIX) :])
            else:
                with contextlib.suppress(OSError, ValueError):
                    sys.stderr.write(line)
        ports.put(None)

    threading.Thread(target=read, name="cpersona-own-service-output", daemon=True).start()
    deadline = time.monotonic() + START_TIMEOUT_SECS
    try:
        try:
            ready = ports.get(timeout=START_TIMEOUT_SECS)
        except queue.Empty:
            ready = None
        if ready is None:
            raise ServiceError(f"a CPersona service for {store} did not start; its messages are in this client's log")
        try:
            port = int(json.loads(ready)["port"])
        except (ValueError, TypeError, KeyError) as e:
            raise ServiceError(f"a CPersona service for {store} gave no port it listens on: {e}") from None
        while True:
            # Given the time left until the deadline, not 2 seconds: on Windows a
            # port nothing listens on is refused only after about 2 seconds, and a
            # shorter wait took that for a busy service and asked again until the
            # deadline before saying the service did not answer.
            left = max(deadline - time.monotonic(), PROBE_TIMEOUT_SECS)
            state, seen = _probe(port, token, connection, timeout=left)
            # Not answered in time -- a busy machine -- is asked again until the
            # deadline, as _start does; anything else is the answer.
            if state != BUSY or proc.poll() is not None or time.monotonic() > deadline:
                break
        if state != ANSWERED or seen is None or seen.get("key") != key:
            raise ServiceError(f"a CPersona service for {store} did not answer on port {port}, the port it gave")
    except BaseException:
        Own(Service(key, "", token, proc.pid, True), proc).end(wait=0)
        raise
    pid = seen.get("pid")
    return Own(Service(key, f"http://127.0.0.1:{port}/mcp/", token, pid if isinstance(pid, int) else proc.pid, True, 0), proc)


#: How long a look that must not count as use waits for a service to prove itself.
#: Longer than the 2 seconds Windows takes to refuse a port nothing listens on: a
#: shorter wait took a record left by a service that had ended for a busy one.
QUIET_PROOF_SECS = 4.0


def _quiet_look(info: dict) -> dict:
    """Whether the service ``info`` records runs, asked without counting as use.

    Only the proof is asked, which carries no token and which the service answers
    before it counts a request (server.LocalServiceMiddleware). ``state`` is
    ``running`` (it proved itself), ``not_running`` (refused, or something else is on
    its port), ``not_answering`` (no answer in time), or ``unknown``: a service of a
    version that cannot prove itself is not asked, because telling it from another
    program would take its token or its lock, and taking a lock makes files.
    """
    if not _proves(info):
        return {"running": None, "state": "unknown"}
    try:
        service_proof.prove(info["port"], info["token"], QUIET_PROOF_SECS)
    except httpx.TimeoutException:
        return {"running": None, "state": "not_answering"}
    except httpx.HTTPError:
        return {"running": False, "state": "not_running"}
    return {"running": True, "state": "running"}


def _quiet_looks(infos: list[dict]) -> dict[str, dict]:
    """:func:`_quiet_look` at each record, by key; all at once, so that several services
    that do not answer take no longer than one."""
    from concurrent.futures import ThreadPoolExecutor  # not loaded by the relay

    with ThreadPoolExecutor(max_workers=max(1, min(len(infos), 32))) as pool:
        return dict(zip((info["key"] for info in infos), pool.map(_quiet_look, infos), strict=True))


def known_services(*, count_as_use: bool = True) -> list[dict]:
    """The services recorded in the directory, without their tokens, then the stores
    kept stopped (:func:`hold`) that have no record. Each row says whether its
    store is ``held``.

    A held store's service withdraws its record as it ends, so without the second
    part a store the user stopped would leave the list.

    Asking a service what it is counts as use of it, so it runs for another idle
    period. ``count_as_use=False`` asks only for its proof (:func:`_quiet_look`),
    takes no lock and makes no file; each row then also has a ``state``, and
    ``running`` is None where that could not be told.
    """
    rows = []
    try:
        names = sorted(os.listdir(service_dir()))
    except OSError:
        return rows
    read = (_read_info(name[: -len(".json")]) for name in names if name.endswith(".json"))
    records = [info for info in read if info is not None]
    looks = {} if count_as_use else _quiet_looks(records)
    for info in records:
        quiet = looks.get(info["key"], {})
        if quiet:
            running = quiet["running"]
        elif _proves(info):
            state, _seen = _probe(info["port"], info.get("token", ""), timeout=1.0)
            running = state == ANSWERED
        else:
            # A service of a version that cannot prove itself is asked only
            # while one holds the store: its port may belong to anything now.
            with _locked(info["key"]):
                held = _liveness_held(info["key"])
            state = _probe(info["port"], info.get("token", ""), timeout=1.0, proven=False)[0] if held else ABSENT
            running = state == ANSWERED
        rows.append(
            {k: v for k, v in info.items() if k not in ("token", "salt", "settings")}
            | {"running": running, "held": is_held(info["key"])}
            | quiet
        )
    listed = {row["key"] for row in rows}
    for name in names:
        if name.endswith(HOLD_SUFFIX) and name[: -len(HOLD_SUFFIX)] not in listed:
            key = name[: -len(HOLD_SUFFIX)]
            info = _hold_info(key)
            rows.append(
                {"key": key, "store": info.get("store"), "held_at": info.get("held_at"), "running": False, "held": True}
                | ({} if count_as_use else {"state": "not_running"})
            )
    return rows


def stop(key: str | None = None) -> list[str]:
    """Ask the recorded services (or the one with ``key``) to stop; return the keys asked.

    The next use starts a stopped service again, and a hold stays as it is: this
    is the pause, :func:`hold` the stop that lasts.
    """
    asked = []
    for row in known_services():
        if key and row["key"] != key:
            continue
        info = _read_info(row["key"]) or {}
        if row["running"]:
            _ask_to_stop(info["port"], info.get("token", ""), _proves(info))
            asked.append(row["key"])
    return asked


def connection_id() -> str:
    return uuid.uuid4().hex


def heartbeat_secs(idle_minutes: int | None) -> float | None:
    """How often a relay tells its service the client is still there; None for never.

    Half the service's idle period, so a beat always falls inside it, and never
    longer than :data:`HEARTBEAT_SECS`. A service that does not stop when idle (0)
    needs none, and one that did not say gets the longest interval.
    """
    if idle_minutes is None:
        return HEARTBEAT_SECS
    if idle_minutes <= 0:
        return None
    return min(HEARTBEAT_SECS, idle_minutes * 60.0 / 2)


def run_relay() -> None:
    """The stdio entry: find or start the service, then relay this client to it."""
    import asyncio

    from cpersona import proxy_stdio

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s: %(message)s", stream=sys.stderr)
    if os.environ.get("CPERSONA_LOCAL_SERVICE", "").strip():
        logger.warning(
            "CPERSONA_LOCAL_SERVICE is no longer read: since 2.7.0b1 every stdio client is served "
            "by a CPersona service, and nothing is served in the client's own process"
        )
    connection = connection_id()
    if own_service():
        _relay_to_own(connection)
        return
    target = proxy_stdio.Target(
        url="",
        token="",
        headers={CONNECTION_HEADER: connection, **tool_surface_headers()},
        recover=_recoverer(connection),
        trust_env=False,
        prove=True,
    )
    try:
        service = ensure(connection=connection)
    except ServiceError as e:
        # The client is waiting for answers on stdout, and a process that exits
        # without one shows up as a server that failed to start, with the reason
        # in a log the person may never open. The relay runs without a service
        # instead: each request asks for one again (the service may have ended or
        # answered since), and one that still finds none is answered with why.
        logger.error("%s", e)
        from cpersona import config

        # The service this relay finds has this relay's settings, its idle period among them.
        interval = heartbeat_secs(config.SERVICE_IDLE_MINUTES)
    else:
        target.url, target.token = service.url, service.token
        interval = heartbeat_secs(service.idle_minutes)
    with _stop_on_exit(target, _store_key()):
        asyncio.run(_relay(target, connection, interval))


def _store_key() -> str:
    """This relay's store's key, or "" when the working directory to resolve it is gone."""
    try:
        return service_key(store_path(dict(os.environ)))
    except OSError:
        return ""


#: What a request is answered with when the service it was for had stopped and a
#: new one was started for it.
RESTARTED = (
    "The local CPersona service had stopped and was started again, so in-memory session "
    "state such as a no-persist pause was lost. This request was not sent; it can be sent again."
)

#: The same for a service of the relay's own, which may have held the store itself.
OWN_RESTARTED = (
    "This client's CPersona service had stopped and was started again, so in-memory session "
    "state such as a no-persist pause was lost, and a store held in memory (:memory:) lost "
    "everything it held. This request was not sent; it can be sent again."
)


def _relay_to_own(connection: str) -> None:
    """Relay this client to a service of its own (:func:`own_service`), and stop
    that service before returning."""
    import asyncio

    from cpersona import proxy_stdio

    holder: dict[str, Own] = {}
    target = proxy_stdio.Target(
        url="",
        token="",
        headers={CONNECTION_HEADER: connection, **tool_surface_headers()},
        recover=_own_recoverer(holder, connection),
        trust_env=False,
        prove=True,
    )
    if _first_process():
        # Ended by the finally below when it is told to stop: a file: store is on disk.
        exiting = _exit_on_sigterm()
    else:
        exiting = contextlib.nullcontext()
    try:
        holder["own"] = start_own(connection=connection)
    except ServiceError as e:
        # As run_relay does when it finds no service: each request asks again.
        logger.error("%s", e)
    else:
        target.url, target.token = holder["own"].service.url, holder["own"].service.token
    try:
        with exiting:
            # No heartbeat: the service does not stop while its relay runs.
            asyncio.run(_relay(target, connection, None))
    finally:
        if "own" in holder:
            holder["own"].end()


def _answers_as_itself(own: Own, connection: str | None) -> bool:
    """Whether a service of a relay's own still runs and answers with its key."""
    if own.proc.poll() is not None:
        return False
    state, seen = _probe(httpx.URL(own.service.url).port, own.service.token, connection, timeout=PROBE_TIMEOUT_SECS)
    return state == ANSWERED and seen is not None and seen.get("key") == own.service.key


def _own_recoverer(holder: dict, connection: str):
    """:func:`_recoverer` for a relay with a service of its own: only this relay
    starts that service, so the one to start again is always the one in ``holder``.
    It is started again only when it has stopped or no longer answers as itself; a
    message it refused while running goes to it again."""
    import asyncio

    lock = asyncio.Lock()

    async def recover(target, sent_with: str | None) -> str | None:
        async with lock:
            if sent_with is None and target.url:
                return None  # another message of this client started it first
            own = holder.get("own")
            if own is not None and own.service.token == sent_with and await asyncio.to_thread(_answers_as_itself, own, connection):
                # The message failed on it, yet it runs and answers as itself: the
                # message goes to it again, as _recoverer sends it to the store's
                # service it finds. Starting another would lose a store in memory.
                return None
            if own is None or own.service.token == sent_with:
                # None, or the service this message failed on: started (again).
                if own is not None:
                    holder.pop("own")
                    await asyncio.to_thread(own.end, 0.0)
                try:
                    own = await asyncio.to_thread(start_own, connection=connection)
                except ServiceError as e:
                    logger.error("%s", e)
                    if sent_with is None:
                        return str(e)
                    return f"This client's CPersona service stopped and could not be started again: {e}"
                holder["own"] = own
                target.url, target.token = own.service.url, own.service.token
            if sent_with is None:
                return None
            return OWN_RESTARTED

    return recover


def _recoverer(connection: str):
    """The coroutine the relay awaits once when its service did not take a message
    (nothing listens at its address, or what answers there refused the message
    unread), and before each message while it has no service at all.

    It finds or starts the service and points the target at it. It returns None when
    the service it found is the one this relay was using, so the request can go
    again, and otherwise what the client is told instead: that the service is a new
    one, whose memory holds none of the state the old one had for this connection,
    or why no service could be had. A new one is told by its token, which every
    service draws afresh, compared with the token the failed message was sent
    with: another relay, or another message of this one, may have started it
    first, and then this recovery did not start it but the state is gone all the
    same.

    ``sent_with=None`` is a relay that has had no service yet: the service found is
    the first this client uses, so there is no state to lose and the message goes
    to it. Each such message looks once rather than waiting for a service that is
    busy or ending, or for long behind another client that holds the start lock; the
    relay's first attempt already waited. So does a message that fails after a
    recovery waited for the same service and could not have it.
    """
    import asyncio

    lock = asyncio.Lock()
    # Whether a recovery has waited for this store's service and could not have it.
    waited_in_vain = False

    async def recover(target, sent_with: str | None) -> str | None:
        nonlocal waited_in_vain
        async with lock:
            if sent_with is None:
                if target.url:
                    return None  # another message of this client found it first
                try:
                    service = await asyncio.to_thread(ensure, connection=connection, patient=False)
                except ServiceError as e:
                    logger.error("%s", e)
                    return str(e)
                target.url, target.token = service.url, service.token
                logger.info("found the CPersona service (pid %d)", service.pid)
                return None
            # A recovery that waited for the service and still could not have it
            # has done the waiting. The messages that fail after it look once, as
            # a relay with no service does, so each is answered within a few seconds:
            # waiting again would hold every one of them, one behind the other, for up
            # to 32 seconds apiece for as long as the service stays unusable, and for
            # up to two minutes apiece behind a client that hangs with the start lock.
            try:
                service = await asyncio.to_thread(ensure, connection=connection, patient=not waited_in_vain)
            except ServiceHeld as e:
                # Not a service that stopped and could not be started: the user
                # stopped it. Nothing was waited for, so the next failure still waits.
                logger.error("%s", e)
                return str(e)
            except ServiceError as e:
                waited_in_vain = True
                logger.error("%s", e)
                return f"The local CPersona service stopped and could not be started again: {e}"
            waited_in_vain = False
            target.url, target.token = service.url, service.token
            if service.started:
                logger.info("started the CPersona service again (pid %d)", service.pid)
            if service.started or service.token != sent_with:
                return RESTARTED
            return None

    return recover


async def _relay(target, connection: str, interval: float | None = HEARTBEAT_SECS) -> None:
    import asyncio

    from cpersona import proxy_stdio

    async def heartbeat():
        # Connected clients count as use, so a client that is open but quiet does
        # not see its service stop under it (and lose its in-process state).
        while True:
            await asyncio.sleep(interval)
            if not target.url:
                continue  # no service yet: the next request asks for one
            port = int(target.url.rsplit(":", 1)[1].split("/", 1)[0])
            await asyncio.to_thread(instance, port, target.token, connection)

    beat = asyncio.create_task(heartbeat()) if interval else None
    try:
        await proxy_stdio.main(target)
    finally:
        if beat is not None:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
