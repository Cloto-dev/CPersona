"""Using the embedding service of this user, with nothing to set.

A CEmbedding process run with ``EMBEDDING_TRANSPORT=resident`` serves every client of
one user. It keeps its record in ``~/.cembedding``, stops after half an hour without
a request, and never downloads a model. CPersona uses it when :func:`missing` finds
nothing missing:

- no embedding mode and no embedding URL is configured. A written mode is the user's
  own choice of backend and is used as it says. A URL without a mode is a choice of
  another server that is not complete: neither is used, and :func:`state` says so;
- the user agreed to the model and its files are there (``cpersona embedding
  install``, cpersona/embedding_model.py);
- the ``cembedding`` package, in a version that has the service, is installed in the
  environment CPersona runs in.

It is found, and started when none runs, in the background
(_vendored_mcp_common/resident_client.py): as this process starts, and whenever a
request finds no service to go to. No store and no recall waits for it. Until it
answers, a record is stored without its vector, which the background fill writes
later (cpersona/vector_backfill.py), and a recall ranks by keyword.

The user can keep it stopped (:func:`hold`, ``cpersona embedding hold``) until they start
it again (:func:`start`): ``~/.cembedding/service.hold``, whose presence alone is the
state, as with the hold of a store's service (cpersona/service.py). While it is there no
process looks for the service, and nothing that goes without a vector for it counts as a
failure. The service itself exits when it finds the hold as it starts, for a client of an
earlier version, which does not know it.

There is one answer to whether vectors are in use, and it is the installed embedding
client. :func:`local_client` decides whether the client is this service's, for every
process that builds one (``vector.build_embedding_client``), and :func:`mode` names
the mode that client works in.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

import httpx

from cpersona import config, embedding_model, generation, service
from cpersona._vendored_mcp_common import fileperms, resident, resident_client, service_proof
from cpersona._vendored_mcp_common.embedding_client import EmbeddingClient, _sibling_route, elsewhere
from cpersona._vendored_mcp_common.resident_client import Unavailable

#: The mode of an installed client of this service (:func:`mode`). It is never
#: written in a configuration.
LOCAL = "local"
#: The version of the service's REST contract this client speaks: the record's ``api``.
API_VERSION = 1
#: The name of the service in a message, and in the URL a failed request reports. The
#: transport replaces the host with the port the service's record names.
LABEL = "the local embedding service"
URL = "http://local-embedding-service/embed"
#: Why a configured server is not used when no mode says how to ask it.
URL_WITHOUT_MODE = (
    "the URL of an embedding server is configured and no embedding mode, so the server is not used; set "
    "CPERSONA_EMBEDDING_MODE to `http` (or to `api` for an OpenAI-compatible endpoint), or remove the URL "
    "and CPersona can run a server itself"
)
#: How long the service may take to say which model it runs. It reads the whole model
#: file for that, once per process.
IDENTITY_SECS = 60.0
#: How often a process with nothing configured looks whether the user agreed to the
#: model meanwhile, so that the agreement needs no restart; and how often one with work
#: left over looks whether the user started the service again.
AGREEMENT_CHECK_SECS = 5.0
#: Why the service is not used while the user keeps it stopped.
HELD = "the user stopped it, and it stays stopped until they start it again (`cpersona embedding start`)"
#: How long :func:`hold` waits for the service to stop. It finishes the requests it is
#: running first, for up to a minute, and can be asked only once it has read its model.
STOP_WAIT_SECS = 120.0

#: The environment the service is started with: these names of this process's, and
#: :func:`_settings`. One process serves every client of the user, so what the client
#: that happened to start it was launched with (a proxy, a GPU choice, another data
#: directory) must not decide how it serves the others. ``SYSTEMROOT`` is needed for
#: sockets on Windows, and the home directory is where both sides look for the files.
PASSED = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "USERNAME",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "TEMP",
    "TMP",
)


def missing() -> str | None:
    """What keeps CPersona from using the local embedding service, for a user to read;
    None when nothing does. For a process whose configuration names no backend."""
    if config.VECTOR_SEARCH_MODE == "remote":
        return "CPERSONA_VECTOR_SEARCH_MODE=remote searches an embedding server of your own, and none is configured"
    state = embedding_model.status()["state"]
    if state == "absent":
        return "the embedding model is not installed; `cpersona embedding install` asks before it fetches it"
    if state != "ready":
        return f"the embedding model is {state}; `cpersona embedding install` fetches what is missing"
    return embedding_model.package_missing()


def none_chosen() -> bool:
    """Whether searching without a model is what the user chose, or they have not chosen
    one yet: the configuration says ``none``, or it names nothing and no model was agreed
    to. Not where a model or a server was chosen and something keeps it from being used."""
    if config.EMBEDDING_CONFIGURED:
        return config.EMBEDDING_MODE_CONFIGURED and config.EMBEDDING_MODE == "none"
    # An agreement that cannot be read is one all the same.
    agreed = embedding_model.status()["state"] != "absent" or os.path.exists(embedding_model.record_path())
    return config.VECTOR_SEARCH_MODE != "remote" and not agreed


def _path(suffix: str) -> str:
    return os.path.join(os.path.expanduser(embedding_model.DEFAULT_DIR), f"service{suffix}")


def is_held() -> bool:
    """Whether the user keeps the service stopped (:func:`hold`)."""
    return resident.is_held(_path(service.HOLD_SUFFIX))


def refused() -> str | None:
    """Why the service must be neither used nor started now, for a user to read; None
    when it may be."""
    return missing() or (HELD if is_held() else None)


def _settings() -> dict[str, str]:
    """What the service is told, beside :data:`PASSED`."""
    settings = {
        "EMBEDDING_TRANSPORT": "resident",
        "EMBEDDING_PROVIDER": "onnx_bge_m3",
        "ONNX_MODEL_DIR": embedding_model.model_dir(),
        # Each store keeps its own vectors; an index here would be a second copy.
        "EMBEDDING_INDEX_ENABLED": "false",
        "PYTHONSAFEPATH": "1",
        # ONNX Runtime sends usage data to Microsoft unless told not to.
        "ORT_DISABLE_TELEMETRY": "1",
    }
    if os.name == "nt":
        settings["PYTHONUTF8"] = "1"
    return settings


def _argv() -> list[str]:
    """The command the service runs. Tests replace it with a stand-in."""
    return [sys.executable, "-P", "-m", "cembedding"]


def log_path() -> str:
    """Where the output of a service CPersona starts goes."""
    return _path(".log")


class _Started:
    """A service this process started, and what it said if it ended."""

    def __init__(self, child, log: str, start: int):
        self._child, self._log, self._from = child, log, start

    def alive(self) -> bool:
        return self._child.alive()

    def why(self) -> str:
        """The last error it logged since it was started, or else its last line."""
        try:
            with open(self._log, "rb") as fh:
                fh.seek(self._from)
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            text = ""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        said = next((line.partition("ERROR:")[2].strip() for line in reversed(lines) if "ERROR:" in line), "")
        said = said or (lines[-1] if lines else "it said nothing")
        # Before the cut, which could leave part of the home directory's path.
        said = resident_client.without_home(said)[:300]
        return f"it ended as it started: {said} (log: {embedding_model.DEFAULT_DIR}/service.log)"


def _start() -> _Started:
    log = log_path()
    directory = os.path.dirname(log)
    fileperms.makedirs_private(directory)
    env = {name: os.environ[name] for name in PASSED if name in os.environ} | _settings()
    try:
        size = os.path.getsize(log)
    except OSError:
        size = 0
    if size > service.LOG_MAX_BYTES:  # launch() starts it afresh
        size = 0
    try:
        return _Started(service.launch(_argv(), directory, env, log), log, size)
    except (OSError, service.ServiceError) as e:
        raise Unavailable(f"it could not be started: {e}") from None


def _accept(record: dict) -> bool:
    """Whether the service ``record`` names is one to use.

    It speaks this client's version of the REST contract and runs the model the user
    agreed to. Its own version is not asked: a service that is older or newer than the
    package here serves as well, and stopping it would take it from its other clients.
    """
    if record.get("api") != API_VERSION:
        raise Unavailable(
            f"the one that is running (cembedding {record.get('version')}) speaks version {record.get('api')} of its "
            f"interface and this CPersona speaks version {API_VERSION}; update the older of the two"
        )
    url = f"http://127.0.0.1:{record['port']}/capabilities"
    timeout = httpx.Timeout(IDENTITY_SECS, connect=resident_client.CONNECT_SECS)
    try:
        response = service_proof.request("GET", url, record["token"], timeout=timeout)
    except httpx.HTTPError:
        return False
    if response.status_code != 200:  # 503 from one that is stopping
        return False
    agreed = {f.name: f.sha256 for f in embedding_model.FILES}
    try:
        digests = response.json()["identity"]["digests"]
        runs = (digests.get("graph"), digests.get("tokenizer"))
    except (ValueError, KeyError, TypeError, AttributeError):
        runs = None  # it could not say
    if runs != (agreed["model.onnx"], agreed["tokenizer.json"]):
        raise Unavailable(
            "the one that is running does not run the model that was agreed to; it stops once nothing has used it "
            "for half an hour. If the model's files changed, `cpersona embedding status --verify` says so"
        )
    return True


def _finder(**parts) -> resident_client.Finder:
    directory = os.path.expanduser(embedding_model.DEFAULT_DIR)
    return resident_client.Finder(
        directory, "service", label=LABEL, start=_start, accept=_accept, refuse=refused, **parts
    )


def hold() -> bool:
    """Stop the service and keep it stopped until :func:`start`; return whether a running
    one was asked to stop. Raises ``service.ServiceError`` when it has not stopped within
    :data:`STOP_WAIT_SECS`, or was started again meanwhile.

    The hold is written first, so that whatever starts one now finds it. Unlike the hold
    of a store, which keeps its start lock until the service has stopped, this takes that
    lock only for each question whether one runs: this service takes it too as it stops,
    and would wait for this command to let go of it.
    """
    fileperms.makedirs_private(os.path.dirname(_path("")))
    resident.write_record(_path(service.HOLD_SUFFIX), {"held_at": time.time()})

    def runs() -> bool:
        with resident.start_lock(_path(".lock"), 2 * resident_client.START_SECS):
            if not is_held():
                raise service.ServiceError(f"{LABEL} was started again while it was being stopped")
            return resident.liveness_held(_path(".alive"))

    if not runs():
        return False
    # Counted from here: the first question may have waited for another client's look.
    deadline = time.monotonic() + STOP_WAIT_SECS
    asked, ended = service.stop_and_wait(runs, lambda: resident.load_record(_path(".json")), deadline)
    if not ended:
        raise service.ServiceError(
            f"{LABEL} is kept stopped, but the one that runs (it holds {_path('.alive')}) has not stopped within "
            f"{STOP_WAIT_SECS:g} seconds. No client of this version uses it or starts another; if it never stops, "
            f"{service.how_to_end(_path('.alive'))}."
        )
    return asked


def start() -> str | None:
    """Lift the hold, if there is one, and find the service or start it; None once it
    answers, else why it does not. The hold is lifted in either case."""
    service.remove_hold(_path(service.HOLD_SUFFIX))
    return find()


def find() -> str | None:
    """Find the service or start it, on this thread; None once it answers, else why it
    does not."""
    finder = _finder(backoff=(0.0,))
    if finder.find() and finder.refused() is None:
        return None
    return finder.state()[1] or "it was stopped again meanwhile"


class LocalClient(EmbeddingClient):
    """The embedding client of the local embedding service."""

    def __init__(self, backoff, **settings):
        self.finder = _finder(backoff=backoff, on_found=self._found)
        self._answers = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        transport = resident_client.ResidentTransport(self.finder)
        super().__init__(mode="http", http_url=URL, transport=transport, **settings)

    async def initialize(self) -> None:
        self._loop = asyncio.get_running_loop()
        await super().initialize()

    async def embed_with_outcome(self, texts, *, input_type: str | None = None):
        # A request that went without a vector because the user keeps the service stopped
        # says nothing about the service, which may go on running (it had not stopped when
        # they started it again): kept, it would be reported as a failure from then on.
        # Asked before as well, as the hold may be lifted while the request is out.
        refused = self.finder.refused()
        result, outcome = await super().embed_with_outcome(texts, input_type=input_type)
        if self.last_outcome is outcome and not outcome.ok and (refused or self.finder.refused()):
            self.last_outcome = None
        return result, outcome

    async def answers(self) -> None:
        """Wait until the service has been found for the first time."""
        await self._answers.wait()

    def _found(self) -> None:
        # Called on the thread that looked.
        try:
            self._loop.call_soon_threadsafe(self._answering)
        except RuntimeError:
            pass  # the loop has closed: this process is stopping

    def _answering(self) -> None:
        self._answers.set()
        # A record stored while the service was starting asked what the backend is and
        # was told nothing; ask again, or the next vectors would not carry its name.
        if generation.fingerprint() is None:
            generation.reset()
        if self.finder.state()[0] == "failed":
            return  # finding this one does not end what the ones before it did
        # What failed so far failed for want of this service.
        self.last_outcome = None
        # Imported here: it imports this module.
        from cpersona import health

        health.observe_new_backend()


def local_client(**settings) -> LocalClient | None:
    """The client of the local embedding service, not yet initialised, or None when the
    configuration names a backend or none (``config.EMBEDDING_CONFIGURED``), or
    something is :func:`missing`."""
    if config.EMBEDDING_CONFIGURED or missing() is not None:
        return None
    # Imported here: it imports vector, which imports this module. The waits are the
    # vector fill's own, so that a service that does not start is tried, and asked
    # for, at one pace.
    from cpersona.vector_backfill import BACKOFF_SECS

    return LocalClient(BACKOFF_SECS, **settings)


def _installed():
    from cpersona import vector

    return vector._embedding_client


def mode() -> str:
    """The embedding mode in use: :data:`LOCAL` while the installed client is the local
    embedding service's, else the configured one."""
    return LOCAL if isinstance(_installed(), LocalClient) else config.EMBEDDING_MODE


def model() -> str | None:
    """The name of the model in use, for a person to read, or None where none is or
    this process does not know it: a configured server is not asked for it here, so it
    may be named only once it has been used."""
    client = _installed()
    if client is None:
        return None
    return embedding_model.MODEL if isinstance(client, LocalClient) else generation.trace_model() or None


def remote() -> bool | None:
    """Whether the embeddings are computed on another machine: False on this one (the
    local embedding service's included), None where none are computed."""
    client = _installed()
    if client is None:
        return None
    if isinstance(client, LocalClient):
        return False
    return elsewhere(config.EMBEDDING_API_URL if config.EMBEDDING_MODE == "api" else config.EMBEDDING_URL)


def unencrypted() -> str | None:
    """What a configured server on another machine is sent unencrypted, for a user to
    read, or None. It names the settings and not the hosts, since it is told to callers
    who may read one agent only (``check_health``)."""
    keyed = "CPERSONA_EMBEDDING_API_URL" if config.EMBEDDING_MODE == "api" else "CPERSONA_EMBEDDING_URL"
    asked = {}
    if config.EMBEDDING_MODE == "api":
        asked["CPERSONA_EMBEDDING_API_URL"] = config.EMBEDDING_API_URL
        # A remote vector index is sent the same texts, on the routes beside the other
        # URL. The key is not sent there.
        if config.VECTOR_SEARCH_MODE == "remote" and _sibling_route(config.EMBEDDING_URL, "index"):
            asked["CPERSONA_EMBEDDING_URL"] = config.EMBEDDING_URL
    elif config.EMBEDDING_MODE == "http":
        asked["CPERSONA_EMBEDDING_URL"] = config.EMBEDDING_URL
    in_clear = [name for name, url in asked.items() if elsewhere(url) and httpx.URL(url).scheme == "http"]
    if not in_clear:
        return None
    key = config.EMBEDDING_API_KEY and keyed in in_clear
    what = "the text of memories and searches" + (" and the embedding key go" if key else " goes")
    which = " and ".join(in_clear) + (" is an http URL" if len(in_clear) == 1 else " are http URLs")
    return f"{what} to an embedding server on another machine without encryption: {which}"


def held() -> bool:
    """Whether this process would use the local embedding service and the user keeps it
    stopped."""
    client = _installed()
    return isinstance(client, LocalClient) and client.finder.refused() == HELD


async def started_again() -> None:
    """Return once the user no longer keeps the service stopped and this process has found
    it. One that does not start is looked for at the finder's own pace."""
    while isinstance(client := _installed(), LocalClient) and client.finder.endpoint() is None:
        client.finder.seek()  # which does nothing while the service is held
        while client.finder.looking():
            await asyncio.sleep(0.2)
        if client.finder.endpoint() is None:
            await asyncio.sleep(AGREEMENT_CHECK_SECS)


def started_elsewhere() -> bool:
    """Whether another process has started the local embedding service since this one
    last looked: another client, or the user, whose hold and start may both lie between
    two looks for a hold."""
    client = _installed()
    return isinstance(client, LocalClient) and client.finder.unseen()


def starting() -> bool:
    """Whether the local embedding service is in use and being found or started now,
    with no failure before that which still stands."""
    client = _installed()
    return isinstance(client, LocalClient) and client.finder.state()[0] == "starting"


def state() -> dict:
    """Whether vectors are in use now, for ``GET /api/v1/state``.

    ``mode`` is :func:`mode`, and ``state`` one of: ``in_use``; ``starting``; ``idle``
    (the service stopped when nothing used it, and the next request starts it); ``held``
    (the user keeps it stopped, :func:`hold`);
    ``failed``, also while it is tried again; ``not_set_up`` (nothing is configured, and
    something is missing for the local service); ``off`` (the configuration says none, or
    names a server and no mode); ``unknown`` (a configured backend that this process has
    not asked yet).
    ``reason`` says why for ``failed``, ``not_set_up`` and a server without a mode, and
    is None otherwise.
    """
    client = _installed()
    outcome = getattr(client, "last_outcome", None)
    if client is None and config.EMBEDDING_CONFIGURED:
        found, reason = "off", None if config.EMBEDDING_MODE_CONFIGURED else URL_WITHOUT_MODE
    elif client is None:
        reason = missing()
        # Nothing missing and no client: the user agreed a moment ago (AGREEMENT_CHECK_SECS).
        found = "not_set_up" if reason else "held" if is_held() else "starting"
    elif isinstance(client, LocalClient):
        found, reason = client.finder.state()
        if found == "refused":
            found, reason = ("held", None) if reason == HELD else ("not_set_up", reason)
    else:
        found, reason = "in_use" if outcome else "unknown", None
    if found == "in_use" and outcome and not outcome.ok:
        found, reason = "failed", outcome.error
    return {"mode": mode(), "state": found, "reason": reason}
