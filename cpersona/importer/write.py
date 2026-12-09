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

Nothing here edits or deletes a row on a guess about whose it is:

- A row the earlier run's file names is edited or deleted only after the store
  has confirmed that it still holds that record there. The file may be old, or
  belong to another store.
- A record without such a row is added as a new record would be. When the store
  answers that it already holds one under that id or text, the row is taken as
  this record's only if its metadata says an import of the same folder, in the
  same mode, wrote it. That is how a run without the earlier file finds its rows
  again. A row anything else wrote is left as it is and listed: an agent that
  stored the same memory by hand under the id both use, or an import of another
  folder that holds a file of the same name.
- A run that read no records deletes nothing: pointing the command at the wrong
  folder must not empty the store. ``remove`` is the way to delete what a run
  wrote.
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

class Store(Protocol):
    """The store's service, as this module uses it."""

    def send(self, ops: list[dict], dry_run: bool) -> list[dict]:
        """One call of the write route: one answer per operation."""

    def row(self, row_id: int) -> dict | None:
        """The memory with this id, when it is one of the agent the run writes for."""


class WriteError(RuntimeError):
    """The store's service could not be reached, or did not answer as the route does."""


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


def _why(answer: dict) -> str:
    return str(answer.get("reason") or answer.get("error") or "refused")


def _batches(ops: list) -> list[list]:
    return [ops[start : start + BATCH_SIZE] for start in range(0, len(ops), BATCH_SIZE)]


def _answers(store: Store, items: list, op_of: Callable[[object], dict], dry_run: bool) -> Iterator[tuple]:
    """Each item with the store's answer to its operation.

    A batch is sent when the answers of the one before have been taken, so a run
    that stops at one batch has already noted what the earlier ones did.
    """
    for batch in _batches(items):
        answers = store.send([op_of(item) for item in batch], dry_run)
        if any(answer.get("persisted") is False for answer in answers):
            # A paused store answers every write as done and keeps none of them.
            raise WriteError("the store is not keeping writes now (persistence is paused there); resume it and run this again")
        yield from zip(batch, answers)


def earlier_rows(previous: dict[str, dict], changes: Changes, records: list[Record]) -> dict[str, dict]:
    """For each record of this run, by id, the earlier run's row for it: the one
    under the same id, or the one it moved from."""
    moved_to = {ref: kept for kept, ref in changes.moved}
    rows = {}
    for record in records:
        before = previous.get(record.id) or previous.get(moved_to.get(record.ref, ""))
        if before is not None:
            rows[record.id] = before
    return rows


def _unchanged(record: Record, before: dict) -> bool:
    return before["content_hash"] == record.content_hash and before["ref"] == record.ref


def carry_rows(records: list[Record], rows: dict[str, dict]) -> None:
    """Give each record that reads as it did in the earlier run the row that run noted.

    Only those: a record that changed has a row holding its old text, and a file
    that named that row beside the new text would make the next run take the
    record for written.
    """
    for record in records:
        before = rows.get(record.id)
        if before is not None and _unchanged(record, before) and isinstance(before.get("row_id"), int):
            record.row_id = before["row_id"]


def _stored_content(row: dict) -> str:
    return row["provenance_line"] + "\n" + row["text"]


def _confirmed(store: Store, rows: list[dict]) -> set[int]:
    """The row ids among ``rows`` that the store still holds for those records.

    Asked as a dry run of adding each record again as the earlier run wrote it:
    the store answers a record it holds with the row that holds it, by the
    record's id or by its text, and writes nothing.
    """
    asked = [row for row in rows if isinstance(row.get("row_id"), int)]

    def again(row: dict) -> dict:
        return {"op": "add", "id": row["id"], "content": _stored_content(row)}

    return {
        row["row_id"]
        for row, answer in _answers(store, asked, again, True)
        if answer.get("result") == "skipped" and answer.get("id") == row["row_id"]
    }


def _written_by(run: Run, held: dict) -> bool:
    """Whether the store's row says an import of this run's folder, in its mode, wrote it."""
    try:
        metadata = json.loads(held.get("metadata") or "{}")
    except ValueError:
        return False
    origin = metadata.get("imported_from") if isinstance(metadata, dict) else None
    return (
        isinstance(origin, dict)
        and origin.get("source") == run.source
        and origin.get("mode") == run.mode
        and bool(run.root)
        and origin.get("root") == run.root
    )


def _holds_text(held: dict, record: Record) -> bool:
    """Whether the row's content, below its first line, is the record's text.

    The first line says when the row was written, so it differs from one run to
    the next while the memory under it is the same.
    """
    return str(held.get("content", "")).partition("\n")[2] == record.text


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
    changes: Changes | None = None,
    dry_run: bool = False,
) -> Outcome:
    """Send what the run needs and note on each record the row that now holds it.

    A run that stops part way (``Outcome.stopped``) has noted the rows it had
    written, so the records file it leaves lets the next run go on from there.
    """
    outcome = Outcome(dry_run=dry_run)
    rebuilds = run.mode == MODE_INDEX
    rows = earlier_rows(previous, changes, records) if previous is not None and changes is not None else {}
    carry_rows(records, rows)
    gone = [previous[key] for key in changes.delete] if previous is not None and changes is not None else []
    try:
        to_add: list[Record] = []
        to_rewrite: list[tuple[Record, int]] = []
        known: list[tuple[Record, dict]] = []
        for record in records:
            if record.row_id is not None or record.held:
                continue
            before = rows.get(record.id)
            if before is not None and isinstance(before.get("row_id"), int):
                known.append((record, before))
            else:
                to_add.append(record)
        if rebuilds:
            confirmed = _confirmed(store, [before for _, before in known] + gone)
            for record, before in known:
                if before["row_id"] in confirmed:
                    to_rewrite.append((record, before["row_id"]))
                else:
                    to_add.append(record)
        else:
            for record, before in known:
                # The store's copy is the original: the row stays this record's
                # whatever the source says now.
                record.row_id = before["row_id"]
                if before["content_hash"] != record.content_hash:
                    outcome.left_changed += 1
            outcome.left_gone = len(gone)

        for record, answer in _answers(store, to_add, lambda record: _add(run, record), dry_run):
            result, row_id = answer.get("result"), answer.get("id")
            if result in ("stored", "would_store"):
                outcome.added += 1
                record.row_id = row_id if isinstance(row_id, int) else None
            elif result == "skipped" and isinstance(row_id, int):
                held = store.row(row_id)
                if held is None or not _written_by(run, held):
                    outcome.refused.append(
                        {
                            "ref": record.ref,
                            "op": "add",
                            "why": f"the store already holds it as row {row_id}, which no {run.mode} run of this "
                            "folder wrote; that row is left as it is",
                        }
                    )
                elif rebuilds and not _holds_text(held, record):
                    # An earlier run's row, holding what the source said then.
                    to_rewrite.append((record, row_id))
                else:
                    outcome.already_there += 1
                    record.row_id = row_id
            else:
                outcome.refused.append({"ref": record.ref, "op": "add", "why": _why(answer)})

        def rewrite(item: tuple[Record, int]) -> dict:
            return {"op": "update", "memory_id": item[1], "content": run.content(item[0])}

        for (record, row_id), answer in _answers(store, to_rewrite, rewrite, dry_run):
            if answer.get("ok") is True and row_id in (answer.get("updated_id"), answer.get("would_update_id")):
                outcome.rewritten += 1
                if not dry_run:
                    record.row_id = row_id
            else:
                outcome.refused.append({"ref": record.ref, "op": "update", "why": _why(answer)})

        if rebuilds and not records:
            outcome.refused.extend(
                {
                    "ref": row["ref"],
                    "op": "delete",
                    "why": "this run read no records, and nothing is deleted on that evidence",
                }
                for row in gone
            )
        elif rebuilds:
            _delete(store, gone, confirmed, dry_run, outcome)
    except WriteError as error:
        outcome.stopped = str(error)
    return outcome


def _delete(store: Store, gone: list[dict], confirmed: set[int], dry_run: bool, outcome: Outcome) -> None:
    """Delete the confirmed rows of ``gone``, and note on ``outcome`` what was not deleted and why."""
    refused = outcome.refused
    to_delete = []
    for row in gone:
        if not isinstance(row.get("row_id"), int):
            refused.append({"ref": row["ref"], "op": "delete", "why": "the earlier run's file names no row for it"})
        elif row["row_id"] not in confirmed:
            refused.append(
                {"ref": row["ref"], "op": "delete", "why": f"row {row['row_id']} of the store is not this record's any more"}
            )
        else:
            to_delete.append(row)
    for row, answer in _answers(store, to_delete, lambda row: {"op": "delete", "memory_id": row["row_id"]}, dry_run):
        if answer.get("ok") is True and row["row_id"] in (answer.get("deleted_id"), answer.get("would_delete_id")):
            outcome.deleted += 1
        else:
            refused.append({"ref": row["ref"], "op": "delete", "why": _why(answer)})


def remove(rows: list[dict], store: Store, *, dry_run: bool = False) -> Outcome:
    """Delete the rows an earlier run's file names: the whole of what that run wrote."""
    outcome = Outcome(dry_run=dry_run)
    try:
        _delete(store, rows, _confirmed(store, rows), dry_run, outcome)
    except WriteError as error:
        outcome.stopped = str(error)
    return outcome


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
