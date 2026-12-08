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

The list is ``~/.cpersona/stores.json`` (``CPERSONA_DASHBOARD_STORES_PATH`` moves
it), owner-only, and holds paths, times and those settings: nothing read from a
store. The settings are read back only from a private regular file of this user's
own: settings planted by someone else would choose where the service sends
what it embeds. ``CPERSONA_DASHBOARD_STORES=false`` stops the notes; a list already
there is still read.
"""

import json
import logging
import os
from datetime import datetime, timezone

from cpersona import fileperms

logger = logging.getLogger(__name__)

DEFAULT_PATH = "~/.cpersona/stores.json"
#: How many stores the list keeps, the most recently used first.
MAX_STORES = 20


def path() -> str:
    return os.path.expanduser(os.environ.get("CPERSONA_DASHBOARD_STORES_PATH") or DEFAULT_PATH)


def _read(file: str) -> list[dict]:
    try:
        with open(file, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    rows = data.get("stores") if isinstance(data, dict) else None
    return [r for r in rows or [] if isinstance(r, dict) and isinstance(r.get("path"), str)]


def remember(db_path: str, settings: dict[str, str] | None = None) -> None:
    """Note that a server opens ``db_path`` now, with ``settings`` when it is a local
    service (None keeps the settings noted before). Never raises: a server starts
    whether or not the note can be written."""
    from cpersona import config  # noqa: PLC0415 - read when called, so a test can turn it off

    if not config.DASHBOARD_STORES or not db_path or db_path == ":memory:" or db_path.startswith("file:"):
        return
    try:
        full = os.path.abspath(db_path)
        file = path()
        rows = _read(file)
        before = next((r for r in rows if r["path"] == full), {})
        rows = [r for r in rows if r["path"] != full]
        row = {"path": full, "last_used": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        # A dashboard or a server that is not a local service notes the path again
        # without settings of its own; it must not drop the service's.
        kept = settings if settings is not None else before.get("settings")
        if isinstance(kept, dict):
            row["settings"] = kept
        rows.insert(0, row)
        fileperms.makedirs_private(os.path.dirname(file))
        # Written whole and swapped in, so a reader never sees half a list.
        tmp = f"{file}.tmp.{os.getpid()}"
        with fileperms.open_private(tmp, "w", encoding="utf-8") as fh:
            json.dump({"stores": rows[:MAX_STORES]}, fh, indent=1)
        os.replace(tmp, file)
    except Exception as e:  # noqa: BLE001 - a note for the dashboard, never a reason to stop
        logger.debug("could not note the store for the dashboard: %s", e)


def known() -> list[dict]:
    """The stores noted, the most recently used first, leaving out any whose file
    is gone."""
    rows = sorted(_read(path()), key=lambda r: str(r.get("last_used", "")), reverse=True)
    return [r for r in rows if os.path.isfile(r["path"])]


def settings_of(db_path: str) -> dict[str, str] | None:
    """The settings the last local service of ``db_path`` ran with, or None when
    none is noted or the list is not this user's private file."""
    full = os.path.abspath(db_path)
    try:
        data = json.loads(fileperms.read_private(path()))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("not using the settings noted in %s: %s", path(), e)
        return None
    rows = data.get("stores") if isinstance(data, dict) else None
    for row in rows or []:
        if isinstance(row, dict) and row.get("path") == full and isinstance(row.get("settings"), dict):
            return {k: v for k, v in row["settings"].items() if isinstance(k, str) and isinstance(v, str)}
    return None
