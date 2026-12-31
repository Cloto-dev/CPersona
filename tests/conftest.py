"""Shared pytest configuration and fixtures for the CPersona test suite.

Two structural guarantees live here, both motivated by the recurring "embedding-path
CI blindspot": an embedding-wiring regression reaching production because the test that
would have caught it was never run (the suite was historically run by hand with ad-hoc
flags, so it rarely ran at all).

1. Hermetic-by-default environment. Pinned BEFORE any ``cpersona`` import so a test that
   forgets to set ``CPERSONA_EMBEDDING_MODE`` can never fall through to a real embedding
   endpoint -- which is what makes a bare ``pytest`` block forever. Combined with the
   per-test ``timeout`` in pyproject, every run is bounded and order-independent, so the
   suite is safe to run in CI on every change.

2. A deterministic in-process embedding client (the ``fake_embedding_client`` fixture)
   that lets a test exercise the REAL ``store -> embed -> vector-search -> fusion`` hot
   path offline. Mocking ``_recall_rsf`` (as the older tests do) skips the embedding
   layer entirely, so it cannot catch a silently-embeddings-off regression; this fixture
   closes that gap. See ``test_embedding_path.py``.
"""
import atexit
import base64
import contextlib
import hashlib
import hmac
import logging
import os
import shutil
import tempfile

# Every scratch file and directory the suite makes through `tempfile` lands under one
# directory per process, removed when the process exits. Nearly a hundred places in
# the suite call tempfile.mkdtemp() and never remove what they made, and each run left
# its databases behind: on one developer machine the runs of a few days left about
# 520,000 directories, 71 GB, and filled the disk. Moving the root fixes every such
# place, and every later one, without editing them. A process killed from outside
# (SIGKILL, or os._exit as pytest-timeout's thread method does) skips atexit and
# leaves its root, as it left the same files before. TMPDIR carries the root to the
# child processes tests start. pytest's own tmp_path directories keep their usual home
# (pytest-of-<user>, the last three runs kept for inspection): PYTEST_DEBUG_TEMPROOT is
# pinned to the original root before it moves, unless the caller already set it.
# conftest.py runs a second time in the same process when a test module imports a
# helper from it (`from tests.conftest import ...`): pytest loaded it as `conftest`,
# and the import loads it again as `tests.conftest`. The second run must not move
# the scratch root or re-pin the database path under the tests already collected,
# so the pins below run once per process. A child process the suite starts has
# another pid and pins its own.
_PINNED_IN = "CPERSONA_TESTS_PINNED_IN"
if os.environ.get(_PINNED_IN) != str(os.getpid()):
    _ORIGINAL_TEMP_ROOT = tempfile.gettempdir()
    _SCRATCH_ROOT = tempfile.mkdtemp(prefix="cpersona-tests-")
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", _ORIGINAL_TEMP_ROOT)
    os.environ["TMPDIR"] = _SCRATCH_ROOT
    tempfile.tempdir = _SCRATCH_ROOT
    atexit.register(shutil.rmtree, _SCRATCH_ROOT, ignore_errors=True)

    # Pin a hermetic environment before cpersona is imported anywhere in the suite. conftest
    # is imported by pytest ahead of every test module, so these values win the import-order
    # race that individual test files would otherwise each have to handle by hand.
    #
    # Assigned, never setdefault: a value inherited from the shell must not survive. With
    # CPERSONA_DB_PATH exported at a real store (as the operations docs' shell commands
    # encourage), setdefault bound config.DB_PATH to it and the fixtures' unscoped
    # DELETE FROM memories wiped every agent's memories there; an exported
    # CPERSONA_EMBEDDING_MODE=http likewise sent test content to a live endpoint.
    os.environ["CPERSONA_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "conftest.db")
    os.environ["CPERSONA_EMBEDDING_MODE"] = "none"
    # Same hermeticity rule for the 2.5.1 operating-context sidecar: a developer's real
    # ~/.cpersona/operating-context.toml must not leak warnings/instructions into the
    # suite. Tests that exercise the feature opt back in per-test via monkeypatch.
    os.environ["CPERSONA_OPERATING_CONTEXT"] = "off"
    # A server the suite starts notes its database for the dashboard; that note goes to a
    # scratch file, never into a developer's ~/.cpersona/stores.json.
    os.environ["CPERSONA_DASHBOARD_STORES_PATH"] = os.path.join(tempfile.mkdtemp(), "stores.json")
    # The local services' records hold the tokens that reach the services a developer's
    # clients use, and the permissions check names (and can narrow) every record there.
    # The suite reads and writes a scratch directory instead of ~/.cpersona/services.
    os.environ["CPERSONA_SERVICE_DIR"] = tempfile.mkdtemp()
    # server.main() schedules the update check, which fetches the package index from
    # pypi.org, and five tests that start the server reached it. The suite does not
    # depend on the network, and whether that background fetch finished before a test
    # ended decided whether the test left a verdict behind. The update check's own
    # tests turn it on per test and answer from a stub transport.
    os.environ["CPERSONA_UPDATE_CHECK"] = "false"
    # The database these tests share holds records and has no note beside it saying
    # it is new, so unset it is a store from before the default tool list: the first
    # recall of every test would carry the notice such a store is given. The tests
    # of the tool list set it per test.
    os.environ["CPERSONA_TOOL_SURFACE"] = "full"
    # git and httpx read the developer's shell too. An inherited GIT_DIR (set
    # inside a git hook, for one) overrides `git -C <dir>`, so the temporary
    # repositories tests build committed into the repository it named while the
    # tests stayed green; global and system git config (hooks paths, templates,
    # signing) reached those commits as well. A proxy in the environment, or the
    # macOS system proxy httpx falls back to when the environment names none,
    # sent requests meant for the suite's loopback stubs through the proxy.
    for _name in [n for n in os.environ if n.startswith("GIT_")]:
        del os.environ[_name]
    _GIT_CONFIG = os.path.join(_SCRATCH_ROOT, "gitconfig")
    open(_GIT_CONFIG, "w").close()
    os.environ["GIT_CONFIG_GLOBAL"] = _GIT_CONFIG
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    for _name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(_name, None)
    # A non-empty NO_PROXY also stops urllib from consulting the system proxy.
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "localhost,127.0.0.1,::1"
    os.environ[_PINNED_IN] = str(os.getpid())
#: The suite's own list of stores, by the name pinned above.
_STORES_LIST = os.environ["CPERSONA_DASHBOARD_STORES_PATH"]

import numpy as np  # noqa: E402
import pytest  # noqa: E402

_FAKE_DIM = 64


def page_proof(key_text: str, nonce: str) -> str:
    """A dashboard server's proof of a page's nonce, made here from the wire format
    the page checks (an HMAC of the label, a NUL and the nonce, in base64url)."""
    key = base64.urlsafe_b64decode(key_text + "=" * (-len(key_text) % 4))
    mac = hmac.new(key, b"cpersona-dashboard-proof-v1\0" + nonce.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def fake_embed_one(text: str) -> list[float]:
    """Deterministic, L2-normalised, bag-of-words embedding.

    Each whitespace token contributes a fixed pseudo-random unit vector seeded by a hash
    of the token, so texts that share tokens land close in cosine space and unrelated
    texts land far apart -- enough for the vector retriever to rank a topically-matching
    row above an unrelated one, deterministically and without any network call.
    """
    vec = np.zeros(_FAKE_DIM, dtype=np.float64)
    tokens = text.lower().split() or [text.lower()]
    for tok in tokens:
        seed = int.from_bytes(hashlib.sha256(tok.encode()).digest()[:8], "big")
        vec += np.random.default_rng(seed).standard_normal(_FAKE_DIM)
    norm = float(np.linalg.norm(vec))
    if norm == 0.0:
        vec[0], norm = 1.0, 1.0
    return (vec / norm).astype(np.float32).tolist()


class FakeEmbeddingClient:
    """Drop-in for ``vector._embedding_client`` with no network. Mirrors only the surface
    the store and local vector-search paths touch: ``embed()``, ``embed_with_outcome()``,
    ``mode``, ``_http_url``, ``_client``."""

    mode = "fake"
    _http_url = None
    _client = None

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [fake_embed_one(t) for t in texts]

    async def embed_with_outcome(self, texts: list[str]):
        """The detailed entry point the recall path reads, derived from ``embed()``.

        A double that only offers ``embed()`` sends the recall path into an
        ``AttributeError`` rather than the branch under test, so the surface has to grow
        with the client's. Derived rather than hand-written so the two cannot disagree.
        """
        from cpersona._vendored_mcp_common.embedding_client import EmbedOutcome

        result = await self.embed(texts)
        return result, EmbedOutcome(
            attempted=True,
            ok=bool(result),
            error=None if result else "test double produced no embeddings",
        )

    #: The embedding window in tokens, special tokens included, for ``count_tokens``.
    #: None (the default) answers "unknown", which is what every non-http client
    #: answers, so a test that does not opt in sees no token report at all.
    token_window: int | None = None

    async def count_tokens(self, texts: list[str]):
        """A deterministic token report shaped like CEmbedding's ``/count_tokens``.

        Tokens are runs of up to three word characters, or one other non-space
        character, plus two special tokens -- so text without spaces (Japanese)
        still has tokens, and a prefix never tokenizes into more tokens than the
        text it was cut from. ``window_end_char`` is where the last token that fits
        ends, as the real report defines it.
        """
        import re

        from cpersona._vendored_mcp_common.embedding_client import TokenInfo

        if self.token_window is None:
            return None
        out = []
        for text in texts:
            tokens = list(re.finditer(r"\w{1,3}|[^\w\s]", text))
            count = len(tokens) + 2
            truncated = count > self.token_window
            end = tokens[self.token_window - 3].end() if truncated else len(text)
            out.append(TokenInfo(count=count, window=self.token_window, truncated=truncated, window_end_char=end))
        return out

    @staticmethod
    def pack_embedding(embedding: list[float]) -> bytes:
        """Little-endian float32 packing, byte-identical to the real client, so the
        null-embedding repair / calibration paths (which call
        ``_embedding_client.pack_embedding``) can be exercised offline."""
        import struct

        return struct.pack(f"<{len(embedding)}f", *embedding)


@pytest.fixture
def fake_embedding_client(monkeypatch):
    """Install the deterministic client as the module-level singleton for one test, so
    the store and recall paths take the real (local) vector branch offline."""
    from cpersona import vector

    client = FakeEmbeddingClient()
    monkeypatch.setattr(vector, "_embedding_client", client)
    return client


@pytest.fixture
def blocks_off(monkeypatch):
    """Both block reach gates closed.

    2.6.0 ships block reach on (docs/BLOCK_REACH_DESIGN.md §7), so a test of the
    path a deployment takes with it switched off -- or of the node and lexical
    quotation it falls back to -- has to say so rather than inherit the default."""
    from cpersona import config

    monkeypatch.setattr(config, "BLOCK_BUILD_ENABLED", False)
    monkeypatch.setattr(config, "BLOCK_RETRIEVAL_ENABLED", False)


@pytest.fixture
def no_keyword_seat(monkeypatch):
    """reconstruct's keyword seat held off.

    Since 2.6.12 a call that names no mode asks for the keyword seat as a mode does
    (bug-808), so a test of another place, the count or the budget whose fixture has a
    keyword-only row would count that seat as well. Such a test says so and holds it off;
    the seat's own behaviour is pinned in test_keyword_seats."""
    from cpersona import reconstruct

    monkeypatch.setattr(reconstruct, "MODE_KEYWORD_SEATS", 0)


@pytest.fixture(autouse=True)
def _forget_backend_identity():
    """Forget the embedding backend identity around every test.

    ``generation`` keeps what the backend reported for five minutes, process-wide. A
    test that installs a client which names itself leaves that name behind, and the
    next test's writes are then labelled with it and its ``embedding_model`` check
    judges against it -- a fact about test order, not about the test.
    """
    from cpersona import generation

    generation.reset()
    yield
    generation.reset()


@pytest.fixture(autouse=True)
def _forget_coarse_suggestion():
    """Forget which sessions heard the coarse index suggestion, around every test.

    ``coarse_notice`` says it once per session and, without a declared key, once per
    process. Left alone, the first test that triggers it silences it for every later
    test in the run -- a fact about test order, not about the test.
    """
    from cpersona import coarse_notice

    coarse_notice.reset()
    yield
    coarse_notice.reset()


@pytest.fixture(autouse=True)
def _forget_dropped_history():
    """Forget the history rows an earlier test made the server drop: the count is the
    process's, and the read API answers with it."""
    from cpersona import recall_log

    recall_log.reset_dropped_for_tests()
    yield
    recall_log.reset_dropped_for_tests()


@pytest.fixture(autouse=True)
def _clear_scope_stats_cache():
    """Empty the per-scope aggregate cache around every test.

    ``scope_stats`` invalidates on ``database.write_generation()``, which the write seam
    bumps after each commit — so production, where the seam is the only committer
    (structural Gate 1), invalidates exactly. The suite is the exception: most fixtures
    write with ``get_db()`` + ``db.commit()`` directly, and that commit is invisible to
    the counter. Left alone, one test's cached scope sizes another's quality gate: a
    file whose earlier test recalled 2 rows under an agent id made a later test's 51
    freshly inserted rows score as a corpus of 2, and its profile row was gate-blocked
    for a reason nothing in that test mentions. Order-dependent, so it appears and
    disappears with unrelated edits.

    Clearing between tests removes the cross-test half. A test that writes AROUND the
    seam and then recalls twice in one body can still read a stale count — write through
    ``do_store`` (or call ``scope_stats.clear()``) when that is the shape you need.
    """
    from cpersona import scope_stats

    scope_stats.clear()
    yield
    scope_stats.clear()


@pytest.fixture(autouse=True)
def _restore_db_path():
    """Put ``config.DB_PATH`` back after every test.

    It is process-global and several tests legitimately move it: the checkup CLI
    sets it from ``--db``, which is right for a CLI that then exits and wrong for
    one called in-process. Nothing used to notice, because the only other reader
    is the vector index -- and an index missing at the leaked path is the same
    silence as an index missing at the real one.

    ``check_file_permissions`` reads the path to find the files beside it, so a
    leak became visible as a health finding about ANOTHER test's database,
    inside whichever scenario happened to run next. Order-dependent, and it
    named the victim rather than the test that moved the path.

    Restored rather than reported, unlike the filter leak below: moving the path
    is what the CLI is supposed to do, so there is no culprit to name.
    """
    from cpersona import config

    before = config.DB_PATH
    yield
    config.DB_PATH = before


@pytest.fixture(autouse=True)
def _no_files_left_beside_the_shared_database():
    """Remove the files a test left beside ``config.DB_PATH``.

    The index files and the calibration sidecar live beside that path
    (``<db>.blocks.blockindex``, ``<db>.<table>.vecindex``,
    ``<db>.calibration.json``). Most tests point ``database.DB_PATH`` at a
    scratch database and leave ``config.DB_PATH`` on the one this file pins for
    the whole process, so what they build lands beside that shared path: 145
    tests did, 138 of them leaving a block index. The next test to read it found
    an index built from another test's database. The suite's own order hid
    that; in another order a golden scenario recorded the stale file's refusal
    reason instead of ``no_file``, and one test passed only because an earlier
    test had left a file behind (alone, it failed).

    Removed rather than reported, like the path above: building those files is
    what these tests exercise, so there is no culprit to name -- only a location
    shared by accident. Files present before the test are left alone.
    """
    from cpersona import config

    folder = os.path.dirname(config.DB_PATH) or "."
    prefix = os.path.basename(config.DB_PATH) + "."

    def beside() -> set[str]:
        try:
            return {name for name in os.listdir(folder) if name.startswith(prefix)}
        except FileNotFoundError:
            return set()

    before = beside()
    yield
    for name in beside() - before:
        try:
            os.remove(os.path.join(folder, name))
        except FileNotFoundError:
            pass


# The fixtures below query the shared write connection after a test. A call on a
# connection whose worker thread has ended, or is still running a call for an event
# loop that has closed and will end when it tries to answer, is never answered. Their
# calls are bounded: past the limit the connection is dropped and the test whose
# teardown met it is errored, rather than the run hanging until pytest-timeout and the
# next test inheriting the connection. CPERSONA_TEST_CLEANUP_SECONDS shortens the
# limit for the suite's own tests of this.
_CLEANUP_SECONDS = float(os.environ.get("CPERSONA_TEST_CLEANUP_SECONDS", "10"))


def _forget_shared_connections() -> None:
    """Drop every cached connection without awaiting it (none of them can answer)."""
    from cpersona import database

    for attr in ("_db", "_read_db", "_read_db_owner", "_bg_read_db", "_bg_read_db_owner",
                 "_side_read_db", "_side_read_db_owner"):
        setattr(database, attr, None)


def _close_shared_connections() -> None:
    """close_db(), then each connection it left, then a collection.

    close_db() closes the readers and the writer, drops rather than waits on a
    connection whose worker has ended (bug-923), and replaces the locks of a loop that
    has closed. Every connection still cached after it is then closed here directly, so
    a defect in close_db() cannot leave a connection's non-daemon worker running and
    hang the interpreter's exit (bug-124). A connection whose worker has ended is
    dropped instead, and each close is bounded for a worker that is ending but has not
    ended. Last, a collection: a dropped connection that had a write transaction open
    holds SQLite's write lock until its object is freed, and until then the next test's
    writer waits out busy_timeout and fails with "database is locked". On Python 3.12
    the dropped connection was freed only by a collection; on 3.13 it was freed without.
    """
    import asyncio
    import gc

    from cpersona import database

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            asyncio.run(asyncio.wait_for(database.close_db(), _CLEANUP_SECONDS))
        except Exception:
            pass
        for attr in ("_read_db", "_bg_read_db", "_side_read_db", "_db"):
            conn = getattr(database, attr)
            if conn is None or (attr != "_db" and conn is database._db):
                continue
            if database._serving(conn):
                try:
                    asyncio.run(asyncio.wait_for(conn.close(), _CLEANUP_SECONDS))
                except Exception:
                    pass
    # A loop is running in this thread when the branch above did not run: nothing can be
    # awaited from here, so the connections are only dropped.
    _forget_shared_connections()
    gc.collect()


def _on_shared_connection(coro):
    """Run ``coro`` against the shared connection, bounded; past the limit, drop it and error the test."""
    import asyncio
    import gc

    try:
        return asyncio.run(asyncio.wait_for(coro, _CLEANUP_SECONDS))
    except TimeoutError:
        _forget_shared_connections()
        gc.collect()
        pytest.fail(
            f"the shared write connection did not answer within {_CLEANUP_SECONDS:g}s in this "
            "test's teardown (its worker was still running a call for an event loop that had "
            "closed); it was dropped so the next test opens a new one",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _no_queued_tasks_left_in_the_shared_database():
    """Delete the background-queue rows a test left in the shared database.

    ``MemoryTaskQueue.enqueue`` persists a row in ``pending_memory_tasks`` and
    only a started queue drains it. A store with block construction on queues
    its block build, and several tests enqueue directly, so a test that never
    starts the queue leaves its rows behind, in the one database this file pins
    for the whole process, and many did. The next test to start a queue drained
    them.

    ``server.main()`` starts one. A test driving startup ran a row another test
    left (an ``update_profile`` that fails and retries) while startup made its
    own write, and the two contended for ``database._write_lock``. That lock is
    a module-level ``asyncio.Lock``, which binds to the event loop of the first
    acquire that has to wait, and every test runs on a loop of its own. The
    first parametrized case of the startup test bound it to its loop; the second
    raised "bound to a different event loop". Green alone and green in the full
    suite, red only behind the test that left the row.

    Removed rather than reported, like the files above: the rows are mostly a
    side effect of the handler paths these tests exercise, so there is no
    culprit to name. Skipped when the test never opened the shared connection,
    and when a transaction is still open on it, because committing the delete
    would also commit whatever that transaction holds.
    """
    yield
    from cpersona import database

    db = database._db
    if db is None or not database._serving(db):  # never opened, or its worker ended
        return

    async def _clear() -> None:
        # in_transaction reads the connection on this thread, not through its worker.
        # While the worker is inside a statement that calls back into Python, that read
        # can wait on the connection holding the GIL the callback needs, and neither
        # moves (seen with SQLite 3.54). One round trip first: once the worker has
        # answered it, it is idle.
        await db.execute_fetchall("SELECT 1")
        if db.in_transaction:
            return
        if await db.execute_fetchall("SELECT 1 FROM pending_memory_tasks LIMIT 1"):
            await db.execute("DELETE FROM pending_memory_tasks")
            await db.commit()

    _on_shared_connection(_clear())


@pytest.fixture(autouse=True)
def _no_leaked_mgp_log_filter():
    """Fail the test that leaves an MGP validation filter on a live log handler.

    ``install_mgp_validation_filter`` attaches to the root logger AND to each of
    its handlers. A teardown that only clears the logger side leaves the filter
    on pytest's capture handlers for the rest of the session, where it silently
    drops every later "Failed to validate request:" record — a test disabling
    other tests' assertions, in exactly the failure class the filtered code is
    about. Measured once: after the 2.5.3 follow-up test ran, the filter was
    live on _LiveLoggingNullHandler, _FileHandler and LogCaptureHandler, and a
    probe from an unrelated logger came back invisible.

    Checked here rather than as a standalone test because a standalone one can
    only fail if it happens to run after the leak, and it names the victim
    instead of the culprit. This fixture runs after every test and reports the
    one that leaked.

    It also detaches what it found, so exactly one test fails. Left in place,
    the dirty state makes every subsequent test fail too, and a wall of errors
    is read as "the suite is broken" rather than "this test leaked" — the first
    name in the list is the only one that means anything, and it is the easiest
    to miss.
    """
    yield
    leaked = [
        (handler, f)
        for handler in logging.getLogger().handlers
        for f in handler.filters
        if type(f).__name__ == "_MgpValidationFilter"
    ]
    for handler, log_filter in leaked:
        handler.removeFilter(log_filter)
    leaked = [(type(h).__name__, type(f).__name__) for h, f in leaked]
    assert not leaked, (
        f"this test left an MGP validation filter on a live handler ({leaked}); it will "
        "swallow 'Failed to validate request:' records for every test after it. Remove "
        "the filter from root.handlers as well as from the root logger in teardown."
    )


#: Objects already reported by ``_no_leaked_schema_drift`` that it could NOT repair.
#: Without this, one unrepairable leak fails every test after it and the culprit's
#: name is buried in the wall — the same reason the MGP filter above detaches what
#: it finds.
_UNREPAIRED_SCHEMA_DRIFT: set[str] = set()


@pytest.fixture(autouse=True)
def _no_leaked_schema_drift(request):
    """Fail the test that leaves the shared database's schema objects drifted.

    ``conftest`` pins ONE ``CPERSONA_DB_PATH`` for the whole process, so the
    indexes and triggers a test drops or redefines stay dropped or redefined for
    every test after it. Several tests legitimately drift them as setup — that is
    how you exercise ``check_schema_objects``, the migration's non-fatal index
    creation, and the ACL-scoped repair — and their fixtures put the ROWS back
    without putting the SCHEMA back.

    Measured 2026-09-07: two tests leaked, and the damage was invisible from
    either end. ``test_store_recall_surface.py`` asserted the dedup index was
    present, got the drifted NON-UNIQUE index of the same name, and then failed
    on ``INSERT OR IGNORE`` returning ``stored`` — under ``-k`` selection only,
    green alone and green in the full suite, naming the victim rather than the
    test that dropped the UNIQUE.

    The comparison and the repair are the production ones
    (``checks.check_schema_objects``) rather than a second implementation here:
    a private copy of the canonical DDL would drift away from the schema it is
    supposed to be pinning, silently and in the direction that reports nothing.

    An object that could not be repaired is reported once and then muted, so
    exactly one test fails for it.
    """
    yield
    from cpersona import checks, database

    db = database._db
    # Never opened, or its worker ended (the shared-state guard names that test):
    # a call on a connection with no worker waits forever.
    if db is None or not database._serving(db):
        return
    issues = _on_shared_connection(checks.check_schema_objects(db, "", fix=True))
    if not issues:
        return
    unreported = [i for i in issues if i["object"] not in _UNREPAIRED_SCHEMA_DRIFT]
    for issue in issues:
        if not issue.get("fixed"):
            _UNREPAIRED_SCHEMA_DRIFT.add(issue["object"])
    assert not unreported, (
        "this test left the shared database's schema drifted: "
        + "; ".join(
            f"{i['object']} {i['state']}"
            + ("" if i.get("fixed") else f" (repair failed: {i.get('fix_error')})")
            for i in unreported
        )
        + ". The next test to read one of these objects gets the drifted definition "
        "and fails on something unrelated. Restore the schema in this test's teardown "
        "— after its rows are deleted, since a UNIQUE index cannot be recreated over "
        "the duplicates that were seeded to block it."
    )


@pytest.fixture(scope="session", autouse=True)
def _close_singleton_db():
    """Close the cached aiosqlite connection at session end.

    ``database.get_db`` caches one connection for the whole process, and aiosqlite runs
    each connection on a NON-daemon worker thread. Left open, that thread blocks the
    interpreter's shutdown join forever -- so ``pytest`` prints its summary and then hangs
    instead of exiting, which would wedge CI past its job timeout. Closing the singleton
    stops the worker thread so the process exits cleanly.
    """
    yield
    _close_shared_connections()


# ---------------------------------------------------------------------------
# What a stuck test's event loops are waiting on.
#
# faulthandler_timeout prints every thread's stack when a test runs too long, and
# CI's test job sets it, with faulthandler_exit_on_timeout, so that a test holding
# its worker is named. For a test stuck inside an event loop, those stacks show
# only the loop waiting in select(): what each of its tasks waits on is in no
# thread's stack. So when faulthandler_timeout is set, a watch thread asks every
# running event loop, at three quarters of that time into a test, to write each of
# its tasks with the frame it is suspended in, and the state of the database
# module's connections and locks. A loop waiting in select() still runs a callback
# handed to it from another thread, so the answer comes from the stuck loop
# itself. It is written where faulthandler writes. Without faulthandler_timeout
# (a plain local run) no thread is started.
# ---------------------------------------------------------------------------

_STUCK_WATCH_SHARE = 0.75  # of faulthandler_timeout: after the 60 s timeout, before the exit


def _write_to(fd: int, text: str) -> None:
    try:
        os.write(fd, text.encode("utf-8", "replace"))
    except OSError:
        pass


def _database_state(loop) -> str:
    """The database module's connections and locks, as a stuck test left them."""
    from cpersona import database

    lines = []
    for name in ("_db", "_read_db", "_bg_read_db", "_side_read_db"):
        conn = getattr(database, name, None)
        if conn is None:
            lines.append(f"  {name}: None")
            continue
        thread = getattr(conn, "_thread", None)
        lines.append(
            f"  {name}: {id(conn):#x} serving={database._serving(conn)} "
            f"thread_alive={thread.is_alive() if thread is not None else None} "
            f"is_writer={conn is database._db}"
        )
    for name in ("_write_lock", "_init_lock", "_read_lock"):
        lock = getattr(database, name)
        lines.append(f"  {name}: locked={lock.locked()} waiters={len(getattr(lock, '_waiters', None) or ())}")
    made_for = database._lock_loop() if database._lock_loop is not None else None
    lines.append(
        f"  locks made for this loop: {made_for is loop} "
        f"(that loop closed: {made_for.is_closed() if made_for is not None else None})"
    )
    return "\n".join(lines)


def _write_loop_tasks(loop, fd: int, nodeid: str) -> None:
    """Runs on ``loop``: write its tasks and the database state."""
    import asyncio
    import io

    parts = [f"--- tasks of the event loop running {nodeid}:"]
    try:
        for task in asyncio.all_tasks(loop):
            stack = io.StringIO()
            task.print_stack(limit=25, file=stack)
            parts.append(f"{task!r}\n{stack.getvalue()}")
        parts.append("--- database state:\n" + _database_state(loop))
    except Exception as exc:  # a diagnostic must not raise into the loop it inspects
        parts.append(f"--- could not finish: {exc!r}")
    _write_to(fd, "\n".join(parts) + "\n")


class _StuckWatch:
    """A daemon thread that asks running event loops for their tasks once a test runs too long."""

    def __init__(self, after: float, fd: int) -> None:
        import threading

        self.after = after
        self.fd = fd
        self._cond = threading.Condition()
        self._item: tuple[str, float] | None = None  # (node id, when to ask)
        self._stopped = False
        self._thread = threading.Thread(target=self._run, name="cpersona-stuck-watch", daemon=True)
        self._thread.start()

    def begin(self, nodeid: str) -> None:
        import time

        with self._cond:
            self._item = (nodeid, time.monotonic() + self.after)
            self._cond.notify()

    def end(self) -> None:
        with self._cond:
            self._item = None
            self._cond.notify()

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        import time

        while True:
            with self._cond:
                while not self._stopped and (
                    self._item is None or self._item[1] > time.monotonic()
                ):
                    self._cond.wait(None if self._item is None else self._item[1] - time.monotonic())
                if self._stopped:
                    return
                nodeid = self._item[0]
                self._item = None  # once per test
            self._ask_running_loops(nodeid)

    def _ask_running_loops(self, nodeid: str) -> None:
        import asyncio
        import gc

        loops = [o for o in gc.get_objects() if isinstance(o, asyncio.AbstractEventLoop) and o.is_running()]
        _write_to(
            self.fd,
            f"\n--- {nodeid} has run {self.after:g} s; asking {len(loops)} running event loop(s) for their tasks\n",
        )
        for loop in loops:
            try:
                loop.call_soon_threadsafe(_write_loop_tasks, loop, self.fd, nodeid)
            except RuntimeError:  # closed since it was found
                pass


_STUCK_WATCH: _StuckWatch | None = None


def pytest_configure(config):
    import sys

    global _STUCK_WATCH
    timeout = float(config.getini("faulthandler_timeout") or 0.0)
    if timeout <= 0:
        return
    # The same stream faulthandler writes to (pytest's faulthandler plugin): xdist
    # replaces sys.stderr in a worker with an object that has no file descriptor.
    try:
        fileno = sys.stderr.fileno()
        if fileno == -1:
            raise AttributeError
    except (AttributeError, ValueError):
        fileno = sys.__stderr__.fileno()
    _STUCK_WATCH = _StuckWatch(timeout * _STUCK_WATCH_SHARE, os.dup(fileno))


def pytest_unconfigure(config):
    global _STUCK_WATCH
    watch, _STUCK_WATCH = _STUCK_WATCH, None
    if watch is not None:
        watch.stop()
        os.close(watch.fd)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    watch = _STUCK_WATCH
    if watch is None:
        return (yield)
    watch.begin(item.nodeid)
    try:
        return (yield)
    finally:
        watch.end()



# ---------------------------------------------------------------------------
# State a test must leave as it found it.
#
# Two kinds of shared state, handled two ways.
#
# Process caches the server itself changes as it works (the embedding health
# state, no-persist pauses, calibration values, the update check's verdict and the
# notices it has given) are reset before and after every
# test, like the scope-stats cache above: any test that recalls moves the health
# state, and asking a hundred tests to put it back would test nothing. Run in
# another order, a pause one test left made a later store answer "skipped". Each
# module's own reset is called rather than its containers cleared here, so a
# value a module adds is reset without this file having to learn its name.
#
# Everything else a test has no business leaving changed: the environment, the
# config module, the database path and flags, the task queue, the ACL
# configuration, the embedding client, the update check's transport. The fixtures above clean
# up after tests without saying who left what, which is how an order dependence
# stays hidden; this guard compares that state before and after every test and
# names the test that changed it and did not put it back. It then puts the state
# back, as CPython's own test runner does for a test that altered its
# environment, so the tests after it run against what they would have found and
# the one failure is not repeated down the run under other names. monkeypatch
# has already undone its changes when the comparison runs (it is a test's own
# fixture, torn down before the autouse ones). State the fixtures above restore
# (config.DB_PATH) is left to them.
#
# A test that leaves the shared write connection without its worker thread (its
# event loop closed while a call was in flight) is named the same way, and the
# dead connection is dropped: every later test would otherwise fail on it with
# "write connection stopped answering", far from the test that broke it. When the
# database path is put back, the connections opened on the other path are closed
# too, so the next test's writer and readers are on the same file. A test that leaves
# the write connection inside a transaction is named too, and the transaction rolled
# back, since its write lock would fail the next write from any other connection.
#
# A test module that changes the environment while it is imported is named too:
# collection imports every module before any test runs, so such a write reaches
# every test, and a later importlib.reload(config) turns it into config values.
#
# CPERSONA_TEST_LEAKS: "fail" (default) errors the test at teardown (and stops
# the run after collection for an import-time write), "warn" lists them at the
# end of the run, "off" skips the comparison. "fail" and "warn" both put the
# state back.
# ---------------------------------------------------------------------------

_LEAKS: list[tuple[str, list[str]]] = []
_MISSING = object()  # a key a snapshot does not have, which None cannot stand for


class _Same:
    """A snapshot entry compared by identity, holding the object so its id cannot be reused."""

    __slots__ = ("obj",)

    def __init__(self, obj):
        self.obj = obj

    def __eq__(self, other):
        return isinstance(other, _Same) and other.obj is self.obj

    def __repr__(self):
        return f"_Same({self.obj!r})"


def _watched_attributes() -> dict:
    """name -> (module, attribute, compared by identity) for each module value a test must put back."""
    from cpersona import acl, block_index, database, tasks, update_check, vector

    return {
        "database.DB_PATH": (database, "DB_PATH", False),
        "database.FTS_ENABLED": (database, "FTS_ENABLED", False),
        "database.SKIP_BOOT_MIGRATIONS": (database, "SKIP_BOOT_MIGRATIONS", False),
        "tasks._task_queue": (tasks, "_task_queue", True),
        "update_check._verdict": (update_check, "_verdict", False),
        "update_check._checked_at": (update_check, "_checked_at", False),
        "update_check._transport": (update_check, "_transport", True),
        "acl._active_config": (acl, "_active_config", True),
        "acl._active_ledger": (acl, "_active_ledger", True),
        "vector._embedding_client": (vector, "_embedding_client", True),
        "block_index._declined_until": (block_index, "_declined_until", False),
    }


def _snapshot_shared_state() -> tuple[dict, dict]:
    """(what to compare, what to put back) for the state a test must leave as it found it."""
    import copy

    from cpersona import config

    def copied(value):
        try:
            return copy.deepcopy(value), True
        except Exception:
            return value, False

    environ = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    view: dict = {"os.environ": dict(environ), "config": {}}
    originals: dict = {"os.environ": environ, "config": {}}
    for key in (k for k in dir(config) if k.isupper() and k != "DB_PATH"):
        value, ok = copied(getattr(config, key))
        view["config"][key] = value if ok else repr(value)
        originals["config"][key] = value
    for name, (module, attribute, by_identity) in _watched_attributes().items():
        current = getattr(module, attribute)
        if by_identity:
            view[name] = _Same(current)
            originals[name] = current
        else:
            value, ok = copied(current)
            view[name] = value if ok else repr(value)
            originals[name] = value
    return view, originals


def _what_changed(before: dict, after: dict) -> list[str]:
    changed = []
    for name, value in before.items():
        if after[name] == value:
            continue
        if isinstance(value, dict) and isinstance(after[name], dict):
            keys = sorted(
                k for k in set(value) | set(after[name]) if value.get(k, _MISSING) != after[name].get(k, _MISSING)
            )
            changed.append(f"{name}: {', '.join(keys)}")
        else:
            changed.append(name)
    return changed


def _put_back(originals: dict, before: dict, after: dict) -> bool:
    """Restore every entry that differs between the two snapshots.

    Returns whether the database path was put back: the connections a test opened on
    the path it set are still cached, and the caller closes them so that the writer
    and the readers the next test opens both follow the restored path.
    """
    from cpersona import config

    watched = _watched_attributes()
    for name, value in before.items():
        if after[name] == value:
            continue
        if name == "os.environ":
            saved = originals["os.environ"]
            for key in set(saved) | set(after["os.environ"]):
                if key not in saved:
                    os.environ.pop(key, None)
                elif os.environ.get(key) != saved[key]:
                    os.environ[key] = saved[key]
        elif name == "config":
            saved = originals["config"]
            for key in set(value) | set(after["config"]):
                if value.get(key, _MISSING) == after["config"].get(key, _MISSING):
                    continue
                if key in saved:
                    setattr(config, key, saved[key])
                elif hasattr(config, key):
                    delattr(config, key)
        else:
            module, attribute, _ = watched[name]
            setattr(module, attribute, originals[name])
    return before["database.DB_PATH"] != after["database.DB_PATH"]


def _write_connection_is_dead() -> bool:
    from cpersona import database

    return database._db is not None and not database._serving(database._db)


def _roll_back_a_transaction_left_on_the_writer() -> bool:
    """Whether the test left the shared write connection inside a transaction; if so, roll it back.

    Every test shares that connection, so a transaction left open on it carries into
    the next test, holding SQLite's write lock if anything was written. Tests on the
    same connection never notice -- the next commit there ends it -- but a write from
    any other connection waits out busy_timeout and fails with "database is locked".
    In the usual order the next test rarely writes from another connection; with the
    files spread over parallel workers, the integrity check that a health run sends
    through a reader came straight after one, and failed. The server opens these
    transactions inside database.transaction(), which ends them; the tests that left
    them had called a fix run directly, which leaves the end to its caller.
    """
    from cpersona import database

    db = database._db
    if db is None or not database._serving(db):
        return False

    async def _check() -> bool:
        # One round trip first, for the reason given in the queued-task cleanup above:
        # in_transaction is read on this thread, so the worker has to be idle.
        await db.execute_fetchall("SELECT 1")
        if not db.in_transaction:
            return False
        await db.rollback()
        return True

    return _on_shared_connection(_check())


def _reset_server_caches() -> None:
    """Put the caches the server changes as it works back to a fresh process's."""
    from cpersona import health, session, tool_surface, update_check, vector, vector_backfill

    health._reset()
    # The suite's own list, by its name: it says whose user was told that no embedding
    # model is in use, which decides whether the next recall says it.
    with contextlib.suppress(OSError):
        os.unlink(_STORES_LIST)
    session.reset_pauses_for_tests()
    vector.reset_calibration_for_tests()
    update_check._reset()
    tool_surface._reset()
    vector_backfill._reset()


@pytest.fixture(autouse=True)
def _no_shared_state_left_behind(request):
    mode = os.environ.get("CPERSONA_TEST_LEAKS", "fail").strip() or "fail"
    if mode not in ("fail", "warn", "off"):
        raise pytest.UsageError(f"CPERSONA_TEST_LEAKS={mode!r}: use 'fail', 'warn' or 'off'")
    _reset_server_caches()
    if mode == "off":
        yield
        _reset_server_caches()
        return
    before, originals = _snapshot_shared_state()
    yield
    after, _ = _snapshot_shared_state()
    changed = _what_changed(before, after)
    moved_database = bool(changed) and _put_back(originals, before, after)
    dead_writer = _write_connection_is_dead()
    left_open = not dead_writer and _roll_back_a_transaction_left_on_the_writer()
    if dead_writer or moved_database:
        _close_shared_connections()
    _reset_server_caches()
    problems = list(changed)
    if dead_writer:
        problems.append("database._db: the write connection's worker thread ended")
    if left_open:
        problems.append("database._db: left inside a transaction")
    if not problems:
        return
    if mode == "warn":
        _LEAKS.append((request.node.nodeid, problems))
        return
    messages = []
    if changed:
        messages.append(
            "this test changed shared state and did not put it back (use monkeypatch, or "
            "restore it in the test; it has been restored for the tests after it): " + "; ".join(changed)
        )
    if dead_writer:
        messages.append(
            "this test left the shared write connection without its worker thread (its event "
            "loop closed while a call was in flight); the connection was dropped so the next "
            "test opens a new one"
        )
    if left_open:
        messages.append(
            "this test left the shared write connection inside a transaction, which holds "
            "SQLite's write lock into the next test once anything was written; it has been "
            "rolled back. Write the way the server does, inside database.transaction(), or "
            "commit or roll back before the test ends"
        )
    pytest.fail(" / ".join(messages), pytrace=False)


_ENV_BEFORE_IMPORT: dict[str, dict] = {}
_ENV_WRITTEN_AT_IMPORT: list[tuple[str, list[str]]] = []


def pytest_collectstart(collector):
    if isinstance(collector, pytest.Module):
        _ENV_BEFORE_IMPORT[collector.nodeid] = dict(os.environ)


def pytest_collectreport(report):
    before = _ENV_BEFORE_IMPORT.pop(report.nodeid, None)
    if before is None:
        return
    now = dict(os.environ)
    keys = sorted(k for k in set(before) | set(now) if before.get(k) != now.get(k))
    if keys:
        _ENV_WRITTEN_AT_IMPORT.append((report.nodeid, keys))


def pytest_collection_finish(session):
    mode = os.environ.get("CPERSONA_TEST_LEAKS", "fail").strip() or "fail"
    if mode != "fail" or not _ENV_WRITTEN_AT_IMPORT:
        return
    names = "; ".join(f"{nodeid}: {', '.join(keys)}" for nodeid, keys in _ENV_WRITTEN_AT_IMPORT)
    raise pytest.UsageError(
        "these test modules change the environment when they are imported, which every "
        f"test then inherits (set it in a fixture with monkeypatch instead): {names}"
    )


def pytest_terminal_summary(terminalreporter):
    if _ENV_WRITTEN_AT_IMPORT:
        terminalreporter.section("environment written at import")
        for nodeid, keys in _ENV_WRITTEN_AT_IMPORT:
            terminalreporter.write_line(f"{nodeid}: {', '.join(keys)}")
    if not _LEAKS:
        return
    terminalreporter.section("shared state left behind")
    for nodeid, changed in _LEAKS:
        terminalreporter.write_line(f"{nodeid}: {'; '.join(changed)}")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """Run the suite in another order when CPERSONA_TEST_ORDER asks for one.

    The suite normally runs in one order only, file by file and top to bottom,
    so a test that passes only because an earlier one left the state it needs,
    or that breaks a later one, stays hidden until something changes the
    order. ``reverse`` runs every test in the opposite order, inside files as
    well as between them. ``shuffle:<seed>`` runs them in a random order that
    the seed reproduces. Unset or empty keeps the usual order.

    trylast: another plugin that reorders the items (by fixture scope or by
    marker) runs first, so the order asked for here is the one that runs.
    """
    import random

    order = os.environ.get("CPERSONA_TEST_ORDER", "").strip()
    if not order:
        return
    if order == "reverse":
        items.reverse()
    elif order.startswith("shuffle:") and order != "shuffle:":
        random.Random(order.split(":", 1)[1]).shuffle(items)
    else:
        raise pytest.UsageError(f"CPERSONA_TEST_ORDER={order!r}: use 'reverse' or 'shuffle:<seed>'")
