"""The stores a dashboard can open without being told which.

Most installs set the database path in an MCP client's configuration, where a
terminal cannot see it, and the server's relative default resolves against
whatever directory a command runs in. So each server notes the absolute path of
the database it opens when it starts (and the dashboard notes one named with
``--db``), and ``cpersona dashboard`` run from a terminal or a desktop shortcut
opens the one used last.

The same reason holds for the settings. A local service notes the settings it
runs with beside its store's path (the store's settings: the ones every client of
the store has to share, ``service.store_settings``), so that a dashboard opened
from a terminal, which has none of them, starts the service for that store as its
clients configured it rather than with no settings at all. A service started with
other settings would refuse the clients that come after it.

A store's row also says whether its user has been told that no embedding model is in
use (cpersona/health.py): that is said once for a store, whichever process says it.

The list is ``~/.cpersona/stores.json`` (``CPERSONA_DASHBOARD_STORES_PATH`` moves
it), owner-only, and holds paths, times and those settings, API keys among them:
nothing read from a store. Settings choose the environment a service starts in,
what it runs and where it sends what it embeds, so they are used only from this
user's private regular file, and only under the names a store's settings have
(``CPERSONA_*`` and ``EMBEDDING_*``, less the ones that describe one connection).
A list that is not that file has its paths read but its settings neither used nor
copied into the private file a note writes. ``CPERSONA_DASHBOARD_STORES=false``
stops the notes; a list already there is still read.
"""

import contextlib
import json
import logging
import os
from collections.abc import Callable
from datetime import datetime, timezone

from cpersona._vendored_mcp_common import fileperms, resident

logger = logging.getLogger(__name__)

DEFAULT_PATH = "~/.cpersona/stores.json"
#: How many stores the list keeps, the most recently used first.
MAX_STORES = 20
#: How long a note waits for another one to be written before it is given up.
LOCK_WAIT_SECS = 2.0


def path() -> str:
    return os.path.expanduser(os.environ.get("CPERSONA_DASHBOARD_STORES_PATH") or DEFAULT_PATH)


def _rows(data) -> list[dict]:
    """The stores a list holds, whatever else its file came to hold."""
    rows = data.get("stores") if isinstance(data, dict) else None
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("path"), str)] if isinstance(rows, list) else []


def _read(file: str) -> list[dict]:
    try:
        with open(file, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return _rows(data)


class UnusableNote(Exception):
    """The list cannot be trusted with settings; the message says why and what to do."""


def _private_rows(file: str) -> list[dict] | None:
    """The list's rows when it is this user's private regular file (none when it is
    missing or unreadable as a list); None when it is something else."""
    try:
        text = fileperms.read_private(file)
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return []
    return _rows(data)


def _store_setting(name, value) -> bool:
    """Whether ``name`` is one of a store's settings, the only names read back."""
    from cpersona import service  # noqa: PLC0415 - the relay's names, without its import at startup

    return (
        isinstance(name, str)
        and isinstance(value, str)
        and name.startswith(service.SETTING_PREFIXES)
        and name not in service.CONNECTION_SETTINGS
    )


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _names(row: dict) -> set[str]:
    """The paths a row, or a note to be made, calls its store by. Nothing is looked at on
    the disk: a store may be on a drive that is slow or not there."""
    settings = row.get("settings")
    canonical = settings.get("CPERSONA_DB_PATH") if isinstance(settings, dict) else None
    return {row["path"]} | ({canonical} if isinstance(canonical, str) else set())


def remember(db_path: str, settings: dict[str, str] | None = None, told: bool | None = None) -> None:
    """Note that a server opens ``db_path`` now, with ``settings`` when it is a local
    service (None keeps the settings noted before), and whether its user is ``told`` that
    no embedding model is in use (:func:`was_told`; None keeps what was noted). Never
    raises: a server starts whether or not the note can be written."""
    from cpersona import config  # noqa: PLC0415 - read when called, so a test can turn it off

    if not config.DASHBOARD_STORES or not db_path or db_path == ":memory:" or db_path.startswith("file:"):
        return
    try:
        full = os.path.abspath(db_path)
        file = path()
        # Read, changed and written back under a lock: two processes that note different
        # stores at the same moment would otherwise each drop the other's.
        with resident.start_lock(f"{file}.lock", LOCK_WAIT_SECS):
            rows = _private_rows(file)
            if rows is None:
                # Not this user's private file: its paths are kept, its settings are not
                # carried into the private file written below, which would vouch for them.
                rows = [{k: v for k, v in r.items() if k != "settings"} for r in _read(file)]
            # One store has one row, under the name it was first noted by: a server started
            # with the settings noted here is given the store's path in another spelling
            # (service.canonical_store), which is a row's second name.
            names = _names({"path": full, "settings": settings})
            same = [r for r in rows if names & _names(r)]
            before = same[0] if same else {}
            rows = [r for r in rows if r not in same]
            row = {"path": before.get("path", full), "last_used": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            # A dashboard or a server that is not a local service notes the path again
            # without settings of its own; it must not drop the service's.
            kept = settings if settings is not None else before.get("settings")
            if isinstance(kept, dict):
                row["settings"] = kept
            if before.get("told") is True if told is None else told:
                row["told"] = True
            rows.insert(0, row)
            # Written whole and swapped in, so a reader never sees half a list. The
            # list holds API keys: the temp file is one no other writer holds, and it
            # is not left behind when the write fails.
            tmp = fileperms.temp_beside(file)
            try:
                with fileperms.open_private(tmp, "w", encoding="utf-8") as fh:
                    json.dump({"stores": rows[:MAX_STORES]}, fh, indent=1)
                os.replace(tmp, file)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
    except Exception as e:  # noqa: BLE001 - a note for the dashboard, never a reason to stop
        logger.debug("could not note the store for the dashboard: %s", e)


def was_told(db_path: str) -> bool:
    """Whether the user of ``db_path`` was told that no embedding model is in use."""
    full = os.path.abspath(db_path)
    return any(r.get("told") is True and (r["path"] == full or _same_file(r["path"], full)) for r in _read(path()))


def known(is_there: Callable[[str], bool] | None = None) -> list[dict]:
    """The stores noted, the most recently used first, leaving out any whose file
    is gone. ``is_there`` answers for a path instead of a look at the disk, for a
    caller that does not look everywhere."""
    rows = sorted(_read(path()), key=lambda r: str(r.get("last_used", "")), reverse=True)
    return [r for r in rows if (is_there or os.path.isfile)(r["path"])]


def settings_of(db_path: str) -> dict[str, str] | None:
    """The store settings the last local service of ``db_path`` ran with, its
    ``CPERSONA_DB_PATH`` spelled as its clients spell the file; None when none
    are noted.

    The file is matched by what it is, so a path spelled another way (a link, a
    relative path) finds its clients' note. Raises :class:`UnusableNote` when the
    list is not this user's private file: settings are then not known, and a
    caller that would act on them stops rather than guess.
    """
    file = path()
    rows = _private_rows(file)
    if rows is None:
        raise UnusableNote(
            f"{file} is not this user's private file, so the settings it notes are not used. "
            f"If it is your own and only its permissions were widened, `chmod 600 {file}` makes it usable again."
        )
    full = os.path.abspath(db_path)
    for row in rows:
        if isinstance(row.get("settings"), dict) and (row["path"] == full or _same_file(row["path"], full)):
            return {k: v for k, v in row["settings"].items() if _store_setting(k, v)}
    return None
