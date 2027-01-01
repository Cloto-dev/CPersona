"""Overflow tree nodes: dividing a long record, and building its nodes on the queue.

docs/OVERFLOW_TREE_DESIGN.md §2 (division), §3 (when nodes are built) and §5
(invariants). The table and the triggers that keep nodes true to their parent are
in database.py (RECORD_NODES_SQL).

Three layers, each testable without the next:

- ``choose_cut`` is pure: where to end one node, given the text and the position
  at which the embedding window closes.
- ``divide`` repeats it over a whole text against an async measure (the embedding
  server's token report), and re-measures each span it cuts, so a node's
  ``token_count`` is counted on the node itself rather than inferred.
- ``build_nodes`` is the queue task: read the parent, divide, embed every span,
  and write the nodes only if the parent still holds the text that was divided.

Nodes are never read by any retrieval path. Nothing in this module writes to
``memories`` or ``episodes``.
"""

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from cpersona import embedding_service, generation, tasks, vector
from cpersona.database import connection, hold_write_lock, transaction
from cpersona.utils import batches

logger = logging.getLogger(__name__)

#: The two parent kinds and the column that holds each one's text.
PARENT_TEXT = {"mem": ("memories", "content"), "ep": ("episodes", "summary")}

#: The queue task type that builds one record's nodes.
TASK_TYPE = "build_nodes"

#: Spans per embedding request while building one record's nodes. The longest
#: stored record (16,000 characters) divides into about fourteen nodes, so this is
#: one request for every record the store limit admits today.
_EMBED_BATCH = 32

# Boundary classes in the order §2 takes them. Each pattern's match END is the cut:
# the separator stays with the node before it, so the nodes still partition the text.
#
# Sentence ends: the full-width marks end a sentence wherever they stand, because
# Japanese and Chinese prose puts the next sentence directly after them. The
# half-width marks count only before whitespace or the end of the text, so a decimal
# point, a version number or a file extension is not read as a sentence end.
_BOUNDARY_CLASSES: tuple[re.Pattern, ...] = (
    re.compile(r"\n[ \t]*\n"),  # blank line (paragraph)
    re.compile(r"\n"),  # line break (line or list item)
    re.compile(r"[。．！？]|[.!?](?=\s|$)"),  # sentence end
    re.compile(r"\s"),  # whitespace
)


def choose_cut(text: str, window_end: int) -> int:
    """Where the node that starts at ``text[0]`` ends, as an exclusive offset.

    ``window_end`` is the position at which the embedding window closes on
    ``text`` (``text[:window_end]`` is what the model would embed). The cut is the
    last boundary at or before it, taking the classes in order, and a class whose
    last boundary would leave the node shorter than half of ``window_end`` is
    passed over for the next one. With no acceptable boundary the cut is
    ``window_end`` itself.

    Always in ``[1, window_end]``: every node has at least one character.
    """
    if window_end < 1:
        raise ValueError(f"window_end must be at least 1, got {window_end}")
    window_end = min(window_end, len(text))
    for pattern in _BOUNDARY_CLASSES:
        best = 0
        # Searched over the whole text, not text[:window_end]: bounding the search
        # would let `$` match at the window and read "3." in "3.14" as a sentence end.
        for match in pattern.finditer(text):
            if match.end() > window_end:
                break
            best = match.end()
        if best and best * 2 >= window_end:
            return best
    return window_end


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    token_count: int
    window: int


#: Measures one text: returns the embedding server's report for it, or None when
#: the report is unavailable. Shaped like ``EmbeddingClient.count_tokens`` for one text.
Measure = Callable[[str], Awaitable[object]]


class TokensUnknown(Exception):
    """The token report was unavailable part-way through a division."""


async def divide(text: str, measure: Measure) -> list[Span]:
    """Divide ``text`` into spans that each fit the embedding window (§2).

    Returns one span covering the whole text when the text already fits. Raises
    ``TokensUnknown`` when any measurement comes back empty, because a division
    built on a guess about the tokens is exactly what §2 rules out.

    Each span is measured on its own text before it is accepted. Cutting a text
    can change how its last characters tokenize, so the position the report gave
    for the longer text is where the search starts, not a promise about the span.
    When a span still runs past the window, the search continues from the span's
    own report, which strictly shrinks the candidate, so the loop ends.

    Only the first measurement reads the whole text. After it, the text ahead is
    measured in a prefix twice as long as the last window reached, and widened
    while the window does not close inside it (bug-499: each node re-measured
    everything after it, so an n-node record posted O(n^2) characters). A prefix
    that reaches the end of the text is the rest itself, so the last span is
    judged exactly as before; and a cut is still accepted only on its own report.
    """
    spans: list[Span] = []
    pos = 0
    reach: int | None = None
    while pos < len(text):
        rest = text[pos:]
        probe = rest if reach is None else rest[: 2 * reach]
        info = await measure(probe)
        if info is None:
            raise TokensUnknown(f"no token report at offset {pos}")
        if not info.truncated:
            if len(probe) < len(rest):
                # The window did not close inside the prefix: look further ahead.
                reach = len(probe)
                continue
            spans.append(Span(pos, len(text), info.count, info.window))
            break
        limit = info.window_end_char
        reach = max(limit, 1)
        while True:
            if limit < 1:
                raise TokensUnknown(f"the window closes before the first character at offset {pos}")
            cut = choose_cut(rest, limit)
            span_info = await measure(rest[:cut])
            if span_info is None:
                raise TokensUnknown(f"no token report for the span at offset {pos}")
            if not span_info.truncated:
                spans.append(Span(pos, pos + cut, span_info.count, span_info.window))
                pos += cut
                break
            limit = min(span_info.window_end_char, cut - 1)
    return spans


def _client_measure(client) -> Measure:
    async def measure(text: str):
        infos = await vector.call_count_tokens(client, [text], input_type="document")
        return infos[0] if infos else None

    return measure


# --------------------------------------------------------------------------------------
# write side: deciding at store time, and queueing
# --------------------------------------------------------------------------------------


def token_report_available() -> bool:
    """Whether the embedding client can report tokens at all.

    bug-462: having a callable ``count_tokens`` is not the question. EmbeddingClient
    has the method in every mode and answers None without a request in all but
    ``http``, so in ``api`` mode every health check read the full text of every
    record without current nodes, and every store scheduled a probe that could
    only come back empty. A client that is not an EmbeddingClient (a test double,
    an embedded host's own) is taken at its method, as before.
    """
    client = vector._embedding_client
    if client is None or not callable(getattr(client, "count_tokens", None)):
        return False
    from cpersona._vendored_mcp_common.embedding_client import EmbeddingClient

    return not isinstance(client, EmbeddingClient) or client.mode == "http"


def building_enabled() -> bool:
    """Whether a write may queue node construction at all.

    Needs a running task queue (§3: with the queue disabled nothing is built at
    write time) and an embedding client that can report tokens.
    """
    return tasks._task_queue is not None and token_report_available()


async def runs_past_window(text: str) -> bool:
    """Whether ``text`` runs past the embedding window, or may. False when not known.

    Unknown is never read as "fits" for the purpose of building (that is the
    task's own check); here it only means no build is queued, so the record is
    quoted from its start, as it is without this feature. Never raises: a write
    must not fail because the token report did.

    While the user keeps the local embedding service stopped nothing can be measured,
    for days if they choose. The answer is True then: the build waits in the queue for
    the start (``MemoryTaskQueue._fetch_next``), and does nothing for a text that fits.
    """
    if not building_enabled():
        return False
    if embedding_service.held():
        return True
    try:
        infos = await vector.call_count_tokens(vector._embedding_client, [text], input_type="document")
    except Exception as e:  # the report is advisory to the write path
        logger.warning("token report failed at write time, no nodes queued: %s", e)
        return False
    if not infos:
        return embedding_service.held()  # stopped while it was asked
    return bool(infos[0].truncated)


async def queue_build(kind: str, parent_id: int, agent_id: str, session_key: str) -> dict | None:
    """Queue one record's node construction. Returns the response field, or None.

    None when the enqueue itself failed: the record is stored, it is quoted from
    its start, and the health check finds it without nodes. A write that
    succeeded does not report a failure it cannot act on.
    """
    queue = tasks._task_queue
    if queue is None:
        return None
    try:
        await queue.enqueue(TASK_TYPE, agent_id, {"kind": kind, "id": parent_id}, session_key=session_key)
    except Exception as e:
        logger.warning("could not queue nodes for %s:%s: %s", kind, parent_id, e)
        return None
    return {"status": "queued"}


# --------------------------------------------------------------------------------------
# the queue task
# --------------------------------------------------------------------------------------


async def _parent_text(db, kind: str, parent_id: int) -> str | None:
    table, column = PARENT_TEXT[kind]
    rows = await db.execute_fetchall(f"SELECT {column} FROM {table} WHERE id = ?", (parent_id,))
    return rows[0][0] if rows else None


def node_set_is_current(spans, text_len: int, keys) -> bool:
    """Whether a record's node set can be used as it stands.

    ``spans`` is the set's ``(start_char, end_char, has_embedding, embedding_model)``
    rows in node order. Current means the spans cover the stored text from 0 to its
    length with no gap or overlap, and every node carries an embedding from a model
    this server reports. The builder, the missing_nodes check and the reader all ask
    this one question (bug-471): when the reader applied a stricter test than the
    other two, a set with a gap or a NULL embedding was quoted from the record's
    start and yet counted as current, so nothing ever rebuilt it.
    """
    if not spans or spans[0][0] != 0 or spans[-1][1] != text_len:
        return False
    if any(a[1] != b[0] for a, b in zip(spans, spans[1:])):
        return False
    return all(has_embedding and model in keys for _, _, has_embedding, model in spans)


_SPAN_COLUMNS = "start_char, end_char, embedding IS NOT NULL, embedding_model"


async def _nodes_current(db, kind: str, parent_id: int, text_len: int, keys: tuple[str, str]) -> bool:
    rows = await db.execute_fetchall(
        f"SELECT {_SPAN_COLUMNS} FROM record_nodes WHERE parent_kind = ? AND parent_id = ? ORDER BY node_index",
        (kind, parent_id),
    )
    return node_set_is_current(rows, text_len, keys)


@dataclass(frozen=True)
class PreparedNodes:
    """One record's division and embeddings, computed outside any write lock."""

    kind: str
    parent_id: int
    text: str
    spans: list[Span]
    blobs: list[bytes]
    model: str


async def prepare_nodes(kind: str, parent_id: int, text: str) -> PreparedNodes | None:
    """Divide ``text`` and embed each span. None when the text fits the window.

    Network I/O only: nothing is read from or written to the database, so a caller
    holding no lock can run it and hand the result to ``write_nodes`` later.
    Raises ``TokensUnknown`` or ``RuntimeError`` when the report or the embedding fails.
    """
    client = vector._embedding_client
    if not token_report_available():
        raise TokensUnknown("no embedding client with a token report")
    spans = await divide(text, _client_measure(client))
    if len(spans) == 1:
        # The record fits: it is its own only span and has no nodes (§2).
        return None
    blobs: list[bytes] = []
    for start in range(0, len(spans), _EMBED_BATCH):
        batch = spans[start : start + _EMBED_BATCH]
        vectors = await vector.call_embed(client, [text[s.start : s.end] for s in batch], input_type="document")
        if not vectors or len(vectors) != len(batch):
            raise RuntimeError("embedding request returned no vectors for the node spans")
        for v in vectors:
            blob = vector.pack_for_storage(v)
            if blob is None:
                raise RuntimeError("embedding for a node span was refused for storage")
            blobs.append(blob)
    return PreparedNodes(kind, parent_id, text, spans, blobs, generation.node_keys()[0])


async def write_nodes(db, prepared: PreparedNodes) -> bool:
    """Replace a record's nodes inside the caller's open transaction. False if stale.

    The division was computed without a lock; the text may have changed or the
    record may be gone since. The triggers only remove nodes that already existed
    at that moment, so a stale set written now would survive. This comparison is
    what keeps invariant 6 across the unlocked window.
    """
    # Hold the write lock across the comparison and the writes, so another
    # process cannot delete or edit the record between them (see write_blocks).
    await hold_write_lock(db)
    if await _parent_text(db, prepared.kind, prepared.parent_id) != prepared.text:
        return False
    await db.execute(
        "DELETE FROM record_nodes WHERE parent_kind = ? AND parent_id = ?",
        (prepared.kind, prepared.parent_id),
    )
    await db.executemany(
        "INSERT INTO record_nodes (parent_kind, parent_id, node_index, start_char, end_char, "
        "token_count, window, embedding, embedding_model) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (prepared.kind, prepared.parent_id, i, s.start, s.end, s.token_count, s.window, blob, prepared.model)
            for i, (s, blob) in enumerate(zip(prepared.spans, prepared.blobs))
        ],
    )
    return True


async def build_nodes(payload: dict) -> str:
    """Build the nodes of one record. Returns what happened, for the queue's log.

    Raises on a failure worth retrying (the token report or the embedding request
    failed); the queue's retry path handles it. Returns without writing when there
    is nothing to do: the record is gone, it fits the window, or its nodes are
    already current.
    """
    kind = payload.get("kind") if isinstance(payload, dict) else None
    parent_id = payload.get("id") if isinstance(payload, dict) else None
    if kind not in PARENT_TEXT or not isinstance(parent_id, int) or isinstance(parent_id, bool):
        return "malformed payload, discarded"

    # bug-461: ask the backend what it is before stamping or judging a key. The
    # identity was refreshed only at boot and on traced recalls, so a backend
    # redeployed with another model under the same URL left builds stamping the
    # old fingerprint and the old nodes reading as current. At most one request
    # per generation.REFRESH_INTERVAL_SECONDS.
    await generation.refresh()
    async with connection() as db:
        text = await _parent_text(db, kind, parent_id)
        if text is None:
            return "parent gone"
        if await _nodes_current(db, kind, parent_id, len(text), generation.node_keys()):
            return "nodes already current"

    prepared = await prepare_nodes(kind, parent_id, text)
    if prepared is None:
        return "fits the window"
    async with transaction() as db:
        if not await write_nodes(db, prepared):
            return "parent changed during the build, discarded"
    return f"built {len(prepared.spans)} nodes"


# --------------------------------------------------------------------------------------
# the health check's half: finding records whose nodes are missing
# --------------------------------------------------------------------------------------

#: Texts per token-report request while scanning for records without nodes. The
#: report runs no model, so the batch is bounded by request size, not compute: a
#: character takes at most 6 bytes in JSON, and a server on aiohttp's default takes
#: 1 MiB, past which the scan would get no report for any record.
_COUNT_BATCH = 64
_COUNT_CHARS = 160_000


async def records_without_current_nodes(db, iso) -> list[tuple[str, int, str]]:
    """Every record in scope whose node set is not current (``node_set_is_current``).

    Includes records that fit the window (they have no nodes by design); the caller
    tells them apart with the token report, which this function does not ask for.
    Locked records are included: building nodes never modifies the record.
    """
    keys = generation.node_keys()
    out: list[tuple[str, int, str]] = []
    for kind, (table, column) in PARENT_TEXT.items():
        records = await db.execute_fetchall(
            f"SELECT r.id, r.{column} FROM {table} r WHERE 1=1{iso.and_clause} ORDER BY r.id",
            iso.params,
        )
        # Spans only, never the blobs: whether an embedding is there is all the rule reads.
        # Joined to the parent so the scan stays inside the same scope as the records.
        spans: dict[int, list] = {}
        for parent_id, *span in await db.execute_fetchall(
            "SELECT n.parent_id, n.start_char, n.end_char, n.embedding IS NOT NULL, n.embedding_model "
            f"FROM record_nodes n JOIN {table} r ON r.id = n.parent_id "
            f"WHERE n.parent_kind = ?{iso.and_clause} ORDER BY n.parent_id, n.node_index",
            (kind, *iso.params),
        ):
            spans.setdefault(parent_id, []).append(span)
        for row_id, text in records:
            if text and not node_set_is_current(spans.get(row_id, []), len(text), keys):
                out.append((kind, row_id, text))
    return out


async def overflowing(records: list[tuple[str, int, str]]) -> list[tuple[str, int, str]] | None:
    """The records whose text runs past the window. None when the report is unavailable."""
    client = vector._embedding_client
    if not token_report_available():
        return None
    out = []
    for chunk in batches(records, lambda record: record[2], _COUNT_BATCH, _COUNT_CHARS):
        infos = await vector.call_count_tokens(client, [text for _, _, text in chunk], input_type="document")
        if not infos:
            return None
        out.extend(record for record, info in zip(chunk, infos) if info.truncated)
    return out
