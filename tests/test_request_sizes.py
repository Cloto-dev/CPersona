"""The health check's requests to the embedding server are bounded by their text, not only
by their number of texts.

A repair sent 32 records in one request. With long records that took longer than the
client waits, so none of them got a vector, however often the repair ran. The scan for
records without nodes sent 64, which with long Japanese records is more than the 1 MiB a
server takes by default, and then no record had a token report.
"""

import json
from types import SimpleNamespace

import pytest

from cpersona import checks, health, nodes, vector
from cpersona._vendored_mcp_common.embedding_client import EmbedOutcome
from cpersona.config import MAX_CONTENT_LENGTH
from cpersona.database import get_db


@pytest.fixture(autouse=True)
def reset_health_state():
    health._reset()
    yield
    health._reset()


class _Backend:
    """Embeds and counts whatever it is sent, and keeps the texts of each request."""

    def __init__(self):
        self.requests = []

    async def embed_with_outcome(self, texts):
        self.requests.append(texts)
        return [[1.0] for _ in texts], EmbedOutcome(attempted=True, ok=True)

    async def count_tokens(self, texts):
        self.requests.append(texts)
        return [SimpleNamespace(truncated=len(text) > 10_000) for text in texts]

    @staticmethod
    def pack_embedding(embedding):
        return bytes([int(embedding[0])])


@pytest.mark.parametrize(
    "sizes, runs",
    [
        ([], []),
        ([1, 1, 1, 1], [[1, 1, 1], [1]]),  # three rows at most
        ([4, 6, 1], [[4, 6], [1]]),  # ten characters fit, eleven do not
        ([3, 25, 3, 3], [[3], [25], [3, 3]]),  # longer than a run may be: alone
        ([25, 25], [[25], [25]]),
        ([1, 1, 1, 4, 6], [[1, 1, 1], [4, 6]]),  # a later run holds as much as the first
        ([1, 1, 1, 4, 7], [[1, 1, 1], [4], [7]]),  # and no more
        ([0, 0, 10], [[0, 0, 10]]),
    ],
)
def test_batches_hold_so_many_rows_and_so_many_characters(sizes, runs):
    from cpersona.utils import batches

    rows = ["x" * size for size in sizes]
    got = list(batches(rows, lambda text: text, 3, 10))
    assert [[len(text) for text in run] for run in got] == runs


def test_a_row_without_a_text_has_no_length():
    from cpersona.utils import batches

    assert list(batches([None, "x"], lambda text: text, 3, 10)) == [[None, "x"]]


@pytest.mark.asyncio
async def test_a_repair_sends_long_records_in_requests_the_backend_can_answer_in_time(monkeypatch):
    backend = _Backend()
    monkeypatch.setattr(vector, "_embedding_client", backend)
    db = await get_db()
    agent = "agent.request-sizes"
    long = [f"{i} " + "あ" * (MAX_CONTENT_LENGTH - 2) for i in range(3)]
    short = [f"short {i}" for i in range(checks.EMBED_BATCH_SIZE + 1)]
    for text in [*long, *short]:
        await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES (?, ?, '')", (agent, text))
    await db.commit()

    cache = await checks.prefetch_null_embeddings(db, agent)

    assert len(cache["memories"]) == len(long) + len(short), "every row got a vector"
    assert backend.requests[:3] == [[text] for text in long], "a long record goes alone"
    # Short ones still share a request, up to the most there may be.
    assert [len(request) for request in backend.requests[3:]] == [checks.EMBED_BATCH_SIZE, 1]


@pytest.mark.asyncio
async def test_the_scan_for_nodes_sends_no_more_than_a_server_takes(monkeypatch):
    backend = _Backend()
    monkeypatch.setattr(vector, "_embedding_client", backend)
    # Six bytes of JSON each, the most a character takes.
    records = [("memory", i, "\x01" * MAX_CONTENT_LENGTH) for i in range(64)]
    records += [("memory", 100 + i, "short") for i in range(130)]

    assert await nodes.overflowing(records) == records[:64]

    assert [text for request in backend.requests for text in request] == [text for _, _, text in records]
    assert max(len(json.dumps({"texts": request})) for request in backend.requests) < 1024 * 1024
    assert max(len(request) for request in backend.requests) == 64
