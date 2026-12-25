"""Which tools `tools/list` shows a connection, when nobody has said.

`CPERSONA_TOOL_SURFACE` chooses: `default` is the tools a session uses and the
gateways that reach the rest, `full` is every tool by its own name
(cpersona/server.py builds both). A client sets it in the environment of its own
MCP entry, and the relay carries it to the server with each request, so two
clients of one store may differ; a server's own setting answers a client that
sends none.

Unset, the store decides: first by the list its owner chose for it, if they
chose one through the versioned API (`/api/v1/tool-surface`), then by its age. A
store this version creates gets the default list. A store that was already there
keeps the full one: the instructions its owner wrote, and the skill pages
installed beside them, call tools by name, and a client builds the tools its
model may call from `tools/list`, so a name the list stopped showing is a call
that never reaches the server. Which of the two a store is, is written beside it
once and read from there afterwards -- a store that was new does not become an
old one by filling up. The owner's choice is written in the same file, which
holds each choice an owner makes for a store: whether its recalls are recorded
(cpersona/recall_log.py) is kept beside this one, by the same functions
(`owners_choice`, `keep_owners_choice`).

A store on the full list for its age says so, on a recall, once a day: the owner
can move to the default list, or say `full` and hear no more of it. The server
detects, the user decides, the agent relays -- the `suggestion` contract
(cpersona/coarse_notice.py).

A connection keeps the list it was shown first. A client builds the tools its
model may call from `tools/list` and this server declares no `listChanged`, so
nothing tells a connected client that the list moved; the owner's choice is for
the connections that come after it, and on a server that cannot tell its
connections apart, for its next start.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone

from cpersona import config, service
from cpersona._vendored_mcp_common import fileperms

logger = logging.getLogger(__name__)

DEFAULT, FULL = "default", "full"
NEW, EXISTING = "new", "existing"

#: What decided the list, in the order each is asked.
BY_CONNECTION, BY_SERVER, BY_STORE_CHOICE, BY_STORE_AGE = "connection", "server", "store_choice", "store_age"

#: The record's key for the list the store's owner chose; absent when they have not.
CHOSEN = "chosen"

#: The request header a relay names its client's choice with, and the setting.
HEADER = service.TOOL_SURFACE_HEADER
ENV = service.TOOL_SURFACE_SETTING

RECORD_SUFFIX = ".tool-surface.json"
KIND = "tool_surface"
NOTICE_EVERY = timedelta(days=1)

# What is known of the store at each path:
# {"store": NEW | EXISTING, "told_at": iso, "chosen": DEFAULT | FULL}, and under a key
# of its own each other choice of the store's owner.
_records: dict[str, dict] = {}

# The file each record was last read from or written as (inode, size, mtime), so a
# record another process wrote since is read again.
_read_as: dict[str, tuple | None] = {}
_UNREAD = ("unread",)

# Held by a thread for as long as it reads or changes what the two above say. The API
# reads a store's record on worker threads while the event loop writes the owner's
# choice: a thread that had read the old file would otherwise put it back over the new
# record, which is marked as read by then, so the process would go on recording recalls
# the owner has turned off. Reentrant, because a choice is made of several such steps.
_knowing = threading.RLock()


def _one_thread_at_a_time(step: Callable) -> Callable:
    @functools.wraps(step)
    def alone(*args, **kwargs):
        with _knowing:
            return step(*args, **kwargs)

    return alone


# The list each connection of the local service was shown first and what decided
# it (`decision`), by the name its relay gives it. Bounded, because connections
# come and go for as long as the service runs; at the bound the one that asked
# least recently is forgotten, and a client still connected under that name is
# decided again the next time it asks.
_shown: dict[str, tuple[str, str]] = {}
MAX_CONNECTIONS = 256

# What the store decided, as this process first read it, for the requests that name
# no connection: an HTTP server's, which keeps no session, and one made to the
# local service without a relay's header.
_unnamed: tuple[str, str] | None = None

# How the server reads the header of the request being answered; "" outside one.
_connection_choice: Callable[[], str] | None = None


def read_connection_choice_with(reader: Callable[[], str] | None) -> None:
    global _connection_choice
    _connection_choice = reader


def chosen(asked: str | None = None) -> str:
    """The list this connection or this server asked for; "" when neither did.

    ``asked`` is what the connection sent; None reads it from the request being answered.
    """
    if asked is None:
        asked = _connection_choice() if _connection_choice is not None else ""
    return asked if asked in config.TOOL_SURFACES else config.TOOL_SURFACE


def record_path(db_path: str | None = None) -> str:
    """The record of the store at ``db_path``; None, here and below, is this server's store."""
    return (config.DB_PATH if db_path is None else db_path) + RECORD_SUFFIX


def _in_memory(db_path: str | None = None) -> bool:
    return (config.DB_PATH if db_path is None else db_path) == ":memory:"


def _read(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("tool surface: %s could not be read (%s)", path, exc)
        return None
    if not isinstance(record, dict) or record.get("store") not in (NEW, EXISTING):
        logger.warning("tool surface: %s does not say whether the store is new", path)
        return None
    return record


def _signature(path: str) -> tuple | None:
    try:
        seen = os.stat(path)
    except OSError:
        return None
    return (seen.st_ino, seen.st_size, seen.st_mtime_ns)


def _changed(record: dict | None, changes: dict) -> dict:
    """``record`` with ``changes`` written over it; a None value removes its key."""
    out = dict(record or {})
    for key, value in changes.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = value
    return out


@contextlib.contextmanager
def _locked(path: str) -> Iterator[bool]:
    """Hold ``<record>.lock`` for the block; yield whether it is held.

    The record is read, changed and replaced whole, so a write built from an
    earlier read would drop what another process wrote since: a recall's told_at
    would undo the owner's choice, or the choice the told_at. Every process takes
    this lock for that span, as for the calibration sidecar; it is a file of its
    own because the record is replaced by a rename.
    """
    lock_path = path + ".lock"
    try:
        fd = fileperms.open_lock(lock_path)
    except OSError as exc:
        logger.warning("tool surface: the lock %s could not be opened (%s)", lock_path, exc)
        yield False
        return
    try:
        try:
            fileperms.lock_file(fd)
            held = True
        except OSError as exc:
            logger.warning("tool surface: the lock %s could not be taken (%s)", lock_path, exc)
            held = False
        try:
            yield held
        finally:
            if held:
                with contextlib.suppress(OSError):
                    fileperms.unlock_file(fd)
    finally:
        os.close(fd)


def _publish(path: str, record: dict, *, over: bool) -> bool:
    """Write ``record`` as the file at ``path``, whole and owner-only; whether it was written.

    ``over`` replaces a file that is there. Without it, a file that is there is
    left as it is and nothing is written: the record is linked into place, which
    fails rather than replace one.
    """
    tmp = ""
    written = False
    try:
        tmp = fileperms.temp_beside(path)
        with fileperms.open_private(tmp, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        if over:
            os.replace(tmp, path)
            tmp = ""
        else:
            os.link(tmp, path)
        written = True
    except FileExistsError:
        pass  # another process wrote it first; the next read takes theirs
    except OSError as exc:
        logger.warning("tool surface: %s could not be written (%s)", path, exc)
    if tmp:
        with contextlib.suppress(OSError):
            os.remove(tmp)
    if written:
        _read_as[path] = _signature(path)
    return written


@_one_thread_at_a_time
def _keep(changes: dict, base: dict | None = None, db_path: str | None = None) -> bool:
    """Write ``changes`` over the record the file holds now; whether it was written.

    ``base`` stands for the record where neither the file nor this process has one.
    A None value removes its key. The rest of the record is the file's, read under
    the lock, so what another process wrote is kept.

    Without the lock (a filesystem that does not lock), a record is only created:
    the first one, which says whether the store is new, is written if no file is
    there yet, so a new store is not taken for an old one once it fills up. A
    change to a record that is there, or the owner's choice, waits for the lock,
    because it could undo what another process wrote.
    """
    path = record_path(db_path)
    if _in_memory(db_path):
        _records[path] = _changed(_records.get(path) or base, changes)
        return True
    with _locked(path) as held:
        on_disk = _read(path) if held else None
        record = _changed(on_disk or _records.get(path) or base, changes)
        # The answer stands for this process either way. A later one decides
        # again, and a store that was new has records by then, so say what was lost.
        _records[path] = record
        if held:
            return _publish(path, record, over=True)
        if "store" in changes:
            return _publish(path, record, over=False)
        return False


@_one_thread_at_a_time
def _record(db_path: str | None = None) -> dict | None:
    """What is known of the store, read again when another process has written it since.

    A record that cannot be read leaves what was known: one that was read stands
    until a readable one replaces it.
    """
    path = record_path(db_path)
    if not _in_memory(db_path):
        seen = _signature(path)
        if seen != _read_as.get(path, _UNREAD):
            found = _read(path) if seen is not None else None
            if found is not None:
                _records[path] = found
            # Last, so that a file is never marked as read before its record is known: a
            # new store would be taken for one without a record, and written down as an old one.
            _read_as[path] = seen
    return _records.get(path)


def store_was_created() -> None:
    """Called where a store is created: it is new, unless a record already says."""
    if _record() is None:
        _keep({"store": NEW})


def store_kind(db_path: str | None = None) -> str:
    """NEW or EXISTING, decided once per store.

    A store that holds something and has no record was there before anything
    wrote one: the place a store is created (`store_was_created`) writes it at
    once. One that is not there yet, or is still empty, will be created by this
    version, and nothing is written for it here -- its creation says so.
    """
    record = _record(db_path)
    if record is not None:
        return record["store"]
    if _in_memory(db_path):
        return NEW
    try:
        holds_something = os.path.getsize(config.DB_PATH if db_path is None else db_path) > 0
    except OSError:
        holds_something = False
    if not holds_something:
        return NEW
    _keep({"store": EXISTING}, db_path=db_path)
    return EXISTING


def is_one_of(value: object, allowed: tuple) -> bool:
    """Whether ``value`` is one of ``allowed``, and of its type: to Python 1 is True, but
    a file or a request that says 1 has not said true."""
    return any(type(value) is type(one) and value == one for one in allowed)


def owners_choice(key: str, allowed: tuple, db_path: str | None = None):
    """What the store's owner chose under ``key`` of the record; None when they have not.

    A value this version does not know is no choice, so what decides without one
    decides. It costs a stat where nothing has changed (`_record`).
    """
    record = _record(db_path)
    own = record.get(key) if record is not None else None
    return own if is_one_of(own, allowed) else None


@_one_thread_at_a_time
def keep_owners_choice(key: str, own, allowed: tuple, what: str, db_path: str | None = None) -> bool:
    """Record ``own`` as the owner's choice under ``key``, or with None that they no
    longer choose; whether it was written beside the store.

    ``what`` names the choice in the server's log. The rest of the record, the owner's
    other choices among it, stays as the file has it. No other thread is answered
    with the choice until it is written.
    """
    if own is not None and not is_one_of(own, allowed):
        raise ValueError(f"not a choice of {what}: {own!r}")
    base = {"store": store_kind(db_path)}
    was = owners_choice(key, allowed, db_path)
    path = record_path(db_path)
    known = _records.get(path)
    if _keep({key: own}, base=base, db_path=db_path):
        # What the server does from here on follows from it, so it is in the log as the
        # write route's requests are, to say when that changed and why.
        logger.info("%s is now %s (it was %s)", what, *("none" if x is None else str(x).lower() for x in (own, was)))
        return True
    # Unwritten, it would hold in this process alone and be gone at its next
    # start, so the owner is told it was not made, and it is not.
    if known is None:
        _records.pop(path, None)
    else:
        _records[path] = known
    return False


def store_choice() -> str:
    """The list the store's owner chose for it; "" when they have not, and the store's
    age decides."""
    return owners_choice(CHOSEN, (DEFAULT, FULL)) or ""


def choose(own: str | None) -> bool:
    """Record the list the store's owner chose, or with None that they no longer
    choose one; whether it was written beside the store.

    It decides for the connections that come after it: one that has been shown a
    list keeps it (`shown_to`).
    """
    return keep_owners_choice(CHOSEN, own, (DEFAULT, FULL), "tool surface: the store's own tool list")


def _by_the_store() -> tuple[str, str]:
    own = store_choice()
    if own:
        return own, BY_STORE_CHOICE
    return {NEW: DEFAULT, EXISTING: FULL}[store_kind()], BY_STORE_AGE


def _by_the_store_once() -> tuple[str, str]:
    global _unnamed
    if _unnamed is None:
        _unnamed = _by_the_store()
    return _unnamed


def decision(asked: str | None = None, *, named: bool = True) -> tuple[str, str]:
    """The list to show and what decided it (``BY_*``).

    ``asked`` is what the connection sent; None reads it from the request being
    answered. ``named`` is False for a connection that has no name (`shown_to`):
    the store decides for it as it did the first time this process asked.
    """
    if asked is None:
        asked = _connection_choice() if _connection_choice is not None else ""
    said = chosen(asked)
    if said:
        return said, BY_CONNECTION if asked in config.TOOL_SURFACES else BY_SERVER
    return _by_the_store() if named else _by_the_store_once()


def surface() -> str:
    """The list to show: what was asked for, else what the store's owner chose, else what its age decides."""
    return decision()[0]


def shown_to(connection: str | None) -> str:
    """The list ``tools/list`` shows this connection: the one it was shown first.

    A connection has a name only on the local service, whose relays give one; an
    HTTP server keeps no session. Where there is no name the store decides as it
    did the first time this process asked: the owner's choice reaches those at the
    server's next start.
    """
    if not connection:
        return decision(named=False)[0]
    shown = _shown.pop(connection, None)
    if shown is None:
        shown = decision()
        if len(_shown) >= MAX_CONNECTIONS:
            del _shown[next(iter(_shown))]
    _shown[connection] = shown  # last, as the one that asked most recently
    return shown[0]


def _seen_by(connection: str | None) -> tuple[str, str]:
    """The list this connection has and what decided it, as `shown_to` answered it.

    One that has not asked, or that was forgotten, is answered as if it asked now,
    and nothing is kept for it: it has been shown no list here.
    """
    if not connection:
        return decision(named=False)
    return _shown.get(connection) or decision()


def described(asked: str = "", *, named: bool = True) -> dict:
    """What the versioned API answers: the list a connection that sent ``asked``
    is shown next, what decided it, and the store's own choice (None for none).

    ``named`` as for `decision`: False where the server's connections have no name.
    """
    shown, by = decision(asked, named=named)
    return {"surface": shown, "decided_by": by, "store_choice": store_choice() or None}


def _told_at(record: dict) -> datetime | None:
    try:
        told = datetime.fromisoformat(record["told_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return told if told.tzinfo is not None else None


def notice(now: datetime | None = None, *, connection: str | None = None) -> dict | None:
    """The `suggestion` for a store shown the full list because nobody chose, or None.

    Once in `NOTICE_EVERY` per store, whichever session's recall comes first.
    Nothing is said to a connection, a server or a store whose owner chose,
    either way: `full` is how the owner answers this. ``connection`` is the name
    `shown_to` was given. What it was shown is what counts, not what the record
    says now: one that has the default list is not told it has the full one, and
    does not spend the day's one notice.
    """
    if store_choice():
        return None
    if _seen_by(connection) != (FULL, BY_STORE_AGE):
        return None
    record = _record() or {"store": EXISTING}
    now = now or datetime.now(timezone.utc)
    told = _told_at(record)
    if told is not None and timedelta(0) <= now - told < NOTICE_EVERY:
        return None
    _keep({"told_at": now.isoformat()}, base=record)
    return {
        "kind": KIND,
        "surface": FULL,
        "message": (
            "This memory store was in use before CPersona's default tool list changed, so it "
            "still shows every tool. The default list now shows six tools and reaches the rest "
            "through read_ops, write_ops and destructive_ops; its tool definitions are about a "
            f"third the size of the full list's. Tell the user they can set {ENV}=default in this "
            "client's CPersona MCP settings to switch, after updating any instructions that call "
            f"the other tools by name, or set {ENV}=full to keep every tool and stop this notice. "
            "Change nothing unless they ask."
        ),
        "choices": {DEFAULT: f"{ENV}={DEFAULT}", FULL: f"{ENV}={FULL}"},
    }


def _reset() -> None:
    """Forget what was read and shown, as a fresh process has (tests)."""
    global _unnamed
    _records.clear()
    _read_as.clear()
    _shown.clear()
    _unnamed = None
