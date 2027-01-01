"""Embedding-health runtime state for the degraded-advisory guard.

CPersona's ``recall`` silently degrades to keyword/FTS-only when the embedding backend
is unavailable — either because it is unconfigured (``mode=none``) or because a
configured http endpoint is unreachable (the process died, the port changed, the DB was
copied to a host without the embedding server, a startup race). The setup-time self-check
in the bundled skill is a snapshot and cannot catch post-install drift.
This module is the runtime guard: a process-level health state machine, fed by a
measurement at the embedding boundary (``vector.py``), read by ``do_recall`` to attach an
``advisory`` to the recall response so the calling agent can notify the user.

The evidence comes from the embedding call that actually failed. ``embed()`` returns
``None`` for both ``mode=none`` and a transport failure, indistinguishable to callers, so
this used to be recovered by sending a *second* request after the first one failed. That
probe could come back 2xx while the real call failed — recording health as OK on a recall
that returned nothing — and it posted the local server's payload shape, which an api-mode
client has no endpoint for. ``embed_with_outcome()`` now returns ``{attempted, ok, error}``
alongside the same value, and the probe is gone. What did not change is the interface this
module presents: the payload struct and the ``do_recall`` ``advisory`` field are the same,
which is what made the swap a change of signal source rather than a redesign.

States
------
- ``unknown`` : no observation yet (initial; silent — no advisory).
- ``healthy`` : embedding produced a usable vector (silent — no advisory).
- ``hint``    : no embedding backend is in use (``mode=none``) — recall is
                keyword/FTS-only. Where the user chose none (``embedding_service.none_chosen``)
                that is a supported way to run and nothing is degraded: they are told
                once for the store (``WORDS_ONLY_RUNBOOK``) and never again. Detected statically at ``do_recall`` entry
                (``observe_config``); the vector embed path is never entered when
                ``mode=none``, so ``hint`` never reaches the probe. Also while the user
                keeps the local embedding service stopped (``HELD_REASON``), seen where a
                request for a vector was refused for it (``observe_failure``); nothing is
                counted meanwhile, and a ``fault`` from before ends.
- ``fault``   : ``mode=http``/``api``, or the local embedding service, but the endpoint
                is unreachable. Promoted only after
                ``FAULT_PROMOTE_THRESHOLD`` consecutive probe failures (single-blip
                debounce). Promotes only from ``unknown``/``healthy``; ``hint`` never
                reaches it.

Firing
------
A store whose user chose no embedding model is not a degraded episode: the first recall
says so once, and the note that it did is kept with the store's row (``known_stores``), so
that neither the next process nor the next command says it again.

On the first ``maybe_advisory()`` of a degraded episode the full runbook fires once;
subsequent calls in the same episode return a short reminder; ``healthy``/``unknown`` are
completely silent. Recovery (``observe_ok``) re-arms the full template.

bug-251: "already fired" is process state, and under a shared transport a process is not
a session. Downgrading there told the user once per OUTAGE instead of once per session —
every session but one received a reminder for a message it never got, with no
``**Notify the user:**`` imperative in it. So a ``fault`` does not downgrade while
``config.shared_transport()`` holds: an outage is rare and the runbook is the point of
the feature. ``hint`` still downgrades, because ``mode=none`` is permanent and repeating
a 650-char runbook on every recall forever is the worse failure. Either way the payload
carries ``advisory_scope`` so a client can see whose suppression state it is looking at
(the no-persist toggle discloses its blast radius the same way).

Concurrency
-----------
State is module-level; the mutators contain no ``await``, so they run atomically between
awaits under the asyncio single thread / GIL — no ``asyncio.Lock`` (same argument as
``_vendored_mcp_common/no_persist.py``). Per-process: a server restart resets to
``unknown``, which is correct (a respawned server re-measures on its first recall).

Per-process is right for the measurement (the embedding backend is shared by every caller
of this process) and wrong for the suppression (whether a given caller has been told is
per caller). The transport supplies no identity to separate them: the HTTP mode is
stateless, so there is no session id, and ``acl.Principal`` identifies a client (plus,
for an OAuth caller, the issuer/subject pair — still not a window) — two client windows
on one credential are one principal.

The caller supplies it instead. ``do_recall`` resolves an optional ``session_key``
(``cpersona.session``) and passes it here; when one is declared the suppression is keyed
on that session and every session in an outage is told once. A keyless caller keeps the
process-global flag and the shared-transport exemption above — unchanged, because that is
the honest substitute when there is nobody to key on. ``advisory_scope`` says which regime
produced the payload.

Versioning: introduced in cloto-mcp-cpersona 2.4.33.
"""

from __future__ import annotations

import contextvars

from cpersona import config, embedding_service, known_stores

# Per-recall async task scope so that under CPERSONA_DEGRADED_ADVISORY_THRESHOLD=1,
# a failed recall cannot lose its own fault advisory to a concurrent healthy call,
# nor can a healthy call be stamped with a concurrent caller's transient failure.
_call_scope: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "cpersona_health_call_scope", default=None
)


def begin_call_scope() -> contextvars.Token:
    """Enter a per-recall observation scope (safe under concurrent async calls)."""
    return _call_scope.set(
        {"ok": False, "failed": False, "evidence": None, "fault_kind": "unreachable", "episode_id": 0}
    )


def end_call_scope(token: contextvars.Token) -> None:
    """Exit a per-recall observation scope."""
    _call_scope.reset(token)

UNKNOWN = "unknown"
HEALTHY = "healthy"
HINT = "hint"
FAULT = "fault"

# Consecutive probe failures required before healthy/unknown -> fault. A single failure
# is debounced so a transient blip does not raise a fault advisory.
FAULT_PROMOTE_THRESHOLD = 2

_state: str = UNKNOWN
_severity: str | None = None
_reason: str | None = None
_evidence: str | None = None
_consecutive_failures: int = 0
# bug-275: which kind of fault is latched. `unreachable` is the backend answering
# nothing; `misconfigured` is a failure that never reached it, which the outcome
# already distinguishes with `attempted`. Kept beside the state rather than as a
# state of its own: recall is degraded identically either way, and the states are
# what decides whether an advisory fires at all.
_fault_kind: str = "unreachable"
_advisory_emitted: bool = False
_episode_id: int = 0
_advisory_episode_id: int = 0

# Suppression memory for callers that declare a session_key: the keys already
# told about the current degraded episode. Bounded, because the key space is
# client-supplied and a client that rotates keys must not grow this without
# limit. Eviction forgets only that a session was already told, so the worst
# case is a repeated full runbook — the safe direction. dict, not set, for
# insertion order: the oldest told session is the one evicted.
ADVISORY_SESSION_CAP = 256
_told_sessions: dict[str, None] = {}
# Per-episode suppression memory so a delayed failure from an already-recovered episode
# still avoids sending a duplicate full runbook to a bucket already told in that episode,
# without mutating the current episode's `_told_sessions` / `_advisory_emitted`.
_EPISODE_TOLD_CAP = 16
_episode_told: dict[int, dict[str, None]] = {}

# Whether this process has looked whether the store's user was told that no embedding
# model is in use (known_stores.was_told), and told them if not.
_words_only_said: bool = False


# --- Runbook templates (static skeletons; the dynamic problem rides the evidence slot) ---

FAULT_RUNBOOK_FULL = (
    "**Notify the user:** CPersona's semantic (vector) recall is currently DEGRADED and "
    "has fallen back to keyword/FTS-only search. Measured failure: {evidence}.\n\n"
    "Impact: recall still returns results, but only on shared keywords — memories phrased "
    "differently from the query, and older memories, may be silently missed. Treat recall "
    "completeness as reduced until this is fixed.\n\n"
    "Investigate: (1) is the embedding server process alive? (2) is its port reachable "
    "from this host? (3) curl the embedding URL; (4) was the embedding model downloaded on "
    "this machine?\n\n"
    "Repair: start (or restart) the embedding server, or correct the embedding URL/port env "
    "(EMBEDDING_HTTP_URL / CPERSONA_EMBEDDING_URL) and restart CPersona. If the backend has "
    "to be reinstalled, follow the setup steps in the bundled skill — any server "
    "implementing the CPersona embedding contract will do, and CEmbedding is the reference "
    "implementation.\n\n"
    "Plain version for the user: \"My long-term memory search is running in a reduced mode "
    "right now, so I might miss things I would normally remember — it needs the embedding "
    "service brought back up.\"\n\n"
    "To silence this advisory set CPERSONA_DEGRADED_ADVISORY=false. That stops the report, "
    "not the degradation: recall stays keyword/FTS-only until the backend is reachable."
)

FAULT_RUNBOOK_SHORT = (
    "Reminder: the embedding backend is still unreachable ({evidence}); recall remains "
    "keyword/FTS-only."
)

# bug-275: a failure that never reached the backend is a configuration fault, and
# the repair for one is nothing like the repair for the other. The four
# investigation steps above are all network-layer — is the process alive, is the
# port reachable, curl the URL, was the model downloaded — and every one of them
# is wasted on a mode string the client never recognised. Recall really is
# degraded either way, so the advisory still fires; what changes is where it
# sends the reader.
CONFIG_RUNBOOK_FULL = (
    "**Notify the user:** CPersona's semantic (vector) recall is DEGRADED and has fallen "
    "back to keyword/FTS-only search, because the embedding backend was never contacted: "
    "{evidence}.\n\n"
    "Impact: recall still returns results, but only on shared keywords — memories phrased "
    "differently from the query, and older memories, may be silently missed.\n\n"
    "This is a configuration fault, not an outage. The embedding server, its port and its "
    "model are not involved and do not need investigating.\n\n"
    "Repair: correct CPERSONA_EMBEDDING_MODE (accepted values: none, http, api) and "
    "restart CPersona. `none` is a supported configuration and disables semantic recall "
    "deliberately; `http` additionally needs CPERSONA_EMBEDDING_URL, and `api` needs "
    "CPERSONA_EMBEDDING_API_KEY.\n\n"
    "Plain version for the user: \"My long-term memory search is running in a reduced mode "
    "because it is misconfigured — no search service was ever contacted.\"\n\n"
    "To silence this advisory set CPERSONA_DEGRADED_ADVISORY=false. That stops the report, "
    "not the degradation."
)

CONFIG_RUNBOOK_SHORT = (
    "Reminder: the embedding backend is still not being contacted ({evidence}); recall "
    "remains keyword/FTS-only."
)

# Where no embedding model was chosen (embedding_service.none_chosen). Not a fault and not
# a lesser mode to be brought back up: what it cannot do, and how to have that as well.
WORDS_ONLY_REASON = "no embedding model is in use; memories are found by their words"
WORDS_ONLY_RUNBOOK = (
    "**Tell the user, this once:** CPersona finds memories by the words in them. That needs "
    "nothing else to run. A search finds more when it names several words for the same thing, "
    "separated by spaces (`birthday present gift`) than when it asks one question.\n\n"
    "With an embedding model it also finds memories by what they mean, when they are worded "
    "differently from the search. {how}\n\n"
    "Plain version for the user: \"I find your memories by their words. If you want, I can also "
    "search by meaning; that needs a model on this computer.\"\n\n"
    "This is said once for this memory store, and is not a fault to repair."
)
WORDS_ONLY_HOW_INSTALL = (
    "`cpersona embedding install` fetches one (about 0.6 GB; ask the user before running it), and "
    "CPersona runs it itself where the `cembedding` package is installed beside it."
)
WORDS_ONLY_HOW_CONFIGURED = (
    "The configuration turns that off (CPERSONA_EMBEDDING_MODE is `none`): without that setting "
    "CPersona can run a model itself, and with `http` it uses the embedding server that "
    "CPERSONA_EMBEDDING_URL names."
)

# A model or a server was chosen and something keeps it from being used: the model is not
# whole, the package that runs it is not there, or a server's URL has no mode beside it.
SETUP_RUNBOOK_FULL = (
    "**Notify the user:** CPersona is running WITHOUT an embedding backend, so recall is "
    "keyword/FTS-only — semantic similarity search is off. Memories phrased differently from "
    "the query are silently missed, and so are older ones.\n\n"
    "What is missing: {missing}.\n\n"
    "To enable semantic recall: once the user has agreed to the embedding model (`cpersona "
    "embedding install`, about 0.6 GB; ask the user before running it) and the `cembedding` "
    "package is installed beside cpersona, CPersona starts its local embedding service "
    "itself. There is nothing to configure and no server to run. An embedding server of the "
    "user's own works as well: set CPERSONA_EMBEDDING_MODE=http and CPERSONA_EMBEDDING_URL "
    "to its /embed endpoint and restart CPersona.\n\n"
    "Plain version for the user: \"My memory search is in keyword-only mode — with the "
    "embedding model installed I could recall by meaning, not just exact words.\"\n\n"
    "To silence this advisory set CPERSONA_DEGRADED_ADVISORY=false."
)

SETUP_RUNBOOK_SHORT = "Reminder: recall stays keyword/FTS-only: {missing}."

# A fault of the local embedding service. The steps of FAULT_RUNBOOK_FULL (is the
# server alive, is its port reachable, start it) are CPersona's own to take here.
LOCAL_RUNBOOK_FULL = (
    "**Notify the user:** CPersona's semantic (vector) recall is currently DEGRADED and "
    "has fallen back to keyword/FTS-only search. Measured failure: {evidence}.\n\n"
    "Impact: recall still returns results, but only on shared keywords — memories phrased "
    "differently from the query, and older memories, may be silently missed.\n\n"
    "CPersona starts its local embedding service itself and tries again by itself, so there "
    "is no server to start by hand. If this stays: `cpersona embedding status --verify` says "
    "whether the model is whole, the `cembedding` package has to be installed beside cpersona "
    "with its `onnx` extra, and ~/.cembedding/service.log holds what the service said.\n\n"
    "Plain version for the user: \"My long-term memory search is running in a reduced mode "
    "right now, so I might miss things I would normally remember.\"\n\n"
    "To silence this advisory set CPERSONA_DEGRADED_ADVISORY=false. That stops the report, "
    "not the degradation."
)

LOCAL_RUNBOOK_SHORT = (
    "Reminder: the local embedding service is still not answering ({evidence}); recall "
    "remains keyword/FTS-only."
)

# While that service starts there is nothing to report to the user and nothing to do.
STARTING_REASON = "the local embedding service is starting; recall is keyword/FTS-only until it answers"
STARTING_RUNBOOK = (
    "The local embedding service is starting, usually for less than a minute, and recall is "
    "keyword/FTS-only until it answers: memories phrased differently from the query may be "
    "missed. Nothing has to be done; recall again later for a search by meaning."
)


# While the user keeps that service stopped there is no failure either: it is their choice.
HELD_REASON = "the user stopped the local embedding service; recall is keyword/FTS-only until they start it again"
HELD_RUNBOOK_FULL = (
    "The user stopped the local embedding service, and it stays stopped until they start it "
    "again. Until then recall is keyword/FTS-only: memories phrased differently from the query "
    "may be missed, and a new record gets its vector after the start, by itself.\n\n"
    "`cpersona embedding start` starts it. Do not run that command unless the user asks for it."
)
HELD_RUNBOOK_SHORT = (
    "Reminder: the user keeps the local embedding service stopped; recall is keyword/FTS-only "
    "until `cpersona embedding start`, which is theirs to ask for."
)


def observe_config() -> None:
    """Detect the static ``hint`` case (``mode=none``) at ``do_recall`` entry.

    When the mode in use is ``none`` the embedding client is never constructed, so the
    vector embed path (the ``fault`` observe point) is never entered — ``hint`` can only be
    detected here. For ``http``/``api`` this is a pure no-op: it must not clobber a latched
    ``fault``/``healthy`` driven by the probe. The mode changes once at most while a server
    runs, from ``none`` to the local embedding service when the user agrees to its model
    (cpersona/embedding_service.py), and that ends the hint.
    """
    global _state, _severity, _reason, _evidence, _advisory_episode_id
    if embedding_service.mode() == "none":
        if _state != HINT:
            _state = HINT
            _severity = "hint"
            _reason = "embeddings disabled (mode=none); recall is keyword/FTS-only"
            _evidence = "mode=none / no embedding backend configured"
            _advisory_episode_id = 0
    elif _state == HINT and not embedding_service.held():
        # The user started the local embedding service again, or agreed to the embedding
        # model while this process ran, and it now has an embedding client.
        observe_new_backend()
    # http/api: no-op — the probe drives healthy/fault.


def observe_new_backend() -> None:
    """What was observed so far was of another backend, or of there being none: of the
    one that is asked from now on nothing has been observed yet.

    For the local embedding service, which starts while recalls go on: those recalls
    failed for want of it, and the state they left would outlast the start until the
    next recall.
    """
    global _state, _severity, _reason, _evidence, _consecutive_failures, _advisory_episode_id
    _state, _severity, _reason, _evidence = UNKNOWN, None, None, None
    _consecutive_failures = 0
    _advisory_episode_id = 0


def observe_ok() -> None:
    """Record a successful embed: clear any degraded state and re-arm the full template."""
    global _state, _severity, _reason, _evidence, _consecutive_failures, _advisory_emitted
    global _advisory_episode_id, _fault_kind
    scope = _call_scope.get()
    if scope is not None:
        scope["ok"] = True
    _state = HEALTHY
    _severity = None
    _reason = None
    _evidence = None
    _consecutive_failures = 0
    _advisory_emitted = False
    _advisory_episode_id = 0
    _fault_kind = "unreachable"
    _told_sessions.clear()


def observe_failure(evidence: str | None, *, attempted: bool = True) -> None:
    """Record a confirmed probe failure; promote to ``fault`` after ``FAULT_PROMOTE_THRESHOLD``.

    ``FAULT_PROMOTE_THRESHOLD`` (2) stays fixed for global fault latching (``is_faulted()``
    used by bulk backfill and health-check short-circuiting). Recall advisory emission is
    decided separately in :func:`maybe_advisory` using ``CPERSONA_DEGRADED_ADVISORY_THRESHOLD``.
    Keeps the last good evidence string if a later call passes ``None``.
    """
    global _state, _severity, _reason, _evidence, _consecutive_failures, _advisory_emitted
    global _episode_id, _advisory_episode_id, _fault_kind
    if embedding_service.held():
        # Not a failure: there is no vector because the user stopped the service.
        if _reason != HELD_REASON:
            observe_new_backend()
            _state, _severity, _reason = HINT, "hint", HELD_REASON
            _advisory_emitted = False
            _advisory_episode_id = 0
            _told_sessions.clear()
        return
    fault_kind = "unreachable" if attempted else "misconfigured"
    _consecutive_failures += 1
    if _consecutive_failures == 1:
        _episode_id += 1
    scope = _call_scope.get()
    if scope is not None:
        scope["failed"] = True
        scope["fault_kind"] = fault_kind
        scope["episode_id"] = _episode_id
        if evidence:
            scope["evidence"] = evidence
    # bug-275: the success side has asked whether the call reached the backend since
    # bug-248; the failure side believed one without asking. A failure with
    # attempted=False is evidence about this process's configuration and none at all
    # about the endpoint, so it must not be reported as an endpoint that went quiet.
    _fault_kind = fault_kind
    # Keep the reason even below the threshold. The debounce exists to decide when to
    # RAISE a fault, not to decide whether the reason is worth remembering: a reader that
    # asks why a single probe came back empty was being told "no detail captured" while
    # the failing call had said exactly why. Promotion below still prefers the newest
    # non-empty reason, which is what it did before.
    _evidence = evidence or _evidence
    if _consecutive_failures >= FAULT_PROMOTE_THRESHOLD:
        if _state != FAULT and _advisory_episode_id != _episode_id:
            # fresh promotion from unknown/healthy — arm the full template for
            # every bucket: a new episode is news to sessions told about the last.
            _advisory_emitted = False
            _told_sessions.clear()
        _state = FAULT
        _severity = "fault"
        _reason = (
            "embedding endpoint unreachable; recall fell back to keyword/FTS-only"
            if _fault_kind == "unreachable"
            else "embedding backend never contacted (configuration); recall fell back to keyword/FTS-only"
        )


def observed_state() -> dict:
    """The current state, read without touching the advisory's suppression memory.

    A reader that wants to *display* the state must not call :func:`maybe_advisory` to
    get it: that call is what decides whether the next recall receives the full runbook
    or the short reminder, so reading through it would consume a user's one full delivery
    on a maintenance surface they never saw. This returns the same facts and decides
    nothing.
    """
    return {
        "state": _state,
        "severity": _severity,
        "reason": _reason,
        "evidence": _evidence,
        "consecutive_failures": _consecutive_failures,
        # Additive (bug-275). Readers that report a repair need to know which one
        # applies; the maintenance check reads this rather than re-deriving it.
        "fault_kind": _fault_kind,
    }


def is_faulted() -> bool:
    """True once faulted; vector recall and health prefetch use it to stop re-probing."""
    return _state == FAULT


def maybe_advisory(session_key: str = "", declared: bool = False) -> dict | None:
    """Return the advisory payload to attach to a recall response, or ``None``.

    ``None`` when opted out, or when the state is silent (``unknown``/``healthy``). The full
    runbook fires once per degraded episode; subsequent calls return the short reminder.

    Which "once" is the point. With a declared ``session_key`` the suppression is keyed on
    that session, so every session in an outage is told once — the per-session suppression
    bug-251 recorded as out of reach without a caller-supplied key. Without one, the keyless
    path is untouched: the process-global flag, and the shared-transport ``fault`` exemption
    that never downgrades because it cannot tell whom it already told (bug-251's substitute).

    A declared key needs no such exemption, which is why it is not applied there: the
    exemption exists to compensate for missing identity, and repeating a 650-character
    runbook to a session that already received it would be the cost it was paying to avoid.
    """
    global _advisory_emitted, _advisory_episode_id
    if not config.DEGRADED_ADVISORY_ENABLED:
        return None
    shared = config.shared_transport()
    if _consecutive_failures and embedding_service.starting():
        # Said from the first recall it holds back, as mode=none is, and each time; not
        # counted as told, since a start that then fails is news.
        return _payload("hint", STARTING_REASON, _evidence, STARTING_RUNBOOK, shared, declared)
    if _state != HINT:
        threshold = max(1, int(getattr(config, "DEGRADED_ADVISORY_THRESHOLD", FAULT_PROMOTE_THRESHOLD)))
        if threshold == 1:
            scope = _call_scope.get()
            if scope is not None:
                if scope.get("failed"):
                    ep = int(scope.get("episode_id") or 0)
                    if ep != _episode_id or _consecutive_failures == 0:
                        # Stale delayed failure from an earlier, already-recovered episode:
                        # still warn this caller with its own evidence and suppress duplicate
                        # full runbooks within the same episode, without mutating any newer
                        # episode's suppression memory.
                        if declared or session_key.startswith("connection:"):
                            full = _remember_episode_told(ep, session_key)
                        else:
                            full = _remember_episode_told(ep, "") or shared
                    else:
                        full = _consume_fault_advisory_full(session_key, declared, shared, episode_id=ep)
                    return _build_fault_payload(
                        full=full,
                        shared=shared,
                        declared=declared,
                        evidence=scope.get("evidence"),
                        fault_kind=scope.get("fault_kind") or "unreachable",
                    )
                if scope.get("ok"):
                    return None
                # Scoped recall that neither succeeded nor failed (e.g. LRU cache hit or
                # blank query): only attach an advisory when the process is globally faulted,
                # never from another concurrent caller's single un-faulted failure.
                if _state != FAULT:
                    return None
                full = _consume_fault_advisory_full(session_key, declared, shared, episode_id=_episode_id)
                return _build_fault_payload(
                    full=full,
                    shared=shared,
                    declared=declared,
                    evidence=_evidence,
                    fault_kind=_fault_kind,
                )
            if _state == FAULT or _consecutive_failures >= 1:
                full = _consume_fault_advisory_full(session_key, declared, shared, episode_id=_episode_id)
                return _build_fault_payload(
                    full=full,
                    shared=shared,
                    declared=declared,
                    evidence=_evidence,
                    fault_kind=_fault_kind,
                )
            return None
        if threshold > FAULT_PROMOTE_THRESHOLD:
            if _state in (UNKNOWN, HEALTHY) or _consecutive_failures < threshold:
                return None
            if _advisory_episode_id != _episode_id:
                _advisory_emitted = False
                _told_sessions.clear()
                _advisory_episode_id = _episode_id
    if _state in (UNKNOWN, HEALTHY):
        return None
    if _reason != HELD_REASON and _state == HINT and embedding_service.none_chosen():
        return _words_only(shared, declared)
    # A keyless caller of the local service still has a bucket of its own (its
    # connection's, session.CONNECTION), so it is told once per connection, as each
    # stdio process was.
    if declared or session_key.startswith("connection:"):
        full = session_key not in _told_sessions
        _remember_told(session_key)
    else:
        full = not _advisory_emitted or (shared and _state == FAULT)
        _advisory_emitted = True
    return _build_payload(full, shared, declared)


def _words_only(shared: bool, declared: bool) -> dict | None:
    """What a user who chose no embedding model is told, once for the store; None after."""
    global _words_only_said
    if _words_only_said:
        return None
    _words_only_said = True
    if known_stores.was_told(config.DB_PATH):
        return None
    known_stores.remember(config.DB_PATH, told=True)
    how = WORDS_ONLY_HOW_CONFIGURED if config.EMBEDDING_CONFIGURED else WORDS_ONLY_HOW_INSTALL
    runbook = WORDS_ONLY_RUNBOOK.format(how=how)
    return _payload("hint", WORDS_ONLY_REASON, None, runbook, shared, declared, degraded=False)


def _remember_episode_told(episode_id: int, bucket: str) -> bool:
    """Record ``bucket`` as told for ``episode_id``; return True iff this is the first time."""
    if episode_id <= 0:
        return True
    ep_map = _episode_told.get(episode_id)
    if ep_map is None:
        ep_map = {}
        _episode_told[episode_id] = ep_map
        if len(_episode_told) > _EPISODE_TOLD_CAP:
            _episode_told.pop(next(iter(_episode_told)))
    is_first = bucket not in ep_map
    ep_map[bucket] = None
    if len(ep_map) > ADVISORY_SESSION_CAP:
        ep_map.pop(next(iter(ep_map)))
    return is_first


def _consume_fault_advisory_full(
    session_key: str, declared: bool, shared: bool, *, episode_id: int
) -> bool:
    """Record a fault advisory delivery and return whether to send the full runbook."""
    global _advisory_emitted, _advisory_episode_id
    if _advisory_episode_id != episode_id:
        _advisory_emitted = False
        _told_sessions.clear()
        _advisory_episode_id = episode_id
    if declared or session_key.startswith("connection:"):
        full = session_key not in _told_sessions
        _remember_told(session_key)
        _remember_episode_told(episode_id, session_key)
        return full
    full = not _advisory_emitted or shared
    _advisory_emitted = True
    _remember_episode_told(episode_id, "")
    return full


def _build_fault_payload(
    *,
    full: bool,
    shared: bool,
    declared: bool,
    evidence: str | None,
    fault_kind: str,
) -> dict:
    """Build a per-call fault advisory without relying on mutable process globals."""
    ev_text = evidence or "no detail captured"
    if fault_kind == "misconfigured":
        template = CONFIG_RUNBOOK_FULL if full else CONFIG_RUNBOOK_SHORT
        reason = "embedding backend never contacted (configuration); recall fell back to keyword/FTS-only"
    elif embedding_service.mode() == embedding_service.LOCAL:
        template = LOCAL_RUNBOOK_FULL if full else LOCAL_RUNBOOK_SHORT
        reason = "embedding endpoint unreachable; recall fell back to keyword/FTS-only"
    else:
        template = FAULT_RUNBOOK_FULL if full else FAULT_RUNBOOK_SHORT
        reason = "embedding endpoint unreachable; recall fell back to keyword/FTS-only"
    return _payload("fault", reason, evidence, template.format(evidence=ev_text), shared, declared)


def _remember_told(session_key: str) -> None:
    """Record that this session has had the full runbook, evicting the oldest if full."""
    _told_sessions[session_key] = None
    while len(_told_sessions) > ADVISORY_SESSION_CAP:
        _told_sessions.pop(next(iter(_told_sessions)))


def _build_payload(full: bool, shared: bool, declared: bool = False) -> dict:
    """Build the ``{degraded, severity, reason, evidence, runbook, advisory_scope}`` struct.

    ``advisory_scope`` names what the once-per-episode suppression is keyed on, so a
    ``process`` reminder is not mistaken for a follow-up this caller received (bug-251).
    It reads ``session`` when the caller declared a ``session_key`` — the suppression is
    then genuinely keyed on that session — and also on stdio without one, where the
    process is a session by construction. It reads ``process`` only where it is true: a
    keyless caller on a transport whose process serves several sessions.
    """
    evidence = _evidence or "no detail captured"
    if _reason == HELD_REASON:
        runbook = HELD_RUNBOOK_FULL if full else HELD_RUNBOOK_SHORT
    elif _severity == "hint":
        if config.EMBEDDING_CONFIGURED:
            missing = embedding_service.URL_WITHOUT_MODE
        else:
            missing = embedding_service.missing() or "nothing; it is used in a few seconds"
        runbook = (SETUP_RUNBOOK_FULL if full else SETUP_RUNBOOK_SHORT).format(missing=missing)
    elif embedding_service.mode() == embedding_service.LOCAL:
        runbook = (LOCAL_RUNBOOK_FULL if full else LOCAL_RUNBOOK_SHORT).format(evidence=evidence)
    else:
        if _fault_kind == "misconfigured":
            template = CONFIG_RUNBOOK_FULL if full else CONFIG_RUNBOOK_SHORT
        else:
            template = FAULT_RUNBOOK_FULL if full else FAULT_RUNBOOK_SHORT
        runbook = template.format(evidence=evidence)
    return _payload(_severity, _reason, _evidence, runbook, shared, declared)


def _payload(
    severity: str | None,
    reason: str | None,
    evidence: str | None,
    runbook: str,
    shared: bool,
    declared: bool,
    degraded: bool = True,
) -> dict:
    return {
        "degraded": degraded,
        "severity": severity,
        "reason": reason,
        "evidence": evidence,
        "runbook": runbook,
        "advisory_scope": "session" if (declared or not shared) else "process",
    }


def _reset() -> None:
    """Test-only: restore all module state to its initial values."""
    global _state, _severity, _reason, _evidence, _consecutive_failures, _advisory_emitted
    global _episode_id, _advisory_episode_id, _fault_kind, _words_only_said
    _told_sessions.clear()
    _episode_told.clear()
    _words_only_said = False
    _state = UNKNOWN
    _severity = None
    _reason = None
    _evidence = None
    _consecutive_failures = 0
    _advisory_emitted = False
    _episode_id = 0
    _advisory_episode_id = 0
    _fault_kind = "unreachable"
