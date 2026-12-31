"""``cpersona init`` and ``cpersona backup``: a store made and copied from the command line alone.

::

    cpersona init [PATH] [--yes]                # make a new store, once the user agrees
    cpersona backup [FILE] [--keep N]           # copy the store while it is in use

For an agent whose host takes no MCP server. ``init`` makes the store the way a
client does, through its local service (cpersona/service.py), so the service's
settings are noted and ``cpersona <tool>`` (cpersona/tool_cli.py) finds the store
afterwards. ``backup`` reads the store's file itself: SQLite's online backup is made
to run beside the store's writer.

Nothing here imports the server.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from cpersona import tool_cli
from cpersona._vendored_mcp_common import fileperms
from cpersona.isolation import isolation_where
from cpersona.tool_cli import NOT_RUN, CommandError

DEFAULT_STORE = "~/.cpersona/memory.db"
#: What SQLite keeps beside a database file. One left from another file would be
#: read into the database that takes its name.
SIDECARS = ("-wal", "-shm", "-journal")
#: How long ``backup`` waits for a store another program has locked.
LOCK_WAIT_SECS = 30.0
#: The time in the name of a copy.
STAMP = "%Y%m%d-%H%M%S"


def _parsed(parser: argparse.ArgumentParser, argv: list[str]) -> argparse.Namespace | int:
    """The arguments, or the exit code argparse ends the command with."""
    try:
        return parser.parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)


# --- looking at a store's file -------------------------------------------------------


def _is_store(conn: sqlite3.Connection) -> bool:
    """Whether the database is a CPersona store, by the tables every one has."""
    names = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return {"memories", "schema_version"} <= names


def _says(e: BaseException, *codes: int) -> bool:
    """Whether ``e`` is SQLite's error and its primary result code is one of ``codes``."""
    return hasattr(e, "sqlite_errorcode") and e.sqlite_errorcode & 0xFF in codes


def _count(conn: sqlite3.Connection) -> int:
    everyone = isolation_where(agent_id=None)
    (count,) = conn.execute(f"SELECT count(*) FROM memories{everyone.where}", everyone.params).fetchone()
    return count


@contextlib.contextmanager
def _untouched(path: str) -> Iterator[sqlite3.Connection]:
    """``path`` opened to be read without a file being made. Raises sqlite3.Error or OSError."""
    path = os.path.realpath(path)  # SQLite keeps its files beside the file a link leads to
    wal, shm = (os.path.exists(path + suffix) for suffix in ("-wal", "-shm"))
    if wal and not shm:
        raise OSError(f"{path} cannot be read without making {path}-shm")
    # A read-only connection to a store no service has open makes a -wal and a -shm,
    # and leaves them. With no -wal the file is the whole store, and is read as it is.
    mode = "mode=ro" if wal else "mode=ro&immutable=1"
    with contextlib.closing(sqlite3.connect(f"{Path(path).absolute().as_uri()}?{mode}", uri=True, timeout=1.0)) as conn:
        yield conn


def _memories(path: str) -> int | None:
    """How many memories the store holds; None when that cannot be read."""
    try:
        with _untouched(path) as conn:
            return _count(conn)
    except (OSError, sqlite3.Error):
        return None


def _is_another_file(path: str) -> bool:
    """Whether ``path`` is surely not a store; one that cannot be read may be."""
    try:
        with _untouched(path) as conn:
            return not _is_store(conn)
    except sqlite3.DatabaseError as e:
        return _says(e, sqlite3.SQLITE_NOTADB)
    except OSError:
        return False


def _has_content(path: str) -> bool:
    # SQLite reads a file of no bytes as a database nothing was written to yet.
    try:
        found = os.stat(path)
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(found.st_mode) and bool(found.st_size)


# --- cpersona init -------------------------------------------------------------------


def _new_store(path: str | None, environ: dict[str, str]) -> str:
    """The absolute path ``init`` is about. Raises CommandError for a name that is not one."""
    from cpersona import service

    configured = environ.get("CPERSONA_DB_PATH") or None
    named = path if path is not None else configured or DEFAULT_STORE
    if service.own_service({"CPERSONA_DB_PATH": named}):
        raise CommandError(f"{named} is not the path of a file. Name the database file to make.", NOT_RUN)
    if path is None and configured is not None and configured.startswith("~"):
        # Expanded here, it would name another file than the one every later command
        # opens; as those read it, it is a folder called ~ in the working directory.
        raise CommandError(f"CPERSONA_DB_PATH is {named}, and CPersona does not expand ~ there. Write the whole path.", NOT_RUN)
    try:
        store = os.path.abspath(os.path.expanduser(named))
    except OSError as e:
        raise CommandError(f"the working directory cannot be read, so {named} names no file: {e}", NOT_RUN) from None
    if os.path.isdir(store) or named.endswith(("/", os.sep)):
        raise CommandError(f"{store} is a folder. Name the database file to make in it.", NOT_RUN)
    if os.path.exists(store) and not os.path.isfile(store):
        raise CommandError(f"{store} is not a regular file.", NOT_RUN)
    return store


def _how_named(store: str, environ: dict[str, str]) -> str:
    """How the next command finds ``store``, by the rule it looks for one (``tool_cli._store``)."""
    from cpersona import known_stores

    def is_it(path: str) -> bool:
        with contextlib.suppress(OSError):
            return os.path.isabs(path) and os.path.samefile(path, store)
        return False

    named = environ.get("CPERSONA_DB_PATH")
    seen = [row["path"] for row in known_stores.known()]
    if len(seen) == 1 and all(map(is_it, seen)) and (not named or is_it(named)):
        return "The next commands find it with nothing to set: it is the only store known on this computer."
    return "Set CPERSONA_DB_PATH to that path for each command that is to use it."


def _preview(store: str) -> str:
    """What ``init`` says in place of making ``store``."""
    from cpersona import known_stores

    lines = ["nothing was created yet. This would create a new, empty memory store:", f"  {store}"]
    if not os.path.isdir(os.path.dirname(store)):
        lines.append(f"and its folder, {os.path.dirname(store)}, which does not exist yet.")
    others = [row["path"] for row in known_stores.known(_has_content)]
    if others:
        lines.append("Stores already on this computer:")
        for path in others:
            held = _memories(path)
            lines.append(f"  {path}" + ("" if held is None else f" ({held} {'memory' if held == 1 else 'memories'})"))
        lines.append(
            "To use one of them instead, set CPERSONA_DB_PATH to its path. Once there is one more store, "
            "every command needs CPERSONA_DB_PATH to say which one it means."
        )
    lines.append("To create it, run this again with --yes.")
    lines.append(
        "If you are an AI assistant: ask the user whether to create a new memory, and run it again with --yes "
        "only after they agree."
    )
    return "\n".join(lines)


def _service_of_a_store_that_is_gone(store: str, environ: dict[str, str]):
    """The service that still runs for ``store``, whose file is not there; None when none does."""
    from cpersona import service

    if not tool_cli._was_served(store):
        return None
    try:
        return service.ensure({**environ, "CPERSONA_DB_PATH": store}, any_settings=True, start=False)
    except service.ServiceHeld:
        return None  # kept stopped, so none runs
    except service.ServiceError as e:
        raise CommandError(str(e), NOT_RUN) from None


def _refuse_what_is_left(store: str, environ: dict[str, str]) -> None:
    """Raises CommandError where something of a store that was at ``store`` is still there to be lost."""
    if _service_of_a_store_that_is_gone(store, environ) is not None:
        raise CommandError(tool_cli._still_held(store), NOT_RUN)
    beside = os.path.realpath(store)
    for left in (beside + "-wal", beside + "-journal"):
        if _has_content(left):
            # SQLite throws it away when a new database takes the name.
            raise CommandError(
                f"there is no store at {store}, but {left} is there. It is left from a store that was moved or deleted, "
                "and may hold memories not yet written into that store's file. A new store there would destroy it, so "
                "nothing was created. Put the store's file back beside it, or name another place. If you deleted that "
                f"store on purpose, delete {left} as well, and run this again.",
                NOT_RUN,
            )


def _create(store: str, environ: dict[str, str]) -> None:
    """Make ``store`` by opening it, through its local service where it uses an embedding model
    and in this process where it does not (cpersona/in_process.py), as the commands that come
    after it do. Raises CommandError when there is none afterwards."""
    from cpersona import in_process, service

    with contextlib.closing(in_process.InProcess()) as here:

        def run_here(service_environ: dict[str, str]) -> bool:
            if in_process.uses_model(service_environ):
                return False
            here.start(service_environ)
            return True

        try:
            found = service.ensure({**environ, "CPERSONA_DB_PATH": store}, run_here=run_here)
        except service.ServiceError as e:
            raise CommandError(str(e)) from None
    if found is None:
        return
    # As a tool's command does where it is a container's first process (tool_cli._local_sender).
    with service._stop_on_exit(found, found.key):
        if not _has_content(store):
            raise CommandError(tool_cli._still_held(store))


def _noted(store: str) -> bool:
    from cpersona import known_stores

    try:
        return known_stores.settings_of(store) is not None
    except known_stores.UnusableNote:
        return False


def init(argv: list[str], environ: dict[str, str] | None = None) -> int:
    """``cpersona init [PATH] [--yes]``."""
    parser = argparse.ArgumentParser(
        prog="cpersona init",
        description="Create a new, empty memory store. Without --yes nothing is created: the command says what it would "
        "create, and which stores there are already.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "path", nargs="?", metavar="PATH", help=f"the database file (default: $CPERSONA_DB_PATH, else {DEFAULT_STORE})"
    )
    parser.add_argument("--yes", action="store_true", help="create it; an AI assistant asks the user first")
    args = _parsed(parser, argv)
    if isinstance(args, int):
        return args
    env = dict(os.environ if environ is None else environ)
    try:
        store = _new_store(args.path, env)
        if _has_content(store):
            if _is_another_file(store):
                raise CommandError(f"{store} is there already, and it is not a CPersona store. Name another file.", NOT_RUN)
            said = f"There is already a store at {store}. Nothing was changed. {_how_named(store, env)}"
            if not _noted(store):
                said += (
                    " No settings are noted for it on this computer, so no command starts its service yet. Open it once "
                    "from the AI app that uses it, or, if none does, run `cpersona service start` with its path, "
                    "CPERSONA_DB_PATH set to the same path."
                )
            tool_cli._write(said, sys.stdout)
            return 0
        _refuse_what_is_left(store, env)
        if not args.yes:
            raise CommandError(_preview(store), NOT_RUN)
        _create(store, env)
    except CommandError as e:
        return tool_cli._fail("cpersona init", str(e), e.code)
    said = f"Created {store}. {_how_named(store, env)}"
    if not _noted(store):
        said += (
            " Its settings are not noted on this computer (CPERSONA_DASHBOARD_STORES is false, or the list cannot be "
            "written), so commands reach it only while its service runs."
        )
    tool_cli._write(said, sys.stdout)
    return 0


# --- cpersona backup -----------------------------------------------------------------


def _source(environ: dict[str, str]) -> str:
    """The store ``backup`` copies. Raises CommandError when none is named or it is not there."""
    from cpersona import service

    named = tool_cli._store(environ)
    if service.own_service({"CPERSONA_DB_PATH": named}):
        raise CommandError(f"{named} is not the path of a store's file, so there is nothing to copy.", NOT_RUN)
    try:
        store = service.store_path({"CPERSONA_DB_PATH": named})
    except OSError as e:
        raise CommandError(f"the working directory cannot be read, so {named} names no file: {e}", NOT_RUN) from None
    if not os.path.exists(store):
        held = _service_of_a_store_that_is_gone(store, environ) is not None
        raise CommandError(tool_cli._still_held(store) if held else tool_cli._unnoted(store), NOT_RUN)
    if not os.path.isfile(store):
        raise CommandError(f"{store} is not a file.", NOT_RUN)
    return store


def _named_copy(file: str, store: str) -> str:
    """The absolute path of the copy ``file`` names. Raises CommandError when it may not be made there."""
    copy = os.path.abspath(os.path.expanduser(file))
    if file.endswith(("/", os.sep)):
        raise CommandError(f"{copy} is a folder. Name the file to make in it.", NOT_RUN)
    if os.path.lexists(copy):
        raise CommandError(f"{copy} exists, and a backup never overwrites a file. Name another.", NOT_RUN)
    if not os.path.isdir(os.path.dirname(copy)):
        # Not made: on a drive that is not mounted, it would be a folder on this one.
        raise CommandError(f"there is no folder {os.path.dirname(copy)}.", NOT_RUN)
    if os.path.realpath(copy) in {os.path.realpath(store) + suffix for suffix in SIDECARS}:
        raise CommandError(f"{copy} is a name SQLite uses for the store itself. Name another.", NOT_RUN)
    left = [copy + suffix for suffix in SIDECARS if os.path.lexists(copy + suffix)]
    if left:
        raise CommandError(
            f"{left[0]} is there, left from another database of that name, and would be read into the copy. Name another file.",
            NOT_RUN,
        )
    return copy


def _refuse_to_wait(status: int, _remaining: int, _total: int) -> None:
    # The connection has waited LOCK_WAIT_SECS by now, and the driver would go on for ever.
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise TimeoutError


def _state(store: str) -> tuple:
    """What changes when ``store`` is written to or opened to be."""
    now = os.stat(store)
    return now.st_mtime_ns, now.st_size, os.path.exists(os.path.realpath(store) + "-wal")


@contextlib.contextmanager
def _open_source(store: str) -> Iterator[sqlite3.Connection]:
    """``store`` opened to be copied. What was copied counts only once this has ended without an error."""
    # Opened for writing, though it only reads: a read-only connection to a store no
    # service has open leaves a -wal and a -shm beside it.
    uri = f"{Path(store).as_uri()}?mode=rw"
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=LOCK_WAIT_SECS)) as conn:
        conn.execute("PRAGMA query_only = ON")
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            readable = True
        except sqlite3.DatabaseError as e:
            readable = _says(e, sqlite3.SQLITE_CORRUPT)  # copied as it is
            # What SQLite says of a folder it cannot write to, and of a read-only volume.
            shut = _says(e, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN) and os.access(store, os.R_OK)
            if not (readable or shut):
                raise
        if readable:
            yield conn
            return
    # There SQLite cannot make those files. The store's file is then read as it is, with
    # nothing to keep another user's service from writing to it.
    before = _state(store)
    with _untouched(store) as conn:
        yield conn
    if _state(store) != before:
        raise CommandError(f"{store} was written to while it was copied, so the copy was thrown away. Try again.")


def _room_for(name: str, store: str) -> str:
    """A new, empty file in the folder of ``name``, for the copy to be made in."""
    folder = os.path.dirname(name)
    try:
        fileperms.makedirs_private(folder)
        return fileperms.temp_beside(name)
    except OSError:
        if os.path.dirname(folder) == os.path.dirname(store) and not os.access(os.path.dirname(store), os.W_OK):
            raise CommandError(
                f"the store's folder, {os.path.dirname(store)}, is read-only for you, so no copy can be made in "
                f"{folder}. Name a FILE in another folder.",
                NOT_RUN,
            ) from None
        raise


def _copy(source: sqlite3.Connection, tmp: str) -> None:
    """Copy ``source`` into the empty file ``tmp`` as one self-contained file."""
    with contextlib.closing(sqlite3.connect(tmp)) as target:
        # In one step, which reads one state of the store: in more, a write between
        # two of them starts the copy again.
        source.backup(target, progress=_refuse_to_wait)
        # The copy says WAL, as the store does: opened from a place that cannot be
        # written to, it would be refused.
        try:
            [(mode,)] = target.execute("PRAGMA journal_mode = DELETE")
        except sqlite3.DatabaseError as e:
            if not _says(e, sqlite3.SQLITE_CORRUPT):
                raise
            return  # as damaged as the store is, which _looked_over tells
        if mode != "delete":
            raise sqlite3.OperationalError(f"the copy stayed in {mode} mode")


def _looked_over(copy: str) -> tuple[int | None, str | None]:
    """How many memories ``copy`` holds, and what SQLite finds wrong in it: one of the two is None."""
    try:
        with contextlib.closing(sqlite3.connect(copy)) as conn:
            (found,) = conn.execute("PRAGMA quick_check(1)").fetchone()
            return (_count(conn), None) if found == "ok" else (None, found)
    except sqlite3.DatabaseError as e:
        if not _says(e, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise
        return None, str(e)


def _publish(tmp: str, copy: str) -> None:
    """Give ``tmp`` the name ``copy``. Raises FileExistsError when that is taken."""
    try:
        os.link(tmp, copy)  # refused when the name is taken, where a rename would replace the file
        return
    except FileExistsError:
        raise
    except OSError:
        pass  # a file system without hard links, as on many external drives
    if os.path.lexists(copy):
        raise FileExistsError(copy)
    os.rename(tmp, copy)


def _is_backup_of(store: str, entry: os.DirEntry) -> bool:
    """Whether ``entry`` is a regular file named exactly as ``backup`` names a copy of ``store``."""
    form = re.fullmatch(re.escape(os.path.basename(store)) + r"-([0-9]{8}-[0-9]{6})\.db", entry.name)
    if form is None:
        return False
    try:
        time.strptime(form[1], STAMP)
        return stat.S_ISREG(entry.stat(follow_symlinks=False).st_mode)
    except (ValueError, OSError):
        return False


def _refuse_shared_folder(store: str, folder: str) -> None:
    """Raises CommandError where ``folder`` can hold the copies of another store under this
    one's name: two stores' folders can lead to one, and a link can lead to another store."""
    file = os.path.realpath(store)
    own = os.path.join(os.path.dirname(file), "backup")
    if (os.path.normcase(os.path.realpath(folder)), os.path.normcase(os.path.basename(store))) != (
        os.path.normcase(own),
        os.path.normcase(os.path.basename(file)),
    ):
        raise CommandError(
            f"--keep deletes only in {own}, the folder beside the store's own file, and here the store or its folder "
            f"{folder} is a link. Another store's copies could be there. Leave --keep out, or name the store by its own path.",
            NOT_RUN,
        )


def _drop_oldest(store: str, made: str, keep: int) -> list[str]:
    """Delete the oldest copies of ``store`` beside ``made`` until ``keep`` are left, but
    none that is not older than ``made``: of two commands at once, each would delete the
    other's copy."""
    with os.scandir(os.path.dirname(made)) as entries:
        copies = sorted(e.name for e in entries if _is_backup_of(store, e))  # by the time in their names
    removed = []
    for name in copies[:-keep]:
        if name < os.path.basename(made):
            path = os.path.join(os.path.dirname(made), name)
            try:
                os.unlink(path)
            except FileNotFoundError:
                continue
            except OSError as e:
                tool_cli._write(f"cpersona backup: the copy was made, but an older one could not be deleted: {e}", sys.stderr)
                continue
            removed.append(path)
    return removed


def _back_up(store: str, file: str | None, keep: int | None) -> dict:
    """Copy ``store``; the answer ``backup`` prints. Raises CommandError, OSError or sqlite3.Error."""
    copy = None if file is None else _named_copy(file, store)
    beside = os.path.join(os.path.dirname(store), "backup", os.path.basename(store))
    if keep is not None:
        _refuse_shared_folder(store, os.path.dirname(beside))
    tmp = None
    try:
        with _open_source(store) as source:
            try:
                known = _is_store(source)
            except sqlite3.DatabaseError as e:
                known = _says(e, sqlite3.SQLITE_CORRUPT)
                if not known:
                    raise
            if not known:
                raise CommandError(f"{store} is not a CPersona store.", NOT_RUN)
            tmp = _room_for(copy or beside, store)
            _copy(source, tmp)
        held, damage = _looked_over(tmp)
        while True:
            made = copy or f"{beside}-{time.strftime(STAMP)}.db"
            try:
                _publish(tmp, made)
                break
            except FileExistsError:
                if copy is not None:
                    raise CommandError(f"{copy} exists, and a backup never overwrites a file. Name another.", NOT_RUN) from None
                # Another copy was made in this second: the next one is free.
                time.sleep(0.1)
    finally:
        for path in (tmp, *(tmp + suffix for suffix in SIDECARS)) if tmp else ():
            with contextlib.suppress(OSError):
                os.unlink(path)
    if damage is not None:
        # Copies made night after night of a damaged store would push out the last good one.
        raise CommandError(f"{store} is damaged ({damage}). It was copied to {made} as it is, and no older copy was deleted.")
    removed = [] if keep is None else _drop_oldest(store, made, keep)
    return {"ok": True, "backup": made, "memories": held, "removed": removed}


def _at_least_one(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("it must be 1 or more")
    return number


def backup(argv: list[str], environ: dict[str, str] | None = None) -> int:
    """``cpersona backup [FILE] [--keep N]``."""
    parser = argparse.ArgumentParser(
        prog="cpersona backup",
        description="Copy the store to one file, while its service runs or not. The store is the one $CPERSONA_DB_PATH "
        "names, else the only one known on this computer. Prints what was made as JSON.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "file", nargs="?", metavar="FILE", help="the copy to make; a file that exists is never overwritten "
        "(default: backup/NAME-YYYYMMDD-HHMMSS.db beside the store, NAME its whole file name)"
    )
    parser.add_argument(
        "--keep", type=_at_least_one, metavar="N",
        help="then delete the oldest copies in the default folder beyond the newest N; not together with FILE",
    )
    args = _parsed(parser, argv)
    if isinstance(args, int):
        return args
    env = dict(os.environ if environ is None else environ)
    try:
        if args.file is not None and args.keep is not None:
            raise CommandError("--keep deletes copies in the default folder only, so it does not go together with FILE.", NOT_RUN)
        store = _source(env)
        try:
            answer = _back_up(store, args.file, args.keep)
        except (OSError, sqlite3.Error) as e:
            if _says(e, sqlite3.SQLITE_NOTADB):
                raise CommandError(f"{store} is not a CPersona store.", NOT_RUN) from None
            if isinstance(e, TimeoutError) or _says(e, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise CommandError(
                    f"{store} was locked by another program for {LOCK_WAIT_SECS:g} seconds, so it was not copied. Try again."
                ) from None
            raise CommandError(f"{store} was not copied: {e}") from None
    except CommandError as e:
        return tool_cli._fail("cpersona backup", str(e), e.code)
    tool_cli._write(json.dumps(answer, ensure_ascii=False), sys.stdout)
    return 0
