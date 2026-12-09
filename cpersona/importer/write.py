"""Write a run's records to a store, through the store's local service.

The records go to the write route of the service's API (``POST /api/v1/batch``,
``cpersona/batch.py``), a batch at a time. Each operation there is the tool a
client would have called, so this module decides only which operations a run
needs:

- a record the store has no row for is added, under the record's id;
- in index mode, where the source stays the original, a record whose text or
  place changed since the earlier run is written over its row, and a record
  that is gone from the source has its row deleted;
- in import mode, where the store's copy became the original when it was
  written, a later run only adds. What changed or went missing in the source
  is counted and left alone.

Two things keep a run from touching a row that is not its own.

**The store says whose a row is.** Before a row is written over or deleted, and
before a row the store already held is taken as a record's, the row is read:
it must belong to the agent the run writes for, carry the record's id, and say
in its metadata that an import of the same source, in the same mode, from the
same folder wrote it. The earlier run's file says which row to look at and
nothing more. A row that fails this is left as it is and listed: a memory an
agent stored by hand under the id an import uses, a row of another folder that
holds a file of the same name, a row of another store whose numbers match.

**The records file says what the store holds** (``Book``). A record's line is
replaced when its row was written, and not before. A record whose row still
holds the earlier text keeps the earlier line, and a row the run did not delete
keeps its line although the record is gone. So a run that stopped part way, a
dry run, a locked row and a run that read no records all leave a file from
which the next run finishes the work, and ``remove`` finds every row a run
wrote.

A record keeps the id it was first written under when its file moves: the row
carries that id and nothing can change it, and the file follows the row
(``keep_ids``).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Protocol

from cpersona.importer.plan import Changes
from cpersona.importer.records import MODE_INDEX, Record, Run

#: Operations per request: half of what the route takes, so one request stays
#: short while the store computes an embedding for each record it writes.
BATCH_SIZE = 50

#: And about this much JSON per request, well under the body a service takes by
#: default. One operation longer than this goes alone.
BATCH_BYTES = 1_000_000


class WriteError(RuntimeError):
    """The store's service could not be reached, or did not answer as the route does."""


class TooLarge(WriteError):
    """The service refused the request for its length, before running any of it."""


class Store(Protocol):
    """The store's service, as this module uses it."""

    def send(self, ops: list[dict], dry_run: bool) -> list[dict]:
        """One call of the write route: one answer per operation."""

    def row(self, row_id: int) -> dict | None:
        """The memory with this id, when it is one of the agent the run writes for."""


@dataclass
class Outcome:
    """What a write did, or with ``dry_run`` what it would do."""

    dry_run: bool = False
    added: int = 0
    rewritten: int = 0
    deleted: int = 0
    #: Held by the store before this run and left as they are.
    already_there: int = 0
    #: Import mode: changed or gone in the source since the earlier run, and not
    #: touched, because the store's copy is the original.
    left_changed: int = 0
    left_gone: int = 0
    #: What the store did not do: {"ref", "op", "why"}.
    refused: list[dict] = field(default_factory=list)
    #: Why the run stopped before it had sent everything, when it did.
    stopped: str = ""

    def to_json(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "added": self.added,
            "rewritten": self.rewritten,
            "deleted": self.deleted,
            "already_there": self.already_there,
            "left_changed": self.left_changed,
            "left_gone": self.left_gone,
            "refused": self.refused,
            "stopped": self.stopped,
        }

    @property
    def complete(self) -> bool:
        """Whether everything the run set out to do was done."""
        return not self.stopped and not self.refused


def _why(answer: dict) -> str:
    return str(answer.get("reason") or answer.get("error") or "refused")


def _row_of(line: dict | None) -> int | None:
    row_id = line.get("row_id") if line else None
    # bool is an int to Python and never a row.
    return row_id if isinstance(row_id, int) and not isinstance(row_id, bool) else None


def keep_ids(previous: dict[str, dict], records: list[Record]) -> None:
    """Give each record that moved in an earlier run the id the file knows it by.

    A reader names a record after its place, so a file that moved reads as a new
    id. Its row carries the id it was first written under, for good, and the
    earlier file follows the row: a record found where the file last saw one
    under another id is that record.

    An id a record of this run already reads as is never given to another: a new
    file under a moved file's old name takes that id, and its row.
    """
    taken = {record.id for record in records}
    last_seen = {line["ref"]: line["id"] for line in previous.values()}
    for record in records:
        kept = last_seen.get(record.ref)
        if record.id not in previous and kept is not None and kept not in taken:
            taken.add(kept)
            record.id = kept


def keep_moved_ids(records: list[Record], changes: Changes) -> None:
    """Give each record that this run found moved (``changes.moved``) the id it had.

    A move pairs one record that is gone with one that is new, so the id is free.
    """
    moved = {ref: kept for kept, ref in changes.moved}
    for record in records:
        record.id = moved.get(record.ref, record.id)


def _unchanged(record: Record, before: dict) -> bool:
    return before["content_hash"] == record.content_hash and before["ref"] == record.ref


class Book:
    """What the run's records file will say, kept as the run goes.

    A line stands for a row: it is the record as it was last written there.
    ``previous`` is the earlier run's file, after ``keep_ids``.
    """

    def __init__(self, run: Run, records: list[Record], previous: dict[str, dict] | None):
        self.run = run
        self.records = records
        previous = previous or {}
        here = {record.id for record in records}
        #: The earlier line of each record that had one with a row.
        self.before = {
            record.id: previous[record.id]
            for record in records
            if record.id in previous and _row_of(previous[record.id]) is not None
        }
        #: Rows an earlier run wrote for records this run did not read.
        self.gone = [line for key, line in previous.items() if key not in here and _row_of(line) is not None]
        self._lines: dict[str, dict] = dict(self.before)
        self._dropped: set[str] = set()

    def wrote(self, record: Record, row_id: int) -> None:
        """The store now holds the record as it reads, in this row."""
        record.row_id = row_id
        self._lines[record.id] = record.to_json(self.run)

    def moved_only(self, record: Record) -> None:
        """Import mode: the record's place changed and its row, which names no place, did not."""
        self._lines[record.id] = {**self.before[record.id], "ref": record.ref}

    def forget(self, line: dict) -> None:
        """The row of a record that is gone is gone too, or was never this source's."""
        self._dropped.add(line["id"])

    def lost(self, record: Record) -> None:
        """The store no longer holds the row the file named for this record."""
        del self.before[record.id]
        del self._lines[record.id]

    def lines(self) -> list[dict]:
        out = [self._lines.get(record.id) or record.to_json(self.run) for record in self.records]
        return out + [line for line in self.gone if line["id"] not in self._dropped]


def _batches(items: list, op_of: Callable[[object], dict]) -> Iterator[list[tuple]]:
    batch: list[tuple] = []
    size = 0
    for item in items:
        op = op_of(item)
        length = len(json.dumps(op, ensure_ascii=False).encode("utf-8", "surrogatepass"))
        if batch and (len(batch) >= BATCH_SIZE or size + length > BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append((item, op))
        size += length
    if batch:
        yield batch


def _sent(store: Store, batch: list[tuple], dry_run: bool) -> Iterator[tuple]:
    try:
        answers = store.send([op for _item, op in batch], dry_run)
    except TooLarge:
        # Nothing of it was run. The service's limit is its own setting, so the
        # request is halved until it fits, and an operation that does not fit
        # alone is answered here instead of stopping the run at the same record
        # every time.
        if len(batch) == 1:
            yield batch[0][0], {"ok": False, "error": "longer than the store's service takes in one request"}
            return
        half = len(batch) // 2
        yield from _sent(store, batch[:half], dry_run)
        yield from _sent(store, batch[half:], dry_run)
        return
    if any(answer.get("persisted") is False for answer in answers):
        # A paused store answers every write as done and keeps none of them.
        raise WriteError("the store is not keeping writes now (persistence is paused there); resume it and run this again")
    yield from zip((item for item, _op in batch), answers)


def _answers(store: Store, items: list, op_of: Callable[[object], dict], dry_run: bool) -> Iterator[tuple]:
    """Each item with the store's answer to its operation.

    A batch is sent when the answers of the one before have been taken, so a run
    that stops at one batch has already noted what the earlier ones did.
    """
    for batch in _batches(items, op_of):
        yield from _sent(store, batch, dry_run)


@dataclass(frozen=True)
class Origin:
    """What a row's metadata must say for it to be a run's own."""

    source: str
    mode: str
    root: str

    @classmethod
    def of(cls, said: dict) -> "Origin":
        return cls(str(said.get("source", "")), str(said.get("mode", "")), str(said.get("root", "")))

    def wrote(self, held: dict) -> bool:
        try:
            metadata = json.loads(held.get("metadata") or "{}")
        except ValueError:
            return False
        origin = metadata.get("imported_from") if isinstance(metadata, dict) else None
        return (
            isinstance(origin, dict)
            and origin.get("source") == self.source
            and origin.get("mode") == self.mode
            and bool(self.root)
            and origin.get("root") == self.root
        )


def _held_as(store: Store, origin: Origin, row_id: int, record_id: str) -> dict | None:
    """The store's row, when it is this source's row for the record; else None."""
    held = store.row(row_id)
    if held is None or held.get("msg_id") != record_id or not origin.wrote(held):
        return None
    return held


def _holds_text(held: dict, run: Run, record: Record) -> bool:
    """Whether the row holds the record as the store would keep it now, below the first line.

    The first line says when the row was written, so it differs from one run to
    the next while the memory under it is the same. The store trims what it is
    given and cuts it at its length cap, so the comparison is with the record
    as the store would keep it, not as it was sent.
    """
    from cpersona.utils import sanitize_content_with_flag

    kept = sanitize_content_with_flag(run.content(record))[0]
    return str(held.get("content", "")).partition("\n")[2] == kept.partition("\n")[2]


def _again(line: dict) -> dict:
    """The add that asks the store for a line's row: under the record's id, as it was written."""
    return {"op": "add", "id": line["id"], "content": line["provenance_line"] + "\n" + line["text"]}


def _add(run: Run, record: Record) -> dict:
    op = {"op": "add", "id": record.id, "content": run.content(record), "metadata": run.metadata(record)}
    if record.timestamp:
        # Only a time a machine recorded. Without one the store dates the row
        # when it writes it, and the metadata says the time is not the record's.
        op["timestamp"] = record.timestamp
    return op


def write(
    run: Run,
    records: list[Record],
    store: Store,
    *,
    previous: dict[str, dict] | None = None,
    dry_run: bool = False,
) -> tuple[Outcome, list[dict]]:
    """Send what the run needs. Returns what was done and the lines of the run's records file.

    ``previous`` is the earlier run's file with ``keep_ids`` applied to ``records``.
    """
    outcome = Outcome(dry_run=dry_run)
    book = Book(run, records, previous)
    origin = Origin(run.source, run.mode, run.root)
    rebuilds = run.mode == MODE_INDEX
    try:
        if rebuilds:
            # The source is the original, so a row that was deleted in the store
            # by other means is written again. Whether each row the file names
            # is still there is asked a batch at a time, as a dry run of adding
            # the record again: the store answers a record it holds with its row.
            tracked = [record for record in records if record.id in book.before]
            for record, answer in _answers(store, tracked, lambda record: _again(book.before[record.id]), True):
                if answer.get("result") != "skipped" or answer.get("id") != _row_of(book.before[record.id]):
                    book.lost(record)
        to_add: list[Record] = []
        to_rewrite: list[tuple[Record, int]] = []
        for record in records:
            before = book.before.get(record.id)
            if before is not None and _unchanged(record, before):
                continue
            if record.held:
                continue
            if before is None:
                to_add.append(record)
            elif not rebuilds:
                # The store's copy is the original: the row stays as it is
                # whatever the source says now.
                if before["content_hash"] != record.content_hash:
                    outcome.left_changed += 1
                else:
                    book.moved_only(record)
            elif _held_as(store, origin, _row_of(before), record.id) is not None:
                to_rewrite.append((record, _row_of(before)))
            else:
                # The row the file names is not this record's: asked for as a
                # record without a row is.
                to_add.append(record)

        def rewrite(item: tuple[Record, int]) -> dict:
            return {"op": "update", "memory_id": item[1], "content": run.content(item[0])}

        def rewrite_all(items: list[tuple[Record, int]]) -> None:
            for (record, row_id), answer in _answers(store, items, rewrite, dry_run):
                if answer.get("ok") is True and row_id in (answer.get("updated_id"), answer.get("would_update_id")):
                    outcome.rewritten += 1
                    if not dry_run:
                        book.wrote(record, row_id)
                else:
                    outcome.refused.append({"ref": record.ref, "op": "update", "why": _why(answer)})

        # Before the adds: a row about to be written over may hold, until then,
        # the very text another record of this run is added with (a file moved
        # away and a new one put under its name), and the store keeps one copy
        # of a text.
        rewrite_all(to_rewrite)
        found: list[tuple[Record, int]] = []
        for record, answer in _answers(store, to_add, lambda record: _add(run, record), dry_run):
            result, row_id = answer.get("result"), answer.get("id")
            if result == "stored" and isinstance(row_id, int):
                outcome.added += 1
                book.wrote(record, row_id)
            elif result == "would_store":
                outcome.added += 1
            elif result == "skipped" and isinstance(row_id, int):
                held = _held_as(store, origin, row_id, record.id)
                if held is None:
                    outcome.refused.append(
                        {
                            "ref": record.ref,
                            "op": "add",
                            "why": f"the store already holds it as row {row_id}, which no {run.mode} run of this "
                            "folder wrote for this record; that row is left as it is",
                        }
                    )
                elif rebuilds and not _holds_text(held, run, record):
                    # An earlier run's row, holding what the source said then.
                    found.append((record, row_id))
                else:
                    outcome.already_there += 1
                    book.wrote(record, row_id)
            else:
                outcome.refused.append({"ref": record.ref, "op": "add", "why": _why(answer)})

        rewrite_all(found)

        if not rebuilds:
            outcome.left_gone = len(book.gone)
        elif not records:
            outcome.refused.extend(
                {
                    "ref": line["ref"],
                    "op": "delete",
                    "why": "this run read no records, and nothing is deleted on that evidence",
                }
                for line in book.gone
            )
        else:
            _delete(store, origin, book.gone, dry_run, outcome, book.forget)
    except WriteError as error:
        outcome.stopped = str(error)
    return outcome, book.lines()


def _delete(
    store: Store, origin: Origin, lines: list[dict], dry_run: bool, outcome: Outcome, forget: Callable[[dict], None]
) -> None:
    """Delete the rows of ``lines`` that are this source's, and note on ``outcome`` what was not deleted and why."""
    to_delete: list[tuple[dict, int]] = []
    astray = []
    for line in lines:
        if _held_as(store, origin, _row_of(line), line["id"]) is not None:
            to_delete.append((line, _row_of(line)))
        else:
            astray.append(line)

    # The file's number is where to look first, not what the row is: a store
    # brought back from a backup numbers its rows anew. The store is asked for
    # the record's row as a write of the record would find it (a dry run of
    # adding it again), and that row is read like any other.
    for line, answer in _answers(store, astray, _again, True):
        row_id = answer.get("id")
        if isinstance(row_id, int) and _held_as(store, origin, row_id, line["id"]) is not None:
            to_delete.append((line, row_id))
        else:
            outcome.refused.append(
                {
                    "ref": line["ref"],
                    "op": "delete",
                    "why": f"the store holds no row of this folder for it (row {_row_of(line)} is not it); nothing was deleted",
                }
            )
            # Nothing of this source is there to keep track of.
            forget(line)

    for (line, row_id), answer in _answers(store, to_delete, lambda item: {"op": "delete", "memory_id": item[1]}, dry_run):
        if answer.get("ok") is True and row_id in (answer.get("deleted_id"), answer.get("would_delete_id")):
            outcome.deleted += 1
            if not dry_run:
                forget(line)
        else:
            outcome.refused.append({"ref": line["ref"], "op": "delete", "why": _why(answer)})


def remove(header: dict, lines: list[dict], store: Store, *, dry_run: bool = False) -> tuple[Outcome, list[dict]]:
    """Delete the rows a run's records file names: the whole of what that run wrote.

    Returns what was done and the lines whose rows are still there.
    """
    outcome = Outcome(dry_run=dry_run)
    named = [line for line in lines if _row_of(line) is not None]
    gone: set[str] = set()
    try:
        _delete(store, Origin.of(header), named, dry_run, outcome, lambda line: gone.add(line["id"]))
    except WriteError as error:
        outcome.stopped = str(error)
    return outcome, [line for line in named if line["id"] not in gone]


#: How long one request may take: the store computes an embedding per record.
REQUEST_TIMEOUT_SECS = 600.0


class ServiceStore:
    """``db_path``'s local service, for ``agent_id``'s records.

    Raises :class:`WriteError` when there is no service to write through.
    """

    def __init__(self, db_path: str, agent_id: str, environ: dict[str, str] | None = None):
        from cpersona import known_stores
        from cpersona.dashboard import client

        self.db_path = db_path
        self.agent_id = agent_id
        try:
            self._reader = client.reader_for(db_path, environ)
        except known_stores.UnusableNote as error:
            raise WriteError(str(error)) from None
        if self._reader is None:
            # As the dashboard decides it: without them a service started here
            # would run on this terminal's settings, write with them, and refuse
            # the store's own clients afterwards.
            raise WriteError(
                f"{db_path} is written through its CPersona service, and the settings that service runs with "
                "are not known here: either the local service is turned off (CPERSONA_LOCAL_SERVICE=off), or no "
                "client has used this store through it yet. Open the store once from the client that uses it, "
                "then run this again."
            )

    def _ask(self, method: str, route: str, **request):
        """One request to the service, sent again once when none of it was run:
        the service had stopped, or said it is stopping before reading it."""
        import httpx

        from cpersona import service

        def once():
            svc = self._reader.connect()
            return httpx.request(
                method,
                svc.url.rsplit("/mcp/", 1)[0] + "/api/v1/" + route,
                headers={"Authorization": f"Bearer {svc.token}"},
                timeout=REQUEST_TIMEOUT_SECS,
                # The request goes to this machine; a proxy named in the environment
                # would otherwise receive the service's token and the records.
                trust_env=False,
                **request,
            )

        try:
            try:
                response = once()
            except httpx.ConnectError:
                response = None
            if response is None or response.status_code == 503:
                response = once()
        except service.ServiceError as error:
            raise WriteError(f"the CPersona service for {self.db_path} could not be used: {error}") from None
        except httpx.HTTPError as error:
            raise WriteError(f"the CPersona service did not answer: {error or type(error).__name__}") from None
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None

    def send(self, ops: list[dict], dry_run: bool) -> list[dict]:
        if not ops:
            return []
        status, answer = self._ask("POST", "batch", json={"agent_id": self.agent_id, "dry_run": dry_run, "ops": ops})
        if status == 413:
            raise TooLarge("the CPersona service answered 413: the request is longer than it takes")
        results = answer.get("results") if isinstance(answer, dict) else None
        if status != 200 or not isinstance(results, list) or len(results) != len(ops):
            said = answer.get("error") if isinstance(answer, dict) else None
            raise WriteError(f"the CPersona service answered {status}: {said or 'not as the write route answers'}")
        return results

    def row(self, row_id: int) -> dict | None:
        status, answer = self._ask("GET", "memory", params={"id": row_id})
        if status == 404:
            return None
        if status != 200 or not isinstance(answer, dict):
            said = answer.get("error") if isinstance(answer, dict) else None
            raise WriteError(f"the CPersona service answered {status}: {said or 'not as the read API answers'}")
        return answer if answer.get("agent_id") == self.agent_id else None
