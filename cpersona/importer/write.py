"""Write a run's records to a store, through the store's local service or a remote server.

The records go to the write route of the store's API (``POST /api/v1/batch``,
``cpersona/batch.py``), a batch at a time. Each operation there is the tool a
client would have called, so this module decides only which operations a run
needs:

- a record the store has no row for is added, under the record's id;
- in index mode, where the source stays the original, the row of each record is
  read and written over when it does not hold what the record says now, and a
  record that is gone from the source has its row deleted;
- in import mode, where the store's copy became the original when it was
  written, a later run only adds. What changed or went missing in the source
  is counted and left alone, on the word of the earlier run's file: no row is
  read there, because nothing is done to one. A text that two files of a run
  share is one memory, and the second is asked for only when the store did not
  take the first.

Three things keep a run from touching a row that is not its own.

**A row belongs to a place.** A record's id says where it is in the source (the
shipped profile makes it from the file's name), and a row carries the id it was
written under for good. A file that moves is therefore a record that is gone
and a record that is new, in both modes: where the source stays the original
its row is deleted and another is added under the new id, and after an import
its text is already there and nothing is written. Nothing follows a file from
one row to another, so whatever is attached to a row (a lock, an association)
stays with the place: a file that takes over a name takes over that name's row.
This is how tools that mirror a folder identify a file, and for the same
reason: a move can only be guessed from two texts being equal, and the guess
fails as soon as the file is edited on the way.

**The store says whose a row is.** Before a row is written over or deleted, and
before a row the store already held is taken as a record's, the row is read:
it must belong to the agent the run writes for, carry the record's id, and say
in its metadata that an import of the same source, in the same mode, from the
same folder wrote it. The earlier run's file says which row to look at and
nothing more. A row that fails this is left as it is and listed: a memory an
agent stored by hand under the id an import uses, a row of another folder that
holds a file of the same name, a row of another store whose numbers match.

**The records file says what the store holds** (``Book``). A record's line is
replaced when the store answered for its row, and not before. A row the run did
not delete keeps its line although the record is gone, and so does the row of a
file that is there and could not be read. So a run that stopped part way, a
locked row and a run that read no records all leave a file from which the next
run finishes the work, and ``remove`` finds every row a run wrote.

And a run does not delete on evidence it does not have: not when it read no
records, not while a file whose text it does not know may be the record under a
new name, and not the row whose text it failed to write under another name.
Nor does it forget on such evidence. When the service does not answer a request
to add records, or the run stops before every answer was read and settled, a
record may have a row the run knows nothing of: the lines of those records say
that their answer is missing, and such a line stays until the store has been
asked.

A record with a line that is held back is not written, and its row, if it has
one, stays as it was.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Protocol

from cpersona.importer.records import HOLDS_NO_RECORD, MODE_INDEX, Record, Run, content_hash

#: Operations per request: half of what the route takes, so one request stays
#: short while the store computes an embedding for each record it writes.
BATCH_SIZE = 50

#: And about this much JSON per request, well under the body a service takes by
#: default. One operation longer than this goes alone.
BATCH_BYTES = 1_000_000


class WriteError(RuntimeError):
    """The store's service could not be reached, or did not answer as the route does."""


#: What ends a run before its end: the store, or the person at the keyboard. A
#: run that is interrupted notes what it did like one the store stopped.
STOPS = (WriteError, KeyboardInterrupt)
#: What an interrupted run says stopped it.
INTERRUPTED = "interrupted"


class NotRun(WriteError):
    """The service refused the whole request before running any of it: too long, or not as the route takes it."""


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
    #: The person at the keyboard stopped it. The command then ends as an
    #: interrupted one does, once it has kept what the run did.
    interrupted: bool = False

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
    return row_id if isinstance(row_id, int) else None


#: On a line of the records file: the store was asked to add the record and did
#: not answer, so the record may have a row that the file has no number for.
UNANSWERED = "unanswered"


def _unread_file(ref: str, unread: dict[str, str]) -> str | None:
    """The file a record came from, when that file is there and was not read.

    A record cut from a file at a heading names its place as the file and the
    heading (``notes.md#one``), and the reader names a file it could not read by
    the file alone.
    """
    if ref in unread:
        return ref
    file = ref.rpartition("#")[0]
    return file if file in unread else None


class Book:
    """What the run's records file will say, kept as the run goes.

    A line stands for a row: it is the record as the row holds it. ``previous``
    is the earlier run's file. ``unread`` names the files that are in the folder
    and could not be read: their rows are neither changed nor forgotten.
    """

    def __init__(
        self, run: Run, records: list[Record], previous: dict[str, dict] | None, unread: dict[str, str] | None = None
    ):
        self.run = run
        self.records = records
        previous = previous or {}
        unread = unread or {}
        here = {record.id for record in records}
        #: The earlier line of each record that had one with a row.
        self.before = {
            record.id: previous[record.id]
            for record in records
            if record.id in previous and _row_of(previous[record.id]) is not None
        }
        rest = [line for key, line in previous.items() if key not in here]
        rows = [line for line in rest if _row_of(line) is not None]
        file_of = {line["id"]: _unread_file(line["ref"], unread) for line in rest}
        #: Lines of files that are there and were not read: they stay as they are.
        self.waiting = [line for line in rest if file_of[line["id"]]]
        #: The rows among them, with the reason the file was not read.
        self.unread = [(line, unread[file_of[line["id"]]]) for line in rows if file_of[line["id"]]]
        #: Rows an earlier run wrote for records that are gone from the source.
        self.gone = [line for line in rows if not file_of[line["id"]]]
        #: The ids whose answer is missing: no row is noted, and there may be one.
        self.unknown = {key for key, line in previous.items() if line.get(UNANSWERED)}
        #: Their lines, for records that are gone: the store is asked before one is dropped.
        self.unsure = [
            line for line in rest if _row_of(line) is None and line.get(UNANSWERED) and not file_of[line["id"]]
        ]
        #: Files in the folder whose text is in no record of this run, with the
        #: reason: any of them may be a record that is gone, under a new name.
        self.strays = {ref: reason for ref, reason in sorted(unread.items()) if reason not in HOLDS_NO_RECORD}
        with_rows = {file_of[line["id"]] for line, _why in self.unread}
        #: The ones among them that no row stands for.
        self.unbrought = [ref for ref in self.strays if ref not in with_rows]
        self._lines: dict[str, dict] = dict(self.before)
        self._dropped: set[str] = set()

    def unanswered(self, record: Record) -> None:
        """The store was asked to add the record, and no answer came."""
        self.unknown.add(record.id)

    def wrote(self, record: Record, row_id: int) -> None:
        """The store holds the record as it reads now, in this row."""
        self.unknown.discard(record.id)
        record.row_id = row_id
        self._lines[record.id] = record.to_json(self.run)

    def holds(self, record: Record, row_id: int, held: dict) -> None:
        """A row found in the store is the record's, and holds another text than the record's."""
        first, _, body = str(held.get("content", "")).partition("\n")
        self.unknown.discard(record.id)
        self._lines[record.id] = {
            **record.to_json(self.run),
            "row_id": row_id,
            "provenance_line": first,
            "text": body,
            "content_hash": content_hash(body),
        }

    def forget(self, line: dict) -> None:
        """The row of a record that is gone is gone too, or was never this source's."""
        self._dropped.add(line["id"])

    def none(self, record: Record) -> None:
        """The store answered for this record, and holds no row that is the record's."""
        self.unknown.discard(record.id)
        self._lines.pop(record.id, None)

    def lines(self) -> list[dict]:
        out = [self._lines.get(record.id) or record.to_json(self.run) for record in self.records]
        out = [{**line, UNANSWERED: True} if line["id"] in self.unknown else line for line in out]
        kept = self.waiting + [line for line in self.gone + self.unsure if line["id"] not in self._dropped]
        return out + kept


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


def _sent(store: Store, batch: list[tuple], dry_run: bool, lost: Callable[[object], None]) -> Iterator[list[tuple]]:
    """The answers to a batch, as one list for each request the store answered."""
    try:
        answers = store.send([op for _item, op in batch], dry_run)
        pairs = [(item, answer) for (item, _op), answer in zip(batch, answers)]
        paused = next((at for at, (_item, answer) in enumerate(pairs) if answer.get("persisted") is False), None)
    except NotRun as refusal:
        # Nothing of it was run, and one operation can be the whole reason: a
        # record longer than the service takes (its limit is its own setting), or
        # an id longer than the route does. The request is halved until the
        # operation stands alone, and that one is answered here instead of
        # stopping every run at the same record.
        if len(batch) == 1:
            yield [(batch[0][0], {"ok": False, "error": str(refusal)})]
            return
        half = len(batch) // 2
        yield from _sent(store, batch[:half], dry_run, lost)
        yield from _sent(store, batch[half:], dry_run, lost)
        return
    except STOPS:
        # No answer, or an answer that was not read, is not a refusal: the
        # service may have run the request.
        for item, _op in batch:
            lost(item)
        raise
    if paused is None:
        yield pairs
        return
    # A paused store answers a write as done and keeps none of it. The answers
    # after that one are not read, and a pause can end between two operations,
    # so those records are not known to have no row. The operations before it
    # were kept, and are handed on to be noted.
    for item, _answer in pairs[paused + 1 :]:
        lost(item)
    yield pairs[:paused]
    raise WriteError("the store is not keeping writes now (persistence is paused there); resume it and run this again")


def _answered(
    store: Store,
    items: list,
    op_of: Callable[[object], dict],
    dry_run: bool,
    lost: Callable[[object], None] = lambda item: None,
) -> Iterator[list[tuple]]:
    """The store's answers, a request at a time: each item of a request with the answer to its operation.

    A request is sent when the answers of the one before have been taken, so a
    run that stops at one request has already noted what the earlier ones did.
    ``lost`` is told each item whose answer is missing: the service did not
    answer the request, or the answer was not read.
    """
    for batch in _batches(items, op_of):
        yield from _sent(store, batch, dry_run, lost)


def _answers(store: Store, items: list, op_of: Callable[[object], dict], dry_run: bool) -> Iterator[tuple]:
    """Each item with the store's answer to its operation, for operations that write no new row."""
    for pairs in _answered(store, items, op_of, dry_run):
        yield from pairs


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
    """Whether the row holds the record as the store would keep it now.

    The first line ends with the day the row was written, so that part differs
    from one run to the next while the memory is the same; what comes before it
    (the record's name, the source, the place) is compared. The store trims what
    it is given and cuts it at its length cap, so the comparison is with the
    record as the store would keep it, not as it was sent.
    """
    from cpersona.utils import sanitize_content_with_flag

    first, _, body = str(held.get("content", "")).partition("\n")
    now_first, _, now_body = sanitize_content_with_flag(run.content(record))[0].partition("\n")
    return body == now_body and first.rpartition(", ")[0] == now_first.rpartition(", ")[0]


def _again(line: dict) -> dict:
    """The add that asks the store for a line's row: the store finds it by the record's id.

    The text is not sent: a line can be of a record that is held back now.
    """
    return {"op": "add", "id": line["id"], "content": line["provenance_line"]}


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
    unread: dict[str, str] | None = None,
    contested: set[str] | frozenset[str] = frozenset(),
    dry_run: bool = False,
) -> tuple[Outcome, list[dict]]:
    """Send what the run needs. Returns what was done and the lines of the run's records file.

    ``previous`` is the earlier run's file. ``unread`` maps the files that could not
    be read to the reason. ``contested`` holds the ids more than one file gives.
    """
    outcome = Outcome(dry_run=dry_run)
    book = Book(run, records, previous, unread)
    origin = Origin(run.source, run.mode, run.root)
    rebuilds = run.mode == MODE_INDEX
    #: Import mode: the texts the store already holds for this folder, wherever their files are now.
    imported = {line["content_hash"] for line in (previous or {}).values() if _row_of(line) is not None}
    #: The texts of records this run asked the store to hold and that it did not take.
    unwritten: dict[str, str] = {}
    #: Import mode: the first record of this run with each text, and the others with the same text.
    first_with: dict[str, str] = {}
    twins: dict[str, list[Record]] = {}
    try:
        to_add: list[Record] = []
        to_rewrite: list[tuple[Record, int]] = []
        for record in records:
            if record.held:
                continue
            before = book.before.get(record.id)
            if record.id in contested:
                # Which of the files is the record depends on their names, so a
                # file added beside another would take over the other's row.
                outcome.refused.append(
                    {
                        "ref": record.ref,
                        "op": "update" if before is not None else "add",
                        "why": f"more than one file gives the id {record.id}; none of them is written until one changes",
                    }
                )
                continue
            if not rebuilds:
                # The store's copy is the original: a row stays as it is whatever
                # the source says now, and a text already imported is not
                # imported again from another place.
                if before is not None:
                    if before["content_hash"] != record.content_hash:
                        outcome.left_changed += 1
                    else:
                        outcome.already_there += 1
                elif record.content_hash in imported:
                    outcome.already_there += 1
                elif record.content_hash in first_with:
                    # The same text as a record this run is about to ask for: one
                    # memory. It waits for what the store says about the first.
                    twins.setdefault(first_with[record.content_hash], []).append(record)
                else:
                    first_with[record.content_hash] = record.id
                    to_add.append(record)
                continue
            if before is None:
                to_add.append(record)
                continue
            # The source is the original, so the row is read on every run: one
            # that was edited in the store is written over, and one that is gone
            # is written again.
            row_id = _row_of(before)
            held = _held_as(store, origin, row_id, record.id)
            if held is None:
                # Not this record's row: asked for as a record without a row is,
                # which finds the record's row if the store holds one. The line
                # stays until the store has answered, so a run that stops before
                # then leaves the file naming what it named.
                to_add.append(record)
            elif _holds_text(held, run, record):
                outcome.already_there += 1
                # The line catches up, if a run whose file was not kept wrote the row.
                book.wrote(record, row_id)
            else:
                to_rewrite.append((record, row_id))

        def settle(batch: list[Record]) -> set[str]:
            """Ask the store to hold each record. Returns the ids of those whose text a row now holds."""
            held_now: set[str] = set()

            def take(record: Record, answer: dict) -> None:
                result, row_id = answer.get("result"), answer.get("id")
                if result == "stored" and isinstance(row_id, int):
                    outcome.added += 1
                    book.wrote(record, row_id)
                    held_now.add(record.id)
                elif result == "would_store":
                    outcome.added += 1
                    held_now.add(record.id)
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
                        unwritten[record.content_hash] = record.ref
                        book.none(record)
                    elif _holds_text(held, run, record):
                        outcome.already_there += 1
                        book.wrote(record, row_id)
                        held_now.add(record.id)
                    else:
                        # An earlier run's row, holding what the source said then.
                        book.holds(record, row_id, held)
                        if rebuilds:
                            to_rewrite.append((record, row_id))
                        else:
                            outcome.left_changed += 1
                else:
                    outcome.refused.append({"ref": record.ref, "op": "add", "why": _why(answer)})
                    unwritten[record.content_hash] = record.ref

            settled: set[str] = set()
            pairs: list[tuple] = []
            try:
                for pairs in _answered(store, batch, lambda record: _add(run, record), dry_run, book.unanswered):
                    for record, answer in pairs:
                        take(record, answer)
                        settled.add(record.id)
            except STOPS:
                # Of the request whose answers were being taken: the one that
                # could not be settled, and the ones after it, which were not read.
                for record, _answer in pairs:
                    if record.id not in settled:
                        book.unanswered(record)
                raise
            return held_now

        while to_add:
            held_now = settle(to_add)
            # A record with the same text as one the store now holds is already
            # there. When the store did not take the first, the next is asked for.
            after: list[Record] = []
            for first in to_add:
                same = twins.pop(first.id, [])
                if first.id in held_now:
                    outcome.already_there += len(same)
                elif same:
                    twins[same[0].id] = same[1:]
                    after.append(same[0])
            to_add = after

        def rewrite(item: tuple[Record, int]) -> dict:
            return {"op": "update", "memory_id": item[1], "content": run.content(item[0])}

        for (record, row_id), answer in _answers(store, to_rewrite, rewrite, dry_run):
            if row_id in (answer.get("updated_id"), answer.get("would_update_id")):
                outcome.rewritten += 1
                book.wrote(record, row_id)
            else:
                outcome.refused.append({"ref": record.ref, "op": "update", "why": _why(answer)})
                unwritten[record.content_hash] = record.ref

        if rebuilds:
            outcome.refused.extend(
                {
                    "ref": line["ref"],
                    "op": "delete",
                    "why": f"the file is there and was not read ({why}); its row is left as it is",
                }
                for line, why in book.unread
            )
        else:
            # After an import the row is the original whatever became of the file.
            outcome.left_changed += len(book.unread)
        outcome.refused.extend(
            {"ref": ref, "op": "add", "why": f"the file was not read ({book.strays[ref]}); nothing is written for it"}
            for ref in book.unbrought
        )
        if not rebuilds:
            outcome.left_gone = len(book.gone)
        elif not records:
            _kept(outcome, book.gone, lambda line: "this run read no records, and nothing is deleted on that evidence")
        elif book.strays:
            stray = next(iter(book.strays))
            _kept(
                outcome,
                book.gone,
                lambda line: f"{stray} is in the folder and was not read ({book.strays[stray]}), and may be this "
                "record under a new name; nothing is deleted until it is read",
            )
        else:
            # A file that moved is deleted here and was written above. When that
            # write was not taken, the old row is the only place the text is.
            stays = [line for line in book.gone if line["content_hash"] in unwritten]
            _kept(
                outcome,
                stays,
                lambda line: f"its text is also that of {unwritten[line['content_hash']]}, which could not be "
                "written; the row is kept so that the text stays in the store",
            )
            twin_of = {record.content_hash: record.ref for record in records}
            going = [line for line in book.gone if line["content_hash"] not in unwritten]
            _delete(store, origin, going + book.unsure, dry_run, outcome, book.forget, twin_of)
    except STOPS as error:
        outcome.interrupted = isinstance(error, KeyboardInterrupt)
        outcome.stopped = str(error) or INTERRUPTED
    return outcome, book.lines()


def _kept(outcome: Outcome, lines: list[dict], why: Callable[[dict], str]) -> None:
    """Note rows that are not deleted in this run, each with the reason."""
    outcome.refused.extend({"ref": line["ref"], "op": "delete", "why": why(line)} for line in lines)


def _delete(
    store: Store,
    origin: Origin,
    lines: list[dict],
    dry_run: bool,
    outcome: Outcome,
    forget: Callable[[dict], None],
    twins: dict[str, str] | None = None,
) -> None:
    """Delete the rows of ``lines`` that are this source's, and note on ``outcome`` what was not deleted and why.

    ``twins`` maps the text of each record of the run to its place: a row that
    could not be deleted and whose text a record of the run also has is in the
    store twice, and the refusal says so.
    """
    to_delete: list[tuple[dict, int]] = []
    astray = []
    for line in lines:
        row_id = _row_of(line)
        if row_id is not None and _held_as(store, origin, row_id, line["id"]) is not None:
            to_delete.append((line, row_id))
        else:
            astray.append(line)

    # The file's number is where to look first, not what the row is: a store
    # brought back from a backup numbers its rows anew, and a request whose
    # answer was lost left a row the file has no number for. The store is asked for
    # the record's row as a write of the record would find it (a dry run of
    # adding it again), and that row is read like any other.
    for line, answer in _answers(store, astray, _again, True):
        row_id = answer.get("id")
        if isinstance(row_id, int) and _held_as(store, origin, row_id, line["id"]) is not None:
            to_delete.append((line, row_id))
        elif not isinstance(row_id, int) and answer.get("result") != "would_store":
            # The store did not say whether it holds the record, so the line stays.
            outcome.refused.append({"ref": line["ref"], "op": "delete", "why": _why(answer)})
        elif _row_of(line) is None:
            # The line named no row and the store holds none: nothing was written for it.
            forget(line)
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
        if row_id in (answer.get("deleted_id"), answer.get("would_delete_id")):
            outcome.deleted += 1
            forget(line)
        else:
            twin = (twins or {}).get(line["content_hash"])
            also = f"; the same text is in the store for {twin} too, until this row can be deleted" if twin else ""
            outcome.refused.append({"ref": line["ref"], "op": "delete", "why": _why(answer) + also})


def remove(header: dict, lines: list[dict], store: Store, *, dry_run: bool = False) -> tuple[Outcome, list[dict]]:
    """Delete the rows a run's records file names: the whole of what that run wrote.

    Returns what was done and the lines whose rows are still there.
    """
    outcome = Outcome(dry_run=dry_run)
    # A line whose answer is missing is asked for too: it may have a row.
    asked = [line for line in lines if _row_of(line) is not None or line.get(UNANSWERED)]
    gone: set[str] = set()
    try:
        _delete(store, Origin.of(header), asked, dry_run, outcome, lambda line: gone.add(line["id"]))
    except STOPS as error:
        outcome.interrupted = isinstance(error, KeyboardInterrupt)
        outcome.stopped = str(error) or INTERRUPTED
    return outcome, [line for line in asked if line["id"] not in gone]


#: How long one request may take: the store computes an embedding per record.
REQUEST_TIMEOUT_SECS = 600.0

#: Statuses a gateway or a server going away answers with: the request may have run.
UNFINISHED = frozenset({502, 503, 504})
UNFINISHED_WRITE = (
    "it, or a proxy in front of it, did not finish the request. Some of its operations may have run; "
    "run the command again and it catches up with them. A proxy that ends long requests needs to let "
    f"/api/v1/batch run for minutes: one request carries up to {BATCH_SIZE} records, each embedded on the server."
)


class ApiStore:
    """A store's API, for ``agent_id``'s records: its write route, and the one read a
    run makes. The two kinds below differ only in how a request reaches the API
    (``_ask``), so they read every answer the same way.

    ``db_path`` names the store as a records file does: its database file, or the
    address of the remote server that holds it.
    """

    db_path: str
    agent_id: str
    #: Who a message says answered, and who refused a request whole.
    ANSWERER = "the CPersona service"
    TAKER = "the store's service"
    #: What a 404 from the write route means, when it says more than "not found".
    NO_ROUTE = ""

    def _ask(self, method: str, route: str, **request) -> tuple[int, object]:
        """One request to the API: its status and its JSON, or None for an answer that is not JSON."""
        raise NotImplementedError

    def send(self, ops: list[dict], dry_run: bool) -> list[dict]:
        if not ops:
            return []
        status, answer = self._ask("POST", "batch", json={"agent_id": self.agent_id, "dry_run": dry_run, "ops": ops})
        said = _said(answer)
        if status == 413:
            # The route's own budget, or one in front of it (a proxy's): either way
            # nothing was run, and a shorter request may be taken.
            raise NotRun(f"longer than {self.TAKER} takes in one request")
        # The route's answer: its results, or its refusal. Anything else came from
        # something that is not the route, and says nothing about the operations.
        routes = isinstance(answer, dict) and ("results" in answer or answer.get("ok") is False)
        if status == 400 and routes:
            raise NotRun(f"{self.TAKER} does not take it: {said or 'bad request'}")
        if not routes and status in UNFINISHED and self.NO_ROUTE:
            # A proxy in front of the server that stopped waiting, or a server that
            # went away: the operations may have run, so this is no missing route.
            raise WriteError(f"{self.ANSWERER} answered {status}: {UNFINISHED_WRITE}")
        if (not routes or status == 404) and self.NO_ROUTE:
            # 404: a server with the read API and no write route (an earlier one).
            raise WriteError(f"{self.ANSWERER} answered {status}, not as its write route answers: {self.NO_ROUTE}")
        results = answer.get("results") if isinstance(answer, dict) else None
        if status != 200 or not isinstance(results, list) or len(results) != len(ops):
            raise WriteError(f"{self.ANSWERER} answered {status}: {said or 'not as the write route answers'}")
        return results

    def row(self, row_id: int) -> dict | None:
        status, answer = self._ask("GET", "memory", params={"id": row_id})
        # The route's answer: a memory, or its refusal.
        routes = isinstance(answer, dict) and ("agent_id" in answer or answer.get("ok") is False)
        if status == 404 and routes:
            return None
        if not routes and status in UNFINISHED and self.NO_ROUTE:
            raise WriteError(f"{self.ANSWERER} answered {status}: it, or a proxy in front of it, did not finish the request")
        if not routes and self.NO_ROUTE:
            raise WriteError(f"{self.ANSWERER} answered {status}, not as its read API answers: {self.NO_ROUTE}")
        if status != 200 or not routes:
            raise WriteError(f"{self.ANSWERER} answered {status}: {_said(answer) or 'not as the read API answers'}")
        return answer if answer.get("agent_id") == self.agent_id else None


def _said(answer) -> str | None:
    """The reason an answer gives, when it gives one as text."""
    said = answer.get("error") if isinstance(answer, dict) else None
    return said if isinstance(said, str) and said else None


def _reason(error: Exception) -> str:
    """What went wrong, in words: an exception is always true, its text may be empty."""
    return str(error) or type(error).__name__


class ServiceStore(ApiStore):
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
        from cpersona._vendored_mcp_common import service_proof

        def once():
            svc = self._reader.connect()
            # On a proven connection, never through a proxy: either would otherwise
            # receive the service's token and the records (cpersona/_vendored_mcp_common/service_proof.py).
            return service_proof.request(
                method,
                svc.url.rsplit("/mcp/", 1)[0] + "/api/v1/" + route,
                svc.token,
                timeout=REQUEST_TIMEOUT_SECS,
                **request,
            )

        try:
            try:
                response = once()
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # Nothing was sent: no connection, or one whose proof failed or
                # was not answered in time (cpersona/_vendored_mcp_common/service_proof.py).
                response = None
            if response is None or response.status_code == 503:
                response = once()
        except service.ServiceError as error:
            raise WriteError(f"the CPersona service for {self.db_path} could not be used: {error}") from None
        except httpx.HTTPError as error:
            raise WriteError(f"the CPersona service did not answer: {_reason(error)}") from None
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None


class RemoteStore(ApiStore):
    """The store of the server whose MCP address is ``remote_url`` (as the stdio proxy
    is given it), for ``agent_id``'s records, written with the server's ``token``.

    The token goes only to an https address, and a redirect is not followed: it
    would send the token on to wherever it points (as ``cpersona dashboard
    --remote`` sends it). Each request is sent once. A request that got no answer
    may have been run, so it is not sent again, as it is not to a local service.

    Raises :class:`WriteError` when there is no server to write to.
    """

    ANSWERER = TAKER = "the server"
    NO_ROUTE = (
        "a server takes writes here from CPersona 2.7.0a2, when CPERSONA_HTTP_WRITE_ROUTE is on there "
        "(it is off unless set). Check the server's version and settings, and that CPERSONA_REMOTE_URL "
        "is the server's MCP address."
    )

    def __init__(self, remote_url: str, token: str, agent_id: str, transport=None):
        from cpersona.dashboard import client

        try:
            self.db_path = client.remote_name(remote_url)
        except RuntimeError as error:
            raise WriteError(str(error)) from None
        if not token:
            raise WriteError("CPERSONA_AUTH_TOKEN is not set: the server takes writes only from a caller with its token.")
        self.agent_id = agent_id
        self._remote_url = remote_url
        self._token = token
        #: In place of the network, for tests.
        self._transport = transport

    def _ask(self, method: str, route: str, **request):
        import httpx

        from cpersona.dashboard import client

        url = client.remote_api(self._remote_url, route)
        try:
            with httpx.Client(timeout=REQUEST_TIMEOUT_SECS, follow_redirects=False, transport=self._transport) as http:
                response = http.request(method, url, headers={"Authorization": f"Bearer {self._token}"}, **request)
        except httpx.HTTPError as error:
            raise WriteError(f"the server did not answer: {_reason(error)}") from None
        if response.is_redirect:
            raise WriteError(
                f"the server answered {response.status_code} with another address, which is not followed: the token "
                "would go with the request. Set CPERSONA_REMOTE_URL to the address the server's MCP endpoint is at."
            )
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None
