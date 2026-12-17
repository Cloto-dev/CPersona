"""Which tools `tools/list` shows a connection, when nobody has said.

`CPERSONA_TOOL_SURFACE` chooses: `default` is the tools a session uses and the
gateways that reach the rest, `full` is every tool by its own name
(cpersona/server.py builds both). A client sets it in the environment of its own
MCP entry, and the relay carries it to the server with each request, so two
clients of one store may differ; a server's own setting answers a client that
sends none.

Unset, the store decides. A store this version creates gets the default list. A
store that was already there keeps the full one: the instructions its owner
wrote, and the skill pages installed beside them, call tools by name, and a
client builds the tools its model may call from `tools/list`, so a name the list
stopped showing is a call that never reaches the server. Which of the two a store
is, is written beside it once and read from there afterwards -- a store that was
new does not become an old one by filling up.

A store on the full list for that reason says so, on a recall, once a day: the
owner can move to the default list, or say `full` and hear no more of it. The
server detects, the user decides, the agent relays -- the `suggestion` contract
(cpersona/coarse_notice.py).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from cpersona import config, service
from cpersona._vendored_mcp_common import fileperms

logger = logging.getLogger(__name__)

DEFAULT, FULL = "default", "full"
NEW, EXISTING = "new", "existing"

#: The request header a relay names its client's choice with, and the setting.
HEADER = service.TOOL_SURFACE_HEADER
ENV = service.TOOL_SURFACE_SETTING

RECORD_SUFFIX = ".tool-surface.json"
KIND = "tool_surface"
NOTICE_EVERY = timedelta(days=1)

# What is known of the store at each path: {"store": NEW | EXISTING, "told_at": iso}.
_records: dict[str, dict] = {}

# How the server reads the header of the request being answered; "" outside one.
_connection_choice: Callable[[], str] | None = None


def read_connection_choice_with(reader: Callable[[], str] | None) -> None:
    global _connection_choice
    _connection_choice = reader


def chosen() -> str:
    """The list this connection or this server asked for; "" when neither did."""
    asked = _connection_choice() if _connection_choice is not None else ""
    return asked if asked in config.TOOL_SURFACES else config.TOOL_SURFACE


def record_path() -> str:
    return config.DB_PATH + RECORD_SUFFIX


def _in_memory() -> bool:
    return config.DB_PATH == ":memory:"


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


def _keep(record: dict) -> None:
    """Remember the record and write it beside the store, replaced whole."""
    path = record_path()
    _records[path] = record
    if _in_memory():
        return
    tmp = ""
    try:
        tmp = fileperms.temp_beside(path)
        with fileperms.open_private(tmp, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(tmp, path)
    except OSError as exc:
        # The answer stands for this process. A later one decides again, and a
        # store that was new has records by then, so say what was lost.
        logger.warning("tool surface: %s could not be written (%s)", path, exc)
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _record() -> dict | None:
    path = record_path()
    if path not in _records and not _in_memory():
        found = _read(path)
        if found is not None:
            _records[path] = found
    return _records.get(path)


def store_was_created() -> None:
    """Called where a store is created: it is new, unless a record already says."""
    if _record() is None:
        _keep({"store": NEW})


def store_kind() -> str:
    """NEW or EXISTING, decided once per store.

    A store that holds something and has no record was there before anything
    wrote one: the place a store is created (`store_was_created`) writes it at
    once. One that is not there yet, or is still empty, will be created by this
    version, and nothing is written for it here -- its creation says so.
    """
    record = _record()
    if record is not None:
        return record["store"]
    if _in_memory():
        return NEW
    try:
        holds_something = os.path.getsize(config.DB_PATH) > 0
    except OSError:
        holds_something = False
    if not holds_something:
        return NEW
    _keep({"store": EXISTING})
    return EXISTING


def surface() -> str:
    """The list to show: what was asked for, else what the store's age decides."""
    return chosen() or (FULL if store_kind() == EXISTING else DEFAULT)


def _told_at(record: dict) -> datetime | None:
    try:
        told = datetime.fromisoformat(record["told_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return told if told.tzinfo is not None else None


def notice(now: datetime | None = None) -> dict | None:
    """The `suggestion` for a store shown the full list because nobody chose, or None.

    Once in `NOTICE_EVERY` per store, whichever session's recall comes first.
    Nothing is said to a connection or a server that chose, either way: `full`
    is how the owner answers this.
    """
    if chosen() or store_kind() != EXISTING:
        return None
    record = _record() or {"store": EXISTING}
    now = now or datetime.now(timezone.utc)
    told = _told_at(record)
    if told is not None and timedelta(0) <= now - told < NOTICE_EVERY:
        return None
    _keep({**record, "told_at": now.isoformat()})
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
    """Forget what was read, as a fresh process has (tests)."""
    _records.clear()
