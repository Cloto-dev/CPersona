"""The maintenance surface can tell an unreachable embedding backend from a green run.

``docs/operations.md`` warned its readers in prose that a green ``check_health`` is not
evidence the embedding server is up: an unreachable endpoint made the dimension check skip
rather than fail, and nothing else here watched liveness. These tests pin the finding that
replaces the warning, and the two states that must NOT be reported as defects.
"""

import importlib
from pathlib import Path

import pytest
import pytest_asyncio

from cpersona import checks, config, embedding_service, findings, health, vector
from cpersona.database import get_db


@pytest_asyncio.fixture
async def db():
    conn = await get_db()
    for table in ("memories", "episodes", "profiles", "pending_memory_tasks"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    return conn


@pytest.fixture(autouse=True)
def reset_health_state():
    health._reset()
    yield
    health._reset()


class _Backend:
    """Answers or does not, the way the real client answers or does not."""

    EVIDENCE = "mode=http / POST http://127.0.0.1:8401/embed failed: ConnectError: connection refused"

    def __init__(self, *, up=True, cached=False):
        self.up = up
        # bug-248: the real client answers a repeated single-text embed from its TTL LRU
        # cache with attempted=False — the same vector, without a request leaving the
        # process. Nothing about `up` is observed on that path, which is the point.
        self.cached = cached
        self.calls = 0

    async def embed(self, texts):
        result, _ = await self.embed_with_outcome(texts)
        return result

    async def embed_with_outcome(self, texts):
        from cpersona._vendored_mcp_common.embedding_client import EmbedOutcome

        self.calls += 1
        if self.cached:
            return [[0.1, 0.2, 0.3] for _ in texts], EmbedOutcome(attempted=False, ok=True)
        if not self.up:
            return None, EmbedOutcome(attempted=True, ok=False, error=self.EVIDENCE)
        return [[0.1, 0.2, 0.3] for _ in texts], EmbedOutcome(attempted=True, ok=True)


def _only(issues):
    assert len(issues) == 1, issues
    return issues[0]


@pytest.mark.asyncio
async def test_a_configured_backend_that_did_not_answer_is_reported_with_its_evidence(
    db, monkeypatch
):
    """The state operations.md said had no red check."""
    monkeypatch.setattr(vector, "_embedding_client", _Backend(up=False))
    health.observe_failure(_Backend.EVIDENCE)

    issues = await checks.check_embedding_backend(
        db, "", fix=True, embedding_cache={"expected_dim": None}
    )

    issue = _only(issues)
    assert issue["type"] == "embedding_backend_unreachable"
    assert issue["severity"] == "warn"
    assert issue["evidence"] == _Backend.EVIDENCE


@pytest.mark.asyncio
async def test_an_answering_backend_produces_no_finding(db, monkeypatch):
    monkeypatch.setattr(vector, "_embedding_client", _Backend(up=True))

    issues = await checks.check_embedding_backend(
        db, "", fix=True, embedding_cache={"expected_dim": 3, "dim_probe_reached_backend": True}
    )

    assert issues == []


@pytest.mark.asyncio
async def test_a_run_that_did_not_probe_says_so_rather_than_implying_health(db, monkeypatch):
    """fix=False makes no network call, so the honest answer is 'not tested'.

    Reporting nothing here would rebuild the silence this check exists to remove: the
    caller could not tell a backend that answered from one nobody asked.
    """
    monkeypatch.setattr(vector, "_embedding_client", _Backend(up=True))

    issues = await checks.check_embedding_backend(db, "", fix=False)

    issue = _only(issues)
    assert issue["type"] == "embedding_backend_not_probed"
    assert issue.get("severity", "info") == "info"


@pytest.mark.asyncio
async def test_an_unprobed_run_still_reports_a_fault_a_recall_already_latched(db, monkeypatch):
    """Nothing was probed, but a recall's own embed already answered the question."""
    monkeypatch.setattr(vector, "_embedding_client", _Backend(up=False))
    for _ in range(health.FAULT_PROMOTE_THRESHOLD):
        health.observe_failure(_Backend.EVIDENCE)

    issues = await checks.check_embedding_backend(db, "", fix=False)

    assert _only(issues)["type"] == "embedding_backend_unreachable"


@pytest.mark.asyncio
async def test_no_backend_configured_is_not_a_finding(db, monkeypatch):
    """A decision, not an omission — see the runner's docstring.

    It is the one state that cannot be mistaken for "the server is up", it is permanent,
    and a finding that can never be resolved is what teaches an operator to skim.
    """
    monkeypatch.setattr(vector, "_embedding_client", None)

    assert await checks.check_embedding_backend(db, "", fix=True, embedding_cache={}) == []
    assert await checks.check_embedding_backend(db, "", fix=False) == []


@pytest.mark.asyncio
async def test_the_dimension_probe_reports_a_dead_backend(monkeypatch):
    """The probe is the only network call the unlocked phase makes when no row needs
    re-embedding, so a fully-embedded database and a dead backend used to be silent
    together."""
    client = _Backend(up=False)
    monkeypatch.setattr(vector, "_embedding_client", client)

    assert await checks.probe_embedding_dim() == (None, True)
    assert client.calls == 1
    assert health.observed_state()["evidence"] == _Backend.EVIDENCE


@pytest.mark.asyncio
async def test_the_dimension_probe_does_not_re_arm_health_on_success(monkeypatch):
    """Same asymmetry as the prefetch: failures are reported, recovery is not."""
    monkeypatch.setattr(vector, "_embedding_client", _Backend(up=True))
    health.observe_failure("a recall's embed failed")

    assert await checks.probe_embedding_dim() == (3, True)

    health.observe_failure("the next recall's embed failed too")
    assert health.is_faulted(), "a maintenance probe must not reset the failure counter"


def test_reading_the_state_does_not_consume_the_advisory():
    """``observed_state`` exists because ``maybe_advisory`` decides something.

    Reading through the advisory would spend a user's one full runbook on a maintenance
    surface they never saw; the next real recall would get the short reminder for a
    message it never received — the defect the session-scoped suppression was built for.
    """
    for _ in range(health.FAULT_PROMOTE_THRESHOLD):
        health.observe_failure("backend down")

    health.observed_state()
    health.observed_state()

    assert health.maybe_advisory()["runbook"] == health.FAULT_RUNBOOK_FULL.format(
        evidence="backend down"
    )


def test_unreachable_is_mapped_to_warn_in_the_static_severity_map():
    """A stamped severity that the map does not know is reported as info (the fallback),
    which would make a dead backend look like an observation."""
    assert findings.severity_for_kind("embedding_backend_unreachable") == "warn"
    assert (
        findings.finding_kind(
            {"check": "embedding_backend", "type": "embedding_backend_unreachable", "severity": "warn"}
        )
        == "embedding_backend_unreachable"
    )
    assert (
        findings.finding_kind(
            {"check": "embedding_backend", "type": "embedding_backend_not_probed", "severity": "info"}
        )
        == "embedding_backend"
    )


# --- bug-248: a value from the embedding cache is not an observation of the backend -----


@pytest.mark.asyncio
async def test_a_dimension_answered_from_cache_is_not_reported_as_connected(db, monkeypatch):
    """The check built to remove this silence used to be answered by it.

    The probe embeds the constant ``"test"``, which makes it the most cache-warm key in
    the process. A cached vector carries the right dimension without a request leaving
    the process, so ``expected_dim`` came back on a run that never reached the endpoint —
    and a dead backend was reported as connected.
    """
    monkeypatch.setattr(vector, "_embedding_client", _Backend(up=False))

    issues = await checks.check_embedding_backend(
        db,
        "",
        fix=True,
        embedding_cache={"expected_dim": 3, "dim_probe_reached_backend": False},
    )

    issue = _only(issues)
    assert issue["type"] == "embedding_backend_not_probed"
    assert issue["reason"] == "served_from_cache"
    assert "cache" in issue["hint"]


@pytest.mark.asyncio
async def test_the_two_ways_liveness_goes_untested_are_told_apart(db, monkeypatch):
    """Both are ``not_probed``; an operator still has to know which one happened.

    ``fix=False`` is a choice the caller made and can undo by passing ``fix=true``. A
    cache hit is not — the same call has to be made again after the entry expires.
    """
    monkeypatch.setattr(vector, "_embedding_client", _Backend(up=True))

    unprobed = _only(await checks.check_embedding_backend(db, "", fix=False))

    assert unprobed["reason"] == "no_probe_on_this_run"


@pytest.mark.asyncio
async def test_the_probe_reports_a_cache_hit_as_not_having_reached_the_backend(monkeypatch):
    """The dimension is still returned — a cached vector has the right length, which is
    all check_embedding_dimension needs. Only the second value carries the liveness."""
    monkeypatch.setattr(vector, "_embedding_client", _Backend(cached=True))

    assert await checks.probe_embedding_dim() == (3, False)


@pytest.mark.asyncio
async def test_a_cache_hit_does_not_clear_a_fault_a_recall_latched(db, monkeypatch):
    """``probe_embedding_dim`` never re-arms, but the value it hands on must not either.

    A latched fault outranks a cached dimension: the run reports ``unreachable``, not the
    ``not_probed`` the cache hit alone would have produced.
    """
    monkeypatch.setattr(vector, "_embedding_client", _Backend(cached=True))
    for _ in range(health.FAULT_PROMOTE_THRESHOLD):
        health.observe_failure(_Backend.EVIDENCE)

    dim, reached = await checks.probe_embedding_dim()
    assert (dim, reached) == (3, False)
    assert health.is_faulted(), "a cache hit must not clear a latched fault"

    issue = _only(
        await checks.check_embedding_backend(
            db, "", fix=True, embedding_cache={"expected_dim": dim, "dim_probe_reached_backend": reached}
        )
    )
    assert issue["type"] == "embedding_backend_unreachable"


# --- A server on another machine, reached over plain http --------------------------------


@pytest.fixture
def server_at(monkeypatch):
    def at(mode, url, key=""):
        monkeypatch.setattr(config, "EMBEDDING_MODE", mode)
        monkeypatch.setattr(config, "EMBEDDING_URL", url if mode == "http" else "")
        monkeypatch.setattr(config, "EMBEDDING_API_URL", url if mode == "api" else "https://api.openai.com/v1/embeddings")
        monkeypatch.setattr(config, "EMBEDDING_API_KEY", key)
        monkeypatch.setattr(config, "VECTOR_SEARCH_MODE", "local")
        monkeypatch.setattr(vector, "_embedding_client", _Backend(up=True))

    return at


@pytest.mark.parametrize(
    "url, elsewhere",
    [
        ("http://127.0.0.1:8401/embed", False),
        ("http://127.8.9.1/embed", False),
        ("http://LOCALHOST:8401/embed", False),
        ("http://[::1]:8401/embed", False),
        ("http://[::ffff:127.0.0.1]/embed", False),
        ("https://localhost/embed", False),
        ("http://localhost.:8401/embed", False),
        # Other spellings of a loopback address that a connection takes.
        ("http://127.1:8401/embed", False),
        ("http://0x7f000001/embed", False),
        ("http://10.1/embed", True),
        # What a server that listens on every address reports as its own.
        ("http://0.0.0.0:8401/embed", False),
        ("http://[::]:8401/embed", False),
        ("http://10.0.0.7:8401/embed", True),
        ("http://[fd00::7]/embed", True),
        ("http://embed.example/embed", True),
        ("https://embed.example/embed", True),
        # The client sends nothing by a scheme that is not HTTP's.
        ("ftp://embed.example/embed", True),
        # Names that only look like this machine's.
        ("http://localhost.example/embed", True),
        ("http://127.0.0.1.example/embed", True),
        ("http://localhost@embed.example/embed", True),
    ],
)
@pytest.mark.parametrize("mode", ["http", "api"])
def test_which_servers_are_on_another_machine(server_at, mode, url, elsewhere):
    server_at(mode, url)
    assert embedding_service.remote() is elsewhere
    assert bool(embedding_service.unencrypted()) is (elsewhere and url.startswith("http:"))


def test_no_embeddings_are_computed_on_neither_side(server_at, monkeypatch):
    server_at("http", "")
    assert embedding_service.remote() is None and embedding_service.unencrypted() is None
    server_at("http", "http://embed.example:port/embed")
    assert embedding_service.remote() is None and embedding_service.unencrypted() is None
    server_at("http", "http://embed.example/embed")
    monkeypatch.setattr(vector, "_embedding_client", None)
    assert embedding_service.remote() is None


@pytest.mark.parametrize("key", ["", "KEY1"])
@pytest.mark.parametrize("mode, setting", [("http", "CPERSONA_EMBEDDING_URL"), ("api", "CPERSONA_EMBEDDING_API_URL")])
def test_what_goes_unencrypted_is_named_and_the_key_is_not_shown(server_at, mode, setting, key):
    server_at(mode, "http://embed.example/embed", key)
    said = embedding_service.unencrypted()
    assert f"{setting} is an http URL" in said
    assert ("and the embedding key" in said) is bool(key)
    assert "KEY1" not in said and "embed.example" not in said


@pytest.mark.parametrize(
    "mode, search, index, named",
    [
        ("api", "remote", "http://index.example/embed", True),
        ("api", "remote", "https://index.example/embed", False),
        ("api", "remote", "http://127.0.0.1:8401/embed", False),
        # No index route is beside this one, so nothing is sent there.
        ("api", "remote", "http://index.example/v1", False),
        ("api", "local", "http://index.example/embed", False),
        ("none", "remote", "http://index.example/embed", False),
    ],
)
def test_a_remote_index_of_the_api_mode_is_sent_the_texts_too(server_at, monkeypatch, mode, search, index, named):
    server_at(mode, "https://api.example/v1", "KEY1")
    monkeypatch.setattr(config, "VECTOR_SEARCH_MODE", search)
    monkeypatch.setattr(config, "EMBEDDING_URL", index)
    said = embedding_service.unencrypted()
    assert bool(said) is named
    if named:
        # The key goes to the endpoint alone, over https.
        assert "CPERSONA_EMBEDDING_URL is an http URL" in said and "key" not in said
        monkeypatch.setattr(config, "EMBEDDING_API_URL", "http://api.example/v1")
        both = embedding_service.unencrypted()
        assert "CPERSONA_EMBEDDING_API_URL and CPERSONA_EMBEDDING_URL are http URLs" in both
        assert "and the embedding key" in both


@pytest.mark.parametrize(
    "settings, named",
    [
        ({"MODE": "http", "URL": "http://embed.example/embed"}, "CPERSONA_EMBEDDING_URL is an http URL"),
        ({"MODE": "api", "API_URL": "http://api.example/v1"}, "CPERSONA_EMBEDDING_API_URL is an http URL"),
        (
            {"MODE": "api", "API_URL": "http://api.example/v1", "URL": "http://index.example/embed"},
            "CPERSONA_EMBEDDING_API_URL and CPERSONA_EMBEDDING_URL are http URLs",
        ),
    ],
)
def test_the_settings_of_the_environment_are_told_apart(monkeypatch, settings, named):
    """Read as the server reads them, and not put into the module by the test."""
    try:
        with monkeypatch.context() as env:
            for name in ("URL", "API_URL"):
                env.delenv(f"CPERSONA_EMBEDDING_{name}", raising=False)
            env.delenv("EMBEDDING_HTTP_URL", raising=False)
            env.delenv("EMBEDDING_API_URL", raising=False)
            for name, value in {**settings, "API_KEY": "KEY1"}.items():
                env.setenv(f"CPERSONA_EMBEDDING_{name}", value)
            env.setenv("CPERSONA_VECTOR_SEARCH_MODE", "remote")
            env.setattr(vector, "_embedding_client", _Backend(up=True))
            importlib.reload(config)
            assert embedding_service.remote() is True
            said = embedding_service.unencrypted()
    finally:
        importlib.reload(config)
    assert said.endswith(f": {named}") and "and the embedding key" in said


def test_the_repair_guide_does_not_take_plain_http_for_a_server_that_is_down():
    """The finding stands beside a server that works, so a guide that waits for no
    finding of this check never ends."""
    path = Path(__file__).parent.parent / "plugin/skills/cpersona-setup/references/embedding-backend-repair.md"
    guide = " ".join(path.read_text(encoding="utf-8").split())
    assert "No finding means it answered" not in guide and "no `embedding_backend` finding" not in guide
    step = guide.partition("4. **`check_health(agent_id, fix=true)`**")[2].partition("## 6.")[0]
    for kind in ("unreachable", "misconfigured", "unencrypted"):
        assert f"`embedding_backend_{kind}`" in step


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fix, cache, beside",
    [
        (True, {"expected_dim": 3, "dim_probe_reached_backend": True}, []),
        (True, {"expected_dim": None}, ["embedding_backend_unreachable"]),
        (False, None, ["embedding_backend_not_probed"]),
    ],
)
async def test_plain_http_to_another_machine_is_a_finding_in_every_state(db, server_at, fix, cache, beside):
    server_at("http", "https://embed.example/embed", "KEY1")
    found = await checks.check_embedding_backend(db, "an-agent", fix, cache)
    assert [i["type"] for i in found] == beside
    server_at("http", "http://embed.example/embed", "KEY1")
    first, *others = await checks.check_embedding_backend(db, "an-agent", fix, cache)
    assert [i["type"] for i in others] == beside
    assert (first["type"], first["severity"]) == ("embedding_backend_unencrypted", "warn")
    assert first["detail"] == embedding_service.unencrypted()
    assert "embed.example" not in str(first) and "KEY1" not in str(first)
    kind = findings.finding_kind({**first, "check": "embedding_backend"})
    assert (kind, findings.severity_for_kind(kind)) == ("embedding_backend_unencrypted", "warn")
