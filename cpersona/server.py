"""Cloto MCP Server: CPersona Memory.

Thin orchestration shell. Tool implementations live in module siblings:

  - config.py             — env var configuration
  - utils.py              — stateless helpers
  - database.py           — connection, schema, migrations
  - tasks.py              — MemoryTaskQueue + _task_queue singleton
  - vector.py             — _embedding_client singleton + _search_vector (EmbeddingClient from _vendored_mcp_common)
  - memory_handlers.py    — store / recall / recall_with_context / archive_episode
  - admin_handlers.py     — profile / list / delete / update / lock / agent_data / threshold / export / import / merge / queue_status
  - maintenance_handlers.py — check_health / deep_check

This shell:
  1. Imports do_* handlers
  2. Defines orchestration wrappers (do_update_profile_or_queue / do_archive_episode_or_queue)
  3. Registers the MCP tools (see the Tool Registry section below for the count)
  4. Wires HTTP/stdio transport
  5. main() initializes singletons (vector._embedding_client, tasks._task_queue) and runs the server
"""

import asyncio
import contextlib
import copy
import hmac
import ipaddress
import json
import logging
import os
import re
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from typing import NamedTuple
from urllib.parse import urlparse

import jsonschema
from mcp.types import ListToolsRequest, ServerResult, ToolAnnotations
from pydantic import AnyHttpUrl, ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from cpersona import __version__
from cpersona import acl
from cpersona import associations as associations_module
from cpersona import batch
from cpersona import block_index
from cpersona import blocks
from cpersona import embedding_service
from cpersona import excerpts
from cpersona import folders as folders_module
from cpersona import in_process
from cpersona import known_stores
from cpersona.dashboard import api as dashboard_api
from cpersona.dashboard import embedded as dashboard_embedded
from cpersona.dashboard import loopback as dashboard_loopback
from cpersona.dashboard import remote as dashboard_remote
from cpersona.dashboard import scope as dashboard_scope
from cpersona.dashboard import store as dashboard_store
from cpersona.dashboard import web as dashboard_web
from cpersona import tokens as tokens_module
from cpersona import generation
from cpersona import health
from cpersona import recall_log
from cpersona._vendored_mcp_common import no_persist
# Re-exported: benchmarks/benchmark_latency.py imports the client from here; the
# server itself builds one through vector.build_embedding_client().
from cpersona._vendored_mcp_common.embedding_client import EmbeddingClient  # noqa: F401
from cpersona._vendored_mcp_common.mcp_utils import ToolRegistry, install_mgp_validation_filter
from cpersona._vendored_mcp_common.validation import validate_int, validate_str

from cpersona._vendored_mcp_common import listen
from cpersona import service
from cpersona._vendored_mcp_common import service_proof
from cpersona import session
from cpersona import tasks
from cpersona import tool_surface
from cpersona import vector
from cpersona import vector_backfill
from cpersona import vector_index
from cpersona.admin_handlers import (
    DIRECTORY_LEVELS,
    LIST_EPISODES_MAX_ROWS,
    LIST_MEMORIES_MAX_ROWS,
    MERGE_MAX_SOURCE_ROWS,
    do_calibrate_threshold,
    do_delete_agent_data,
    do_delete_episode,
    do_delete_memory,
    do_export_memories,
    do_get_profile,
    do_get_queue_status,
    do_get_recall_precision,
    do_import_memories,
    do_list_directory,
    do_list_folder_view,
    do_list_episodes,
    do_list_memories,
    do_lock_memory,
    do_merge_memories,
    do_set_recall_precision,
    do_unlock_memory,
    do_update_memory,
    do_update_profile,
    ensure_calibrated_on_startup,
)
from cpersona.config import (
    AUTO_CALIBRATE,
    CALIBRATE_ON_MODEL_CHANGE,
    STORE_BLOB,
    TASK_QUEUE_ENABLED,
    VECTOR_SEARCH_MODE,
    local_blobs_stored,
)
from cpersona import config
from cpersona import utils
from cpersona import operating_context
from cpersona import update_check
from cpersona.session import SESSION_KEY_MAX_CHARS, resolve_session_key
from cpersona.database import close_db, init_db
from cpersona.maintenance_handlers import (
    do_check_health,
    do_check_update,
    do_deep_check,
    do_get_session_findings,
    failed_repairs,
    read_repair,
)
from cpersona.memory_handlers import (
    _key_field_too_long,
    do_archive_episode,
    do_get_contents,
    do_recall,
    do_recall_with_context,
    do_store,
)
from cpersona.reconstruct import MAX_ADJACENCY_SECONDS, MODE_LITE, do_reconstruct
from cpersona import checks as checks_module
from cpersona.checks import HEALTH_CHECK_NAMES
from cpersona.utils import CANONICAL_SOURCE_TYPES, error_response, lone_surrogate_in, source_type_alias_summary

logger = logging.getLogger(__name__)


# =============================================================================
# Queue dispatch wrappers (thin orchestration over handlers + _task_queue)
# =============================================================================


async def do_update_profile_or_queue(agent_id: str, profile: str = "", session_key: str = "") -> dict:
    """Save pre-computed profile. Queue is bypassed since no LLM processing is needed."""
    return await do_update_profile(agent_id, profile=profile, session_key=session_key)


async def do_archive_episode_or_queue(
    agent_id: str,
    history: list,
    summary: str = "",
    keywords: str = "",
    resolved: bool | None = None,
    project_id: str = "",
    channel: str = "",
    session_key: str = "",
) -> dict:
    """Enqueue episode archival if task queue is enabled, otherwise run synchronously.

    When summary/keywords are pre-computed, bypass the queue and store directly
    (no LLM call needed, so queuing for retry is unnecessary).
    """
    # Gate the wrapper too: enqueue() itself writes to pending_memory_tasks,
    # so guarding only the synchronous do_archive_episode would still let the
    # queue path leak rows into SQLite.
    key, _declared = resolve_session_key(session_key)
    if session.is_paused_for(key):
        return session.make_skipped_response(
            {"ok": True, "queued": False, "task_id": None, "episode_id": None, "id": 0},
            "archive_episode",
            key,
        )
    if summary:
        return await do_archive_episode(
            agent_id,
            history,
            summary=summary,
            keywords=keywords,
            resolved=resolved,
            project_id=project_id,
            channel=channel,
            session_key=session_key,
        )
    # Server-side summary synthesis was removed prior to v2.4.10 (the queue no
    # longer has an LLM to turn raw history into a summary). Enqueuing an
    # empty-summary archive therefore produced a task the worker completed as a
    # no-op — the episode was silently dropped while the caller got
    # {ok:true, queued:true} (bug-006). Surface the misuse instead: callers MUST
    # pre-compute the summary (see the archive_episode cost-efficiency guidance).
    return {
        "ok": False,
        "episode_id": None,
        "error": (
            "summary is required: server-side episode summarisation was removed; "
            "pre-compute summary (and keywords) before calling archive_episode"
        ),
    }


# =============================================================================
# Operating-context boundary (2.5.1, docs/OPERATING_CONTEXT_DESIGN.md §5)
# =============================================================================

# Hard-layer gate for the six project_id-accepting tools. Boundary-layer only,
# same layering as the preview tier below: library callers (do_store/do_recall)
# never see the sentinel or the registry — resolution and validation happen
# here, so a direct library caller keeps today's exact semantics.


def _oc_annotate(result: dict, passed: str | None, resolved: str | None, warning: str | None) -> dict:
    """Attach the gate's advisory fields to a handler response (additive only)."""
    if warning:
        result["operating_context_warning"] = warning
    if passed == operating_context.AUTO_SENTINEL:
        # §5.2 transparency: the caller can always see what @auto became.
        result["resolved_project_id"] = resolved
    return result


def _oc_reject(error: str) -> dict:
    context = operating_context.get_context()
    return {
        "ok": False,
        "error": error,
        "operating_context_revision": context.revision if context else None,
    }


def _store_refused(reason: str, lock: bool = False) -> dict:
    """A store refused at the boundary, in the shape every store refusal takes.

    Under lock:true the response promises `locked`, and these refusals return
    before the lock rider can answer it; a refused store has no row, so the
    answer is false, as it is for every other store that resolved to no row.
    """
    refused = {"ok": False, "result": "rejected", "reason": reason}
    if lock:
        refused["locked"] = False
    return refused


# What the registry hands do_store_boundary when a call sent no top-level
# `source`. The dict validator returns its default untouched when the key is
# absent, so this object arriving means "omitted" — which a caller's explicit {}
# ("the producer is unknown") must not be read as.
_SOURCE_OMITTED = object()


def _flat_message(
    agent_id: str,
    content: str | None,
    msg_id: str,
    source,
    timestamp: str,
    metadata: dict | None,
) -> dict:
    """The legacy `message` dict do_store reads, built from the top-level fields.

    A top-level call names no producer far more often than it names one: a model
    calling store is the producer, and when it had to spell that out it wrote the
    same three nested keys on almost every call and closed their braces wrongly
    on a sixth of them, a mistake the client refuses before the server can read
    anything. So an omitted source means this agent. The legacy form keeps its
    own default, the anonymous {}, so no existing caller's attribution moves.
    """
    message: dict = {"content": content or ""}
    if msg_id:
        message["id"] = msg_id
    message["source"] = {"type": "Agent", "id": agent_id, "name": ""} if source is _SOURCE_OMITTED else source
    if timestamp:
        message["timestamp"] = timestamp
    if metadata:
        message["metadata"] = metadata
    return message


async def do_store_boundary(
    agent_id: str | None,
    message: dict | None = None,
    channel: str = "",
    project_id: str = "",
    session_key: str = "",
    associations: dict | None = None,
    content: str | None = None,
    msg_id: str = "",
    source=_SOURCE_OMITTED,
    timestamp: str = "",
    metadata: dict | None = None,
    lock: bool = False,
) -> dict:
    # The two forms are one call each. A call that mixes them has no reading that
    # is not a guess about which half the caller meant, so it is refused rather
    # than merged. An omitted message arrives as {} through MCP.
    flat_given = content is not None or bool(msg_id or timestamp or metadata) or source is not _SOURCE_OMITTED
    if message and flat_given:
        return _store_refused(
            "send content, id, source, timestamp and metadata either at the top level or inside "
            "message, not both",
            lock,
        )
    if agent_id is None:
        # Under ACL the guard fills agent_id in before this runs when the connection
        # can write to exactly one agent (acl.connection_agent); an omission that
        # arrives here had no such agent to stand for.
        return _store_refused(
            "agent_id is required: it can be omitted only on a connection whose ACL grants "
            "write access to exactly one agent",
            lock,
        )
    if message and message.get("timestamp") == "":
        # One tool, one reading of a field: the top-level form treats an empty
        # timestamp as omitted (_flat_message), so the message form does too. Kept,
        # it stored a row with no time at all, outside every time cue and every
        # timestamp check and repair, where the same call in the other form is
        # dated now.
        message = {key: value for key, value in message.items() if key != "timestamp"}
    if not message:
        message = _flat_message(agent_id, content, msg_id, source, timestamp, metadata)
    resolved, warning, error = operating_context.check_project_id(project_id, agent_id, write=True)
    if error:
        # b1-1: `result` is total over every store response, so the gate refusal
        # speaks the same contract as the handler's own rejections — a caller
        # branches on `result` alone and never has to know the gate exists.
        # `error` is kept for the shape the other five gated tools share.
        return {**_oc_reject(error), **_store_refused(error, lock)}
    result = await do_store(
        agent_id, message, channel=channel, project_id=resolved, session_key=session_key
    )
    # The associative-memory rider (docs/ASSOCIATIVE_MEMORY_DESIGN.md §2). It
    # is declared against whichever row the store resolved to — a new row, or
    # the pre-existing one a dedup branch echoed — because the declaration is
    # about that memory either way. A paused or rejected store resolved to no
    # row, so there is nothing to anchor and the rider is not recorded.
    #
    # Truthiness, not `is not None`: the MCP argument validator hands an omitted
    # object argument over as {}, so `is not None` ran an empty declaration on
    # every store and added an `associations` key to every response. An empty
    # object declares nothing and is treated as absent.
    #
    # Both riders run after the memory has committed, each in a transaction of its
    # own. An exception from either one used to replace the whole response, so the
    # caller was told the store failed for a row that exists (and, when the
    # associations rider raised, the lock rider never ran). A rider failure is
    # therefore reported in the rider's own field, next to `result` and `id`.
    if associations and isinstance(result.get("id"), int) and result["id"] > 0:
        try:
            result["associations"] = await associations_module.declare(
                agent_id,
                associations,
                project_id=resolved,
                channel=channel,
                anchor_ref=f"mem:{result['id']}",
            )
        except Exception as exc:
            logger.warning("store: associations rider failed for mem:%s: %r", result["id"], exc)
            result["associations"] = {
                "entities": [],
                "mentions": 0,
                "relations": [],
                "dropped": [{"item": "associations", "reason": f"declaration failed: {exc}"}],
            }
    # The lock rider: the same row the associations rider anchors to, for the same
    # reason. A store answered by an existing row is still a request that this
    # memory end up locked. A paused, refused or id-less (unique-index race) store
    # has no row, and the response says so rather than staying silent.
    if lock:
        row_id = result.get("id")
        locked = False
        if isinstance(row_id, int) and row_id > 0:
            try:
                outcome = await do_lock_memory(row_id, agent_id=agent_id, session_key=session_key)
            except Exception as exc:
                logger.warning("store: lock rider failed for mem:%s: %r", row_id, exc)
                outcome = {}
            # A paused lock answers ok:true with its id nulled, so the id is the test.
            locked = outcome.get("ok") is True and outcome.get("locked_id") == row_id
            if locked:
                recall_log.changed(agent_id, n=0, lock=True)
        result["locked"] = locked
    return _oc_annotate(result, project_id, resolved, warning)


def _declare_refused(error: str) -> dict:
    """A declare_associations call refused before anything was declared.

    `result` is on every other response this tool gives (declared, skipped), so a
    refusal carries it too, in the word store's refusal uses, with the empty lists
    and count the other responses carry.
    """
    return {
        "ok": False,
        "error": error,
        "result": "rejected",
        "entities": [],
        "mentions": 0,
        "relations": [],
        "dropped": [],
    }


async def do_declare_associations_boundary(
    agent_id: str,
    associations: dict | None = None,
    anchor_ref: str = "",
    retract: dict | None = None,
    channel: str = "",
    project_id: str = "",
    session_key: str = "",
) -> dict:
    resolved, warning, error = operating_context.check_project_id(project_id, agent_id, write=True)
    if error:
        return {**_oc_reject(error), **_declare_refused(error)}
    key, _declared = resolve_session_key(session_key)
    if session.is_paused_for(key):
        return session.make_skipped_response(
            {"ok": True, "result": "skipped", "entities": [], "mentions": 0, "relations": [], "dropped": []},
            "declare_associations",
            key,
        )
    # bug-1017: entities and relations are keyed on these three, as memories are.
    # Only a declaration writes them; a retract deletes the caller's own rows, so
    # a call that declares nothing is not refused.
    if associations:
        too_long = _key_field_too_long(agent_id=agent_id, channel=channel, project_id=resolved)
        if too_long:
            return _declare_refused(too_long)
    result: dict = {"ok": True, "result": "declared"}
    # An omitted object argument arrives as {} through MCP (see do_store_boundary);
    # an empty one declares and retracts nothing, so it is treated as absent.
    if associations:
        result.update(await associations_module.declare(
            agent_id, associations, project_id=resolved, channel=channel, anchor_ref=anchor_ref
        ))
    else:
        result.update({"entities": [], "mentions": 0, "relations": [], "dropped": []})
    # bug-475: a retract that is not an object never reaches this function. The
    # schema declares it an object and the MCP layer refuses anything else before
    # the handler runs ("Input validation error"), which is the report; the branch
    # that reported it here was unreachable, and validate_dict would have turned
    # the value into {} had the schema not caught it.
    if retract:
        retracted = await associations_module.retract(
            agent_id, relations=retract.get("relations"), mentions=retract.get("mentions")
        )
        result["dropped"].extend(retracted.pop("dropped"))
        result["retracted"] = retracted
    return _oc_annotate(result, project_id, resolved, warning)


async def do_traverse_boundary(
    agent_id: str,
    entity: str,
    max_hops: int = 1,
    limit: int = 20,
    channel: str = "",
    project_id: str | None = None,
    source_id: str = "",
) -> dict:
    pid, warning, error = operating_context.check_project_id(project_id, agent_id, write=False)
    if error:
        return {**_oc_reject(error), "entity": entity, "entities": [], "relations": []}
    result = await associations_module.traverse(
        agent_id, entity, max_hops=max_hops, limit=limit, project_id=pid, channel=channel, source_id=source_id
    )
    return _oc_annotate(result, project_id, pid, warning)


async def do_archive_episode_boundary(
    agent_id: str,
    history: list,
    summary: str = "",
    keywords: str = "",
    resolved: bool | None = None,
    project_id: str = "",
    channel: str = "",
    session_key: str = "",
) -> dict:
    pid, warning, error = operating_context.check_project_id(project_id, agent_id, write=True)
    if error:
        # bug-169: every OTHER archive_episode failure carries episode_id (the
        # handler's own refusal, the or_queue wrapper's, the paused no-op), and
        # utils.error_response names it as the archetypal field a failure still
        # owes its caller. Only the gate refusal dropped it, so a caller reading
        # resp["episode_id"] hit a KeyError on exactly one path.
        return {**_oc_reject(error), "episode_id": None}
    result = await do_archive_episode_or_queue(
        agent_id,
        history,
        summary=summary,
        keywords=keywords,
        resolved=resolved,
        project_id=pid,
        channel=channel,
        session_key=session_key,
    )
    return _oc_annotate(result, project_id, pid, warning)


async def do_list_memories_boundary(
    agent_id: str, limit: int, project_id: str | None = None, path: list | None = None
) -> dict:
    resolved, warning, error = operating_context.check_project_id(project_id, agent_id, write=False)
    if error:
        # bug-232 (the bug-169 class, on the read side): every OTHER failure mode of
        # this tool keeps its collection, so a caller reading resp["memories"] hit a
        # KeyError on exactly the gate-refusal path. A failure still owes its caller
        # the shape it documents.
        if path is not None:
            return {**_oc_reject(error), "path": path, "children": []}
        return {**_oc_reject(error), "memories": [], "count": 0}
    if path is not None:
        # Only the logical directory's registration passes a path (see below).
        result = await do_list_directory(agent_id, limit, path, project_id=resolved)
    else:
        result = await do_list_memories(agent_id, limit, project_id=resolved)
    return _oc_annotate(result, project_id, resolved, warning)


async def do_list_episodes_boundary(agent_id: str, limit: int, project_id: str | None = None) -> dict:
    resolved, warning, error = operating_context.check_project_id(project_id, agent_id, write=False)
    if error:
        return {**_oc_reject(error), "episodes": [], "count": 0}  # bug-232
    result = await do_list_episodes(agent_id, limit, project_id=resolved)
    return _oc_annotate(result, project_id, resolved, warning)


# =============================================================================
# Recall preview boundary (2.5.0)
# =============================================================================

# The library layer (do_recall / do_recall_with_context) always returns full
# content — trimming is an MCP-boundary concern, the same layering as the Task
# #190 limit cap (library bounds resources, the boundary shapes the agent-facing
# payload). Direct library callers (bench full-ranking, future rerank) are
# untouched by design.


def _apply_preview(result: dict) -> dict:
    """Trim message content to the preview tier (config.RECALL_PREVIEW_CHARS).

    The preview is a PURE prefix — no ellipsis marker — so a preview fed back
    into a later call's exclude_contents still starts-with-matches the stored
    full text (the _content_excluded dedup contract). Trimmed messages gain
    content_truncated=true + content_len; their `ref` resolves the full row via
    get_contents. A cap of 0 disables trimming entirely.
    """
    cap = config.RECALL_PREVIEW_CHARS
    if cap <= 0:
        return result
    for m in result.get("messages", []):
        # bug-117: injected rows without a ref ([Profile], external_context echoes)
        # have no get_contents handle — truncating them would make their full
        # content permanently unreachable. Only trim rows the caller can expand.
        if not m.get("ref"):
            continue
        content = m.get("content")
        if isinstance(content, str) and len(content) > cap:
            m["content_len"] = len(content)
            m["content"] = content[:cap]
            m["content_truncated"] = True
    return result


# bug-211: the write-cap raise (2000 -> 16000) was followed
# on the read side only at get_contents. recall(full_content=true) bypasses
# _apply_preview entirely, so its worst case grew 8x with it — limit 100 x
# 16000 = 1.6M characters, an opt-in flag away. Same doctrine as
# GET_CONTENTS_MAX_CHARS: the budget is pinned at what the worst case USED to
# be (100 x 2000), deliberately not derived from MAX_CONTENT_LENGTH, so a
# relaxation of the write bound never enlarges the read blast radius again.
RECALL_FULL_CONTENT_MAX_CHARS = 200_000


def _apply_full_content_budget(result: dict, cut: dict[str, str] | None = None) -> dict:
    """Bound a full_content recall response in characters (bug-211).

    Mirrors the get_contents budget discipline, adapted to recall's contract:
    recall returns the RANKED LIST, so rows past the budget are not dropped or
    deferred — they DEGRADE to the preview tier (pure prefix + content_len +
    content_truncated + ref), exactly what the caller would have seen without
    full_content, and get_contents fetches them whole.

    bug-214: the budget is spent from the END of `messages` backwards, because
    the tail is the valuable end in BOTH callers — do_recall reverses its ranked
    list before emitting it (most relevant LAST, memory_handlers.do_recall's
    `results.reverse()`), and do_recall_with_context sorts chronologically
    (newest last). Spending front-to-back admitted the weakest rows whole and
    degraded the strongest ones, i.e. the caller that paid for full_content got
    the full text of the rows it cares about least.

    Whole rows only: the budget never cuts a row that fits, and the LAST row is
    admitted whatever its size (the top-ranked row must stay reachable, not be
    made unreadable by its own length). Rows without a ref are never trimmed
    (bug-117 — no handle would remain to the lost tail) but still spend the
    budget they occupy.

    When the budget bites, the response carries full_content_budget_chars —
    absent otherwise, so a caller that never meets it sees the same shape as
    before (additive). CPERSONA_RECALL_PREVIEW_CHARS=0 disables the preview
    tier wholesale; degradation to a disabled tier would silently drop content,
    so it disables this budget too (the operator opted out of trimming).

    ``cut``, when given, is filled with ``ref -> whole text`` for every row this
    cut to the preview, so the caller can give those rows the excerpt a
    preview-cut row carries (see _full_content_with_budget).
    """
    cap = config.RECALL_PREVIEW_CHARS
    if cap <= 0:
        return result
    used = 0
    over_budget = False
    # bug-214: rank order, not payload order — the most valuable row is last.
    for m in reversed(result.get("messages", [])):
        content = m.get("content")
        if not isinstance(content, str):
            continue
        if not over_budget:
            if used and used + len(content) > RECALL_FULL_CONTENT_MAX_CHARS:
                over_budget = True
            else:
                used += len(content)
                continue
        if not m.get("ref"):
            used += len(content)
            continue
        if len(content) > cap:
            m["content_len"] = len(content)
            m["content"] = content[:cap]
            m["content_truncated"] = True
            if cut is not None:
                cut[m["ref"]] = content
        used += len(m["content"])
    if over_budget:
        result["full_content_budget_chars"] = RECALL_FULL_CONTENT_MAX_CHARS
    return result


async def _full_content_with_budget(agent_id: str, query: str, result: dict, query_vec: list) -> dict:
    """Apply the full_content budget, and give each row it cut its excerpt.

    A full_content recall asks the library for no excerpts, because a row shown
    whole needs none and the response rarely meets the budget. A row the budget
    cuts back to the preview is a preview-cut row like any other, though, and the
    contract gives such a row the part of the record that matched. It is computed
    here, for those rows only, from the same inputs the library would have used:
    the query vector the recall embedded (``query_vec``, filled through
    do_recall's ``query_vec_out``) and the row's whole text.
    """
    cut: dict[str, str] = {}
    result = _apply_full_content_budget(result, cut)
    if not cut or config.RECALL_EXCERPT_CHARS <= 0 or not query.strip():
        return result
    found = await excerpts.for_refs(
        agent_id, list(cut), query, query_vec[0] if query_vec else None,
        config.RECALL_EXCERPT_CHARS, texts=cut,
    )
    for m in result.get("messages", []):
        if m.get("content_truncated") and m.get("ref") in cut and m["ref"] in found:
            m["excerpt"] = found[m["ref"]]["excerpt"]
            m["excerpt_basis"] = found[m["ref"]]["basis"]
    return result


async def do_recall_boundary(
    agent_id: str,
    query: str,
    limit: int,
    deep: bool,
    channel: str,
    exclude_contents: list,
    project_id: str | None,
    source_id: str,
    full_content: bool = False,
    session_key: str = "",
    trace: bool = False,
    time_cue: dict | None = None,
) -> dict:
    pid, warning, error = operating_context.check_project_id(project_id, agent_id, write=False)
    if error:
        # bug-232: `messages` is the documented shape of every recall response (the
        # preview / get_contents workflow tells callers to read it), so the gate
        # refusal carries the empty collection rather than making one path KeyError.
        return {**_oc_reject(error), "messages": []}
    query_vec: list = []
    record = _records_recall(session_key)
    started = time.perf_counter()
    result = await do_recall(
        agent_id,
        query,
        limit,
        deep=deep,
        channel=channel,
        exclude_contents=exclude_contents,
        project_id=pid,
        source_id=source_id,
        session_key=session_key,
        # A full_content response shows rows whole, so the library computes no
        # excerpt for it; the rows its budget cuts get theirs below, from the
        # query vector this call hands back.
        excerpt_chars=0 if full_content else config.RECALL_EXCERPT_CHARS,
        **({"query_vec_out": query_vec} if full_content else {}),
        # The recall log keeps the trace of a call that did not ask for one; it is taken
        # out of the response below, so the caller receives exactly what it asked for.
        **({"trace": True} if trace or record else {}),
        **({"time_cue": time_cue} if time_cue is not None else {}),
        **_recall_seats(),
    )
    if record and "trace" in result:
        await recall_log.keep_recall(
            tool="recall", agent_id=agent_id, project_id=pid, channel=channel, deep=deep, query=query,
            args={"limit": limit, "full_content": full_content, "source_id": source_id,
                  **({"time_cue": time_cue} if time_cue is not None else {})},
            returned=[m.get("ref") for m in result.get("messages") or [] if isinstance(m, dict)],
            ms=(time.perf_counter() - started) * 1000,
            trace=result["trace"] if trace else result.pop("trace"),
        )
    if full_content:
        result = await _full_content_with_budget(agent_id, query, result, query_vec)
    else:
        result = _apply_preview(result)
    return _oc_annotate(result, project_id, pid, warning)


def _recall_seats() -> dict:
    """The options the recall tool passes that change which rows it returns, beyond
    its own arguments: read here for the tool and for a person's ranked search
    (``_ranked_recall``), so the two rank alike.

    The propagation seat is measured on this tool only (cpersona/propagation.py);
    passed only when on, so a recall with it off is called exactly as before.
    """
    return {"propagation_seat": True} if config.RECALL_PROPAGATION_SEAT else {}


async def _vectors() -> dict:
    """What ``/api/v1/state`` says under ``vectors``: whether search by meaning is in
    use, by which model and on which side of the network, and how far the fill of the
    vectors that are missing has come."""
    return {
        **embedding_service.state(),
        "model": embedding_service.model(),
        "remote": embedding_service.remote(),
        **await vector_backfill.state(),
    }


async def _ranked_recall(agent_id: str, query: str, limit: int) -> dict:
    """One agent's recall for a person's search in a client (``/api/v1/search`` with
    ``sort=relevance``, cpersona/dashboard/ranked.py).

    The rows and their order are those the recall tool returns for ``agent_id``,
    ``query`` and ``limit`` with its other arguments left out: the same function, with
    the options the tool adds (``_recall_seats``). It is not a recall: nothing is
    counted, logged or written, and no notice is used up (do_recall's
    ``count_as_recall``). The operating context's project check is not applied, as
    no read of the API applies it.

    The answer carries ``vector``, whether the query was ranked with a vector: "off"
    with no embedding client, "used" when this recall embedded the query or the
    remote vector service answered it, else "unavailable" (the embedding failed and
    recall ranked by its keyword arms). A remote answer leaves no vector here; it is
    told from the embedding health it leaves clear, which a failure elsewhere at the
    same moment could hide.
    """
    query_vec: list = []
    result = await do_recall(
        agent_id, query, limit, count_as_recall=False, query_vec_out=query_vec, **_recall_seats()
    )
    if vector._embedding_client is None:
        state = "off"
    elif query_vec or (
        vector.remote_arm_armed(vector.VECTOR_SEARCH_MODE) and not health.observed_state()["consecutive_failures"]
    ):
        state = "used"
    else:
        state = "unavailable"
    return {**result, "vector": state}


def _records_recall(session_key: str) -> bool:
    """Whether this call goes to the recall log: on, and the session has not paused
    persistence (a paused session writes nothing, the log included)."""
    if not recall_log.enabled():
        return False
    return not session.is_paused_for(session.resolve_session_key(session_key)[0])


async def do_reconstruct_boundary(
    agent_id: str,
    query: str,
    count: int | None,
    top_k: int | None,
    max_hops: int | None,
    max_evidence: int | None,
    deep: bool,
    channel: str,
    project_id: str | None,
    source_id: str,
    session_key: str = "",
    trace: bool = False,
    budget: int | None = None,
    time_cue: dict | None = None,
    lite: bool | None = None,
    mode: str | None = None,
    adjacency_seconds: int | None = None,
) -> dict:
    pid, warning, error = operating_context.check_project_id(project_id, agent_id, write=False)
    if error:
        # Same reasoning as do_recall_boundary: `items` is the documented shape of
        # every reconstruct response, so a refusal carries the empty collection
        # rather than making one path KeyError.
        return {**_oc_reject(error), "items": [], "returned_count": 0}
    # 2.7: a call that names no answer size is answered as "lite". An agent seldom
    # names one, so the size it receives is the one given here; with lite in this
    # place an agent answered as many questions of a registered test. The response
    # without a cap has a name of its own, "full", and the older flag keeps its two
    # meanings: true is "lite", false is "full".
    if mode is None and lite is None:
        mode = MODE_LITE
    lite = bool(lite)
    record = _records_recall(session_key)
    sink: dict | None = {} if record and not trace else None
    started = time.perf_counter()
    result = await do_reconstruct(
        agent_id,
        query,
        count=count,
        top_k=top_k,
        max_hops=max_hops,
        max_evidence=max_evidence,
        deep=deep,
        channel=channel,
        project_id=pid,
        source_id=source_id,
        session_key=session_key,
        trace=trace,
        budget=budget,
        adjacency_seconds=adjacency_seconds,
        lite=lite,
        mode=mode,
        # What _oc_annotate adds below, and what the ACL guard adds after this
        # returns (the resolved_agent_id echo), so that a mode's token cap and
        # used_tokens count them too.
        envelope={**_oc_annotate({}, project_id, pid, warning), **acl.response_echo()},
        **({"time_cue": time_cue} if time_cue else {}),
        **({"trace_sink": sink} if sink is not None else {}),
    )
    traced = result.get("trace") if trace else (sink or {}).get("trace")
    if record and traced is not None:
        await recall_log.keep_recall(
            tool="reconstruct", agent_id=agent_id, project_id=pid, channel=channel, deep=deep, query=query,
            args={"count": count, "top_k": top_k, "max_hops": max_hops, "max_evidence": max_evidence,
                  "budget": budget, "lite": lite, "mode": mode, "source_id": source_id,
                  **({"adjacency_seconds": adjacency_seconds} if adjacency_seconds is not None else {}),
                  **({"time_cue": time_cue} if time_cue else {})},
            returned=[i.get("head_ref") for i in result.get("items") or [] if isinstance(i, dict)],
            ms=(time.perf_counter() - started) * 1000,
            trace=traced,
        )
    # bug-485: no preview cut here. Heads are already cut where they are quoted --
    # to the preview tier with filling off, to RECONSTRUCT_QUOTE_CHARS with it on --
    # so a cut at this boundary could never fire.
    return _oc_annotate(result, project_id, pid, warning)


async def do_recall_with_context_boundary(
    agent_id: str,
    query: str,
    external_context: list,
    limit: int,
    channel: str,
    deep: bool,
    project_id: str | None,
    source_id: str,
    full_content: bool = False,
    session_key: str = "",
) -> dict:
    pid, warning, error = operating_context.check_project_id(project_id, agent_id, write=False)
    if error:
        return {**_oc_reject(error), "messages": []}  # bug-232
    query_vec: list = []
    result = await do_recall_with_context(
        agent_id,
        query,
        external_context=external_context,
        limit=limit,
        channel=channel,
        deep=deep,
        project_id=pid,
        source_id=source_id,
        session_key=session_key,
        # As in do_recall_boundary: the rows the full_content budget cuts get their
        # excerpt below, from the query vector this call hands back.
        excerpt_chars=0 if full_content else config.RECALL_EXCERPT_CHARS,
        **({"query_vec_out": query_vec} if full_content else {}),
    )
    if full_content:
        result = await _full_content_with_budget(agent_id, query, result, query_vec)
    else:
        result = _apply_preview(result)
    return _oc_annotate(result, project_id, pid, warning)


# =============================================================================
# C26 (d): '@auto' is accepted by every project_id-taking tool (the nine
# *_boundary wrappers above, each calling check_project_id), but it used to be
# documented only on store — so the other schemas hid a sentinel the server
# implements. One clause, appended everywhere it is true. The unmapped-agent
# outcome follows check_project_id: a warning, none under enforce='off', and a
# refusal only for a write under enforce='reject' (a bad read filter loses
# nothing, a bad write pollutes a bucket).
#
# bug-186: with no operating context (the default, or an unparsable sidecar)
# the sentinel is not resolved, and a caller that trusted it files writes under
# a literal '@auto' bucket. The second sentence is that warning; the first is
# all the rest a caller acts on, since a response names its own
# operating_context_warning when there is one.
_AUTO_PROJECT_ID_CLAUSE = (
    "'@auto' takes this agent's default from the server's operating context and echoes it as resolved_project_id. "
    "With no operating context configured it is NOT resolved: it is stored and filtered as the literal '@auto', so check resolved_project_id before relying on it."
)

# MCP Tool Registry
# =============================================================================

# 2.5.1 Soft layer (§4): the sidecar's instructions.summary rides the MCP
# initialize response verbatim.
#
# bug-252: it is read ONCE, here, at import time, and it stays that way for the
# life of the process. The SDK's Server keeps the string as an attribute set in
# __init__, and every create_initialization_options() returns that attribute —
# so a client that reconnects to a RUNNING server is re-served this text however
# old it is. Only restarting the process publishes an operator's edit. (A stdio
# client relaunches the server per session and therefore gets one for free; the
# streamable-HTTP transport, where one long-lived process serves every client,
# does not.) The comment here used to claim the opposite — "clients see operator
# edits on reconnect" — which was true of nothing.
#
# The Hard layer is NOT frozen with it: operating_context.get_context() re-parses
# the sidecar whenever its mtime changes, so project_id validation, '@auto'
# resolution and get_operating_context are live within the same process.
#
# CPersona's own guidance comes first. A client that defers tool definitions
# (Claude Code's tool search) shows an agent only the tool names and these
# instructions at session start, so they say when to look for CPersona's tools;
# Claude Code cuts them at 2,048 characters, so the operator's summary follows.
SERVER_INSTRUCTIONS = (
    "CPersona is this agent's long-term memory: decisions, rules, preferences and "
    "findings from earlier sessions, stored as records that can be quoted. Use "
    "reconstruct when a session starts and whenever a question depends on something "
    "from before this conversation; use store when something should outlive this "
    "conversation, and archive_episode when the session ends. get_contents reads a "
    "quoted record further. check_health, list_memories and list_episodes answer "
    "questions about the store itself, through read_ops where the list omits them."
)


def server_instructions(operator_summary: str | None) -> str:
    """The `initialize` instructions: CPersona's guidance, then the operator's summary."""
    if not operator_summary:
        return SERVER_INSTRUCTIONS
    return f"{SERVER_INSTRUCTIONS}\n\n{operator_summary}"


registry = ToolRegistry(
    "cloto-mcp-cpersona",
    instructions=server_instructions(operating_context.instructions_text()),
    version=__version__,
)


# One description, referenced by every schema that takes the key. The parameter is
# not free — each tool that accepts it carries this text in the tool list every client
# loads on every session — so it is written once and kept short on purpose
# (docs/SESSION_IDENTITY_DESIGN.md §6, which also commits to measuring the cost).
_SESSION_KEY_PROPERTY = {
    "type": "string",
    "description": (
        "Opaque session identity you declare — a partition hint, NOT authentication. "
        "It scopes this process's per-session state: the degraded-recall advisory's "
        '"already told you" memory, and which no-persist pause applies to this call. '
        "It does NOT "
        "filter stored data (use agent_id / project_id / channel for that), and it "
        "never reaches the database. Omit it to share one bucket with every other "
        "caller that omits it, which is the behaviour that predates this parameter."
    ),
    "default": "",
    # bug-386: the key is held in process-global maps, so its length is bounded.
    "maxLength": SESSION_KEY_MAX_CHARS,
}

# Arm D of the stage 2 cost decision (design §6): the full text above is kept only
# on recall / recall_with_context, where "does this filter which memories I can
# see?" is the question a reader actually arrives with. Every other keyed tool
# carries this compressed form. It keeps the clause that prevents that misreading
# — dropping it is what makes arm C cheaper — and drops the elaboration around it.
# Measured on the serialized tool list: 509 chars per tool for the full text, 289
# for this one. That difference across twenty tools is what makes stage 2
# affordable; see docs/SESSION_IDENTITY_DESIGN.md §6 for the arms.
_SESSION_KEY_PROPERTY_SHORT = {
    "type": "string",
    "description": (
        "Opaque session identity you declare: a partition hint, not authentication "
        "and not a data filter. Selects which no-persist pause applies to this call. "
        "Omit to share one bucket with every caller that omits it. Full text on "
        "recall."
    ),
    "default": "",
    "maxLength": SESSION_KEY_MAX_CHARS,
}

# The associative-memory declaration (docs/ASSOCIATIVE_MEMORY_DESIGN.md §2),
# declared by `declare_associations` (store carries the typed shape below).
_ASSOCIATIONS_PROPERTY = {
    "type": "object",
    "description": (
        "Associative memory to declare alongside this call: entities the text mentions, "
        "with their aliases, and subject–predicate–object relations. Stored verbatim; the "
        "server extracts nothing and infers nothing. On store, the stored memory is "
        "recorded as mentioning every entity named here and anchors every relation. "
        "Malformed items are reported in the response's associations.dropped and skipped; "
        "the memory is stored regardless. Optional."
    ),
    "properties": {
        "entities": {
            "type": "array",
            "description": "Entities to register (if new) and mark as mentioned. Names and aliases are compared after normalization (NFKC, case-folded, whitespace collapsed), so two that normalize alike name one entity.",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "The canonical name, kept as written."},
                    "aliases": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Other names for the same entity. An alias resolves to at most one entity per scope; a second claim on it is dropped.",
                    },
                },
                "required": ["name"],
            },
        },
        "relations": {
            "type": "array",
            "description": "Declared relations. subject / object are entity names (registered if new) or record refs 'mem:<id>' / 'ep:<id>' of this agent; predicate is free text, normalized. A predicate from the role vocabulary (supports, supersedes, corrects, qualifies, contradicts, temporal_predecessor) on a record → record relation is read by reconstruct as that role.",
            "items": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string"},
                    "predicate": {"type": "string"},
                    "object": {"type": "string"},
                },
                "required": ["subject", "predicate", "object"],
            },
        },
    },
}

# bug-489: the property above speaks of the stored memory and of
# associations.dropped. declare_associations takes the same object with a
# description of its own, and its tool description no longer restates what the
# nested descriptions already carry.
_DECLARE_ASSOCIATIONS_PROPERTY = {
    **_ASSOCIATIONS_PROPERTY,
    "description": "The entities and relations to declare. Malformed items are reported in `dropped` and skipped.",
}

# store's rider: the same object, its shape said in one sentence instead of
# nested schemas. store is loaded with every session (ALWAYS_LOADED_TOOLS), so
# every character here is paid for by sessions that never declare anything; the
# rules are declare_associations', which carries them in full, and malformed
# items are reported per item by the handler rather than refused by a schema.
_STORE_ASSOCIATIONS_PROPERTY = {
    "type": "object",
    "description": (
        "Entities and relations to declare against this memory, as declare_associations "
        "takes them: {entities: [{name, aliases}], relations: [{subject, predicate, object}]}, "
        "subject / object being entity names or 'mem:<id>' / 'ep:<id>' refs. Malformed items "
        "are reported in the response's associations.dropped and skipped; the memory is "
        "stored regardless."
    ),
}

# Session no-persist controls — registered first for discoverability.
async def do_pause_persistence(
    ttl_seconds: int = no_persist.DEFAULT_TTL_SECONDS, session_key: str = ""
) -> dict:
    """Pause persistence for the caller's session (or the shared bucket) for a TTL window.

    ``session_key`` scopes the pause: a declared key silences that session's writes and
    nobody else's, and the response says so in ``scope``. A caller that declares nothing
    lands in the one bucket every keyless caller shares — which under stdio is the
    session, and under the shared HTTP transport is still process-wide.
    """
    key, declared = resolve_session_key(session_key)
    try:
        return session.pause_for(key, declared, ttl_seconds)
    except ValueError as e:
        return error_response(str(e))


async def do_resume_persistence(session_key: str = "") -> dict:
    """Re-enable persistence immediately, clearing this bucket's active TTL.

    A caller clears the bucket its key names and no other: ``was_active`` reports whether
    *this* key was paused. Reaching a different key's pause requires sending that key —
    which nothing prevents, because the key is compared and never verified. The partition
    is between keys, not between callers.
    """
    key, declared = resolve_session_key(session_key)
    return session.resume_for(key, declared)


async def do_persistence_status(session_key: str = "") -> dict:
    """Report whether this caller's writes are currently being skipped, and the TTL left."""
    key, declared = resolve_session_key(session_key)
    return session.pause_status_for(key, declared)


registry.auto_tool(
    "pause_persistence",
    "Pause write operations on this MCP server for an opt-in TTL window (default 1800 "
    "seconds, at most 86400). While "
    # C26 (c): the list was four tools short and omitted the fix-downgrade.
    # bug-166: it also promised a uniform no-op body that only two tools return.
    # `persisted: false` is the one field every skipped write carries, so it is
    # the field to branch on; the id sentinel and the dry-run downgrade are
    # per-tool details, stated here as such rather than as a blanket rule.
    "paused, every write tool — store, declare_associations, archive_episode, update_memory, "
    "delete_memory, delete_episode, delete_agent_data, lock_memory, unlock_memory, update_profile, "
    "import_memories, merge_memories, calibrate_threshold, set_recall_precision — "
    "returns a no-op response carrying `persisted: false`, `dry_run: true` and a "
    "`reason` (with the TTL remaining) instead of writing. Branch on `persisted: false`, "
    'not on an id: an `id` reads `"no-persist"` (store, archive_episode), and the '
    "action-specific id keys (deleted_id / updated_id / locked_id / unlocked_id / "
    "episode_id) are null. check_health and deep_check instead downgrade to "
    "fix=false (repairs_skipped: true). Read tools answer normally, but recall does not "
    "bump recall_count / last_recalled_at. "
    "**Blast radius follows session_key (response `scope`). Pass the same session_key "
    'here and on your write calls and the pause covers that key alone (`scope: "session"`): '
    "a session that sends a different key is neither silenced by it nor able to clear it. "
    "The key is a partition hint, not a credential, so anyone who sends the same string "
    "shares the pause. Omit "
    'it and you arm the bucket every keyless caller shares (`scope: "process"`) — on a '
    "streamable-HTTP deployment one process serves every client, so a keyless pause "
    "silences writes for every other keyless session until resume or TTL elapse, and "
    "those sessions get no signal. Under stdio (one process per client) that bucket is "
    "the session.** This affects only cpersona; pause cscheduler separately.",
    {
        "type": "object",
        "properties": {
            "ttl_seconds": {
                "type": "integer",
                "description": "TTL until automatic resume. Min 1, max 86400 (clamped). Default 1800.",
                "default": no_persist.DEFAULT_TTL_SECONDS,
                "minimum": 1,
                "maximum": no_persist.MAX_TTL_SECONDS,
            },
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
    },
    do_pause_persistence,
    [("ttl_seconds", int, no_persist.DEFAULT_TTL_SECONDS), ("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
)

registry.auto_tool(
    "resume_persistence",
    "Re-enable persistence immediately, clearing this caller's active no-persist TTL. "
    "Returns was_active=true if THIS bucket was paused before the call. **It clears "
    "only the bucket session_key selects (response `scope`): with a session_key, your "
    "own pause and no other session's; without one, the shared keyless bucket, which "
    "on a streamable-HTTP deployment re-enables writes for every other keyless session "
    "too.**",
    {"type": "object", "properties": {"session_key": _SESSION_KEY_PROPERTY_SHORT}},
    do_resume_persistence,
    [("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
)

registry.auto_tool(
    "persistence_status",
    "Report whether persistence is currently paused and the TTL remaining (in "
    "seconds). It reports the bucket session_key selects (response `scope`), not the "
    "server as a whole: with a session_key it answers for your session only, so "
    "`paused: false` here does not mean no other session is paused. Without one it "
    "reflects the bucket every keyless caller shares, which on a streamable-HTTP "
    "deployment means `paused: true` may have been armed by a different keyless session.",
    {"type": "object", "properties": {"session_key": _SESSION_KEY_PROPERTY_SHORT}},
    do_persistence_status,
    [("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=True),
)


async def do_get_operating_context(section: str = "") -> dict:
    """Serve the operator-owned operating context (v2.5.1, read-only).

    No args → preview tier (revision, summary, registry, defaults, section
    names). section="X" → that doctrine section's full body. The write path is
    the filesystem, deliberately not MCP (§7).
    """
    context = operating_context.get_context()
    if context is None:
        state = operating_context.load_state()
        if not state["enabled"]:
            reason = "disabled (CPERSONA_OPERATING_CONTEXT=off)"
        elif state["parse_error"]:
            reason = f"sidecar unusable: {state['parse_error']}"
        else:
            reason = f"no sidecar file at {state['path']}"
        # bug-1011: where the sidecar lives is the operator's view. A caller without
        # read on every agent gets its file name only, the copy of the path in an OS
        # error included, as a check_health scoped to one agent does.
        if not acl.caller_holds_every_agent(acl.PERM_READ):
            reason = checks_module.without_host_path(reason, state["path"])
        return {"ok": False, "enabled": False, "error": f"operating context is dormant — {reason}"}
    if section:
        body = context.doctrine.get(section)
        if body is None:
            return {
                "ok": False,
                "error": f"unknown doctrine section '{section}'",
                "doctrine_sections": sorted(context.doctrine),
            }
        return {"ok": True, "context_revision": context.revision, "section": section, "body": body}
    return {
        "ok": True,
        "context_revision": context.revision,
        "instructions_summary": context.summary,
        "registry": {"project_ids": context.project_ids, "enforce": context.enforce},
        "defaults": context.defaults,
        "doctrine_sections": sorted(context.doctrine),
    }


registry.auto_tool(
    "get_operating_context",
    "Read the server-served operating context (v2.5.1): the operator-owned doctrine "
    "distributed to every connected client. Without arguments returns the preview tier "
    "— context_revision, instructions_summary, project_id registry (+ enforce mode), "
    "@auto defaults, and doctrine section names. Pass section to fetch one section's "
    "full body. Read-only: the context is edited by the operator on the filesystem "
    "(~/.cpersona/operating-context.toml), never via MCP.",
    {
        "type": "object",
        "properties": {
            "section": {
                "type": "string",
                "description": "Doctrine section name to fetch in full (from doctrine_sections). Empty = preview tier.",
                "default": "",
            },
        },
    },
    do_get_operating_context,
    [("section", str, "")],
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "store",
    # This text is loaded with every session, so it says each thing once: what an
    # argument takes is in that argument's description, and here is what the
    # response means. Fields that explain themselves when they appear (embedded,
    # nodes) are not introduced.
    "Store a memory for later recall: put the text in content. "
    # b1-1 (2.5.2b1, CONTRACT BREAK): `result` replaces the old `skipped` flag.
    "Every response carries result, the one field to branch on: "
    "'stored' (a new row, with its id; truncated:true when the text was cut to the "
    "length cap), 'skipped' (nothing written and nothing wrong: a duplicate id, or "
    "content already stored under the same source id), or "
    "'rejected' (ok:false, nothing written; reason is human-readable, not a stable token). "
    # bug-141: the no-persist branch has its own shape — document it so
    # consumers branch on `persisted`, not on key presence.
    "While pause_persistence is in force nothing is written and the response carries "
    "persisted:false, which tells a paused write from a duplicate.",
    {
        "type": "object",
        "properties": {
            "content": {
                "type": "string",
                # bug-168: "skipped" means ok:true in this tool's own
                # vocabulary, so the old wording told callers to treat a
                # refusal as a harmless no-op.
                "description": "The text to store; a [Memory from …] annotation is removed anywhere in it, and text left empty is refused with ok:false, result:'rejected'.",
            },
            "agent_id": {
                "type": "string",
                "description": "Agent identifier. May be omitted when this connection can write to exactly one agent; the response names the one used as resolved_agent_id.",
            },
            "id": {
                "type": "string",
                "maxLength": config.MAX_KEY_FIELD_LENGTH,
                "description": "Optional caller id: a later store with the same id in the same project is skipped as a duplicate.",
            },
            "source": {
                # Object-only at the top level, unlike message.source below: the
                # registry extracts this field with the dict validator, so a string
                # sent here would reach the handler as "omitted" (the bug-398
                # class). The schema refuses it instead, where the caller sees it.
                "type": "object",
                "description": (
                    "Who produced the content, {type, id, name}. Default: "
                    "{type:'Agent', id:<agent_id>}. Pass {} only when the producer is unknown."
                ),
                "properties": {
                    "type": {
                        "type": "string",
                        # bug-233: NO `enum` here. The MCP SDK validates every call
                        # against inputSchema before dispatch, so an enum of the
                        # canonical values rejected the legacy spellings the next
                        # sentence promises to fold. The list stays in the
                        # description, derived from utils.CANONICAL_SOURCE_TYPES /
                        # _TYPE_ALIASES so it cannot drift from the write seam.
                        "description": (
                            "One of "
                            + ", ".join(f"'{t}'" for t in CANONICAL_SOURCE_TYPES)
                            + "; legacy spellings are folded (" + source_type_alias_summary() + ")."
                        ),
                    },
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                },
            },
            "timestamp": {
                "type": "string",
                "maxLength": config.MAX_TIMESTAMP_LENGTH,
                "description": "ISO-8601 with an offset, e.g. '2026-07-22T12:00:00+00:00'; one this server cannot read is refused. Default: now.",
            },
            "metadata": {
                "type": "object",
                "description": (
                    # Bounded since 2.5.2b1. Unlike content, refused rather than cut:
                    # a truncated JSON document is not a JSON document.
                    f"Free-form JSON, at most {config.MAX_METADATA_LENGTH} characters serialised "
                    "(source has the same cap). Larger is rejected, not truncated."
                ),
            },
            "lock": {
                "type": "boolean",
                "description": "Also lock the memory against edits and deletion, as lock_memory does; the response says locked. Default false.",
                "default": False,
            },
            "message": {
                # The pre-2.6.6 form, typed but no longer described: its fields are
                # the top-level ones above. source keeps the shapes the write seam
                # folds (bug-233 / bug-398: a bare 'user' / 'assistant' word, null).
                "type": "object",
                "description": "The older form of content, id, source, timestamp and metadata. Use it or those, not both.",
                "properties": {
                    "content": {"type": "string"},
                    "id": {"type": "string", "maxLength": config.MAX_KEY_FIELD_LENGTH},
                    "source": {
                        # bug-398: the shapes the write seam folds. bug-140: null and
                        # {} converge at the write seam; recall echoes {} for both.
                        "type": ["object", "string", "null"],
                        "description": "Also a bare 'user' / 'assistant' word, or null, stored as the anonymous {}.",
                    },
                    "timestamp": {"type": "string", "maxLength": config.MAX_TIMESTAMP_LENGTH},
                    "metadata": {"type": "object"},
                },
            },
            "channel": {
                "type": "string",
                "maxLength": config.MAX_KEY_FIELD_LENGTH,
                "description": "Memory channel for context separation (e.g. 'chat'). Default: '' (shared).",
            },
            "project_id": {
                "type": "string",
                "maxLength": config.MAX_KEY_FIELD_LENGTH,
                "description": (
                    "Isolation bucket; omit or '' for the global pool (a read in 'X' returns "
                    "'X' and the global pool). " + _AUTO_PROJECT_ID_CLAUSE
                ),
            },
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
            "associations": _STORE_ASSOCIATIONS_PROPERTY,
        },
    },
    do_store_boundary,
    [
        ("agent_id", str, None),
        ("message", dict),
        ("channel", str, ""),
        ("project_id", str, ""),
        ("session_key", str, ""),
        ("associations", dict, None),
        ("content", str, None),
        ("id", str, ""),
        ("source", dict, _SOURCE_OMITTED),
        ("timestamp", str, ""),
        ("metadata", dict, None),
        ("lock", bool, False),
    ],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
)

registry.auto_tool(
    "declare_associations",
    "Declare associative memory after the fact: entities with aliases, and "
    "subject–predicate–object relations, recorded verbatim and walked by "
    "reconstruct. The server extracts nothing and infers nothing — coverage is "
    "exactly what was declared. `anchor_ref` names the record "
    "(`mem:<id>` / `ep:<id>`) the declaration is evidenced by: every entity named "
    "is recorded as mentioned by it and every relation carries it. "
    "Malformed items are reported in `dropped` and skipped; nothing else in the call "
    "is refused for them. `retract` removes relations by id and mentions by "
    "{entity, ref} — the only way a declaration leaves the store. "
    "Response: {ok, result:'declared', entities:[{id, name, created}], mentions, "
    "relations:[ids], dropped:[{item, reason}], retracted?:{relations, mentions}}. "
    "Under pause_persistence nothing is written (result:'skipped', persisted:false).",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent identifier"},
            "associations": _DECLARE_ASSOCIATIONS_PROPERTY,
            "anchor_ref": {
                "type": "string",
                "description": "The record this declaration is evidenced by: 'mem:<id>' or 'ep:<id>' of this agent. Optional.",
                "default": "",
            },
            "retract": {
                "type": "object",
                "description": "Declarations to remove: {relations: [relation ids], mentions: [{entity: <entity id>, ref: 'mem:<id>'}]}. Only this agent's rows are touched.",
                "properties": {
                    "relations": {"type": "array", "items": {"type": "integer"}},
                    "mentions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"entity": {"type": "integer"}, "ref": {"type": "string"}},
                        },
                    },
                },
            },
            "channel": {
                "type": "string",
                "description": "Memory channel the declaration belongs to. Default: '' (shared).",
            },
            "project_id": {
                "type": "string",
                "description": "Project the declaration belongs to. Optional — omit or pass '' for the global pool. " + _AUTO_PROJECT_ID_CLAUSE,
            },
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["agent_id"],
    },
    do_declare_associations_boundary,
    [
        ("agent_id", str),
        ("associations", dict, None),
        ("anchor_ref", str, ""),
        ("retract", dict, None),
        ("channel", str, ""),
        ("project_id", str, ""),
        ("session_key", str, ""),
    ],
    # Destructive because of `retract`, which deletes relations and mentions (bug-458):
    # hosts gate approval on the hint, so it names the worst thing a call can do.
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True),
)

registry.auto_tool(
    "traverse",
    "The neighbourhood of a declared entity, as a graph: the entity named, its aliases, "
    "the entity -> entity relations declared on it and on what they reach, up to `max_hops` "
    "in either direction, and the refs of the records that mention each entity. Only what "
    "was declared (declare_associations, or `associations` on store); nothing is inferred. "
    "No record text: expand a ref with get_contents. "
    "`entity` is a name or an alias, compared after normalization; when it names more than "
    "one entity this call can read (a project's and the global pool's), all are starts. "
    "ORDER: entities by hops, then by the most recently declared relation that reached them, "
    "then by id; mentions by record id; relations most recently declared first. "
    "`limit` bounds both the entities returned and the refs listed per entity. "
    "Response: {entity, max_hops, limit, entities:[{id, name, hops, aliases?, mentions?, "
    "mentions_omitted?}], relations:[{id, subject, predicate, object, declared_by, "
    "declared_at, anchor_ref?}] (subject/object are entity ids from `entities`; a relation "
    "is listed when both ends are), entities_omitted?, bounds?:{omitted:[max_hops | limit]}, "
    "reason?:'no_such_entity'}. Relation ids are what declare_associations' `retract` takes. "
    "Records are listed only when this call could read them: the project, channel and "
    "source_id filters apply as in recall.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent identifier"},
            "entity": {"type": "string", "description": "A declared entity name or alias."},
            "max_hops": {
                "type": "integer",
                "minimum": 0,
                "maximum": associations_module.TRAVERSE_MAX_HOPS,
                "default": 1,
                "description": "Relations to follow from the entity, in either direction. 0 returns the entity alone.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "default": 20,
                "description": "Maximum entities returned, and maximum mentioning refs listed per entity.",
            },
            "channel": {"type": "string", "description": "Memory channel filter -- same semantics as in `recall`."},
            "project_id": {
                "type": "string",
                "description": "γ filter -- same semantics as in `recall`. " + _AUTO_PROJECT_ID_CLAUSE,
            },
            "source_id": {
                "type": "string",
                "description": "Per-user source filter on the mentioning records -- same semantics as in `recall`.",
            },
        },
        "required": ["agent_id", "entity"],
    },
    do_traverse_boundary,
    [
        ("agent_id", str),
        ("entity", str),
        ("max_hops", int, 1),
        ("limit", int, 20),
        ("channel", str, ""),
        ("project_id", str, None),
        ("source_id", str, ""),
    ],
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "recall",
    # Cut to Claude Code's 2,048-character description limit with the reading rules
    # first; the preview tier and excerpts are specified in
    # docs/RECALL_PREVIEW_TIER_DESIGN.md.
    "Recall memories by multi-strategy search (vector + FTS5 + keyword). To answer a "
    "question from memory, prefer `reconstruct`: it returns items that quote the rows "
    "supporting them, within a character budget. "
    "Rows come in ascending order of relevance: the LAST row is the best match "
    "(docs/behavior-contracts.md section 1). "
    # The rescue keys on rows the cosine backfill marked, and that backfill runs only
    # when confidence orders recall (memory_handlers._confidence_orders).
    "`gate_fallback: true` (absent otherwise) means every candidate fell below the "
    "quality gate and the below-gate lexical matches were returned: treat them as "
    "low-confidence. That rescue runs only with CPERSONA_CONFIDENCE_ENABLED=true and "
    "CPERSONA_CONFIDENCE_ORDERING=legacy; otherwise an all-below-gate recall is empty. "
    "`suggestion` (absent otherwise) is something only the user can decide, such as "
    "building the coarse index a time cue needs once this scope has outgrown the scan "
    "window. Relay its message, and run the fix it names, if any, only if the user agrees. "
    "Content is a preview of the record's start by default. A row the preview cut also "
    # Rendered from the configuration, which is what bounds the served excerpt.
    "carries `excerpt`, the part of the record that matched the query (at most "
    f"{config.RECALL_EXCERPT_CHARS} characters, CPERSONA_RECALL_EXCERPT_CHARS, 0 = none; "
    "passages joined by ' … ' in text "
    "order), and `excerpt_basis` (blocks / lexical / start). Read the excerpt before "
    "expanding a row with get_contents(refs). `full_content=true` returns whole rows, "
    "capped at 200,000 characters per response: rows past it fall back to the preview "
    "and the response carries `full_content_budget_chars`. "
    "Each scored row carries `match_reason` {signal, score, ...}: `signal` is the branch "
    "the quality gate keyed on (rsf > cosine > rrf), the other keys are the "
    "per-retriever contributions, and `prior` is the age weight when one ordered the "
    "row. An enabled confidence score is returned beside each row but neither orders "
    "nor gates it (unless CPERSONA_CONFIDENCE_ORDERING=legacy). Unscored rows (cascade "
    "FTS/keyword) have no match_reason.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent identifier"},
            "query": {"type": "string", "description": "Search query (empty returns recent memories)"},
            "limit": {
                "type": "integer",
                "description": "Per-retriever search depth, not a pure response cap: the value is handed to each retrieval channel (vector / episode FTS / keyword) as its top-K, so lowering it shrinks the candidate pool itself — rows beyond the depth are unreachable at any gate value, and score normalization / autocut operate on the smaller pool, which can also reorder what remains. Fewer rows than this may be returned, and more: "
                # The held places sit beside the count: do_recall appends them after the
                # gate and the cut, and providers.check_recall_count allows for them.
                f"places held beside it add up to {blocks.BLOCK_RESERVATION} rows the block arm reached, which the "
                "quality gate does not judge (CPERSONA_BLOCK_RETRIEVAL_ENABLED, on by default), and any "
                "`time_cue`, far or propagation seats. (Agent-facing cap; the library layer accepts up to the scan window for direct callers.)",
                "default": 10,
                "minimum": 0,
                "maximum": 100,
            },
            "deep": {
                "type": "boolean",
                "description": "Deep recall — halves the quality gate (and the calibrated fused gate), so weaker matches are admitted. It also disables time and completion decay, which are inert unless CPERSONA_CONFIDENCE_ENABLED=true, and the age weight (CPERSONA_PRIOR_AGE_RATE, off by default), and it does NOT widen the scan window (CPERSONA_MAX_MEMORIES) — deep is about how weak a match may be, not how far back the search reaches.",
                "default": False,
            },
            "channel": {
                "type": "string",
                "description": "Filter memories by channel (e.g. 'chat', 'discord'). Default: '' (all channels).",
            },
            "exclude_contents": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Normalized content strings to exclude from results (starts-with match). "
                "Used to prevent duplication with conversation context already known to the caller. "
                # bug-399: the starts-with rule holds only above a floor that was
                # stated on no surface, while recall_with_context builds this list
                # from every external_context entry -- so short conversational turns
                # land under it in ordinary use and the caller gets back the
                # duplication the parameter exists to prevent. The floor itself is
                # deliberate (bug-217) and is not what changes here.
                f"bug-399: the starts-with rule holds only at or above {utils.EXCLUDE_PREFIX_MIN_CHARS} characters. "
                "A shorter entry has to EQUAL the stored content (after the normalization this parameter "
                "already asks for: stripped and lower-cased) — a short prefix would otherwise suppress every "
                "memory beginning with it, inside the retrievers and with nothing in the response reporting "
                "the exclusion. Size entries at or above that length when you mean a prefix.",
            },
            "session_key": _SESSION_KEY_PROPERTY,
            "project_id": {
                "type": "string",
                "description": (
                    "v2.4.17 γ filter. Omit → no filter (all projects). "
                    "'' → global pool only. 'X' → 'X' bucket ∪ global pool. "
                    "Threaded through cascade / RRF / vector / FTS / keyword paths. "
                    + _AUTO_PROJECT_ID_CLAUSE
                ),
            },
            "source_id": {
                "type": "string",
                "description": (
                    "v2.4.20 per-user source filter. Empty (default) = no filter. "
                    "Non-empty = match against json_extract(source, '$.id'): a value "
                    "ending in a letter or digit matches that one id exactly, e.g. "
                    "'discord:12345' to restrict to one Discord user; a value ending in "
                    "any other character is a prefix, e.g. 'discord:' to scope to all "
                    "Discord-sourced memories. "
                    # C26 (e): the exception is real behaviour, not an edge case —
                    # the session-start grounding path relies on it.
                    "Episodes carry no per-user source tagging, so they are skipped "
                    "when this is set — UNLESS channel is also set, which scopes "
                    "episodes to one conversation and re-admits them."
                ),
                "default": "",
            },
            "full_content": {
                "type": "boolean",
                "default": False,
                "description": (
                    "v2.5.0 preview tier opt-out. By default message content longer than "
                    "the preview cap (CPERSONA_RECALL_PREVIEW_CHARS, default 500) is "
                    "returned as a pure prefix with content_truncated/content_len markers; "
                    "each message's `ref` expands via get_contents. true returns full text."
                ),
            },
            "trace": {
                "type": "boolean",
                "default": False,
                "description": (
                    "2.6 recall trace: true adds `trace` to the response — which rows each stage "
                    "(retrieval arms, fusion, quality gate, autocut, final order, count cut, reserved "
                    "seats) kept, dropped or reordered, and why, with ranks and scores. It carries "
                    "references only, never stored text, and is not stored on the server. "
                    "trace_version identifies its shape. False (the default) returns the response "
                    "unchanged."
                ),
            },
            "time_cue": {
                "type": "object",
                "description": (
                    "2.6: when the answer was stored, as far as you remember. Give after and/or "
                    "before (a date YYYY-MM-DD, which includes that whole day, or an ISO-8601 "
                    "timestamp), or ago, plus confidence. The server also searches that period. "
                    "Among the rows it returns anyway, one found there moves up by at most 3 / 2 / 1 "
                    "places (sure / likely / vague), and as many extra seats (3 / 2 / 1) hold the best "
                    "records that search found which the answer does not already hold: one no other "
                    "search reached, or one the count cut. The returned rows are those of a recall "
                    "without the cue, reordered, plus at most those seats: no row is removed or re-scored, "
                    "and which rows pass the quality gate does not change. If the period holds nothing it is widened once, one "
                    "confidence step. likely widens the period by half its length on each side, "
                    "vague by its whole length. The response then carries time_cue: the period "
                    "searched, whether it was widened, how many rows moved and how many seats were "
                    "used, and remainder when the period held more records than the vector search "
                    "reads and no coarse index could search the rest. Pass it only when the request itself says when (a date, a month, "
                    "\"last week\", \"in the spring\"); omit it when the request names no time, and "
                    "never fill it with today's date or a guess. A cue whose own period starts "
                    "within the last 24 hours (today, or later) is not used: the rows are those of "
                    "a recall without a cue, and time_cue in the response says ignored. A cue that "
                    "cannot be read returns an error and no messages."
                ),
                "properties": {
                    "after": {"type": "string"},
                    "before": {"type": "string"},
                    "ago": {
                        "description": (
                            'Relative to now: {"unit": "days" | "weeks" | "months", "value": N} '
                            "names the unit-long period centred N units ago (a month is 30 days); "
                            '"long_ago" names the oldest third of what this scope holds.'
                        ),
                        "oneOf": [
                            {
                                "type": "object",
                                "properties": {
                                    "unit": {"type": "string", "enum": ["days", "weeks", "months"]},
                                    "value": {"type": "integer", "minimum": 0},
                                },
                                "required": ["unit", "value"],
                                "additionalProperties": False,
                            },
                            {"type": "string", "enum": ["long_ago"]},
                        ],
                    },
                    "confidence": {"type": "string", "enum": ["sure", "likely", "vague"]},
                },
                "required": ["confidence"],
                "additionalProperties": False,
            },
        },
        "required": ["agent_id", "query"],
    },
    do_recall_boundary,
    [
        ("agent_id", str),
        ("query", str),
        ("limit", int, 10),
        ("deep", bool, False),
        ("channel", str, ""),
        ("exclude_contents", list, []),
        ("project_id", str, None),
        ("source_id", str, ""),
        ("full_content", bool, False),
        ("session_key", str, ""),
        ("trace", bool, False),
        ("time_cue", dict, None),
    ],
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "recall_with_context",
    "Recall memories and merge with external conversation context. "
    "Automatically deduplicates, sorts chronologically, and returns a unified list. "
    "Replaces separate recall + manual merge in the caller. "
    "Content is preview-tiered by default — see recall's full_content / get_contents "
    "(full_content shares recall's 200k-char response budget, bug-211); a recalled row the "
    "preview cut carries excerpt / excerpt_basis as recall's do. "
    # audit C13: disclose the asymmetry instead of leaving it invisible.
    "Every external_context entry's content filters the recall (the caller already "
    "holds that text), but only role=user / role=assistant entries are merged into "
    "messages. When entries of other roles are present the response carries "
    # bug-172: the disclosure fires whenever such entries carry content, without
    # checking that a memory was in fact dropped — claiming suppression happened
    # overstated it. It reports what CAN filter invisibly, not what did.
    "context_filter_only={roles:[...]} — those entries filtered the recall without "
    "appearing in the output, whether or not they dropped a memory this time. "
    # bug-291/bug-292: the entry shape is declared now, so a mismatch is reportable.
    "context_field_issues={entries:[{index, fields}]} (absent otherwise) names entries "
    "whose declared field was not a string: it was read as absent and the entry merged "
    "without it. CPERSONA_EXTERNAL_CONTEXT_MODE=reject refuses such a call instead. "
    "gate_fallback=true (absent otherwise) is forwarded from the underlying recall: every "
    "candidate fell below the quality gate and the below-gate lexical matches were returned "
    "— treat them as low-confidence. Only CPERSONA_CONFIDENCE_ORDERING=legacy with "
    "confidence on does that; otherwise such a recall contributes no rows.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent ID"},
            "query": {"type": "string", "description": "Search query"},
            "external_context": {
                "type": "array",
                # bug-163: the item shape was advertised in prose only, so a
                # caller had no schema-level statement that role / content are
                # strings. The server coerces either way (_ctx_role/_ctx_content);
                # this states the intent the handler assumes.
                # bug-292: the three fields below were read by the handler and named
                # only in the free-text description, which nothing validates
                # against. A caller reading the schema had no statement that a
                # timestamp was even consulted -- so their conversation merged
                # undated -- and no statement of what any of them must be.
                # additionalProperties stays open by design: a caller sending its
                # own bookkeeping alongside these keeps working.
                # bug-387: the five fields below declared `type: string` as a
                # statement of intent, but the SDK validates arguments against
                # inputSchema before dispatch — so the boundary refused every
                # non-string and the fail-soft reading this tool documents (the
                # field is read as absent, the entry is merged, the call answers
                # with context_field_issues) was unreachable over MCP, along
                # with the `warn` default and the `off` setting of
                # CPERSONA_EXTERNAL_CONTEXT_MODE. Worse, the SDK's error result
                # carries no `messages` key at all, against the bug-232 rule
                # that a failing recall still answers with `messages: []`. The
                # expectation each field states is kept in its description,
                # where it informs a caller without deciding the call.
                "items": {
                    "type": "object",
                    "properties": {
                        "role": {
                            "description": "'user' or 'assistant'; other roles filter the recall without being merged. A string — a value that is not one is read as absent and reported in context_field_issues.",
                        },
                        "content": {
                            "description": "The entry's text. A string — a value that is not one is read as absent and reported in context_field_issues.",
                        },
                        "name": {
                            "description": "Display label for a role=user entry; becomes source.name, and source.id when user_id is absent. Default 'User'. A string — a value that is not one is read as absent and reported in context_field_issues.",
                        },
                        "user_id": {
                            "description": "Stable id for a role=user entry; becomes source.id as 'discord:<user_id>'. A string — a value that is not one is read as absent and reported in context_field_issues.",
                        },
                        "timestamp": {
                            "description": "ISO-8601 stamp deciding where this entry lands in the merged chronology. An entry without one — or with one that names no instant — sorts ahead of every dated message. A string — a value that is not one is read as absent and reported in context_field_issues.",
                        },
                    },
                },
                "description": "Conversation history entries [{role, content, name?, user_id?, timestamp?}, ...]. Every declared field is a string; one that is not is read as absent and reported in context_field_issues (CPERSONA_EXTERNAL_CONTEXT_MODE).",
            },
            "limit": {
                "type": "integer",
                "description": "Per-retriever search depth for the underlying recall, not a pure response cap — same semantics as recall's limit: lowering it shrinks the candidate pool itself, not just the rows returned. (Agent-facing cap; the library layer accepts up to the scan window for direct callers.)",
                "default": 10,
                "minimum": 0,
                "maximum": 100,
            },
            "channel": {"type": "string", "description": "Memory channel filter"},
            "deep": {"type": "boolean", "description": "Deep recall — same semantics as in `recall`: halves the quality gate so weaker matches are admitted.", "default": False},
            "project_id": {
                "type": "string",
                "description": "v2.4.17 γ filter — passed through to recall. Same semantics as in `recall`. " + _AUTO_PROJECT_ID_CLAUSE,
            },
            "source_id": {
                "type": "string",
                "description": "v2.4.20 per-user source filter — passed through to recall. Same semantics as in `recall`.",
                "default": "",
            },
            "full_content": {
                "type": "boolean",
                "default": False,
                "description": "v2.5.0 preview tier opt-out — same semantics as in `recall`.",
            },
            "session_key": _SESSION_KEY_PROPERTY,
        },
        "required": ["agent_id", "query"],
    },
    do_recall_with_context_boundary,
    [
        ("agent_id", str),
        ("query", str),
        ("external_context", list, []),
        ("limit", int, 10),
        ("channel", str, ""),
        ("deep", bool, False),
        ("project_id", str, None),
        ("source_id", str, ""),
        ("full_content", bool, False),
        ("session_key", str, ""),
    ],
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "get_contents",
    # What a caller needs to form a ref and to read what comes back. The reasons an
    # exact range can be refused are named by the response; the two given here are
    # the ones a caller can do something about.
    "Read stored records in full, or the part of one that a range names. A ref is "
    "'mem:<id>' / 'ep:<id>' as reconstruct and recall return them, an item's `expand` "
    "passed as it is, or a range object: {ref, node: i} or {ref, node: [first, last]} "
    "(inclusive; `block` likewise) for the numbered pieces of a long record, e.g. a "
    "reconstruct quote's index and its neighbours, or {ref, span: [start, end]} for "
    "characters of the stored text (an episode's summary without its '[Episode] ' "
    "label). A range's item carries the slice as `content`, and `range` says what was "
    "served. A range that cannot be served exactly is never widened to the whole "
    "record: it comes back in `unresolved` as {ref, reason}, e.g. no_current_nodes (a "
    "short record has no nodes, and a new long one gets them shortly after store) or "
    "stale_revision (the record was rewritten since the `revision` its `expand` "
    "carried). The batch shares a 40,000-character budget: records are never cut to "
    "fit, refs past it come back in `deferred` for a second call, and one record "
    "larger than the budget is still returned whole.",
    {
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": "Agent identifier; another agent's refs come back in `missing`",
            },
            "refs": {
                "type": "array",
                "items": {
                    "anyOf": [
                        {"type": "string"},
                        {
                            "type": "object",
                            "properties": {
                                "ref": {"type": "string"},
                                "node": {
                                    "anyOf": [
                                        {"type": "integer", "minimum": 0},
                                        {
                                            "type": "array",
                                            "items": {"type": "integer", "minimum": 0},
                                            "minItems": 2,
                                            "maxItems": 2,
                                        },
                                    ]
                                },
                                "block": {
                                    "anyOf": [
                                        {"type": "integer", "minimum": 0},
                                        {
                                            "type": "array",
                                            "items": {"type": "integer", "minimum": 0},
                                            "minItems": 2,
                                            "maxItems": 2,
                                        },
                                    ]
                                },
                                "span": {
                                    "type": "array",
                                    "items": {"type": "integer", "minimum": 0},
                                    "minItems": 2,
                                    "maxItems": 2,
                                },
                                "revision": {"type": "string"},
                            },
                            "required": ["ref"],
                        },
                    ]
                },
                "maxItems": 20,
                "description": (
                    "Refs, `expand` objects or range objects, at most 20 per call; a range "
                    "object names at most one of node / span / block"
                ),
            },
        },
        "required": ["agent_id", "refs"],
    },
    do_get_contents,
    [("agent_id", str), ("refs", list, [])],
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "reconstruct",
    # Claude Code shows a tool description only up to 2,048 characters, and this text
    # is loaded with every session, so it keeps what a caller acts on, most important
    # first, and says each thing once: an argument's own rules are in that argument's
    # description. The contract lives in docs/RELIABLE_RECALL_2_6.md section 7.
    "The way to answer a question from memory. Returns up to `count` ITEMS (10 by "
    "default): units of memory, each quoting verbatim its most relevant record. "
    "`content` is the parts of that record that matched the query. No model is called "
    "and nothing is summarised. "
    "COUNT IS A CEILING, not a fill target or a search depth: fewer items is a normal "
    "result and carries `shortfall_reason`, and a few reserved items (`reserved_count`) "
    "may follow the window. When items are missing evidence raise `top_k`, not `count`. "
    # A quote carries `node` or `block` by how its record is split (reconstruct._quote);
    # a filled head quote carries neither, and its `expand` is the next read.
    "READ FURTHER IN STEPS with get_contents, smallest first: an item's `expand` as it "
    "is, then the neighbours "
    "of a quote's `node` or `block` index ({ref, node: [i-1, i+1]}, or block), and "
    "the bare `head_ref`, the whole record, last. "
    "ITEM: `claims` lists the retained rows newest first (`ref`, `as_of`, `why`, `hops`, "
    "`roles`); `excerpts` quote the other claims. `roles[].role` names what the "
    "REFERENCED row is to this claim (supports / supersedes / corrects / qualifies / "
    "contradicts / temporal_predecessor); ignore a role you do not know. `conflicts` "
    "appears only when two rows cannot be ordered. "
    "A response adds fields only when the server did something other than asked "
    "(count_policy, budget_policy, `bounds`, gate_fallback); their absence does not "
    "say the items suffice or that the whole store was searched. Full contract: "
    "docs/RELIABLE_RECALL_2_6.md section 7.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent identifier"},
            "query": {"type": "string", "description": "Search query (empty returns recent memories)"},
            "count": {
                "type": "integer",
                "minimum": 0,
                "description": (
                    "Ceiling on the items returned. Omit to take the server default (10 "
                    "unless configured)."
                ),
            },
            "top_k": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": (
                    "Candidate depth: how many rows the retrieval hands to bundling, "
                    "independently of `count`."
                ),
            },
            "max_hops": {
                "type": "integer",
                "minimum": 0,
                "maximum": associations_module.TRAVERSE_MAX_HOPS,
                "description": (
                    "Relation hops the walk may follow from an item's candidates through declared "
                    "entity -> entity relations, at most "
                    f"{associations_module.TRAVERSE_MAX_HOPS}. Followed only under mode \"full\"; 0 adds no walked evidence."
                ),
            },
            "max_evidence": {
                "type": "integer",
                "minimum": 1,
                "maximum": associations_module.TRAVERSE_MAX_LIMIT,
                "description": (
                    "Maximum retained rows per item, at most "
                    f"{associations_module.TRAVERSE_MAX_LIMIT}. A cut is counted in the item's "
                    "claims_omitted."
                ),
            },
            "deep": {
                "type": "boolean",
                "description": "Admit weaker matches to the candidates. It does not reach further back in time.",
            },
            "channel": {"type": "string", "description": "Memory channel filter"},
            "project_id": {
                "type": "string",
                "description": (
                    "Omit to read every project; '' reads the global pool only; 'X' reads "
                    "'X' and the global pool. " + _AUTO_PROJECT_ID_CLAUSE
                ),
            },
            "source_id": {
                "type": "string",
                "description": (
                    "Keep only records whose source id is this value, or begins with it when "
                    "it ends in a character that is not a letter or digit (e.g. 'discord:'). "
                    "Episodes carry no source and are left out when this is set, unless "
                    "channel is set too."
                ),
            },
            "trace": {"type": "boolean", "description": "Add the audit for diagnosis: candidate refs, cluster membership and the candidate search's own trace. No text is added."},
            "budget": {
                "type": "integer",
                "minimum": 1,
                "description": (
                    "Characters of quoted text (item `content` plus `excerpts`) the response "
                    "may carry. Excerpts are omitted before any item is, so a small budget "
                    "shortens items and never removes one. Omit for the server default."
                ),
            },
            "session_key": {
                "type": "string",
                "description": (
                    "Opaque session identity you declare: a partition hint, not authentication "
                    "and not a data filter. Forwarded to the candidate recall."
                ),
                "maxLength": SESSION_KEY_MAX_CHARS,
            },
            "time_cue": {
                "type": "object",
                "description": (
                    "When the answer was stored, only if the request itself says when (a date, "
                    "a month, \"last week\"): {after and/or before: 'YYYY-MM-DD' or an ISO-8601 "
                    "timestamp, or ago: {unit: 'days' | 'weeks' | 'months', value: N} or "
                    "'long_ago'; confidence: 'sure' | 'likely' | 'vague'}. Rows stored in that "
                    "period move up; none is removed. Never fill it with today's date or a "
                    "guess: a period that starts within the last 24 hours is ignored."
                ),
            },
            "mode": {
                "type": "string",
                "enum": ["lite", "pro", "full"],
                "description": (
                    "A named answer size. \"lite\" and \"pro\" return JSON of at most `cap` "
                    "cl100k_base tokens, a notice for the user aside. "
                    "\"lite\" (cap 3,000) is for a question one or two records can answer: "
                    "up to 2,800 characters unless `budget` is given. "
                    "\"pro\" (cap 5,000) reads 15 items by default and quotes as much as the "
                    "cap holds. Both leave out `ranges`, `bounds` and the budget fields. "
                    "\"full\" has no cap, keeps those fields and follows declared relations. "
                    "Omit it for \"lite\"."
                ),
            },
            "lite": {
                "type": "boolean",
                "description": (
                    "The older spelling: true is `mode: \"lite\"`, false is `mode: \"full\"`. "
                    "Not together with `mode`."
                ),
            },
            "adjacency_seconds": {
                "type": "integer",
                "minimum": 0,
                "maximum": MAX_ADJACENCY_SECONDS,
                "description": (
                    "Conversational burst adjacency window in seconds (same source within this "
                    f"window bundles into one item), at most {MAX_ADJACENCY_SECONDS}. "
                    "Pass 0 to disable time-adjacency bundling for this call; omit for the server default."
                ),
            },
        },
        "required": ["agent_id", "query"],
    },
    do_reconstruct_boundary,
    [
        ("agent_id", str),
        ("query", str),
        ("count", int, None),
        ("top_k", int, None),
        ("max_hops", int, None),
        ("max_evidence", int, None),
        ("deep", bool, False),
        ("channel", str, ""),
        ("project_id", str, None),
        ("source_id", str, ""),
        ("session_key", str, ""),
        ("trace", bool, False),
        ("budget", int, None),
        ("time_cue", dict, None),
        # None, not False: a call that passes no `lite` is told apart from one that
        # passes false, which asks for the response without a cap.
        ("lite", bool, None),
        ("mode", str, None),
        ("adjacency_seconds", int, None),
    ],
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "get_profile",
    "Get the current profile for an agent.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent identifier"},
        },
        "required": ["agent_id"],
    },
    do_get_profile,
    [("agent_id", str)],
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "update_profile",
    "Save a pre-computed agent profile to the database. "
    # The cap was invisible at this boundary while store / update_memory both
    # state theirs, and the profile row is the ONLY copy of that text (it is not
    # a memory row and has no ref), so an unannounced cut is unrecoverable.
    "The text passes through the same sanitizer as store, against the profile's own "
    f"ceiling: it is capped at {config.MAX_PROFILE_LENGTH} characters "
    "(CPERSONA_MAX_PROFILE_LENGTH) and the response carries truncated:true when the cap "
    "bit — branch on it, the discarded remainder is not stored anywhere else.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent identifier"},
            "profile": {
                "type": "string",
                "description": (
                    "Profile text to save (pre-computed by caller). Capped at "
                    f"{config.MAX_PROFILE_LENGTH} characters (CPERSONA_MAX_PROFILE_LENGTH); "
                    "the response says truncated:true when the cap cut it."
                ),
            },
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["agent_id", "profile"],
    },
    do_update_profile_or_queue,
    [("agent_id", str), ("profile", str, ""), ("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False),
)

registry.auto_tool(
    "archive_episode",
    "Archive a conversation as an episode. You write the summary and the keywords: the "
    "server calls no model.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent identifier"},
            "history": {
                "type": "array",
                "description": "The conversation's messages; only their timestamps are read, for the episode's start and end",
                "items": {"type": "object"},
            },
            "summary": {
                "type": "string",
                "description": "Episode summary, the text later searches read",
            },
            "keywords": {
                "type": "string",
                "description": "Space-separated keywords",
            },
            "resolved": {
                "type": "boolean",
                "description": "Whether the topic was completed/concluded",
            },
            "project_id": {
                "type": "string",
                "maxLength": config.MAX_KEY_FIELD_LENGTH,
                "description": "Isolation bucket; omit or '' for the global pool. " + _AUTO_PROJECT_ID_CLAUSE,
            },
            "channel": {
                "type": "string",
                "maxLength": config.MAX_KEY_FIELD_LENGTH,
                "description": (
                    "Conversation-channel tag (e.g. a Discord channel id). Default '' "
                    "(= unscoped). A channel-scoped search returns episodes whose channel matches."
                ),
            },
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["agent_id", "summary"],
    },
    do_archive_episode_boundary,
    [
        ("agent_id", str),
        ("history", list, []),
        ("summary", str, ""),
        ("keywords", str, ""),
        ("resolved", bool, None),
        ("project_id", str, ""),
        ("channel", str, ""),
        ("session_key", str, ""),
    ],
    # bug-064: NOT idempotent — do_archive_episode does a bare INSERT with no OR IGNORE and
    # no unique constraint, so every call appends a new episode. idempotentHint=True falsely
    # advertised retry-safety; a host retrying after a lost response would double-store the
    # episode (inflating recall + list_episodes). False is the safe, honest declaration.
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False),
)

registry.auto_tool(
    "list_memories",
    (
        "List recent memories for an agent (for dashboard display). "
        f"bug-385: `limit` is clamped to {LIST_MEMORIES_MAX_ROWS} rows. When the caller asked for "
        "more and rows past the cap exist, the response carries budget_rows (the cap), "
        "so a capped listing can be told from one that reached the end of the data — "
        "reach the rest through export_memories or a narrower filter, not a larger limit. "
        "bug-255: within that cap the response holds a 1,000,000-character content budget. "
        "Rows are returned newest-first and none is dropped by the budget; once it is spent, later "
        "rows LONGER than the preview cap (CPERSONA_RECALL_PREVIEW_CHARS, default 500) "
        "degrade to a pure prefix with content_truncated/content_len and a `ref` that "
        "get_contents expands under the row's own agent_id (in an all-agents listing, "
        "pair the ref with the row's agent_id field). budget_chars appears iff at least "
        "one row was degraded. The effective ceiling is the budget plus one whole row "
        "plus the degraded rows' prefixes, so it scales with the preview cap; preview "
        "cap 0 disables trimming and the budget with it."
    ),
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent identifier (empty for all agents)"},
            "limit": {"type": "integer", "description": "Max memories to return", "default": 100},
            "project_id": {
                "type": "string",
                "description": "v2.4.17 γ filter. Omit → no filter; '' → global pool only; 'X' → 'X' ∪ global pool. " + _AUTO_PROJECT_ID_CLAUSE,
            },
        },
        "required": [],
    },
    do_list_memories_boundary,
    [("agent_id", str), ("limit", int, 100), ("project_id", str, None)],
    annotations=ToolAnnotations(readOnlyHint=True),
)


# The logical directory (CPERSONA_LOGICAL_DIRECTORY, off by default; a trial in
# the 2.6 line). Off, the registration above is the whole tool, so its definition
# and its answers are exactly what they were. On, list_memories also takes
# `path`. Swapped in here rather than declared through auto_tool because the list
# validator answers a missing list with [] -- and [] is a real path, the top of
# the directory -- so "no path" has to be read from the arguments themselves.
_LIST_MEMORIES_PATH_DESCRIPTION = (
    " With `path`, the call returns one level of a read-only folder view instead of "
    "the list. The folders are agent, project ('' is the global pool), channel ('' is "
    "none), then the UTC year and month of each record's time ('' when it cannot be "
    "read): [] lists the agents, [agent, project] lists that project's channels, and a "
    "five-part path lists the refs in that month, newest first, which get_contents "
    "expands. Every folder gives memory_count, episode_count, first and last; memories "
    "and episodes share the folders. Nothing is moved, and recall is unchanged."
)
_LIST_MEMORIES_PATH_PROPERTY = {
    "type": "array",
    "items": {"type": "string"},
    "maxItems": len(DIRECTORY_LEVELS),
    "description": "The folder to open: agent, project, channel, year (YYYY), month (MM). [] is the top.",
}


def _enable_logical_directory(registry) -> None:
    for index, tool in enumerate(registry._tools):
        if tool.name == "list_memories":
            schema = copy.deepcopy(tool.inputSchema)
            schema["properties"]["path"] = _LIST_MEMORIES_PATH_PROPERTY
            registry._tools[index] = tool.model_copy(
                update={"description": tool.description + _LIST_MEMORIES_PATH_DESCRIPTION, "inputSchema": schema}
            )
            break
    listing = registry._handlers["list_memories"]

    async def list_memories(arguments: dict) -> dict:
        if arguments.get("path") is None:
            return await listing(arguments)
        return await do_list_memories_boundary(
            validate_str(arguments, "agent_id"),
            validate_int(arguments, "limit", 100),
            validate_str(arguments, "project_id", None),
            arguments["path"],
        )

    registry._handlers["list_memories"] = list_memories


if config.LOGICAL_DIRECTORY:
    _enable_logical_directory(registry)

registry.auto_tool(
    "list_episodes",
    (
        "List archived episodes for an agent (for dashboard display). "
        f"bug-385: `limit` is clamped to {LIST_EPISODES_MAX_ROWS} rows. When the caller asked for "
        "more and rows past the cap exist, the response carries budget_rows (the cap), "
        "so a capped listing can be told from one that reached the end of the data — "
        "reach the rest through export_memories or a narrower filter, not a larger limit. "
        "bug-255: within that cap the response holds an 800,000-character budget across `summary` and "
        "`keywords` together, with the same degradation and ceiling semantics as "
        "list_memories — rows past the budget that exceed the preview cap carry pure "
        "prefixes plus summary_truncated/summary_len and keywords_truncated/"
        "keywords_len; budget_chars appears iff at least one row was degraded. Their "
        "`ref` expands the summary via get_contents (under the row's own agent_id); a "
        "full keywords string is only available through export_memories."
    ),
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent identifier (empty for all agents)"},
            "limit": {"type": "integer", "description": "Max episodes to return", "default": 50},
            "project_id": {
                "type": "string",
                "description": "v2.4.17 γ filter. Same semantics as list_memories. " + _AUTO_PROJECT_ID_CLAUSE,
            },
        },
        "required": [],
    },
    do_list_episodes_boundary,
    [("agent_id", str), ("limit", int, 50), ("project_id", str, None)],
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "delete_agent_data",
    "Delete ALL data (memories, profiles, episodes) for a specific agent. Used by kernel during agent deletion.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent ID whose data should be purged"},
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["agent_id"],
    },
    do_delete_agent_data,
    [("agent_id", str), ("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True),
)

registry.auto_tool(
    "calibrate_threshold",
    "Auto-calibrate the vector search threshold from the null (random-pair) cosine "
    "distribution. Samples random memory pairs and places the threshold ABOVE the "
    "null mean so unrelated pairs are rejected. method='separation' (default) learns "
    "the operating point from two populations — null pairs vs temporally-adjacent "
    "same-session positives (nearest-neighbour fallback when too few exist); "
    "method='percentile' uses a quantile of the null distribution (robust to "
    "anisotropic models such as bge-m3); method='zscore' uses mean + z*std. No labels "
    "used, purely statistical. Adapts to both embedding model and corpus characteristics.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent ID whose memories to sample"},
            "sample_size": {"type": "integer", "description": "Number of embeddings to sample (default: 200)"},
            "z_factor": {"type": "number", "description": "Z-score multiplier for method='zscore' (default: 1.0, higher = stricter)"},
            # bug-231: the enum is rendered from config.CALIBRATE_METHODS, the same tuple
            # the handler validates against — an unknown spelling is now refused at the
            # boundary instead of silently taking the percentile branch.
            "method": {"type": "string", "enum": list(config.CALIBRATE_METHODS), "description": "'separation' (default; two-population — learns the operating point from null pairs vs temporally-adjacent same-session positives, falling back to nearest-neighbour when too few exist), 'percentile', or 'zscore'"},
            "percentile": {"type": "number", "description": "Null-distribution quantile for method='percentile' (default: 0.95, higher = stricter)"},
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["agent_id"],
    },
    do_calibrate_threshold,
    [
        ("agent_id", str),
        ("sample_size", int, 0),
        ("z_factor", float, 0),
        ("method", str, ""),
        ("percentile", float, 0),
        ("session_key", str, ""),
    ],
    # Mutates the agent's persisted calibration state; each run redraws the
    # sample, so repeating it is not idempotent (ACL_DESIGN.md §6 survey gap).
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False),
)

registry.auto_tool(
    "set_recall_precision",
    "Set an agent's recall precision (knob 3) and recalibrate its quality gate. "
    "precision = strict | balanced | lenient maps to a specificity weight beta of "
    "2.0 / 1.0 / 0.5 in the gate separation objective (sensitivity + beta*specificity): "
    "strict sits the gate higher (fewer contaminants, more misses), lenient lower "
    "(fewer misses, more contaminants). A raw beta > 0 overrides the named level; an "
    "empty precision with beta <= 0 clears the per-agent override and returns the agent "
    "to the global CPERSONA_RECALL_PRECISION default. The gate is recalibrated at the new "
    "beta immediately and persisted, so the change is live without a restart. Precision is "
    "a per-agent setting, not a per-recall argument: the gate threshold is precomputed on "
    "the separation curve at a fixed beta, so this tool recalibrates once instead.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent whose precision to set"},
            "precision": {
                "type": "string",
                "description": "strict / balanced / lenient. Empty (with beta <= 0) clears the override.",
                "default": "",
            },
            "beta": {
                "type": "number",
                "description": "Raw specificity weight; overrides the named precision when > 0.",
                "default": 0,
            },
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["agent_id"],
    },
    do_set_recall_precision,
    [
        ("agent_id", str),
        ("precision", str, ""),
        ("beta", float, 0),
        ("session_key", str, ""),
    ],
    # Writes the agent's beta override and recalibrates its gate. Each call draws a
    # new calibration sample and restamps the calibration time, so setting the same
    # precision twice can leave a different gate: not idempotent, as calibrate_threshold.
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False),
)

registry.auto_tool(
    "get_recall_precision",
    "Read an agent's effective recall precision (knob 3) — the read-back companion to "
    "set_recall_precision. Returns the resolved specificity weight (beta) and its named "
    "precision level (strict / balanced / lenient, or 'custom' for a raw beta), and flags "
    "whether the value is a per-agent override or the global CPERSONA_RECALL_PRECISION "
    "default (overridden + global_precision / global_beta). Read-only: it never "
    "recalibrates and never persists, so a UI can load the current setting, let the user "
    "edit it, and write it back instead of the control being write-only.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent whose precision to read"},
        },
        "required": ["agent_id"],
    },
    do_get_recall_precision,
    [
        ("agent_id", str),
    ],
    # bug-065: pure read (never recalibrates, never persists) — declare readOnlyHint like
    # every peer read tool (get_profile / list_memories / persistence_status / …) so a host
    # that auto-approves reads treats it consistently instead of prompting for a safe read.
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "delete_memory",
    "Delete a single memory by ID. Refused when the memory is locked.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent ID; when given, the memory must belong to it"},
            "memory_id": {"type": "integer", "description": "Memory ID to delete"},
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["memory_id"],
    },
    do_delete_memory,
    [("memory_id", int), ("agent_id", str), ("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True),
)

registry.auto_tool(
    "delete_episode",
    "Delete a single episode by ID. Ownership is enforced when agent_id is provided.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent ID for ownership verification (injected by kernel)"},
            "episode_id": {"type": "integer", "description": "Episode ID to delete"},
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["episode_id"],
    },
    do_delete_episode,
    [("episode_id", int), ("agent_id", str), ("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True),
)

registry.auto_tool(
    "update_memory",
    "Replace a memory's content by ID. Refused when the memory is locked. "
    # bug-156 (C12): the edit path now applies the write path's content policy, so
    # state it here — the two seams used to disagree silently.
    "The new content passes through the same sanitizer as store: "
    "it is capped at the content length limit (the response carries truncated:true "
    "when the cap bit) and [Memory from ...] annotations are stripped, so content "
    "consisting only of those is refused rather than written as an empty row. A new "
    "text that another memory in the same agent, project and channel already holds is "
    "refused with ok:false naming that memory, since one copy is kept per bucket.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent ID; when given, the memory must belong to it"},
            "memory_id": {"type": "integer", "description": "Memory ID to update"},
            "content": {"type": "string", "description": "New content for the memory"},
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["memory_id", "content"],
    },
    do_update_memory,
    [("memory_id", int), ("content", str), ("agent_id", str), ("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
)

registry.auto_tool(
    "lock_memory",
    "Lock a memory to prevent deletion and editing (delete_memory, update_memory). Operator re-scoping "
    "(merge_memories move) still relocates it, lock kept; delete_agent_data removes it. "
    "Ownership enforced when agent_id provided.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent ID for ownership verification"},
            "memory_id": {"type": "integer", "description": "Memory ID to lock"},
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["memory_id"],
    },
    do_lock_memory,
    [("memory_id", int), ("agent_id", str), ("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
)

registry.auto_tool(
    "unlock_memory",
    "Unlock a memory to allow deletion and editing. Ownership enforced when agent_id provided.",
    {
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "Agent ID for ownership verification"},
            "memory_id": {"type": "integer", "description": "Memory ID to unlock"},
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["memory_id"],
    },
    do_unlock_memory,
    [("memory_id", int), ("agent_id", str), ("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
)

registry.auto_tool(
    "get_queue_status",
    "Get the status of the background task queue (pending tasks, retry config).",
    {
        "type": "object",
        "properties": {},
    },
    do_get_queue_status,
    [],
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "export_memories",
    "Export memories, episodes, profiles and declared associations (entities, aliases, mentions, relations) "
    "to a JSONL file for backup or portability.",
    {
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": "Agent identifier (empty string to export all agents)",
            },
            "output_path": {
                "type": "string",
                "description": "File path for the JSONL output",
            },
            "include_embeddings": {
                "type": "boolean",
                "description": "Include embedding BLOBs as base64 (default false, usually not needed)",
                "default": False,
            },
        },
        "required": ["agent_id", "output_path"],
    },
    do_export_memories,
    [("agent_id", str), ("output_path", str), ("include_embeddings", bool, False)],
    # bug-054: export_memories WRITES/overwrites a caller-supplied filesystem path
    # (os.makedirs + open(path,'w') in do_export_memories), so it must NOT be
    # readOnlyHint=True — a host that auto-approves read-only tools would perform an
    # unconfirmed, environment-modifying (and potentially destructive) file write.
    # do_export_memories additionally confines output_path against traversal.
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True),
)

registry.auto_tool(
    "import_memories",
    # bug-220: the claim now matches the code. Episodes were re-inserted on every run
    # while this said "idempotent" and the annotation below said idempotentHint=True,
    # which is what a host acts on when it retries a lost response.
    "Import memories, episodes, profiles and declared associations from a JSONL file; the associations are "
    "pointed at the records they name as restored. Idempotent: memories deduplicate on "
    "msg_id (and on content within a project/channel), episodes on their summary within a project/channel.",
    {
        "type": "object",
        "properties": {
            "input_path": {
                "type": "string",
                "description": "Path to the JSONL file to import",
            },
            "target_agent_id": {
                "type": "string",
                "description": "Remap all records to this agent ID (empty to use original agent_id from file)",
                "default": "",
            },
            "dry_run": {
                "type": "boolean",
                "description": "Count records without writing to DB (preview mode)",
                "default": False,
            },
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["input_path"],
    },
    do_import_memories,
    [("input_path", str), ("target_agent_id", str, ""), ("dry_run", bool, False), ("session_key", str, "")],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True),
)

registry.auto_tool(
    "merge_memories",
    "Merge memories, episodes, profiles and declared associations from one agent into another. "
    "Atomic one-shot equivalent of export→import without intermediate files. "
    "Every other write waits behind the one transaction, so a source agent of more than "
    f"{MERGE_MAX_SOURCE_ROWS:,} rows is refused before anything is copied; move a larger agent "
    "with export_memories and import_memories. "
    "Strategy 'skip' deduplicates by msg_id (memories) and summary (episodes).",
    {
        "type": "object",
        "properties": {
            "source_agent_id": {
                "type": "string",
                "description": "Agent ID to merge FROM",
            },
            "target_agent_id": {
                "type": "string",
                "description": "Agent ID to merge INTO",
            },
            "strategy": {
                "type": "string",
                "description": "Merge strategy: 'skip' (default) — skip duplicates, keep target's version",
                "default": "skip",
            },
            "mode": {
                "type": "string",
                "description": "Merge mode: 'copy' (preserve source) or 'move' (delete source after merge)",
                "default": "copy",
            },
            "dry_run": {
                "type": "boolean",
                "description": "Preview merge without writing to DB",
                "default": False,
            },
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["source_agent_id", "target_agent_id"],
    },
    do_merge_memories,
    [
        ("source_agent_id", str),
        ("target_agent_id", str),
        ("strategy", str, "skip"),
        ("mode", str, "copy"),
        ("dry_run", bool, False),
        ("session_key", str, ""),
    ],
    # bug-078: annotations must reflect the WORST reachable behavior. mode='move'
    # ends with do_delete_agent_data(source) — the same irreversible whole-agent wipe
    # the delete_agent_data tool declares destructiveHint=True for. Advertising
    # destructiveHint=False let that wipe bypass any host-side HITL approval gate
    # keyed on the hint (the bug-054 annotation-truthfulness class).
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True),
)

registry.auto_tool(
    "check_health",
    # C26 doc-drift class: the count is rendered from the registry, not typed
    # in prose (it said 20 while the registry held 23).
    f"Check memory database health ({len(HEALTH_CHECK_NAMES)}-check registry, each issue "
    "tagged critical/warn/info): contamination, duplicates, oversized content, embeddings, "
    "FTS and schema integrity, SQLite file integrity, naming, JSON and timestamp drift, "
    "stale tasks, profiles and sources. Returns storage stats with project_id/channel "
    "distributions. "
    # b1-3 (2.5.2b1, CONTRACT BREAK): one verdict, not two.
    "The verdict is `status` (healthy / degraded / unhealthy, from severity counts; info "
    "never degrades). "
    # bug-428: 'healthy' is read as "the installation works", which is more than
    # this verdict can say. A database whose every row is missing its embedding
    # because the backend was never reachable is healthy by this definition, and
    # was reported that way to someone whose import had silently embedded nothing.
    "Read it as a verdict on what is IN the database, not on whether the "
    "pipeline that fills it is working: a corpus whose every embedding is NULL scores healthy while "
    "semantic recall is dead. Only fix=true judges the backend's liveness: a report-only "
    "run still contacts it (a probe embed, its identity, token counts) but reads none of "
    "that as liveness, so a quiet report-only run is not evidence the backend answered; "
    "the `null_embedding` finding says why its repair cannot run. "
    # bug-230: an unrecognised name used to select nothing and answer 'healthy'.
    "`checks` runs a subset: an unknown name is rejected (ok=false), and every response "
    "echoes `checks_run`. "
    # bug-310: some repairs are not agent-scoped, and saying so is the difference
    # between a caller that knows what it authorised and one that does not. The
    # names are rendered from the registry flag the ACL guard reads, so the two
    # cannot drift apart.
    "fix=true repairs, agent-scoped and locked-safe, except "
    f"{', '.join(sorted(checks_module.CROSS_AGENT_FIX_CHECKS))}, whose repairs reach every "
    "agent, so under an ACL they need read-write on '*'; leave them out of `checks` to "
    "stay agent-scoped. critical file-integrity findings are report-only. "
    # Every repair that discards stored data, not only the two truncations.
    "Lossy, irreversible repairs: oversized memories are cut to "
    "CPERSONA_MAX_CONTENT_LENGTH (default 16000) and the profile to "
    "CPERSONA_MAX_PROFILE_LENGTH (default 2000), keeping the start (lowering a cap "
    "shortens rows that fit the old one); duplicate_content and empty_content delete "
    "rows; memory_annotation and discord_mention strip text; invalid_json blanks "
    "unparseable JSON to '{}'; stale_pending_tasks deletes queued writes over an hour "
    "old; dedup_msg_id_index blanks colliding msg_ids; timestamp checks copy created_at "
    "over bad stamps. Some repairs are bounded per run (source "
    # bug-364/362: the bound was typed here while the enforced cap lives in the
    # configuration, so the two drifted by an order of magnitude. Render it.
    f"canonicalisation classifies at most {checks_module.INVALID_SOURCE_CLASSIFY_CAP} rows): "
    "a fix response with `remaining` > 0 has NOT converged; run fix again until "
    "`remaining` stops decreasing.",
    {
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": "Agent ID to check (empty = all agents)",
            },
            "fix": {
                "type": "boolean",
                "description": "Auto-fix detected issues",
                "default": False,
            },
            "checks": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Registry check names to run (empty = all). See "
                "cpersona.checks.HEALTH_CHECK_NAMES.",
            },
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
    },
    do_check_health,
    [("agent_id", str, ""), ("fix", bool, False), ("checks", list, []), ("session_key", str, "")],
    # fix=true deletes rows (duplicate_content, empty_content) and rewrites others.
    # The hint is written out, not left to the protocol's default: a host that
    # reads a missing destructiveHint as "not destructive" would run those
    # repairs without asking.
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True),
)

registry.auto_tool(
    "get_session_findings",
    "Pull the storage-integrity findings on demand (the SuperAuditor pull contract, "
    "docs/SUPERAUDITOR_STANDARD.md) instead of reading them off check_health: the same "
    "detector as check_health(fix=false) over the WHOLE database. Read-only, never "
    "repairs. "
    # bug-391: `kind` was described as the registry name a caller re-runs, with
    # an escalation tier offered as the example — but the tiers this seam mints
    # are not in the check registry and check_health refuses every name outside
    # it, so the one documented diagnostic follow-up answered with an error on
    # exactly the findings an operator most wants to re-check. The name that
    # re-runs is `check`, which every finding already carries.
    "Each finding carries `kind` (a check registry name, or an escalation tier this seam "
    "mints for a runner that grades its own severity, e.g. null_embedding_pipeline_down — "
    "a tier is NOT a registry name), `check` (the registry name that produced it: "
    "check_health(checks=[finding['check']]) re-runs exactly that probe) and a static "
    "per-kind `severity` (critical = the read contract is broken now / warn = two stored "
    "facts contradict / info = an observation). check_health's own verdict rides along as "
    "`health_severity`; a probe that raised is reported as kind `check_crashed` instead of "
    "failing the pull. "
    "NOT free: the registry runs unfiltered, including two whole-database reads (the FTS5 "
    "integrity-check over both indexes and PRAGMA quick_check), so every pull is "
    "O(database); budget it by call frequency. There is deliberately no cheap subset. "
    "Findings are NOT filtered by agent_id or project_id: slicing them by the caller's "
    "bucket would hide exactly the forgotten rows (scope a repair with "
    "check_health(agent_id=...)). Honest caps: `findings` holds at most per_kind_limit "
    "rows per kind, `capped_kinds` names every kind that had more, and `total` and the "
    "counts describe the RETURNED set only. `summary` restates it in prose "
    "(include_summary=false skips it). Without a session_key on a shared remote "
    "transport the response carries `identity_shared: true`; `_meta.server_version` "
    "identifies the running instance.",
    {
        "type": "object",
        "properties": {
            # NOT _SESSION_KEY_PROPERTY_SHORT, and not an oversight. The shared
            # text says the key "selects which no-persist pause applies to this
            # call" — true of every tool that carries it except this one, which
            # consults no pause at all. Replacing this with the shared text to
            # make the surface uniform would make it uniformly false here. What
            # the key does on this tool is mark a keyless remote response
            # identity_shared, which is what it says.
            "session_key": {
                "type": "string",
                "description": "Opaque client-declared session identity (partition hint, not "
                "authentication). Empty on a non-stdio transport marks the response "
                "identity_shared.",
                "default": "",
                "maxLength": SESSION_KEY_MAX_CHARS,
            },
            "per_kind_limit": {
                "type": "integer",
                "description": "Maximum findings returned per kind (default 5, minimum 1). Kinds "
                "that hit it are listed in capped_kinds.",
                "default": 5,
            },
            "include_summary": {
                "type": "boolean",
                "description": "Include the human-readable `summary` rendering (default true). "
                "It restates `findings` in prose — set false when machine-reading.",
                "default": True,
            },
        },
    },
    do_get_session_findings,
    [("session_key", str, ""), ("per_kind_limit", int, 5), ("include_summary", bool, True)],
    annotations=ToolAnnotations(readOnlyHint=True),
)

registry.auto_tool(
    "deep_check",
    "Deep heuristic analysis of memory data quality. Detects issues requiring "
    "recovery or judgment (anonymous sources, short/trivial content, stale "
    "profiles, orphaned episodes, stale threshold calibration, embedding-space "
    "near-duplicate pairs as merge candidates). "
    # C26: rendered from checks.DEEP_FIX_CAPABLE — the prose named only two of
    # the four report-only checks, so fix=true silently no-opped on the others.
    f"fix=true applies repairs for: {', '.join(sorted(checks_module.DEEP_FIX_CAPABLE))}. "
    # The short_content repair is a DELETE, not a rewrite: an operator who
    # reads "repairs" as reversible must learn it here, before the call.
    "The short_content repair deletes every unlocked row it reports; run "
    "without fix first and read its samples. "
    f"Report-only (fix is accepted and ignored): {', '.join(checks_module.DEEP_REPORT_ONLY)} "
    "— apply those decisions via merge_memories / delete_memory / "
    "calibrate_threshold / update_profile. Use checks parameter to select "
    "specific checks.",
    {
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": "Agent ID to check (required)",
            },
            "fix": {
                "type": "boolean",
                "description": "Apply repairs (default: dry-run preview only)",
                "default": False,
            },
            "checks": {
                "type": "array",
                "items": {"type": "string"},
                # bug-364: the hand-typed list named six of the eight
                # registered checks, so two probes were undiscoverable from the
                # schema and an explicit subset chosen from it ran short while
                # answering in the shape of a full run. Render the registry.
                "description": "Checks to run (empty = all). Options: "
                + ", ".join(checks_module.DEEP_CHECK_NAMES),
            },
            "session_key": _SESSION_KEY_PROPERTY_SHORT,
        },
        "required": ["agent_id"],
    },
    do_deep_check,
    [("agent_id", str), ("fix", bool, False), ("checks", list, []), ("session_key", str, "")],
    # fix=true deletes every unlocked row the short_content check reports. The
    # hint states that worst case, so no host reads its absence as safe.
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True),
)

registry.auto_tool(
    "check_update",
    "Report whether a newer release of this server exists, and — only if you ask — "
    "install it. The check runs ONCE per process start, in a background task, "
    "and its verdict is cached for 24h "
    "(CPERSONA_UPDATE_CHECK_INTERVAL_SECONDS) in a file beside the database; a bare "
    "call here reads that verdict and reaches neither the network nor the disk. "
    "`state` is one of: ok (running the newest release) / newer (a newer final "
    "release exists — pre-releases are never proposed) / yanked (every file of the "
    "RUNNING version has been withdrawn on PyPI; `reason` carries the publisher's "
    "text) / unlisted (this version is not on the index at all — a development "
    "checkout; not a defect) / unknown (no check has completed, e.g. no network) / "
    "disabled. `install` names how this process was installed (uvx / pip / checkout / "
    "managed / unknown) and the command that updates it; for managed, `note` names the "
    "program that does. "
    "refresh=true fetches now (3s budget) and updates the cache. "
    "apply=true runs that command as an argv list (never a shell), returning "
    "exit_code and the last 40 lines of output, and ONLY on a server started with "
    "CPERSONA_UPDATE_CHECK=apply: on any other it starts nothing and answers "
    "applied=false, and the command in `install` is for a person to run. Supported "
    "for pip and checkout installs only; under uvx the environment is a cache entry "
    "keyed by the launch arguments, so the update belongs in your client's config "
    "(uvx cpersona@latest). A checkout parked at a tag (detached HEAD) is refused "
    "before anything runs, and answers with the `git fetch --tags && git checkout "
    "<tag>` form to use instead. One apply runs at a time. "
    "Updating is NEVER automatic and never a side effect of any other call. "
    "A RESTART IS ALWAYS REQUIRED afterwards: this process serves the old "
    "code until replaced. "
    "Unaffected by pause_persistence: an install writes no memory row. "
    "Set CPERSONA_UPDATE_CHECK=false to disable the feature entirely: no fetch, no "
    "cache, no notice on recall or check_health, and this tool answers "
    "state=disabled. Managed installs default to that.",
    {
        "type": "object",
        "properties": {
            "refresh": {
                "type": "boolean",
                "description": "Fetch the package index now instead of reading the "
                "cached verdict (3s budget). A failed fetch keeps the verdict already "
                "known, so `checked_at` does not move; with none known it answers "
                "state=unknown.",
                "default": False,
            },
            "apply": {
                "type": "boolean",
                "description": "Run the detected update command (pip / checkout installs "
                "only, and only where the server was started with "
                "CPERSONA_UPDATE_CHECK=apply). Off by default; a restart is required "
                "afterwards.",
                "default": False,
            },
        },
    },
    do_check_update,
    [("refresh", bool, False), ("apply", bool, False)],
    # apply=true installs software into this environment. The annotation states
    # the worst case the tool can be called with, not the common one, so a host
    # gating on the hint cannot be walked past by an argument (the bug-054
    # annotation-truthfulness class).
    # destructiveHint is written out so that a host reading its absence as
    # "not destructive" still asks before apply=true.
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True),
)


# Half of a UTF-16 surrogate pair (JSON "\udfff" on its own) decodes to a code
# point no UTF-8 encoder accepts, and SQLite binds text as UTF-8. store,
# archive_episode, recall, reconstruct and get_contents refused it over the fields
# they bind (bug-633); every other tool raised out of the first statement that
# bound it and answered with a bare error, or quoted the encoder in its refusal.
# Refused once here, for every string in every tool's arguments, in the shape the
# tool's own argument refusals take: the tools below promise fields on a refusal,
# and the rest refuse with error_response.
_ARGUMENT_REFUSALS: dict[str, Callable[[str, dict], dict]] = {
    "store": lambda error, arguments: _store_refused(error, arguments.get("lock") is True),
    "declare_associations": lambda error, arguments: _declare_refused(error),
    "archive_episode": lambda error, arguments: {"ok": False, "episode_id": None, "error": error},
    "recall": lambda error, arguments: error_response(error, messages=[]),
    "recall_with_context": lambda error, arguments: error_response(error, messages=[]),
    "reconstruct": lambda error, arguments: error_response(error, items=[], returned_count=0),
    "update_profile": lambda error, arguments: {"ok": False, "profiles_updated": 0, "reason": error},
    "organize_folders": lambda error, arguments: error_response(error, applied=[], dropped=[]),
}


def _refuse_lone_surrogates(name: str, handler):
    refuse = _ARGUMENT_REFUSALS.get(name, lambda error, arguments: error_response(error))

    async def checked(arguments: dict) -> dict:
        issue = lone_surrogate_in(arguments)
        if issue:
            return refuse(issue, arguments)
        return await handler(arguments)

    checked.__wrapped__ = handler
    return checked


def _install_surrogate_guard(registry) -> None:
    for name, handler in list(registry._handlers.items()):
        registry._handlers[name] = _refuse_lone_surrogates(name, handler)


# Declared folders (2.6.14a1, config.DECLARED_FOLDERS, off by default). On, store
# takes `folder` and organize_folders is registered; off, neither definition nor
# any response changes. Folders classify and never narrow: no search reads them.
_ORGANIZE_FOLDERS_DESCRIPTION = (
    "Declare folders under a project and file records into them, so memories can be "
    "grouped by what they are about. A path is a list of folder names below the "
    "project ([] is the project itself); folders nest up to {depth} levels. Operations "
    "run in order: create (path; its parent must exist), rename (path, name), move "
    "(path, parent), file (ref, path: a memory or episode of this agent and project; "
    "a record is in at most one folder, so filing it again moves it), unfile (ref), "
    "delete (path; empty folders only). Names compare case- and width-insensitively. "
    "A refused operation is listed in `dropped` with its reason, and a missing folder "
    "names the folders that exist at that level (the first {existing} by name; "
    "existing_omitted counts the rest). Filing changes no search result, and "
    "the records themselves are not written, so a locked record can be filed."
)
_STORE_FOLDER_DESCRIPTION = (
    " With `folder`, the stored memory is also filed into that declared folder "
    "(organize_folders creates folders); a folder that does not exist leaves it stored "
    "but unfiled, and the response's `folder` names the folders that exist (the first "
    "{existing} by name; existing_omitted counts the rest)."
)
_INCLUDE_FOLDERS_PROPERTY = {
    "type": "boolean",
    "description": "Also return the declared folder of each record (a list of names below the project; "
    "[] when unfiled). Added after the answer is cut, outside a mode's cap: used_tokens counts them and "
    "folder_tokens says how many they add.",
}
_LIST_MEMORIES_VIEW_PROPERTY = {
    "type": "string",
    "enum": ["folders"],
    "description": "With path: \"folders\" opens the declared folders: [agent, project, folder, ...].",
}
_LIST_MEMORIES_VIEW_DESCRIPTION = (
    " With `view: \"folders\"`, `path` opens the declared folders instead: [] lists the agents, "
    "[agent] their projects, and [agent, project, folder...] a folder's subfolders, each counting its whole "
    "subtree, with the refs of the records filed directly there (at the project, the records in no folder)."
)


def _attach_folders(found: dict, rows, key: str) -> None:
    for row in rows or []:
        ref = row.get(key) if isinstance(row, dict) else None
        if ref:
            row["folder"] = found.get(ref, [])


def _settle_folder_tokens(result: dict, before: int) -> None:
    """used_tokens becomes the whole response's count; folder_tokens what the folders added."""
    result["folder_tokens"] = 0
    for _ in range(6):
        result["used_tokens"] = before + result["folder_tokens"]
        total = tokens_module.count_json(result)
        added = total - before
        if added == result["folder_tokens"] and total == result["used_tokens"]:
            return
        result["folder_tokens"] = added
    result["used_tokens"] = tokens_module.count_json(result)


_STORE_FOLDER_PROPERTY = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Declared folder to file the memory into: names below the project.",
}


async def do_organize_folders_boundary(
    agent_id: str, operations=None, project_id: str = "", session_key: str = ""
) -> dict:
    resolved, warning, error = operating_context.check_project_id(project_id, agent_id, write=True)
    if error:
        return {**_oc_reject(error), "applied": [], "dropped": []}
    key, _declared = resolve_session_key(session_key)
    if session.is_paused_for(key):
        return session.make_skipped_response({"ok": True, "applied": [], "dropped": []}, "organize_folders", key)
    # bug-1017: folders are keyed on agent_id, so it takes store's bound.
    too_long = _key_field_too_long(agent_id=agent_id)
    if too_long:
        return {**error_response(too_long), "applied": [], "dropped": []}
    result = {"ok": True, **await folders_module.organize(agent_id, operations, project_id=resolved)}
    return _oc_annotate(result, project_id, resolved, warning)


# Tools registered only under a setting. The structural gates read the source, so
# they see these tools whatever the setting is; this is how they know a tool is
# absent by design rather than missing a row, and which setting brings it.
SETTING_GATED_TOOLS = {"organize_folders": "CPERSONA_DECLARED_FOLDERS", "open_dashboard": "CPERSONA_DASHBOARD"}


def _enable_declared_folders(registry) -> None:
    registry.auto_tool(
        "organize_folders",
        _ORGANIZE_FOLDERS_DESCRIPTION.format(
            depth=config.FOLDER_MAX_DEPTH, existing=folders_module.MAX_EXISTING
        ),
        {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "Agent identifier"},
                "project_id": {
                    "type": "string",
                    "maxLength": 256,
                    "description": "The project the folders sit under; '' is the global pool. '@auto' resolves "
                    "this agent's default from the server's operating context, echoed as resolved_project_id.",
                },
                "operations": {
                    "type": "array",
                    "maxItems": folders_module.MAX_OPERATIONS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "op": {"type": "string", "enum": list(folders_module.OPERATIONS)},
                            "path": {"type": "array", "items": {"type": "string"}},
                            "name": {"type": "string"},
                            "parent": {"type": "array", "items": {"type": "string"}},
                            "ref": {"type": "string"},
                        },
                        "required": ["op"],
                    },
                },
                "session_key": _SESSION_KEY_PROPERTY_SHORT,
            },
            "required": ["agent_id", "operations"],
        },
        do_organize_folders_boundary,
        [("agent_id", str, ""), ("operations", list, None), ("project_id", str, ""), ("session_key", str, "")],
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False),
    )
    for index, tool in enumerate(registry._tools):
        if tool.name == "store":
            schema = copy.deepcopy(tool.inputSchema)
            schema["properties"]["folder"] = _STORE_FOLDER_PROPERTY
            registry._tools[index] = tool.model_copy(
                update={
                    "description": tool.description
                    + _STORE_FOLDER_DESCRIPTION.format(existing=folders_module.MAX_EXISTING),
                    "inputSchema": schema,
                }
            )
            break
    for index, tool in enumerate(registry._tools):
        if tool.name == "pause_persistence":
            registry._tools[index] = tool.model_copy(
                update={"description": tool.description.replace(
                    "set_recall_precision — ", "set_recall_precision, organize_folders — ", 1)}
            )
            break
    storing = registry._handlers["store"]

    async def store(arguments: dict) -> dict:
        if "folder" not in arguments:
            return await storing(arguments)
        arguments = dict(arguments)
        folder = arguments.pop("folder")
        result = await storing(arguments)
        if result.get("result") == "stored" and isinstance(result.get("id"), int):
            # bug-834: the memory has committed, so a filing failure is reported in
            # `folder`, as the other riders report theirs, not raised over the store.
            try:
                result["folder"] = await folders_module.file_stored(
                    result.get("resolved_agent_id") or arguments.get("agent_id") or "",
                    result.get("resolved_project_id", arguments.get("project_id", "")),
                    f"mem:{result['id']}",
                    folder,
                )
            except Exception as exc:
                logger.warning("store: folder rider failed for mem:%s: %r", result["id"], exc)
                result["folder"] = {"filed": False, "reason": f"filing failed: {exc}"}
        return result

    registry._handlers["store"] = store

    def add_property(name: str, prop: str, value: dict, description: str = "") -> None:
        for index, tool in enumerate(registry._tools):
            if tool.name == name:
                schema = copy.deepcopy(tool.inputSchema)
                schema["properties"][prop] = value
                registry._tools[index] = tool.model_copy(
                    update={"description": tool.description + description, "inputSchema": schema}
                )
                return

    # recall and reconstruct: the folder of each record, on request, after the answer.
    add_property("recall", "include_folders", _INCLUDE_FOLDERS_PROPERTY)
    add_property("reconstruct", "include_folders", _INCLUDE_FOLDERS_PROPERTY)
    recalling = registry._handlers["recall"]
    reconstructing = registry._handlers["reconstruct"]

    async def recall(arguments: dict) -> dict:
        if arguments.get("include_folders") is not True:
            return await recalling({k: v for k, v in arguments.items() if k != "include_folders"})
        result = await recalling({k: v for k, v in arguments.items() if k != "include_folders"})
        messages = result.get("messages") or []
        found = await folders_module.read_folders_of([m["ref"] for m in messages if m.get("ref")])
        _attach_folders(found, messages, "ref")
        return result

    async def reconstruct(arguments: dict) -> dict:
        if arguments.get("include_folders") is not True:
            return await reconstructing({k: v for k, v in arguments.items() if k != "include_folders"})
        result = await reconstructing({k: v for k, v in arguments.items() if k != "include_folders"})
        items = result.get("items") or []
        refs = [i["head_ref"] for i in items if i.get("head_ref")]
        refs += [c["ref"] for i in items for c in i.get("claims") or [] if c.get("ref")]
        found = await folders_module.read_folders_of(sorted(set(refs)))
        for item in items:
            head = found.get(item.get("head_ref"), [])
            if item.get("head_ref"):
                item["folder"] = head
            for claim in item.get("claims") or []:
                if claim.get("ref") and found.get(claim["ref"], []) != head:
                    claim["folder"] = found.get(claim["ref"], [])
        if isinstance(result.get("used_tokens"), int):
            _settle_folder_tokens(result, result["used_tokens"])
        return result

    registry._handlers["recall"] = recall
    registry._handlers["reconstruct"] = reconstruct

    # list_memories: the folder view, beside the logical directory's when that is on.
    for index, tool in enumerate(registry._tools):
        if tool.name == "list_memories":
            schema = copy.deepcopy(tool.inputSchema)
            path_property = dict(schema["properties"].get("path") or _LIST_MEMORIES_PATH_PROPERTY)
            path_property["maxItems"] = 2 + config.FOLDER_MAX_DEPTH_CEILING
            schema["properties"]["path"] = path_property
            schema["properties"]["view"] = _LIST_MEMORIES_VIEW_PROPERTY
            registry._tools[index] = tool.model_copy(
                update={"description": tool.description + _LIST_MEMORIES_VIEW_DESCRIPTION, "inputSchema": schema}
            )
            break
    listing = registry._handlers["list_memories"]

    async def list_memories(arguments: dict) -> dict:
        view = arguments.get("view")
        if view is None:
            if arguments.get("path") is not None and not config.LOGICAL_DIRECTORY:
                return error_response(
                    'path opens the declared folders with view: "folders"', path=arguments["path"], children=[]
                )
            return await listing(arguments)
        if view != "folders":
            return error_response('view must be "folders"', path=arguments.get("path"), children=[])
        path = [] if arguments.get("path") is None else arguments["path"]
        agent_id = validate_str(arguments, "agent_id")
        project_id = validate_str(arguments, "project_id", None)
        # bug-835: the folder view passes the same gate as every other listing, so
        # '@auto' resolves and the warning / resolved_project_id are echoed.
        resolved, warning, error = operating_context.check_project_id(project_id, agent_id, write=False)
        if error:
            return {**_oc_reject(error), "path": path, "children": []}
        result = await do_list_folder_view(agent_id, validate_int(arguments, "limit", 100), path, resolved)
        return _oc_annotate(result, project_id, resolved, warning)

    registry._handlers["list_memories"] = list_memories


if config.DECLARED_FOLDERS:
    _enable_declared_folders(registry)


# The dashboard also opens without an agent, from `cpersona dashboard`. Both
# descriptions and every answer's hint say so, so an agent can tell the person.
_WITHOUT_AN_AGENT = "The person can also open the dashboard without an agent by running `cpersona dashboard`."
_OPEN_DASHBOARD_DESCRIPTION = (
    "Open the read-only dashboard of this memory store and return its address, for "
    "the person to view in a browser: what is stored and when, the logical directory, "
    "each memory in full with how it is split, and the store's health. It runs on "
    "127.0.0.1 behind a per-start token and writes nothing. Give the returned url to "
    "the person; open_browser=true also opens it on this machine. " + _WITHOUT_AN_AGENT
)
# Over HTTP the person signs in from the command line that has this server's token
# (the stdio proxy's settings), or on the page where the server offers a sign-in.
_REMOTE_WITHOUT_AN_AGENT = (
    "The person can also open this server's dashboard without an agent: "
    "`cpersona dashboard --remote` on a machine set up with CPERSONA_REMOTE_URL and "
    "CPERSONA_AUTH_TOKEN, or by signing in on the dashboard's page where the server offers it."
)
# bug-977: the link signs a browser in, so neither text has the agent put it in a
# command's arguments.
_OPEN_REMOTE_DASHBOARD_DESCRIPTION = (
    "Make a link to the read-only dashboard of this memory store, for the person to "
    "open in a browser: what is stored and when, the logical directory, and each "
    "memory in full with how it is split. It shows only the agents this connection "
    "can read and writes nothing. The link opens once, within ten minutes, and then "
    "the browser stays signed in for 30 days on an https address (so the person can "
    "bookmark the page) or for 8 hours in the tab on a plain-http one; "
    "each call makes a new link. A connection an identity provider signs in gets the "
    "address of the page's sign-in instead. Do not pass it to a command such as `open`: other "
    "accounts on a machine can read a command's arguments. Give it to the person, or "
    "open it in their browser through a file only they can read that forwards to it. "
    "open_browser is ignored here. The person can also open the dashboard without an agent "
    "(the answer's hint says how), or sign in on the dashboard's page where the server offers it."
)


#: How long the dashboard waits for its health report before it gives the check up.
DASHBOARD_HEALTH_TIMEOUT_SECS = 120


def _dashboard_health(loop: asyncio.AbstractEventLoop):
    """The dashboard's health report: check_health without repairs, on the server's
    loop (the page runs in another thread), cut to what the page shows."""

    def report() -> dict:
        running = asyncio.run_coroutine_threadsafe(do_check_health(), loop)
        try:
            result = running.result(timeout=DASHBOARD_HEALTH_TIMEOUT_SECS)
        except BaseException:
            # A check given up on stops too, rather than run on beside the next one.
            running.cancel()
            raise
        return {
            "status": result.get("status"),
            "severity_summary": result.get("severity_summary"),
            "issues": [
                {k: issue.get(k) for k in ("check", "type", "severity", "count", "hint")}
                for issue in result.get("issues", [])
            ],
        }

    return report


async def do_open_dashboard(open_browser: bool = False) -> dict:
    if not config.serves_local_user():
        return _open_remote_dashboard()
    if config.transport() == config.LOCAL_SERVICE_TRANSPORT and _local_dashboard:
        # The local service serves the page itself; the link signs the browser in.
        if _local_dashboard.get("refused"):
            return {"ok": False, "error": f"The dashboard is not served: {_local_dashboard['refused']}"}
        url = _local_dashboard_link()
        opened = bool(open_browser) and webbrowser.open(dashboard_web.browser_address(url))
        return {
            "ok": True,
            "url": url,
            "read_only": True,
            "opened": opened,
            "expires_in_seconds": dashboard_loopback.LINK_SECONDS,
            "hint": (
                "Give this address to the person. It opens only on this machine, once, within two "
                "minutes. The page asks to be opened again when its session ends or the service "
                "stops. Do not pass it to a command: other accounts on a machine can read a "
                "command's arguments. " + _WITHOUT_AN_AGENT
            ),
        }
    try:
        url = dashboard_embedded.open_for(config.DB_PATH, _dashboard_health(asyncio.get_running_loop()))
    except dashboard_store.StoreError as e:
        return error_response(str(e))
    # bug-918: the browser is given a page that sends it on, not the token's address.
    opened = bool(open_browser) and webbrowser.open(dashboard_web.browser_address(url))
    return {
        "ok": True,
        "url": url,
        "read_only": True,
        "opened": opened,
        "hint": (
            "Give this address to the person. It opens only on this machine and stops when the "
            "server stops. " + _WITHOUT_AN_AGENT
        ),
    }


def _remote_dashboard_app(auth_token: str, signing_in=None):
    """The dashboard an HTTP server serves at /dashboard. bug-994: on a plain-http
    public address (http://127.0.0.1, say) the session is a token the page holds for
    its tab, not a cookie, since every program on that host would be sent a cookie.
    ``signing_in`` signs people in on the page through an identity provider."""
    plain = _public_scheme() == "http"
    return dashboard_remote.make_app(
        config.DB_PATH,
        _dashboard_health,
        bearer=auth_token,
        door=dashboard_remote.HeaderDoor(config.DB_PATH, auth_token) if plain else None,
        origins=frozenset({_origin_of(config.DASHBOARD_PUBLIC_URL)}) if config.DASHBOARD_PUBLIC_URL else frozenset(),
        signing_in=signing_in,
    )


#: The sign-in on the remote dashboard's page, while this HTTP server offers it
#: (set where the app is built).
_dashboard_signing_in = None


def _dashboard_sign_in(oauth, acl_config, verifier):
    """The sign-in on the remote dashboard's page, or None when it is not offered.

    Offered when the access table has a ``dashboard_sign_in`` section and the rest
    is there for it to work: the remote dashboard on an https public address, and
    token verification on, with the section's issuer among the configured ones. A
    section that cannot work is said in the log, once, at startup.
    """
    section = acl_config.dashboard_sign_in if acl_config is not None else None
    if section is None:
        return None
    missing = None
    if not (config.DASHBOARD and config.DASHBOARD_REMOTE):
        missing = "the remote dashboard is off (CPERSONA_DASHBOARD, CPERSONA_DASHBOARD_REMOTE)"
    elif _public_scheme() != "https" or _misread_address(config.DASHBOARD_PUBLIC_URL):
        missing = "CPERSONA_DASHBOARD_PUBLIC_URL is not an https address"
    elif oauth is None or verifier is None:
        missing = "OAuth token verification is off (CPERSONA_OAUTH_RESOURCE, CPERSONA_OAUTH_AUTHORIZATION_SERVERS)"
    elif section.issuer not in oauth.authorization_servers:
        missing = f"its issuer {section.issuer!r} is not one of CPERSONA_OAUTH_AUTHORIZATION_SERVERS"
    if missing:
        logger.warning("The access table's dashboard_sign_in is not used: %s.", missing)
        return None
    from cpersona.dashboard import sign_in

    return sign_in.SignIn(
        config.DB_PATH,
        section,
        verifier,
        oauth.resource,
        oauth.scopes,
        config.DASHBOARD_PUBLIC_URL,
        dashboard_remote.PREFIX,
    )


def _public_address_problem() -> str | None:
    """Why people cannot reach the remote dashboard at CPERSONA_DASHBOARD_PUBLIC_URL,
    or None when they can: the checks open_dashboard makes before it gives a link."""
    url = config.DASHBOARD_PUBLIC_URL
    if not url:
        return "CPERSONA_DASHBOARD_PUBLIC_URL is not set"
    if _misread_address(url):
        return "CPERSONA_DASHBOARD_PUBLIC_URL names a user or holds a backslash"
    if not _secure_origin(url):
        return (
            "CPERSONA_DASHBOARD_PUBLIC_URL is neither an https address nor the loopback "
            "address and port this server listens on"
        )
    return None


def _serves_remote_dashboard() -> bool:
    """Whether this HTTP server serves the remote dashboard.

    bug-1026: it was mounted, and let past the bearer check, whenever it was turned
    on, although without a usable public address no link opens a session on it, so
    nobody could use it while the parts of it that need no session stayed reachable
    by anyone who reaches the port. It is now served only with such an address; a
    server without one starts all the same and says why in its log.
    """
    if not (config.DASHBOARD and config.DASHBOARD_REMOTE):
        return False
    problem = _public_address_problem()
    if problem is not None:
        logger.warning(
            "The remote dashboard is not served: %s. Set it to the https address people "
            "reach this server at to serve it.",
            problem,
        )
        return False
    return True


def _public_scheme() -> str:
    """The scheme of CPERSONA_DASHBOARD_PUBLIC_URL, in lower case, as a browser reads it."""
    from urllib.parse import urlsplit

    return urlsplit(config.DASHBOARD_PUBLIC_URL).scheme


def _origin_of(url: str) -> str:
    """The origin a browser names for a page under ``url``: its scheme, host and a
    port other than the scheme's default, without a path."""
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    netloc = parts.netloc.rpartition("@")[2].lower()
    default = {"http": ":80", "https": ":443"}.get(parts.scheme, "")
    if default and netloc.endswith(default):
        netloc = netloc[: -len(default)]
    return f"{parts.scheme}://{netloc}"


def _open_remote_dashboard() -> dict:
    """A one-time link to /dashboard on this server, for the caller's agents only."""
    if not config.DASHBOARD_PUBLIC_URL:
        return error_response(
            "The remote dashboard needs CPERSONA_DASHBOARD_PUBLIC_URL: the address people "
            "reach this server at (for example https://memory.example.com)."
        )
    if _misread_address(config.DASHBOARD_PUBLIC_URL):
        return error_response(
            "CPERSONA_DASHBOARD_PUBLIC_URL must name no user and hold no backslash: a browser "
            "reads such an address as another host than this server does, and would send "
            "the link there."
        )
    if not _secure_origin(config.DASHBOARD_PUBLIC_URL):
        # Plain http off this machine would carry the link and the session over the
        # network unencrypted.
        return error_response(
            "CPERSONA_DASHBOARD_PUBLIC_URL must start with https://, because the link and the "
            "session would otherwise cross the network unencrypted. Plain http works only at "
            "the loopback address and port this server listens on (CPERSONA_HTTP_HOST, "
            "CPERSONA_HTTP_PORT), written as such: http://127.0.0.1:<port> for 127.0.0.1 "
            "(the default) or 0.0.0.0, http://[::1]:<port> for ::1 or ::. A browser looks "
            "the name localhost up on both ::1 and 127.0.0.1, and a program of another "
            "account can listen at an address or port this server does not hold. Plain http "
            "works only when the browser reaches this server's own socket: behind a "
            "container's published port or a forward to another port, use https."
        )
    try:
        # Refuses a caller the dashboard cannot serve; the session reads the grants
        # again on every request, so the scope itself is not kept.
        dashboard_scope.for_principal()
    except PermissionError as e:
        return error_response(str(e))
    principal = acl.current_principal()
    owner = principal.client_id if principal is not None and acl.is_active() else ""
    if not dashboard_remote.link_opens(owner):
        # bug-961: a connection an identity provider asserts has no static token to
        # bind a link's session to; the person signs in on the page instead.
        if _dashboard_signing_in is None:
            return error_response(
                "This connection signs in through an identity provider, so the dashboard opens "
                "for it only by signing in on the dashboard's page, which this server does not "
                "offer: its access table has no dashboard_sign_in section, or the server's log says "
                "why the section is not used (docs/ACL_DESIGN.md)."
            )
        return {
            "ok": True,
            "url": f"{config.DASHBOARD_PUBLIC_URL}{dashboard_remote.PREFIX}/login",
            "read_only": True,
            "sign_in": True,
            "hint": (
                "This connection signs in through an identity provider, so the person signs in "
                "on the dashboard's page: give them this address. The page shows what the "
                "dashboard's own sign-in client may read. " + _REMOTE_WITHOUT_AN_AGENT
            ),
        }
    code = dashboard_remote.issue_link(owner)
    https = _public_scheme() == "https"
    return {
        "ok": True,
        "url": f"{config.DASHBOARD_PUBLIC_URL}{dashboard_remote.PREFIX}/#c={code}",
        "read_only": True,
        "expires_in_seconds": dashboard_remote.LINK_SECONDS,
        "hint": (
            "Give this address to the person, or open it in their browser through a file "
            "only they can read that forwards to it. Do not pass it to a command: other "
            "accounts on a machine can read a command's arguments. It opens once, within "
            "ten minutes, "
            + (
                "signs the browser in for 30 days, "
                if https
                else "signs in only the tab it opens in, for eight hours at most while it is used, "
            )
            + "and shows only the agents this connection can read. "
            + _REMOTE_WITHOUT_AN_AGENT
        ),
    }


async def _remote_dashboard_link(_request):
    """``POST /api/v1/dashboard/link``: a one-time link to the dashboard, for the caller.

    The command line asks with its connection's token (``cpersona dashboard
    --remote``), so a person signs a browser in without an agent. The answer is
    the one ``open_dashboard`` gives, for the same caller.
    """
    out = _open_remote_dashboard()
    if not out.get("ok"):
        return JSONResponse({"error": out.get("error", "The dashboard cannot be opened.")}, status_code=409)
    keep = ("url", "expires_in_seconds", "sign_in")
    return JSONResponse({k: out[k] for k in keep if k in out})


#: The loopback address a plain-http public address may name, and the bind
#: addresses (CPERSONA_HTTP_HOST) that listen there.
_PLAIN_HTTP_BINDS = {"127.0.0.1": ("127.0.0.1", "0.0.0.0"), "::1": ("::1", "::")}


def _secure_origin(url: str) -> bool:
    """Whether a page at ``url`` reaches this server without crossing the network in
    clear: https, or plain http at the loopback address this server listens on,
    written as one. bug-1048: not the name localhost, nor the other loopback
    address: a browser looks localhost up on both ::1 and 127.0.0.1, trying ::1
    first, and a program of another account can listen at the one the server does
    not hold, relay to it, and read the link and the session it opens; and at the
    port the server listens on, for the same reason."""
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if parts.scheme == "https":
        return True
    bind = os.environ.get("CPERSONA_HTTP_HOST", "127.0.0.1")
    if parts.scheme == "http" and not _listens_at_port(parts):
        return False
    return parts.scheme == "http" and bind in _PLAIN_HTTP_BINDS.get(parts.hostname or "", ())


def _listens_at_port(parts) -> bool:
    """Whether the port of ``parts`` (80 when it names none) is the one this server
    listens on: a program of another account may hold any other."""
    try:
        return (80 if parts.port is None else parts.port) == _resolve_http_port()
    except ValueError:
        return False


def _misread_address(url: str) -> bool:
    """Whether a browser would read ``url`` as another host than urlsplit does: a
    user name, or a backslash, which a browser takes as a slash."""
    from urllib.parse import urlsplit

    return "\\" in url or "@" in urlsplit(url).netloc


def _enable_dashboard(registry) -> None:
    remote = not config.serves_local_user()
    registry.auto_tool(
        "open_dashboard",
        _OPEN_REMOTE_DASHBOARD_DESCRIPTION if remote else _OPEN_DASHBOARD_DESCRIPTION,
        {
            "type": "object",
            "properties": {
                "open_browser": {
                    "type": "boolean",
                    "description": "Also open the address in this machine's browser. Default false.",
                },
            },
        },
        do_open_dashboard,
        [("open_browser", bool, False)],
        # Remotely each call makes a new link, so a repeated call is not the same call.
        annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, idempotentHint=not remote, openWorldHint=False
        ),
    )


# Under stdio the page opens on the person's own machine. Over HTTP the server's
# loopback is out of the person's reach, so the tool is there only with the remote
# dashboard on, which serves the page from this server's own address.
if config.DASHBOARD and (config.serves_local_user() or config.DASHBOARD_REMOTE):
    _enable_dashboard(registry)


# =============================================================================
# The gateways: the tools the default list leaves out, reached by name
# =============================================================================

# The tools a session uses. `tools/list` shows these and the gateways by default
# (config.TOOL_SURFACE, below the guards); every other tool is an operation of one
# gateway, under the name it has as a tool, so an instruction that names it still
# leads to it.
CORE_TOOLS = ("store", "reconstruct", "get_contents", "archive_episode", "update_memory", "delete_memory")

# One gateway per kind of effect, because a host decides from a tool's annotations
# whether to ask before running it: a call that only reads should not wait behind
# the question asked of one that deletes.
READ_GATEWAY, WRITE_GATEWAY, DESTRUCTIVE_GATEWAY = "read_ops", "write_ops", "destructive_ops"
GATEWAYS = (READ_GATEWAY, WRITE_GATEWAY, DESTRUCTIVE_GATEWAY)

# What each operation is for, in the words of its gateway's description. A tool
# outside CORE_TOOLS without a line here fails the import, so a new tool cannot be
# registered and left unreachable from the default list.
_OPERATION_SUMMARIES = {
    "recall": "search memories, returned as rows (reconstruct is the usual way to answer from memory)",
    "recall_with_context": "recall, merged with the conversation turns you pass",
    "traverse": "the declared relations around one entity",
    "list_memories": "an agent's recent memories",
    "list_episodes": "an agent's archived episodes",
    "get_profile": "an agent's stored profile",
    "get_recall_precision": "an agent's recall precision",
    "get_operating_context": "the operating guidance this server serves",
    "get_session_findings": "storage-integrity findings over the whole store",
    "get_queue_status": "the background task queue",
    "persistence_status": "whether writes are paused",
    "open_dashboard": "the address of the read-only dashboard",
    "check_health": "check the store's integrity",
    "deep_check": "heuristic data-quality analysis",
    "check_update": "whether a newer release exists",
    "lock_memory": "protect a memory from edits and deletion",
    "unlock_memory": "lift that protection",
    "update_profile": "save an agent's profile",
    "pause_persistence": "stop writes for a period (no-persist)",
    "resume_persistence": "end that pause",
    "calibrate_threshold": "recompute an agent's vector search threshold",
    "set_recall_precision": "set an agent's recall precision and recalibrate",
    "declare_associations": "declare entities and relations, or retract them",
    "organize_folders": "create, rename, move and delete folders, and file records",
    "delete_episode": "delete one episode",
    "delete_agent_data": "delete everything an agent has stored",
    "export_memories": "write an agent's records to a JSONL file",
    "import_memories": "load records from a JSONL file",
    "merge_memories": "copy or move one agent's records into another",
}

# A tool that only reads when called bare, and whose one argument makes the call
# repair or install. It is annotated for that argument, which would put a health
# check behind the question a host asks before deleting. So the gateways split it:
# the reading form keeps the tool's name and refuses the argument, and the form
# that sets it has a name of its own among the destructive operations. One name,
# one effect.
_ESCALATIONS = {
    "check_health": ("fix", "repair_health", "check the store's integrity and repair what it finds"),
    "deep_check": ("fix", "repair_deep_check", "data-quality analysis that repairs what it finds"),
    "check_update": ("apply", "apply_update", "install the newer release"),
}

_DESCRIBE = "describe"


class _Operation(NamedTuple):
    name: str  #: what a caller passes as `op`
    tool: str  #: the registered tool that runs it
    gateway: str
    schema: dict  #: what `args` is checked against
    summary: str
    refuses: str = ""  #: an argument this form does not take
    sets: tuple = ()  #: the argument this form always sends, as (name, value)


def _without_property(schema: dict, name: str) -> dict:
    properties = {key: value for key, value in (schema.get("properties") or {}).items() if key != name}
    trimmed = {**schema, "properties": properties}
    if "required" in schema:
        trimmed["required"] = [key for key in schema["required"] if key != name]
    return trimmed


def _gateway_of(tool) -> str:
    if tool.annotations.readOnlyHint:
        return READ_GATEWAY
    return DESTRUCTIVE_GATEWAY if tool.annotations.destructiveHint else WRITE_GATEWAY


def _operations(tools) -> dict[str, _Operation]:
    operations: dict[str, _Operation] = {}
    for tool in tools:
        if tool.name in CORE_TOOLS:
            continue
        summary = _OPERATION_SUMMARIES[tool.name]
        if tool.name in _ESCALATIONS:
            argument, repair, repair_summary = _ESCALATIONS[tool.name]
            schema = _without_property(tool.inputSchema, argument)
            operations[tool.name] = _Operation(tool.name, tool.name, READ_GATEWAY, schema, summary, refuses=argument)
            operations[repair] = _Operation(
                repair, tool.name, DESTRUCTIVE_GATEWAY, schema, repair_summary, refuses=argument, sets=(argument, True)
            )
        else:
            operations[tool.name] = _Operation(tool.name, tool.name, _gateway_of(tool), tool.inputSchema, summary)
    return operations


KEY_ARGUMENTS = ("agent_id", "source_agent_id", "target_agent_id", "channel", "project_id")


def _bound_keys(schema: dict) -> None:
    """Publish the key bound on every agent id, channel and project id ``schema`` takes, at any depth.

    bug-1066: these are keys, and the write paths already refused one past
    MAX_KEY_FIELD_LENGTH (bug-1017), but only store and archive_episode said so
    in their schemas: every other tool took an agent id of any length, and the
    reads took a channel or a project id of any length. The bound is set here,
    once, rather than in each definition, so a tool added later carries it too;
    the MCP layer and the write route then refuse a longer key before any
    handler runs, read or write alike.
    """
    for name, prop in (schema.get("properties") or {}).items():
        if not isinstance(prop, dict):
            continue
        if name in KEY_ARGUMENTS and prop.get("type") == "string":
            prop["maxLength"] = config.MAX_KEY_FIELD_LENGTH
        _bound_keys(prop)
    if isinstance(schema.get("items"), dict):
        _bound_keys(schema["items"])


# Before the gateways copy any schema, so their operations carry the bound too.
for _tool in registry._tools:
    _bound_keys(_tool.inputSchema)

_OPERATIONS = _operations(registry._tools)
_TOOLS_BY_NAME = {tool.name: tool for tool in registry._tools}


# A required argument that is not text says so in its operation's line: `args` is
# an object of any shape to the client, which therefore cannot hold a model to
# the type the operation's own schema asks for. An id sent as "3" is refused, and
# naming the type here is cheaper than the round trip the refusal costs.
_TYPE_NAMES = {"integer": "int", "number": "number", "boolean": "bool", "array": "list", "object": "object"}


def _signature(operation: _Operation) -> str:
    properties = operation.schema.get("properties") or {}
    required = [name for name in properties if name in (operation.schema.get("required") or [])]
    optional = [name for name in properties if name not in required]
    typed = [f"{name}: {_TYPE_NAMES[kind]}" if (kind := properties[name].get("type")) in _TYPE_NAMES else name for name in required]
    arguments = ", ".join(typed + ([f"[{', '.join(optional)}]"] if optional else []))
    return f"- {operation.name}({arguments}): {operation.summary}"


_GATEWAY_OPENINGS = {
    READ_GATEWAY: "Run one of CPersona's read-only operations that the tool list does not show.",
    WRITE_GATEWAY: "Run one of CPersona's operations that change settings or state and delete nothing, and that the tool list does not show.",
    DESTRUCTIVE_GATEWAY: "Run one of CPersona's operations that can delete or overwrite records or files, or install software, and that the tool list does not show.",
}
_GATEWAY_USE = (
    " Give its name in `op` and its own arguments in `args`; required arguments come first below,"
    " optional ones in brackets."
)
_DESCRIBE_HERE = (
    f" `{_DESCRIBE}` returns the full description and argument schema of any operation of"
    f" {READ_GATEWAY}, {WRITE_GATEWAY} or {DESTRUCTIVE_GATEWAY} without running it."
)
_DESCRIBE_THERE = f" {READ_GATEWAY}'s `{_DESCRIBE}` returns an operation's full description and argument schema."
_DESCRIBE_LINE = f"- {_DESCRIBE}(op): the full description and argument schema of an operation"


def _gateway_description(gateway: str) -> str:
    lines = [_signature(operation) for operation in _OPERATIONS.values() if operation.gateway == gateway]
    if gateway == READ_GATEWAY:
        return "\n".join([_GATEWAY_OPENINGS[gateway] + _GATEWAY_USE + _DESCRIBE_HERE, _DESCRIBE_LINE, *lines])
    return "\n".join([_GATEWAY_OPENINGS[gateway] + _GATEWAY_USE + _DESCRIBE_THERE, *lines])


def _described(operation: _Operation) -> dict:
    """An operation as `describe` returns it, and as a refused `args` is answered."""
    described = {
        "op": operation.name,
        "gateway": operation.gateway,
        "description": _TOOLS_BY_NAME[operation.tool].description,
        "arguments": operation.schema,
    }
    if operation.sets:
        described["sets"] = dict([operation.sets])
    return described


def _unknown_operation(gateway: str, op) -> dict:
    here = sorted(name for name, operation in _OPERATIONS.items() if operation.gateway == gateway)
    if gateway == READ_GATEWAY:
        here = [_DESCRIBE, *here]
    if isinstance(op, str) and op in _OPERATIONS:
        elsewhere = _OPERATIONS[op].gateway
        return error_response(f"{op} is an operation of {elsewhere}, not of {gateway}", use=elsewhere, operations=here)
    return error_response(f"{gateway} has no operation {op!r}", operations=here)


def _describe(arguments: dict) -> dict:
    name = arguments.get("op")
    if not isinstance(name, str) or name not in _OPERATIONS:
        return error_response(f"no operation {name!r} to describe", operations=sorted(_OPERATIONS))
    return {"ok": True, **_described(_OPERATIONS[name])}


def _gateway_handler(gateway: str):
    async def run(op: str, args: dict) -> dict:
        if gateway == READ_GATEWAY and op == _DESCRIBE:
            return _describe(args)
        operation = _OPERATIONS.get(op)
        if operation is None or operation.gateway != gateway:
            return _unknown_operation(gateway, op)
        if operation.refuses and operation.refuses in args and not operation.sets:
            # The reading form of a tool whose one argument repairs or installs:
            # that argument is not this form's to take, whatever value it carries.
            if args[operation.refuses] not in (None, False):
                argument, repair, _ = _ESCALATIONS[operation.tool]
                return error_response(
                    f"{operation.name} through {gateway} only reads; {argument} belongs to {repair}",
                    use=DESTRUCTIVE_GATEWAY,
                    op=repair,
                )
        call = {key: value for key, value in args.items() if key != operation.refuses}
        if gateway != READ_GATEWAY:
            # A gateway that can change something runs nothing it was not exactly
            # asked for. A tool called by its own name ignores an argument it does
            # not declare; here that let a call meant to read an operation's
            # description -- `args: {op: "describe"}` under repair_health -- run the
            # repair. The refusal carries the description the caller was after.
            strangers = sorted(set(call) - set(operation.schema.get("properties") or {}))
            if strangers:
                return error_response(
                    f"{operation.name} does not take {', '.join(strangers)}; nothing was run", **_described(operation)
                )
        try:
            jsonschema.validate(instance=call, schema=operation.schema)
        except jsonschema.ValidationError as invalid:
            return error_response(f"{operation.name} does not take these arguments: {invalid.message}", **_described(operation))
        if operation.sets:
            call[operation.sets[0]] = operation.sets[1]
        # The operation's own handler, as the guards below leave it: the call is
        # authorised and read exactly as a call to the tool by its own name is.
        with recall_log.arriving("gateway"):
            return await registry._handlers[operation.tool](call)

    return run


def _tool_schema_refusal(name: str, arguments: dict) -> str | None:
    """Why ``name``'s argument schema refuses ``arguments``, or None when it takes them.

    The MCP layer makes this check before it dispatches a call; a caller that
    reaches a handler another way makes it here.
    """
    try:
        jsonschema.validate(instance=arguments, schema=_TOOLS_BY_NAME[name].inputSchema)
    except jsonschema.ValidationError as invalid:
        return invalid.message
    return None


async def _tool_call(name: str, arguments: dict) -> dict:
    # Looked up at each call: the handler as the access guard left it.
    return await registry._handlers[name](arguments)


async def _batch_writes(payload) -> tuple[int, dict]:
    """The versioned API's write route (cpersona/batch.py), run by this server's tools."""
    async with recall_log.batch() as request:
        status, answer = await batch.run(payload, refusal=_tool_schema_refusal, call=_tool_call)
        request.requested = len(answer.get("results", ()))
    principal = acl.current_principal()
    logger.info("write route: %s", batch.summary(payload, status, answer, principal.client_id if principal else ""))
    return status, answer


#: The repair route's run: a repair or a dry run of one, one at a time.
_repairing = dashboard_api.OneRun()


async def _repair_route(payload) -> tuple[int, dict]:
    """The versioned API's repair route (``POST /api/v1/repair``, the local service only)."""
    request, wrong = read_repair(payload)
    if request is None:
        return 400, error_response(f"{wrong}; nothing was run")
    if _repairing.busy() or vector_backfill.repair_busy():
        # A repair that a client asked for with the tool counts too: it holds what this one needs.
        return 429, error_response("A repair or a dry run of one is running; ask again when it has finished.")
    return await _repairing.run(_repair(**request))


async def _repair(checks: list[str], dry_run: bool, continue_backfill: bool) -> tuple[int, dict]:
    """One run of the repair route: ``check_health`` by its own handler, so its caller's
    grants, a paused session and every rule of a repair hold as for a call of the tool.

    check_health commits a repair in steps (the repairs of rows together, then the
    vectors those cleared, then a file it builds), each whole or not at all. The run
    is not its caller's request, so a caller that goes away ends neither it nor its count
    in ``vectors.repair_busy``; a service asked to stop finishes the requests it is
    running first, this one among them. So a run ends in one of three ways, and the log
    has a line for each. Every repair ran: what an embedding backend that failed on the
    way left without a vector is in ``remaining``. Some repair failed
    (``failed_repairs``): what the others wrote is committed, and the answer is a
    failure that names it beside the findings. Or check_health raised outside its checks:
    the steps it had committed stay, and there are no findings to give. They stay too after
    a process that ended at once (a crash, a kill). In every case
    ``vectors.backfill.remaining`` in the state, and a dry run, count what is left from the
    store.
    """
    vector_backfill.REPAIR_CONTINUES.set(continue_backfill)  # for this run's own context
    named = f"{'dry run of ' if dry_run else ''}{', '.join(checks)}"
    try:
        with recall_log.arriving("batch"):  # the history's word for the API's write routes
            result = await _tool_call("check_health", {"checks": checks, "fix": not dry_run})
        if result.get("ok") is False:
            logger.info("repair route: %s was refused: %s", named, result.get("error"))
            return 403, result
        filling = (await vector_backfill.state())["backfill"]["state"]
    except Exception as e:  # noqa: BLE001 - answered, and logged for a caller that has gone
        logger.warning("repair route: %s did not finish: %r", named, e)
        # The exception's text may name the store's path; only its owner is told it.
        said = f": {e}" if acl.active_config() is None else "."
        return 502, error_response(f"The repair did not finish{said}")
    answer = {"ok": True, "dry_run": dry_run, **result, "backfill_queued": filling not in ("idle", "disabled")}
    failed = ", ".join(failed_repairs(result))
    if failed:
        logger.warning("repair route: %s: the repair of %s failed", named, failed)
        return 502, {**answer, **error_response(f"The repair of {failed} failed.")}
    logger.info("repair route: %s: status %s, %d findings", named, result["status"], len(result["issues"]))
    return 200, answer


_OP_PROPERTY = {"type": "string", "description": "The operation to run, by name."}
_ARGS_PROPERTY = {"type": "object", "description": "The operation's own arguments."}

registry.auto_tool(
    "read_ops",
    _gateway_description(READ_GATEWAY),
    {"type": "object", "properties": {"op": _OP_PROPERTY, "args": _ARGS_PROPERTY}, "required": ["op"]},
    _gateway_handler(READ_GATEWAY),
    [("op", str), ("args", dict, None)],
    annotations=ToolAnnotations(readOnlyHint=True),
)
registry.auto_tool(
    "write_ops",
    _gateway_description(WRITE_GATEWAY),
    {"type": "object", "properties": {"op": _OP_PROPERTY, "args": _ARGS_PROPERTY}, "required": ["op"]},
    _gateway_handler(WRITE_GATEWAY),
    [("op", str), ("args", dict, None)],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False),
)
registry.auto_tool(
    "destructive_ops",
    _gateway_description(DESTRUCTIVE_GATEWAY),
    {"type": "object", "properties": {"op": _OP_PROPERTY, "args": _ARGS_PROPERTY}, "required": ["op"]},
    _gateway_handler(DESTRUCTIVE_GATEWAY),
    [("op", str), ("args", dict, None)],
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False),
)


# Below the last registration and above the capability guard, so a call is
# authorised before its arguments are read.
_install_surrogate_guard(registry)


# Between the two guards: a call whose arguments were refused leaves no row because it
# changed nothing, and one the access guard below refuses never gets here.
recall_log.install(registry)


# Capability guard (docs/ACL_DESIGN.md §5.2): wrap every handler registered
# above. Installed unconditionally — with no active ACL configuration the wrap
# passes straight through (legacy mode, zero decisions). This line must stay
# BELOW the last auto_tool registration; the §8 exhaustiveness test fails red
# if a tool is registered without a classification, and test_acl.py's
# wrap-coverage check fails if one is registered without the guard.
acl.install(registry)


# The tools a session uses every time, loaded with the session instead of found
# by a tool search when first needed. Claude Code defers MCP tool definitions
# and reads `anthropic/alwaysLoad` in a tool's _meta to exempt that tool
# (code.claude.com/docs/en/mcp, "Exempt a server from deferral"); other clients
# ignore the key. A deferred definition is written to the prompt cache again in
# the middle of every session that loads it; one loaded with the session sits in
# the cached prefix the next session reads back. Every session pays for these
# definitions whether it calls them or not, so the list stays short.
ALWAYS_LOADED_TOOLS = ("reconstruct", "store", "archive_episode")
# The gateways are loaded with the session too. A client that defers definitions
# shows an agent tool names alone, and a gateway's name says nothing of the
# operations behind it: asked to save a profile with only `write_ops` in view, an
# agent stored an ordinary memory and reported the profile saved. Their
# descriptions are where the operations are named, so they have to be read.
for _tool in registry._tools:
    if _tool.name in ALWAYS_LOADED_TOOLS or _tool.name in GATEWAYS:
        _tool.meta = {**(_tool.meta or {}), "anthropic/alwaysLoad": True}


# The tools `tools/list` shows (cpersona/tool_surface.py). Every definition in the list
# is read by every session of a client that loads the list whole, and some clients
# print the definition of each tool an agent looks up, every time it looks; most
# sessions call the same few tools. So the default list carries those and the
# gateways that reach the rest, and the full list carries every tool by its own
# name.
#
# Only the answer to `tools/list` is narrowed. Every tool stays registered: the
# SDK validates a call against its own cache of definitions, which the handler
# below fills with all of them before the answer is cut. That keeps a caller that
# speaks the protocol directly working against either list. It does not carry an
# agent past the list: a client builds the tools its model may call from
# `tools/list`, so a name the list leaves out never reaches this server from one.
#
# Which list is decided per connection, and a connection the local service has
# named keeps the list it was shown first (tool_surface.shown_to). The server
# declares no `listChanged` and sends no notice of a change, so a client reads the
# list when it connects; a list that changed under it would leave the client
# calling tools by the names it read before.
SHOWN_BY_DEFAULT = frozenset(CORE_TOOLS + GATEWAYS)

_list_every_tool = registry.server.request_handlers[ListToolsRequest]


async def _list_the_shown_tools(req):
    listed = (await _list_every_tool(req)).root
    if tool_surface.shown_to(session.CONNECTION.get()) == tool_surface.FULL:
        # Every tool under its own name; the gateways would only say each one twice.
        shown = [tool for tool in listed.tools if tool.name not in GATEWAYS]
    else:
        shown = [tool for tool in listed.tools if tool.name in SHOWN_BY_DEFAULT]
    return ServerResult(listed.model_copy(update={"tools": shown}))


registry.server.request_handlers[ListToolsRequest] = _list_the_shown_tools


def _tool_surface_of_the_request() -> str:
    """What the client asked to be shown, from the header its relay sends; "" when
    the request carries none or there is no request."""
    try:
        request = registry.server.request_context.request
    except LookupError:
        return ""
    headers = getattr(request, "headers", None)
    return (headers.get(tool_surface.HEADER, "") if headers is not None else "").strip().lower()


tool_surface.read_connection_choice_with(_tool_surface_of_the_request)


# =============================================================================
# Streamable HTTP transport (Bearer auth, CORS)
# =============================================================================

# Peer names that belong to the local machine but are not IP literals, so
# _peer_is_remote cannot decide them arithmetically. Note what this does NOT
# mean: binding to loopback does not make the server unreachable from the
# network. A tunnel (cloudflared, ngrok), a reverse proxy, `kubectl
# port-forward`, or a published Docker port all forward to a loopback address.
# This is only used to tell a local peer from a remote one once a request has
# actually arrived.
_LOOPBACK_HTTP_HOSTS = frozenset({"localhost"})

# Headers a reverse proxy or tunnel adds on the way in. Their presence is
# evidence that the request did not originate on this machine, whatever the
# socket peer says. `via` is the RFC 7230 one and was missing; the
# x-forwarded-proto / -host pair is what a proxy configured to rewrite the URL
# but not the client address sends, which is a common nginx snippet.
_FORWARDED_HEADERS = (
    "x-forwarded-for",
    "x-forwarded-proto",
    "x-forwarded-host",
    "forwarded",
    "via",
    "x-real-ip",
    "true-client-ip",
    "cf-connecting-ip",
)


def _peer_is_remote(peer: str) -> bool:
    """Is this socket peer somewhere other than this machine?

    Decided arithmetically rather than by string membership. The set-based
    version missed ``::ffff:127.0.0.1`` — the form a dual-stack listener
    (``CPERSONA_HTTP_HOST=::``) reports for an IPv4 client on the same host —
    and called it remote. That direction of error is the expensive one here:
    the warning latches after the first hit, so one false positive on a purely
    local request means the genuine remote arrival later in the same process is
    never reported. A detector whose noise silences its own signal is worse
    than no detector, and suppressing repeats is the reason this one exists.

    An unparseable peer is treated as remote. Erring loud is right for a
    warning: the cost is a line in the log, and the alternative is a silent
    miss of exactly the case nobody anticipated.
    """
    if not peer or peer in _LOOPBACK_HTTP_HOSTS:
        return False
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return True
    # An IPv4-mapped IPv6 address is that IPv4 address; ask the mapped one.
    address = getattr(address, "ipv4_mapped", None) or address
    return not address.is_loopback


# The browser origins the CORS policy admits.
_CORS_ORIGINS = ("https://claude.ai", "https://www.claude.ai")


def _names_this_machine(value: str) -> bool:
    """Does this Host value or Origin name localhost or a loopback address?"""
    try:
        name = urlparse(value if "//" in value else "//" + value).hostname
    except ValueError:
        return False
    return bool(name) and not _peer_is_remote(name)


def _foreign_browser_refusal(headers) -> JSONResponse | None:
    """bug-919: the answer to a web page on another site, or None to serve.

    Without authentication, Host and Origin are all that tell a local client
    from a page that pointed its own host name at 127.0.0.1 (DNS rebinding): a
    browser always sends Host, and sends Origin on a POST. A client that is not
    a browser may send neither, and is served.
    """
    host = headers.get("host")
    if host and not _names_this_machine(host):
        return JSONResponse(
            {"error": "Without authentication this server answers only requests addressed to localhost or a loopback address."},
            status_code=421,
        )
    origin = headers.get("origin")
    if origin and origin not in _CORS_ORIGINS and not _names_this_machine(origin):
        return JSONResponse(
            {"error": "Without authentication this server refuses requests from a web page on another site."},
            status_code=403,
        )
    return None


def _foreign_origin_refusal(headers) -> JSONResponse | None:
    """bug-927: with credentials, the answer to a web page on another site, or None to serve.

    The MCP Streamable HTTP transport requires a server to validate the Origin
    header on every incoming connection and to answer 403 when it is present and
    invalid. Host is not checked here: an authenticated deployment behind a
    proxy or tunnel is addressed by its public host name. An Origin is valid when
    it is one the CORS policy admits, when it names this machine, or when it names
    the host the request was sent to (the same site). A request without an Origin
    comes from a client that is not a browser, and is served.
    """
    origin = headers.get("origin")
    if not origin or origin in _CORS_ORIGINS or _names_this_machine(origin):
        return None
    try:
        origin_host = urlparse(origin).netloc.lower()
    except ValueError:
        origin_host = ""
    host = (headers.get("host") or "").lower()
    if origin_host and origin_host == host:
        return None
    return JSONResponse(
        {"error": "This server refuses requests from a web page on another site."},
        status_code=403,
    )


class _OAuthDiscovery(NamedTuple):
    """Resolved RFC 9728 discovery configuration (docs/OAUTH_DESIGN.md §7).

    Discovery only — nothing in this tuple verifies a token. It does decide
    *what* the other half accepts, though: ``resource`` is the audience a token
    must be minted for, and ``authorization_servers`` is the closed set of
    issuers whose keys will be trusted. See ``_oauth_verifier``.
    """

    #: The operator's strings, kept verbatim. RFC 8414 §3.3 and RFC 9728 §3.3
    #: both compare identifiers by identity: a client MUST NOT use metadata
    #: whose issuer / resource differs from the value it started with, and a
    #: normalised copy is a different value. AnyHttpUrl validates them below;
    #: it does not get to decide what is published (bug-266).
    resource: str
    authorization_servers: list[str]
    scopes: list[str]
    #: Exact request path the metadata document is served at. Matched
    #: exactly, never as a prefix — see BearerTokenMiddleware.__call__.
    metadata_path: str
    #: The full WWW-Authenticate value for a 401 while discovery is on.
    challenge: str


def _scope_tokens(raw: str) -> list[str]:
    """Split a configured scope string, dropping anything that is not a scope.

    RFC 6749 §3.3 defines a scope token as printable ASCII excluding the double
    quote and the backslash. That is not pedantry here: this value is
    interpolated into a quoted WWW-Authenticate parameter, so a quote arriving
    from configuration would end the parameter early and hand the client a
    malformed challenge — the one header discovery depends on. Filtering at the
    boundary keeps a configuration typo from becoming a protocol error, and
    warns rather than dropping silently.
    """
    kept, rejected = [], []
    for token in raw.replace(",", " ").split():
        if all("\x21" <= ch <= "\x7e" and ch not in '"\\' for ch in token):
            kept.append(token)
        else:
            rejected.append(token)
    if rejected:
        logger.warning(
            "ignoring %d scope value(s) that are not RFC 6749 scope tokens: %r",
            len(rejected),
            rejected,
        )
    return kept


def _oauth_discovery() -> "_OAuthDiscovery | None":
    """Resolve the discovery configuration, or None when the feature is off.

    Off is the default and off must be indistinguishable from the server that
    has never heard of OAuth: no route, no pass-through, and a 401 carrying the
    bare ``Bearer`` challenge it carries today. Both halves of the switch are
    required — a resource URI with no authorization server would publish a
    metadata document whose one mandatory field (RFC 9728 §2,
    ``authorization_servers``) is empty, which is worse than publishing
    nothing.

    A malformed URL warns and disables rather than raising. This mirrors the
    bug-133 handling of malformed numeric settings: a typo in an additive,
    optional setting must not stop the server from serving the callers that
    never asked for it. The warning is the part that keeps it from being a
    silent failure.
    """
    resource = (config.OAUTH_RESOURCE or "").strip()
    if not resource:
        return None
    # Whitespace or comma, so an operator can write either form.
    raw_servers = (config.OAUTH_AUTHORIZATION_SERVERS or "").replace(",", " ").split()
    if not raw_servers:
        logger.warning(
            "CPERSONA_OAUTH_RESOURCE is set but CPERSONA_OAUTH_AUTHORIZATION_SERVERS is "
            "empty; protected resource metadata is disabled (RFC 9728 requires at least "
            "one authorization server)."
        )
        return None
    from mcp.server.auth.routes import build_resource_metadata_url

    try:
        # Validated, then set aside: build_resource_metadata_url needs the
        # parsed form, the published document needs the written one.
        resource_url = AnyHttpUrl(resource)
        for server in raw_servers:
            AnyHttpUrl(server)
        metadata_url = build_resource_metadata_url(resource_url)
    except (ValidationError, ValueError) as exc:
        logger.warning(
            "invalid OAuth discovery configuration (resource=%r, authorization_servers=%r): "
            "%s; protected resource metadata is disabled",
            resource,
            config.OAUTH_AUTHORIZATION_SERVERS,
            exc,
        )
        return None

    scopes = _scope_tokens(config.OAUTH_SCOPES or "")
    challenge = f'Bearer resource_metadata="{metadata_url}"'
    if scopes:
        # Measured (docs/OAUTH_DESIGN.md §2): the client adopts the scope the
        # 401 advertises, verbatim — so an advertised scope the issuer does
        # not define ends every authorization at invalid_scope. This branch is
        # for the operator who knows their issuer's scopes; the default
        # advertises none.
        challenge += f', scope="{" ".join(scopes)}"'
    return _OAuthDiscovery(
        resource=resource,
        authorization_servers=raw_servers,
        scopes=scopes,
        metadata_path=urlparse(str(metadata_url)).path,
        challenge=challenge,
    )


def _oauth_verifier(oauth: "_OAuthDiscovery | None", acl_config: "acl.AclConfig | None"):
    """Build the token verifier, or None when verification must stay off.

    Two conditions, and the second is the one worth reading twice.

    Discovery must be on. The same two settings enable both halves on purpose:
    the failure §7 set out to end was a client that could not find the door, and
    replacing it with a door that opens for nobody would be the same failure
    wearing a different status code.

    **ACL mode must be on.** The adopted design provisions grants per client
    (docs/OAUTH_DESIGN.md §8, §11). Without a grant table there is nothing to
    provision *against*: a verified token would authenticate, and with no
    enforcement layer behind it the holder would reach every tool — including
    delete_agent_data and the file-reading import/export. That is a fail-open,
    and it would arrive silently, so verification refuses to start instead and
    says why. Discovery is left on, because a client that can still find the
    issuer and is then refused has learned something true.
    """
    if oauth is None:
        return None
    if acl_config is None:
        logger.warning(
            "OAuth discovery is configured but no ACL file is active, so token "
            "verification stays OFF: a verified token would authenticate with no "
            "grant table to limit it, reaching every tool. Set CPERSONA_ACL_FILE "
            "and give the provider's clients grants (docs/ACL_DESIGN.md) to enable "
            "it. Discovery keeps working; clients will find the issuer and then be "
            "refused."
        )
        return None
    from cpersona.oauth import IdpTokenVerifier

    jwks_override = (config.OAUTH_JWKS_URI or "").strip()
    require_public_subject = bool(acl_config.per_subject_clients)
    if require_public_subject and jwks_override:
        # The override skips authorization-server metadata entirely, and the
        # metadata is where subject_types_supported would be read — so the
        # pairwise fail-closed check (docs/OAUTH_DESIGN.md §12) cannot run.
        # Said at startup, where the operator who set both is still looking.
        logger.warning(
            "CPERSONA_OAUTH_JWKS_URI bypasses authorization server metadata, so "
            "subject_types_supported cannot be checked; per-subject partitioning "
            "relies on the issuer using public subject identifiers — verify that "
            "yourself"
        )
    return IdpTokenVerifier(
        oauth.authorization_servers,
        oauth.resource,
        jwks_uri=jwks_override,
        require_public_subject=require_public_subject,
    )


def _preserve_empty_url_paths_in_metadata() -> None:
    """Stop the SDK's metadata model from rewriting a path-less identifier.

    ``AnyHttpUrl`` normalises ``https://host`` to ``https://host/``, and the
    document the SDK builds is typed with it — so an issuer written without a
    path is published with one no matter what this server passes in. That is
    not cosmetic: RFC 8414 §3.3 requires the ``issuer`` a client reads back to
    be *identical* to the value it started from and says the response MUST NOT
    be used otherwise, and RFC 9728 §3.3 says the same of ``resource``. An
    identifier we altered is a value no authorization server will ever return.

    Upstream fixed this by setting ``url_preserve_empty_path`` on the models
    (modelcontextprotocol/python-sdk#2925, closing #2883), and the fix ships
    in SDK 2.0 — a major upgrade this server has not taken yet. Rather than
    hand-writing the document to route around one config flag, the same flag
    is set here on the same models. Where the SDK already carries it this is a
    no-op, so the patch retires itself when the upgrade lands; both halves are
    needed until then, because a value this server normalised before handing
    it over arrives already altered (bug-266).
    """
    from pydantic import ConfigDict

    from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata

    for model in (ProtectedResourceMetadata, OAuthMetadata):
        if model.model_config.get("url_preserve_empty_path"):
            continue
        try:
            model.model_config = ConfigDict(
                **{**dict(model.model_config), "url_preserve_empty_path": True}
            )
            model.model_rebuild(force=True)
        except Exception as exc:  # pragma: no cover - a pydantic that lacks the flag
            # Discovery still serves; identifiers keep the trailing slash the
            # specification objects to. Loud, because the alternative is a
            # conformance defect nobody is looking at.
            logger.warning(
                "could not preserve empty URL paths on %s (%s); published OAuth "
                "identifiers may differ from the configured ones",
                model.__name__,
                exc,
            )


def _bearer_credential(header: str) -> str:
    """The credential out of an ``Authorization: Bearer <token>`` header, or "".

    One implementation for both credential modes. They previously parsed the
    same header by different rules — the ACL branch case-insensitively, the
    static-token branch not — so a client sending the equally legal
    ``authorization: bearer <token>`` authenticated in ACL mode and got a bare
    401 from the same server, the same client and the same credential in
    ``CPERSONA_AUTH_TOKEN`` mode. RFC 7235 §2.1: the auth-scheme is
    case-insensitive. Divergence is prevented here rather than corrected in
    two places, because two spellings of one rule is what produced it
    (bug-265).
    """
    return header[7:] if header[:7].lower() == "bearer " else ""


class RequestBodyBudgetMiddleware:
    """Bound — or at minimum, measure — an HTTP request body as it arrives (bug-290).

    Every payload cap this package has lives in a tool handler, and a handler is
    the sixth thing that happens to a request: TCP, ASGI body, ``json.loads``,
    MCP validation, dispatch, and only then ``MAX_CONTENT_LENGTH``. Measured on
    this transport before this class existed, a 64 MiB POST arrived at the tool
    surface entire, and the three ways a body can misdeclare its size — an
    honest Content-Length, a Content-Length of 10 in front of 8 MiB, and no
    Content-Length at all — were indistinguishable, because nothing was counting.

    So the count happens where the bytes do: summed over ``receive()`` events.
    A header is a claim; a chunk is evidence. That is also what makes the
    accounting correct for chunked transfer, which has no length to read.

    Placement is between CORS and authentication. Outside CORS would answer a
    browser without the headers that let it read the answer; inside
    ``BearerTokenMiddleware`` would leave any future middleware that reads a body
    unmeasured. Note what the position does NOT buy: this counts bytes the
    application pulls, and a 401 is returned without pulling any, so an
    unauthenticated flood is refused before this sees it — by the credential
    check, not by this budget.

    ``mode`` decides what crossing the budget costs, and defaults to ``reject``
    (config.HTTP_BODY_LIMIT_MODE): 413, and the rest is not read. ``warn``
    delivers the body and reports the crossing; the MCP transport behind it is
    handed the same budget and refuses the body itself (bug-959).
    """

    def __init__(self, app, max_bytes: int | None = None, mode: str | None = None):
        self.app = app
        self.max_bytes = config.HTTP_MAX_BODY_BYTES if max_bytes is None else max_bytes
        self.mode = (config.HTTP_BODY_LIMIT_MODE if mode is None else mode).strip().lower()
        if self.mode not in ("warn", "reject", "off"):
            # An operator who misspells the mode gets the documented default and
            # is told, rather than silently getting whichever branch an unknown
            # string happens to miss. Fail-safe, not fail-open: `off` would answer
            # a typo by removing the limit the typo was reaching for.
            logger.warning(
                "CPERSONA_HTTP_BODY_LIMIT_MODE=%r is not one of warn/reject/off; using 'reject'",
                self.mode,
            )
            self.mode = "reject"
        #: Requests whose body exceeded the budget, this process, all paths.
        self.over_budget_requests = 0

    def _report(self, scope, observed: int) -> None:
        """Log a crossing, at the 1st, 10th, 100th ... occurrence.

        One line per oversized request would bury the condition in the log an
        operator is scanning for it; a warn-once would say nothing about whether
        it kept happening. Decades are bounded in volume, carry the running
        total, and need no clock — so the test for this asserts an exact set of
        lines rather than a rate.
        """
        self.over_budget_requests += 1
        n = self.over_budget_requests
        while n % 10 == 0:
            n //= 10
        if n != 1:
            return
        logger.warning(
            "HTTP request body exceeded CPERSONA_HTTP_MAX_BODY_BYTES on %s %s: "
            "at least %d bytes against a budget of %d (mode=%s). Occurrence %d this process. "
            "%s",
            scope.get("method", "?"),
            scope.get("path", "?"),
            observed,
            self.max_bytes,
            self.mode,
            self.over_budget_requests,
            (
                "The request was answered 413 and the rest of the body was not read."
                if self.mode == "reject"
                else "The body was passed on, and the MCP transport refuses a body over the "
                "same budget; raise the budget if this traffic is legitimate, or set "
                "CPERSONA_HTTP_BODY_LIMIT_MODE=reject to refuse it here."
            ),
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or self.mode == "off":
            await self.app(scope, receive, send)
            return

        state = {"seen": 0, "over": False, "answered": False}

        async def budgeted_receive():
            if state["answered"]:
                # We have already responded 413. Starlette turns this into
                # ClientDisconnect, which is the truth from the application's
                # point of view: nothing further is coming.
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") != "http.request":
                return message
            state["seen"] += len(message.get("body", b""))
            if state["seen"] > self.max_bytes and not state["over"]:
                state["over"] = True
                self._report(scope, state["seen"])
                if self.mode == "reject":
                    state["answered"] = True
                    response = JSONResponse(
                        {"error": "payload_too_large", "max_bytes": self.max_bytes},
                        status_code=413,
                    )
                    await response(scope, receive, send)
                    return {"type": "http.disconnect"}
            return message

        async def budgeted_send(message):
            if state["answered"]:
                # The 413 is already on the wire; a second response.start would
                # be a protocol error, and the application only reached one
                # because we cut its body off.
                return
            await send(message)

        try:
            await self.app(scope, budgeted_receive, budgeted_send)
        except ClientDisconnect:
            if not state["answered"]:
                raise


class BearerTokenMiddleware:
    """Simple Bearer token authentication middleware.

    bug-134: module-level so the real class is unit-tested, not a hand-copied
    replica.
    """

    def __init__(
        self,
        app,
        auth_token: str = "",
        acl_config: "acl.AclConfig | None" = None,
        oauth: "_OAuthDiscovery | None" = None,
        oauth_verifier=None,
        passthrough_prefix: str | None = None,
    ):
        self.app = app
        # The remote dashboard's mount point, or None: the one path a browser reaches
        # without a bearer token, because the dashboard checks its own session.
        self.passthrough_prefix = passthrough_prefix
        self.auth_token = auth_token
        # ACL mode (docs/ACL_DESIGN.md §5.1): token → Principal via the
        # identity seam; auth_token is not consulted while this is set (D3).
        self.acl_config = acl_config
        # RFC 9728 discovery, or None when the feature is off. Resolved once by
        # _build_http_app rather than per request: a malformed setting then
        # costs one warning at startup instead of a 500 on every arrival.
        self.oauth = oauth
        # The other half (docs/OAUTH_DESIGN.md §8): a verifier that turns a
        # provider-issued token into the same Principal the local table
        # produces. None whenever verification is off, which is the default and
        # is also what an operator who configured discovery without a grant
        # table gets — see _oauth_verifier.
        self.oauth_verifier = oauth_verifier
        self._exposure_warned = False

    def _unauthorized(self, scope, receive, send):
        """The 401 both credential modes return, with one challenge builder.

        The two modes had the header spelled out separately, so a change to one
        was a change to one. Discovery lives or dies on this header (RFC 9728
        §5.1 — it is one of the two ways a client can find the metadata), and a
        client that authenticates by static token would have been left with the
        bare challenge while the ACL path advertised discovery. One builder,
        both callers.
        """
        challenge = self.oauth.challenge if self.oauth is not None else "Bearer"
        response = JSONResponse(
            {"error": "unauthorized"},
            status_code=401,
            headers={"WWW-Authenticate": challenge},
        )
        return response(scope, receive, send)

    def _is_dashboard_request(self, scope) -> bool:
        prefix = self.passthrough_prefix
        if not prefix:
            return False
        path = scope.get("path", "")
        # Only what is below the prefix: Mount(prefix) matches "prefix/..." and not the
        # bare prefix, which would fall through to the MCP mount without a token.
        return path.startswith(prefix + "/")

    def _is_public_metadata_request(self, scope) -> bool:
        """Is this the one unauthenticated request the server owes an answer?

        Protected resource metadata is a public document by construction: a
        client that cannot read it without a token cannot learn where to get a
        token, which is precisely today's failure. So this path — and only this
        path — is exempt from the credential check.

        Exact match, never a prefix. ``startswith`` would exempt
        ``/.well-known/oauth-protected-resource/mcp/../../mcp`` and anything
        else a caller can hang off the end of that string, turning one public
        document into an unauthenticated subtree. Reads only, too: the document
        is served by GET, and a POST to that path has no business skipping
        authentication.
        """
        if self.oauth is None:
            return False
        if scope.get("path") != self.oauth.metadata_path:
            return False
        return scope.get("method") in ("GET", "HEAD", "OPTIONS")

    async def _oauth_principal(self, presented: str) -> "acl.Principal | None":
        """The last resort of the composed resolver: a provider-issued token.

        Order is chosen for cost and attack surface rather than correctness
        (docs/OAUTH_DESIGN.md §8). The local comparisons are cheap and cannot be
        fooled by a remote token; the token parse is the only step that reads
        attacker-controlled structure, so it goes last. Every caller who
        authenticates the way they do today therefore reaches a verdict without
        this path running at all — which is what makes enabling OAuth additive
        for them.

        Rejection is silent here because the caller turns it into the same 401
        every other failed credential gets: a response that distinguished "your
        JWT was malformed" from "your token is not in the table" would hand a
        prober the shape of our configuration.
        """
        if self.oauth_verifier is None or not presented:
            return None
        verified = await self.oauth_verifier.verify_token(presented)
        if verified is None:
            return None
        # The seam carries the verified subject and its issuer onto the
        # principal (docs/OAUTH_DESIGN.md §12) — both were checked as signed
        # claims, which is what entitles enforcement to consume them. Static
        # resolvers leave these fields empty; only this one may fill them.
        claims = getattr(verified, "claims", None) or {}
        return acl.Principal(
            client_id=verified.client_id,
            issuer=str(claims.get("iss") or ""),
            subject=str(getattr(verified, "subject", "") or ""),
        )

    def _warn_once_if_remotely_reached(self, request) -> None:
        """Report observed reachability while running without authentication.

        The startup guard can only reason about the bind address, and a bind
        address does not determine who can reach the process. An arriving
        request is better evidence — a forwarding header, or a peer that is not
        this machine, proves something outside the host is talking to an
        unauthenticated server — but only in one direction. Read what this
        cannot do:

        A relay that egresses from loopback and adds no HTTP headers is
        indistinguishable, from inside this process, from a local client. That
        is ``ssh -L``, ``socat``, ``kubectl port-forward``, and a bare nginx
        ``proxy_pass`` with no ``proxy_set_header`` — measured with a real TCP
        relay: the request is served, and nothing here fires. The peer this
        code observes IS loopback and there are no headers to read, so the
        information needed to decide is not present at this layer at any price.
        Silence from this detector is therefore not evidence of a local-only
        deployment. The conditions below are sufficient, never necessary, and
        the opt-in warning in ``_assert_safe_http_bind`` says so where an
        operator reading it is still in a position to act.

        Warn once per process — this is a standing condition, not a per-request
        event, and one line per request would bury it in the very log an
        operator is scanning.
        """
        if self._exposure_warned:
            return
        via = next((h for h in _FORWARDED_HEADERS if h in request.headers), "")
        peer = (request.scope.get("client") or ("", 0))[0]
        remote_peer = _peer_is_remote(peer)
        if not via and not remote_peer:
            return
        self._exposure_warned = True
        logger.warning(
            "CPersona is serving requests that reach it from outside this machine "
            "while UNAUTHENTICATED (%s). Every tool is callable by whoever can reach "
            "this endpoint, including delete_agent_data and export/import file access. "
            "Set CPERSONA_AUTH_TOKEN and restart.",
            f"proxy header {via!r}" if via else f"peer {peer}",
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            # Startup/shutdown, not a request: there is nobody to authenticate
            # and refusing it would stop the server from starting.
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # Anything else — websocket today — used to be forwarded
            # unauthenticated, because "not http" was read as "not a request".
            # It is a request; it just carries its credentials somewhere this
            # middleware does not look. Reach is limited (no websockets/wsproto
            # is installed, so uvicorn never completes the upgrade) but the
            # contract "no unauthenticated request reaches a tool" has to hold
            # as written, not as far as the dependency list happens to allow.
            if self.auth_token or self.acl_config is not None:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                return
            await self.app(scope, receive, send)
            return
        if self._is_dashboard_request(scope):
            # The dashboard answers only GET and checks its own session cookie. The
            # router reads the same scope["path"], so a path this lets through is
            # routed to the dashboard and never to the MCP mounts.
            await self.app(scope, receive, send)
            return
        if self._is_public_metadata_request(scope):
            # RFC 9728 metadata, and nothing else, is served without
            # credentials. Placed ahead of both credential modes because the
            # exemption has to hold in either; placed behind nothing else,
            # because every other path below must stay refused.
            await self.app(scope, receive, send)
            return
        # bug-1021: OPTIONS is checked like every other method. CORSMiddleware,
        # outside this one, answers a browser preflight before it gets here.
        request = Request(scope, receive)
        if self.acl_config is not None or self.auth_token:
            # bug-927: the transport requires the Origin check with credentials too.
            refusal = _foreign_origin_refusal(request.headers)
            if refusal is not None:
                await refusal(scope, receive, send)
                return
        if self.acl_config is not None:
            # ACL mode (docs/ACL_DESIGN.md §5.1): resolve the bearer token to a
            # Principal and carry it to the dispatch guard via contextvar. The
            # stateless HTTP transport executes the tool call inside this
            # request's task lineage, so the value set here is visible at
            # dispatch — pinned end-to-end by tests/test_acl.py.
            token = _bearer_credential(request.headers.get("authorization", ""))
            principal = acl.resolve_token(self.acl_config, token)
            if principal is None:
                principal = await self._oauth_principal(token)
            if principal is None:
                await self._unauthorized(scope, receive, send)
                return
            ctx_token = acl.set_principal(principal)
            try:
                await self.app(scope, receive, send)
            finally:
                acl.reset_principal(ctx_token)
            return
        if not self.auth_token:
            self._warn_once_if_remotely_reached(request)
            # bug-919: no credential to check, so refuse a foreign Host or Origin.
            refusal = _foreign_browser_refusal(request.headers)
            if refusal is not None:
                await refusal(scope, receive, send)
                return
        if self.auth_token:
            token = _bearer_credential(request.headers.get("authorization", ""))
            # A missing/malformed header yields an empty token, which must
            # be rejected — the earlier code let header-less requests fall
            # through to the app (auth bypass, bug-003). compare_digest keeps
            # the check constant-time against token-probing; it runs over
            # UTF-8 bytes because the str overload raises on non-ASCII input,
            # and a header a remote caller controls must never turn a 401
            # into a 500 (bug-259).
            if not token or not hmac.compare_digest(token.encode("utf-8"), self.auth_token.encode("utf-8")):
                await self._unauthorized(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _assert_safe_http_bind(
    auth_token: str, host: str, *, allow_unauthenticated: bool | None = None, warn: bool = True
) -> None:
    """Fail closed before the HTTP transport binds (bug-017, reworked in 2.5.3).

    ``auth_token`` defaults to '' and ``BearerTokenMiddleware`` only enforces
    credentials when it is truthy, so an unset token turns auth into a no-op,
    leaving every tool — including ``delete_agent_data`` and the
    file-reading/writing ``import``/``export`` — callable by anyone who can
    reach the port.

    Until 2.5.3 this guard decided using the bind address: a non-loopback bind
    without a token was refused, a loopback bind was allowed with a warning
    saying it was "bound to loopback only". That premise does not hold. A
    tunnel, a reverse proxy, ``kubectl port-forward``, or a published container
    port all forward to loopback, so a loopback bind can be world-reachable —
    and the reassuring wording is what let this deployment run publicly
    reachable and unauthenticated for 13 days without anyone noticing. The
    guard believed it was failing closed while it was failing open.

    So the bind address no longer decides anything. Without a token the server
    refuses to start, wherever it binds. Local development that genuinely wants
    no auth opts in explicitly via ``CPERSONA_ALLOW_UNAUTHENTICATED_HTTP=true``,
    which states the intent that an address never could. ``host`` is still taken
    so the error can name what was being attempted; it is not part of the
    decision. ``allow_unauthenticated`` is read from the environment when not
    passed — it is a parameter so tests can drive both branches directly.

    ``warn=False`` performs the refusal without logging the opt-in warning, so
    the pre-flight in ``main()`` can fail closed before the process opens the
    database or calls the embedding backend without printing the same paragraph
    twice.
    """
    if auth_token:
        return
    if allow_unauthenticated is None:
        allow_unauthenticated = (
            os.environ.get("CPERSONA_ALLOW_UNAUTHENTICATED_HTTP", "false").lower() == "true"
        )
    if not allow_unauthenticated:
        raise SystemExit(
            f"CPersona: refusing to start the HTTP transport on {host!r} without "
            "CPERSONA_AUTH_TOKEN. Every tool (delete_agent_data, export/import file "
            "access) would be callable without credentials by anything that can reach "
            "the port — and a loopback bind does not mean nothing can: tunnels, reverse "
            "proxies, port-forwards and published container ports all forward to it. "
            "Set CPERSONA_AUTH_TOKEN. If you really want no authentication (local "
            "development only), set CPERSONA_ALLOW_UNAUTHENTICATED_HTTP=true to say so."
        )
    if not warn:
        return
    logger.warning(
        "CPERSONA_ALLOW_UNAUTHENTICATED_HTTP is set — the HTTP transport on %s is "
        "UNAUTHENTICATED and every tool is callable without credentials. Binding to a "
        "loopback address does not contain this: tunnels, reverse proxies and "
        "port-forwards reach it. This server warns if it observes a request arriving "
        "from outside the host, but it CANNOT see a relay that forwards from loopback "
        "without adding headers (ssh -L, socat, a plain nginx proxy_pass), so silence "
        "is not evidence that nothing outside can reach this port. Use this for local "
        "development only; set CPERSONA_AUTH_TOKEN anywhere else.",
        host,
    )


def _resolve_http_port() -> int:
    """Resolve CPERSONA_HTTP_PORT via the bug-133 warn+fall-back-to-default parse.

    C10: a bare int() here raised an uncaught ValueError on a malformed value
    (unit suffix, stray quote, trailing junk), aborting the HTTP transport
    before it could bind. Route through config.parse_int so a bad value warns
    and falls back to the default instead of crashing startup.
    """
    return config.parse_int("CPERSONA_HTTP_PORT", 8402)


def _resolve_embedding_timeout() -> int:
    """Resolve CPERSONA_EMBEDDING_TIMEOUT_SECS via the bug-133 warn+fall-back parse.

    C10: this read runs in main() whenever embeddings are enabled, before the
    transport is selected, so a bare int() raising on a malformed value crashed
    BOTH the stdio and streamable-http transports. config.parse_int warns and
    falls back to the default instead.
    """
    return config.embedding_timeout_secs()


def _build_http_app(auth_token: str, mcp_endpoint, lifespan, acl_config: "acl.AclConfig | None" = None):
    """Assemble the Starlette app the HTTP transport serves, middleware included.

    Factored out of ``_run_http_server`` so the wiring itself is testable. A
    middleware that is written and unit-tested but never mounted is
    indistinguishable at runtime from one that was never written: dropping the
    ``BearerTokenMiddleware`` entry below serves every tool without credentials
    AND silences the bug-198 reachability warning, while every test that
    constructs the middleware directly keeps passing. tests/
    test_253_middleware_wiring.py therefore builds this app and drives real
    ASGI requests through it, so the mounting — not just the class — is pinned.

    Order is load-bearing: CORS is outermost so a browser preflight (which
    carries no Authorization header) is answered before authentication runs,
    and BearerTokenMiddleware sits in front of the MCP mounts so no
    unauthenticated request can reach a tool. RequestBodyBudgetMiddleware goes
    between them (bug-290) — inside CORS so a 413 carries the headers that let a
    browser read it, outside authentication so the body budget covers everything
    downstream of it rather than only the mounts.
    """
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware
    from starlette.routing import Mount

    global _dashboard_signing_in
    from starlette.routing import Route

    oauth = _oauth_discovery()
    verifier = _oauth_verifier(oauth, acl_config)
    routes = [Mount("/mcp", app=mcp_endpoint), Mount("/", app=mcp_endpoint)]
    remote_dashboard = _serves_remote_dashboard()
    write_route = config.HTTP_WRITE_ROUTE
    _dashboard_signing_in = _dashboard_sign_in(oauth, acl_config, verifier)
    ahead = []
    if remote_dashboard:
        # Ahead of Mount("/"), which matches every path. The dashboard checks its
        # own session cookie; the bearer check lets only this prefix through.
        # So does the link a command line signs a browser in with (`cpersona dashboard --remote`).
        ahead += [
            Mount(dashboard_remote.PREFIX, app=_remote_dashboard_app(auth_token, _dashboard_signing_in)),
            Route(f"{dashboard_api.PREFIX}/dashboard/link", _remote_dashboard_link, methods=["POST"]),
        ]
    if (config.DASHBOARD and config.DASHBOARD_REMOTE) or write_route:
        # The read API, behind the bearer check: a caller reads what the dashboard
        # would show them. It goes with the dashboard's setting, served or not (a
        # caller with a token reads it at any address), and with the write route
        # (`cpersona import --write --remote`), which reads back the rows it wrote.
        # The write route is its own setting: each of its operations is the tool
        # call the MCP endpoint would take from the same caller, under the same
        # access check, but a request carries up to 100 of them. No cookie reaches it.
        ahead.append(
            Mount(
                dashboard_api.PREFIX,
                app=dashboard_api.make_app(
                    config.DB_PATH,
                    dashboard_api.caller_viewer,
                    _dashboard_health,
                    beside={"dashboard/link": ("POST",)} if remote_dashboard else None,
                    writes=_batch_writes if write_route else None,
                    recall=_ranked_recall,
                    vectors=_vectors,
                ),
            )
        )
    routes = ahead + routes
    if oauth is not None:
        # RFC 9728 (docs/OAUTH_DESIGN.md §7). The SDK builds the route and the
        # document; writing either by hand would be a second implementation of
        # a format whose whole value is that clients already parse it.
        #
        # Ahead of the mounts, and it has to be: Mount("/") matches every path,
        # so a metadata route registered after it is never reached. Off (the
        # default) the list is what it has always been.
        from mcp.server.auth.routes import create_protected_resource_routes

        # Before the document is built: the models normalise at validation.
        _preserve_empty_url_paths_in_metadata()

        routes = (
            create_protected_resource_routes(
                resource_url=oauth.resource,
                authorization_servers=oauth.authorization_servers,
                scopes_supported=oauth.scopes or None,
            )
            + routes
        )

    return Starlette(
        routes=routes,
        middleware=[
            Middleware(
                CORSMiddleware,
                allow_origins=list(_CORS_ORIGINS),
                allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                allow_headers=[
                    "Authorization",
                    "Content-Type",
                    "Mcp-Session-Id",
                    "Mcp-Protocol-Version",
                    "Last-Event-Id",
                ],
                expose_headers=["Mcp-Session-Id"],
            ),
            Middleware(RequestBodyBudgetMiddleware),
            Middleware(
                BearerTokenMiddleware,
                auth_token=auth_token,
                acl_config=acl_config,
                oauth=oauth,
                oauth_verifier=verifier,
                passthrough_prefix=dashboard_remote.PREFIX if remote_dashboard else None,
            ),
        ],
        lifespan=lifespan,
    )


def _sdk_body_limit() -> int:
    """The SDK's own ceiling on a request body: the configured budget.

    From mcp 1.29.0 the session manager answers 413 to a body over this limit,
    and buffers the body whole below it. Its fixed 4 MiB default would overrule
    CPERSONA_HTTP_MAX_BODY_BYTES (bug-805), so it is handed that budget instead.
    bug-959: never sys.maxsize unless the mode is `off`, because under `warn` the
    budget delivers the body, and this buffer is then the only bound on it.
    """
    if config.HTTP_BODY_LIMIT_MODE == "off":
        return sys.maxsize
    # The SDK refuses a limit below 1 at construction.
    return max(config.HTTP_MAX_BODY_BYTES, 1)


def _http_session_manager():
    """The session manager the streamable-HTTP transport serves through.

    Stateless: each request gets a fresh transport and no session outlives it,
    so the SDK's idle-session expiry and session cap have nothing to bound here.
    Built in one place so the transport tests drive the construction production
    serves, rather than a copy that keeps passing after this one changes.
    """
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    return StreamableHTTPSessionManager(
        app=registry.server,
        stateless=True,
        max_request_body_size=_sdk_body_limit(),
    )


async def _run_http_server():
    """Run CPersona as a Streamable HTTP MCP server with Bearer token auth."""
    import contextlib
    from collections.abc import AsyncIterator

    import uvicorn
    from starlette.applications import Starlette

    auth_token = os.environ.get("CPERSONA_AUTH_TOKEN", "")
    acl_config = acl.active_config()
    if os.environ.get("CPERSONA_ACL_FILE", "") and acl_config is None:
        # The operator asked for ACL mode but nothing activated it — a wiring
        # regression (main() skipped, or activate dropped). Serving now would
        # fall back to the legacy token path, silently granting a lingering
        # CPERSONA_AUTH_TOKEN full capability: the exact fail-open D3 exists
        # to prevent. Refuse to serve (review finding on PR #112).
        raise RuntimeError(
            "CPERSONA_ACL_FILE is set but no ACL configuration is active; "
            "refusing to serve on the legacy authentication path"
        )
    if acl_config is not None:
        # D3 (docs/ACL_DESIGN.md §4.1): one credential authority at a time.
        # main() has already warned when both were set; here the token is
        # simply not handed to the middleware.
        auth_token = ""

    session_manager = _http_session_manager()

    async def mcp_endpoint(scope, receive, send):
        await session_manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with session_manager.run():
            logger.info("CPersona Streamable HTTP server ready")
            yield

    app = _build_http_app(auth_token, mcp_endpoint, lifespan, acl_config=acl_config)

    # The bind address is chosen here, but it is NOT what makes the port safe
    # (bug-198): tunnels, reverse proxies and published container ports all
    # forward to loopback. The guard below therefore requires a token wherever
    # this binds, and the old "a public bind additionally requires a token"
    # rule (bug-017) is withdrawn — do not reintroduce it.
    host = os.environ.get("CPERSONA_HTTP_HOST", "127.0.0.1")
    port = _resolve_http_port()
    # main() has already run this check (see _preflight_http_auth); it stays
    # here because _run_http_server is also entered directly by tests and by
    # anything embedding the transport, and a guard that only one caller
    # reaches is a guard one refactor away from being absent. ACL mode IS
    # authentication — every request must resolve to a principal — so the
    # empty-token refusal does not apply there.
    if acl_config is None:
        _assert_safe_http_bind(auth_token, host)
    logger.info("Starting Streamable HTTP on %s:%d", host, port)

    # Not named `config`: that is the module this file imports, and shadowing it
    # here is a loaded gun for the next edit — any config.* read added to this
    # function would raise UnboundLocalError before the assignment below and
    # take the whole HTTP transport down at startup.
    uvicorn_config = uvicorn.Config(app, host=host, port=port, log_level="info")
    server = uvicorn.Server(uvicorn_config)
    await server.serve()


class _Activity:
    """When the local service was last used, and whether a request is in progress."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.last = time.monotonic()

    def idle_for(self) -> float:
        # A repair is use until it ends, though its caller may have gone (its request with it).
        return 0.0 if self.in_flight or vector_backfill.repair_busy() else time.monotonic() - self.last


# A relay's connection name: what service.connection_id() makes (32 hex digits).
# Anything else is ignored rather than refused; the name is a bucket, not a credential.
_CONNECTION_NAME = re.compile(r"[0-9a-f]{8,64}")


class LocalServiceMiddleware:
    """The local service's door (docs/LOCAL_SERVICE_DESIGN.md, "What the service accepts").

    The Host header must name this service's loopback address and port, or the
    request is refused (421) before anything else is looked at, so a web page that
    rebinds a name of its own to 127.0.0.1 cannot reach the service through the
    person's browser, not even its unauthenticated proof route. Every other request
    carries the service's token, which only the owner's relays can read (the
    service directory is owner-only), and an Origin header must not name another
    site (the HTTP transport's check). The relay's connection name becomes the
    bucket of callers that declare no session key, and with an ACL configured every
    request is the reserved "local" principal, as the stdio process it replaces was.

    The proof route (cpersona/_vendored_mcp_common/service_proof.py) is the one path served without the
    token: it is how a client tells this service from another program on its port
    before it sends the token. It is not use, so it does not keep the service from
    stopping when idle.

    The dashboard (``/dashboard``, cpersona/dashboard/loopback.py) is served without
    the token too, since its page signs in with its own session, and only at the
    host name made for this start (``page_host``, ``<label>.localhost:<port>``),
    which serves nothing else. Its use keeps the service running, as a client's does.
    """

    def __init__(self, app, token: str, port: int, activity: _Activity, page_host: str = ""):
        self.app = app
        self.token = token.encode("utf-8")
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        self.page_host = page_host.lower()
        self.activity = activity

    async def _used(self, scope, receive, send, app) -> None:
        self.activity.in_flight += 1
        try:
            await app(scope, receive, send)
        finally:
            self.activity.in_flight -= 1
            self.activity.last = time.monotonic()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        from starlette.responses import JSONResponse

        host = headers.get("host", "").lower()
        path = scope.get("path", "")
        page = path == dashboard_remote.PREFIX or path.startswith(dashboard_remote.PREFIX + "/")
        if page != (bool(self.page_host) and host == self.page_host):
            # bug-967, bug-986: the page only at the name made for this start, and
            # that name only for the page.
            await JSONResponse(
                {"error": "The dashboard is served only at the address `cpersona dashboard` opens."}
                if page
                else {"error": "This service answers only requests addressed to its own loopback address."},
                status_code=421,
            )(scope, receive, send)
            return
        if not page and host not in self.hosts:
            await JSONResponse(
                {"error": "This service answers only requests addressed to its own loopback address."},
                status_code=421,
            )(scope, receive, send)
            return
        if page:
            await self._used(scope, receive, send, _foreign_origin_refusal(headers) or self.app)
            return
        if scope.get("path") == service_proof.PATH:
            refusal = _foreign_origin_refusal(headers)
            await (refusal or self.app)(scope, receive, send)
            return
        token = _bearer_credential(headers.get("authorization", ""))
        if not token or not hmac.compare_digest(token.encode("utf-8"), self.token):
            await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        # The Origin check the HTTP transport makes with credentials, as the MCP
        # transport asks of a server: a web page on another site is refused even
        # if the token ever reached it.
        refusal = _foreign_origin_refusal(headers)
        if refusal is not None:
            await refusal(scope, receive, send)
            return
        name = headers.get(service.CONNECTION_HEADER.lower(), "")
        connection_token = session.CONNECTION.set(name if _CONNECTION_NAME.fullmatch(name) else None)
        principal_token = acl.set_principal(acl.Principal(acl.LOCAL_CLIENT_ID)) if acl.is_active() else None
        try:
            await self._used(scope, receive, send, self.app)
        finally:
            if principal_token is not None:
                acl.reset_principal(principal_token)
            session.CONNECTION.reset(connection_token)


def _local_service_settings() -> dict:
    try:
        settings = json.loads(os.environ.get("CPERSONA_SERVICE_SETTINGS", "") or "{}")
    except ValueError:
        return {}
    return settings if isinstance(settings, dict) else {}


#: The local service's dashboard, once it serves one: what makes its links, and why
#: it gives none when it does not.
_local_dashboard: dict = {}

#: Why a local service gives no link to its dashboard.
_NO_PAGE = (
    "this service could not hold its port on ::1, where a browser looks first for the "
    "dashboard's name, so another program could take the sign-in there. Stop it "
    "(`cpersona service stop`) and open the dashboard again."
)


def _local_dashboard_viewer() -> dashboard_scope.Scope | None:
    """What the local service's dashboard shows: everything, or with an access table
    the grants of the local service's caller (None when it has none), as the read
    API narrows that caller."""
    config_ = acl.active_config()
    if config_ is None:
        return dashboard_scope.Scope(None)
    grants = config_.grants_by_client.get(acl.LOCAL_CLIENT_ID)
    return None if grants is None else dashboard_scope.Scope(grants)


def _local_dashboard_link() -> str:
    """A one-time link that signs a browser in to the local service's dashboard."""
    return _local_dashboard["link"]()


def _build_local_service_app(
    token: str,
    port: int,
    mcp_endpoint,
    lifespan,
    activity: _Activity,
    stop,
    stopping,
    label: str = "",
    serves_page: bool = True,
):
    """The local service's app: the MCP endpoint, two small routes, the read API
    (``/api/v1``, cpersona/dashboard/api.py) and the dashboard
    (``/dashboard``, at ``<label>.localhost``), behind one door.

    No CORS (no page on another origin talks to it), no OAuth and no catch-all
    mount: a path that is not listed answers 404 rather than reaching the MCP endpoint.
    """
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.responses import JSONResponse, PlainTextResponse
    from starlette.routing import Mount, Route

    async def instance(_request):
        if stopping():
            # Still listening while it shuts down: a relay that took this answer
            # would send its client's messages to a service about to close them.
            return JSONResponse({"service": "cpersona", "stopping": True}, status_code=503)
        return JSONResponse(
            {
                "service": "cpersona",
                "version": __version__,
                "key": os.environ.get("CPERSONA_SERVICE_KEY", ""),
                "store": os.path.abspath(config.DB_PATH),
                "pid": os.getpid(),
                "settings": _local_service_settings(),
                "idle_minutes": config.SERVICE_IDLE_MINUTES,
            }
        )

    async def stop_service(_request):
        stop()
        return JSONResponse({"stopping": True})

    page_host = f"{label or dashboard_web.page_label()}.localhost:{port}"
    door = dashboard_loopback.Door(_local_dashboard_viewer)

    def link() -> str:
        return f"http://{page_host}{dashboard_remote.PREFIX}/#c={door.issue()}"

    _local_dashboard.update(link=link, refused=None if serves_page else _NO_PAGE)
    page = dashboard_remote.make_app(
        config.DB_PATH,
        _dashboard_health,
        door=door,
        again=dashboard_loopback.AGAIN,
        origins=frozenset({f"http://{page_host}"}),
    )

    async def dashboard_link(_request):
        # Asked with the service's token: only its owner's command line gets one.
        if not serves_page:
            return JSONResponse({"error": _NO_PAGE}, status_code=503)
        return JSONResponse({"url": link(), "expires_in_seconds": dashboard_loopback.LINK_SECONDS})

    async def dashboard(scope, receive, send):
        if stopping():
            await JSONResponse({"service": "cpersona", "stopping": True}, status_code=503)(scope, receive, send)
            return
        await page(scope, receive, send)

    async def prove(request):
        if stopping():
            # A client that proves this connection would send its request to a
            # service about to close it.
            return JSONResponse({"service": "cpersona", "stopping": True}, status_code=503)
        # Asked without the token, so read only as far as a nonce, and only briefly.
        try:
            nonce = await service_proof.read_nonce(request.headers.get("content-length"), request.body)
        except service_proof.Refused as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        return PlainTextResponse(service_proof.answer(token, nonce, port))

    async def mcp(scope, receive, send):
        if stopping():
            # A service on its way out runs nothing more: the relay takes this
            # answer as a message that was not read, and sends it to the next service.
            await JSONResponse({"service": "cpersona", "stopping": True}, status_code=503)(scope, receive, send)
            return
        await mcp_endpoint(scope, receive, send)

    reads = dashboard_api.make_app(
        config.DB_PATH,
        dashboard_api.caller_viewer,
        _dashboard_health,
        local=True,
        beside={"instance": ("GET", "HEAD"), "stop": ("POST",), "proof": ("POST",), "dashboard/link": ("POST",)},
        # Not on an HTTP server at all: a repair can discard records, and a remote caller has the tool.
        repair=_repair_route,
        # Only here. An HTTP server mounts the same app without it, so a write
        # route on a public address waits for the review of how callers sign in.
        writes=_batch_writes,
        recall=_ranked_recall,
        vectors=_vectors,
    )

    async def api(scope, receive, send):
        if stopping():
            # As for a message: a reader sent this answer asks the next service.
            await JSONResponse({"service": "cpersona", "stopping": True}, status_code=503)(scope, receive, send)
            return
        await reads(scope, receive, send)

    return Starlette(
        routes=[
            Route("/api/v1/instance", instance, methods=["GET"]),
            Route("/api/v1/stop", stop_service, methods=["POST"]),
            Route(service_proof.PATH, prove, methods=["POST"]),
            Route(f"{dashboard_api.PREFIX}/dashboard/link", dashboard_link, methods=["POST"]),
            # After the routes above, which it would otherwise answer 404 for.
            Mount(dashboard_api.PREFIX, app=api),
            Mount(dashboard_remote.PREFIX, app=dashboard),
            Mount("/mcp", app=mcp),
        ],
        middleware=[
            Middleware(RequestBodyBudgetMiddleware),
            Middleware(LocalServiceMiddleware, token=token, port=port, activity=activity, page_host=page_host),
        ],
        lifespan=lifespan,
    )


async def _idle_watch(activity: _Activity, stop, limit: float, interval: float = 60.0) -> None:
    """Stop the service once nothing has used it for ``limit`` seconds (0 = never).

    A relay's heartbeat is a request, so an open client keeps its service.
    """
    if limit <= 0:
        return
    while True:
        await asyncio.sleep(min(interval, limit))
        if activity.idle_for() >= limit:
            logger.info("Local service idle for %.0f minute(s); stopping", limit / 60)
            stop()
            return


#: The local service's hold on its store's liveness lock (service.hold_liveness),
#: kept open for as long as the process runs.
_liveness_fd: int | None = None
#: Its hold on the locks the services of service.LEGACY_KEYED_VERSIONS had for the
#: same store, so that a client still on one of those versions is refused rather
#: than starting a second writer beside this service.
_legacy_liveness_fds: list[int] = []


def _hold_service_liveness() -> None:
    """Take the store's liveness lock before the local service opens anything, or exit.

    The lock is held while a service runs, so finding it held means another
    service runs for this store, and serving as well would make two writers. The
    relays never start one while the lock is held; this is the backstop.

    It exits too when the user keeps the store stopped (service.hold), and looks
    for that only once it holds the lock: ``cpersona service hold`` writes the hold
    before it looks at the lock, so a service starting as the store is held either
    sees the hold here or is found holding the lock and asked to stop. The relays
    of this version never start a held store; this covers one that started it
    anyway (an earlier version's relay running this code after an update in
    place). The hold is looked for under the store's own key, since it belongs
    to the store, whatever key the relay that started this service computed.
    """
    global _liveness_fd
    key = os.environ.get("CPERSONA_SERVICE_KEY", "")
    if not key:
        raise RuntimeError("the local service needs CPERSONA_SERVICE_KEY; it is started by the stdio relay")
    fd = service.hold_liveness(key)
    if fd is None:
        logger.error(
            "Another CPersona local service is running for this store (it holds %s); this one exits without serving",
            service.alive_path(key),
        )
        raise SystemExit(1)
    held = []
    for legacy in service.legacy_keys(service.store_path()):
        legacy_fd = service.hold_liveness(legacy)
        if legacy_fd is None:
            for open_fd in [fd, *held]:
                os.close(open_fd)
            logger.error(
                "A CPersona local service of an earlier version is running for this store (it holds %s); "
                "this one exits without serving",
                service.alive_path(legacy),
            )
            raise SystemExit(1)
        held.append(legacy_fd)
    store = service.store_path()
    if service.is_held(service.service_key(store)):
        for open_fd in [fd, *held]:
            os.close(open_fd)
        logger.error("%s This service exits without serving.", service.held_message(store, service.service_key(store)))
        raise SystemExit(1)
    _liveness_fd = fd
    _legacy_liveness_fds[:] = held


def _refuse_without_access_table() -> None:
    """Raise when the operator asked for ACL mode and nothing activated a configuration.

    The invariant the HTTP transport keeps (and the in-process stdio server kept,
    review finding on PR #112): serving then would run every call of every stdio
    client unrestricted.
    """
    if os.environ.get("CPERSONA_ACL_FILE", "") and not acl.is_active():
        raise RuntimeError(
            "CPERSONA_ACL_FILE is set but no ACL configuration is active; "
            "refusing to serve the local service unrestricted"
        )


async def _run_local_service():
    """Run the local service that stdio clients relay to (cpersona/service.py).

    It listens on a port it binds itself, on 127.0.0.1 and ::1 (cpersona/_vendored_mcp_common/listen.py),
    and records itself once it does (service.advertise), so no other process ever
    holds the port between being told it and listening there. The record is removed as it
    ends. A service that cannot record itself does not serve: no relay would
    find it, and the next would start a second writer on the store.

    A service a relay started for itself alone (service.is_own) records itself
    nowhere: it tells its relay the port on its output, and stops when its input
    closes, which is when its relay closes it or exits.
    """
    import contextlib
    from collections.abc import AsyncIterator

    from starlette.applications import Starlette

    _refuse_without_access_table()
    token = os.environ.get("CPERSONA_SERVICE_TOKEN", "")
    key = os.environ.get("CPERSONA_SERVICE_KEY", "")
    own = service.is_own()
    # bug-1019: bound here, by the process that serves on it; never a port another
    # process chose and let go of. On ::1 as well, where a browser looks first for
    # the dashboard's page name: when that cannot be held, no link to it is given.
    socks, serves_page = listen.loopback()
    port = socks[0].getsockname()[1]
    if not serves_page:
        logger.warning("CPersona local service: port %d could not be held on ::1, so it gives no dashboard link", port)
    # The dashboard's host name for this start (cpersona/dashboard/loopback.py).
    label = dashboard_web.page_label()
    session_manager = _http_session_manager()
    activity = _Activity()
    holder: dict = {}

    def stop() -> None:
        holder["stopping"] = True
        if "server" in holder:
            holder["server"].should_exit = True

    async def mcp_endpoint(scope, receive, send):
        await session_manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with session_manager.run():
            watch = asyncio.create_task(_idle_watch(activity, stop, config.SERVICE_IDLE_MINUTES * 60.0))
            try:
                # The socket already listens: a relay that reads the record and
                # connects at once waits in its backlog until serving begins.
                if own:
                    _stop_when_input_ends(stop, asyncio.get_running_loop())
                    _tell_relay_the_port(port)
                else:
                    service.advertise(
                        key, port, token, os.environ.get("CPERSONA_SERVICE_SALT", ""), _local_service_settings()
                    )
                logger.info("CPersona local service ready on 127.0.0.1:%d (pid %d)", port, os.getpid())
                yield
            finally:
                if not own:
                    service.withdraw(key, token)
                watch.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watch

    app = _build_local_service_app(
        token,
        port,
        mcp_endpoint,
        lifespan,
        activity,
        stop,
        lambda: holder.get("stopping", False),
        label,
        serves_page=serves_page,
    )
    server = _service_server(app, holder)
    holder["server"] = server
    try:
        await server.serve(sockets=socks)
    finally:
        for sock in socks:
            sock.close()
    if not server.started:
        raise SystemExit("the CPersona local service did not start; the lines above say why")


def _tell_relay_the_port(port: int) -> None:
    """Tell the relay that started this service for itself alone the port it listens on."""
    sys.stdout.write(f"{service.READY_PREFIX}{json.dumps({'port': port})}\n")
    sys.stdout.flush()


def _stop_when_input_ends(stop, loop: asyncio.AbstractEventLoop) -> None:
    """Stop a service a relay started for itself once its input closes: the relay
    closed it to stop the service, or the relay exited, however it exited, and the
    system closed it. The service reads nothing else there."""

    def wait() -> None:
        with contextlib.suppress(OSError, ValueError):
            while sys.stdin.buffer.read(65536):
                pass
        with contextlib.suppress(RuntimeError):  # the loop has closed: stopped already
            loop.call_soon_threadsafe(stop)

    threading.Thread(target=wait, name="cpersona-relay-input", daemon=True).start()


def _service_server(app, holder: dict):
    """The uvicorn server the local service runs, which a signal stops as stop() does."""
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="warning"))
    _stop_on_signal(server, holder)
    return server


def _stop_on_signal(server, holder: dict) -> None:
    """A signal stops the service as ``stop()`` does: it marks it stopping first, so
    the dashboard is answered 503 until the listeners close, and gives no page a
    proof in the moment before another program could take the port."""
    import types

    exit_on = server.handle_exit

    def handle_exit(_server, sig, frame) -> None:
        holder["stopping"] = True
        exit_on(sig, frame)

    # uvicorn installs the instance's handle_exit as the signal handler when it
    # serves. It stays a method of the server, as uvicorn's own is: sse_starlette
    # finds the server from the installed handler's __self__ to end event streams.
    server.handle_exit = types.MethodType(handle_exit, server)


def _preflight_http_auth() -> None:
    """Refuse an unauthenticated HTTP start before anything expensive happens.

    The guard's inputs are two environment variables; nothing it decides needs
    the database, the embedding client, or the task queue. Those were all
    initialised first anyway, because the only call site was inside
    ``_run_http_server`` at the end of ``main()``. Under the production unit —
    ``Restart=always``, ``RestartSec=10``, ``EnvironmentFile`` (verified on the
    deployment) — a token that fails to load turns every restart into: open and
    migrate the database, then, with CALIBRATE_ON_MODEL_CHANGE defaulting on,
    an HTTP round-trip to the embedding backend, then start and stop the queue,
    then exit 1. Every ten seconds. The security outcome was already right; the
    cost of reaching it was not.

    Runs for the HTTP transport only, and silently for stdio, which has no bind
    and no token.
    """
    if config.transport() == "local-service":
        # Started by a relay with a fresh token; without one every request would
        # be refused, and a service nobody can reach should not hold the store.
        if not os.environ.get("CPERSONA_SERVICE_TOKEN", ""):
            raise RuntimeError("the local service needs CPERSONA_SERVICE_TOKEN; it is started by the stdio relay")
        return
    if config.transport() != "streamable-http":
        return
    if os.environ.get("CPERSONA_ACL_FILE", ""):
        # ACL mode is authentication (every request must resolve to a
        # principal); the file itself is validated fail-closed in main().
        # The activation invariant lives here as well as in _run_http_server
        # so an env/activation mismatch dies BEFORE the database, the
        # embedding backend and the queue are initialised — under
        # Restart=always that difference is a cheap failure loop versus the
        # expensive one this preflight exists to avoid.
        if not acl.is_active():
            raise RuntimeError(
                "CPERSONA_ACL_FILE is set but no ACL configuration is active; "
                "refusing to serve on the legacy authentication path"
            )
        return
    _assert_safe_http_bind(
        os.environ.get("CPERSONA_AUTH_TOKEN", ""),
        os.environ.get("CPERSONA_HTTP_HOST", "127.0.0.1"),
        warn=False,
    )


# =============================================================================
# Entry point
# =============================================================================

#: How long startup waits for the embedding backend to say what it is before it
#: opens the database and the transport without the answer. A /capabilities
#: answer is a small JSON document, so a backend that is up gives it well inside
#: this; the same three seconds bound the startup update check.
STARTUP_IDENTITY_PROBE_SECONDS = 3.0


async def _embedding_in_use() -> None:
    """Return once this process has an embedding backend to calibrate against.

    At once for a configured one. Where nothing is configured there may be none yet:
    this waits until the user agrees to the embedding model, and then begins to use the
    local embedding service as :func:`main` does when it finds the agreement there. That
    service is started in the background, and a calibration made before it answers would
    measure recalls that ranked by keyword alone, so its first answer is waited for too.
    """
    if vector._embedding_client is None and not config.EMBEDDING_CONFIGURED:
        while (client := vector.build_embedding_client()) is None:
            await asyncio.sleep(embedding_service.AGREEMENT_CHECK_SECS)
        await _use_embedding_client(client)
        known_stores.remember(config.DB_PATH, told=False)
        await vector_backfill.queue_vector_backfill("startup")
        await blocks.queue_backfill()
    if isinstance(vector._embedding_client, embedding_service.LocalClient):
        await vector._embedding_client.answers()


async def _use_embedding_client(client) -> None:
    """Install ``client`` as this process's, ready to embed. The local embedding service
    is looked for, and started, from here on, in the background."""
    await client.initialize()
    vector._embedding_client = client
    if isinstance(client, embedding_service.LocalClient):
        client.finder.seek()
    logger.info("Embedding client ready (mode=%s)", embedding_service.mode())


def _schedule_startup_calibration() -> asyncio.Task:
    """Run the startup calibration guard as a background task (bug-258).

    The task owns nothing the serving path waits on: gates and thresholds land
    in vector's module state as each agent's calibration completes, and until
    then recall uses the heuristic fallback — the same degraded mode as a failed
    calibration, and infinitely better than the bound-nothing full outage that
    awaiting the guard inline produced. The done-callback exists because a task
    created and awaited only at shutdown would otherwise swallow its exception
    for the whole session (the same silent-death shape the stdio bridge's
    writer had): a failed guard must say so the moment it fails, and say what
    the operator can do about it.
    """

    async def _run():
        await _embedding_in_use()
        status = await ensure_calibrated_on_startup(AUTO_CALIBRATE, CALIBRATE_ON_MODEL_CHANGE)
        logger.info("Vector threshold startup calibration: %s", status)

    task = asyncio.create_task(_run())

    def _report(t: asyncio.Task) -> None:
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error(
                "Startup calibration failed; recall gates stay on the heuristic "
                "fallback until calibrate_threshold is run manually: %r",
                exc,
            )

    task.add_done_callback(_report)
    return task


def _schedule_startup_update_check() -> asyncio.Task:
    """Run the new-release check as a background task.

    Same shape as the calibration guard above and for the same reason: nothing
    on the serving path waits for it, so it must not hold the transport closed
    while a package index answers. The done-callback exists because a task
    created and never awaited swallows its exception for the whole session —
    and while update_check is written so that every expected failure (offline,
    proxy, 500, malformed body) already resolves to state=unknown in silence, a
    callback that assumed that would be trusting the code under it to be
    correct. Anything reaching here is a defect in the check, not an outage,
    which is why it is logged at warning while the outage cases are logged at
    debug.
    """

    async def _run():
        verdict = await update_check.run_startup_check()
        logger.info("Update check: %s", verdict.get("state"))

    task = asyncio.create_task(_run())

    def _report(t: asyncio.Task) -> None:
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.warning(
                "Update check raised instead of reporting state=unknown; no version "
                "notice will be attached this session: %r",
                exc,
            )

    task.add_done_callback(_report)
    return task


async def _assert_no_reserved_agent_ids() -> None:
    """Refuse startup when per-subject reserved names are already in use.

    Runs only when some ACL row declared per_subject (docs/OAUTH_DESIGN.md
    §12), after the schema is ready. The names it guards: the literal ``@me``
    sentinel — a stored row under it could never be addressed again, because
    the guard rewrites the name before any query — and the ``u-`` alias
    prefix, where an agent the alias ledger does not record is
    indistinguishable from an issued alias and the boundary could hand one
    subject another tenant's data. Aliases the ledger records are exempt
    (bug-267): they are the server's own prior issuance, and refusing them
    meant every restart after the first mint failed here — measured in
    production, 2026-08-31. A collision is a configuration error, not a
    migration. The common cause is a restore that brought the database back
    without the ledger file beside it, so the refusal names that file and
    offers restoring it first: renaming the agents (merge_memories) or
    dropping per_subject would leave every signed-in subject with a fresh
    alias and none of the memory it stored. Those two are the remedy only for
    ids the server never issued.
    """
    from cpersona import database
    from cpersona.isolation import isolation_where

    iso_all = isolation_where(agent_id=None)  # deliberate cross-agent enumeration
    agent_ids: set[str] = set()
    async with database.connection() as db:
        for table in ("memories", "profiles", "episodes", "pending_memory_tasks"):
            async with db.execute(
                f"SELECT DISTINCT agent_id FROM {table}{iso_all.where}", iso_all.params
            ) as cursor:
                agent_ids.update(row[0] for row in await cursor.fetchall())
    ledger = acl.active_ledger()
    known_aliases = ledger.issued_aliases() if ledger is not None else frozenset()
    collisions = acl.reserved_agent_id_collisions(agent_ids, known_aliases)
    if collisions:
        ledger_path = ledger.path if ledger is not None else config.alias_ledger_path()
        raise RuntimeError(
            "per_subject is configured but the database already uses reserved "
            f"agent ids: {', '.join(collisions)}. The @me sentinel and the "
            f"{acl.ALIAS_PREFIX!r} prefix belong to subject aliasing "
            f"(docs/OAUTH_DESIGN.md §12), and the alias ledger at {ledger_path} "
            "records none of these ids as issued. If this database was restored "
            "from a backup, restore the alias ledger saved with it to that path "
            "(alias_ledger.json beside the database, or CPERSONA_ALIAS_LEDGER_FILE) "
            "and start again: the two remedies that follow would leave every signed-in "
            "subject with a fresh alias and none of the memory it stored. Only "
            "for ids the server never issued: rename those agents (merge_memories) "
            "or remove per_subject from the ACL file"
        )


def _log_vector_fallback_trade() -> None:
    """State at boot what recall has to fall back on when no local embedding is stored.

    bug-180: in this configuration the local cosine scan -- the fallback for a
    remote /search outage -- has no rows to scan, and the degraded advisory watches
    the embed boundary only, so the first symptom would otherwise be recall quietly
    returning FTS/keyword hits alone. check_vector_fallback_config reports the same
    thing on the maintenance surface.

    bug-371: the notice named the risk before asking whether the remote arm was
    armed. With no HTTP endpoint -- the shape an api-mode embedding configuration
    leaves -- there is no arm to lose to an outage: recall holds no vector for any
    row from the first write onward. That is worth more than an info line. An
    endpoint whose URL does not end in /embed is the same case: no index route
    derives from it, so nothing is pushed or searched remotely (bug-669, bug-786).
    """
    if local_blobs_stored(VECTOR_SEARCH_MODE, STORE_BLOB):
        return
    if not vector.remote_arm_armed(VECTOR_SEARCH_MODE):
        logger.warning(
            "Vector search mode=%s with CPERSONA_STORE_BLOB=false and no remote "
            "embedding endpoint configured whose URL ends in /embed: memories keep "
            "no local embedding and none is pushed remotely, so recall runs on "
            "FTS/keyword only for every row written in this configuration — set "
            "CPERSONA_STORE_BLOB=true, or configure the endpoint this mode pushes to",
            VECTOR_SEARCH_MODE,
        )
    else:
        logger.info(
            "Vector search mode=%s with CPERSONA_STORE_BLOB=false: memories keep no "
            "local embedding, so a remote /search outage leaves recall with FTS/keyword only",
            VECTOR_SEARCH_MODE,
        )


async def _serve_in_process(serve) -> None:
    """Serve one command from inside its own process (cpersona/in_process.py): the app
    the local service puts behind its port, given to ``serve`` until it returns."""
    _refuse_without_access_table()
    session_manager = _http_session_manager()
    token = os.environ["CPERSONA_SERVICE_TOKEN"]

    async def mcp_endpoint(scope, receive, send):
        await session_manager.handle_request(scope, receive, send)

    app = _build_local_service_app(
        token,
        in_process.PORT,
        mcp_endpoint,
        None,
        _Activity(),
        lambda: None,
        lambda: False,
        # Its page would go with the command.
        serves_page=False,
    )
    async with session_manager.run():
        await serve(app)


async def main(serve=None):
    """Run the server on the transport the environment names, until it is stopped.

    ``serve`` takes the transport's place for a command that serves its store itself
    (cpersona/in_process.py): it is awaited with the local service's app, and the
    server ends when it returns. Work that outlasts a command is not begun then: the
    background queue takes tasks and leaves them for the store's next service, no
    vector is filled in, nothing is calibrated (the values a service measured are
    read back) and no release is looked up.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    # Section 7: a count configuration whose default or forced value exceeds the
    # maximum is a startup error, not a silent clamp. Validated before anything
    # expensive, with the same failure posture as the ACL table below.
    config.validate_reconstruct_counts()
    config.validate_block_gates()
    config.validate_content_caps()
    config.validate_transport()
    if config.transport() == "stdio":
        # Since 2.7.0b1 a stdio launch is a relay (cpersona/entry.py), and the
        # client is served by a CPersona service; nothing serves stdio in process.
        raise RuntimeError(
            "the stdio transport is not served in process: the `cpersona` command relays "
            "a stdio client to a CPersona service (docs/local-service.md)"
        )

    # ACL mode (docs/ACL_DESIGN.md): load and validate the grant table before
    # anything expensive, failing closed on any defect — the server refuses to
    # start rather than serve a policy other than the one written (§7).
    acl_path = os.environ.get("CPERSONA_ACL_FILE", "")
    if acl_path:
        acl.activate(acl.load_config(acl_path))
        logger.info(
            "ACL mode active: %d client(s) from %s",
            len(acl.active_config().grants_by_client),
            acl_path,
        )
        if acl.active_config().per_subject_clients:
            # Per-subject partitioning (docs/OAUTH_DESIGN.md §12). The ledger
            # loads with the same failure posture as the grant table: a file
            # that exists but cannot be parsed refuses startup — starting over
            # would re-issue every subject's alias and sever each person from
            # the memory space they already own.
            from cpersona.aliases import AliasLedger

            ledger_path = config.alias_ledger_path()
            acl.activate_ledger(AliasLedger(ledger_path))
            logger.info(
                "per-subject partitioning active: %d client(s); alias ledger at %s",
                len(acl.active_config().per_subject_clients),
                ledger_path,
            )
        # Only with the grant table: without one every caller already holds
        # write on every agent, and the export directory separates nobody.
        config.validate_export_dir()
        if os.environ.get("CPERSONA_AUTH_TOKEN", ""):
            logger.warning(
                "CPERSONA_AUTH_TOKEN is IGNORED while CPERSONA_ACL_FILE is set: "
                "credentials come from the ACL file only (docs/ACL_DESIGN.md §4.1). "
                "To keep using that token, list it as a client in the ACL file."
            )

    # Before the database, the embedding backend and the queue — see the
    # docstring for what a restart loop costs when this runs last instead.
    _preflight_http_auth()
    if config.transport() == "local-service" and not service.is_own():
        # Before the database too: a second service for the store opens nothing.
        # A service of a relay's own is not the store's: no client looks for it.
        _hold_service_liveness()

    # bug-275: before the client, because an unsupported mode is a startup
    # failure and not a per-call one. Constructing the client anyway produced a
    # server that ran, answered every recall in keyword/FTS-only mode, and
    # reported the embedding endpoint as unreachable although nothing was ever
    # contacted.
    config.assert_embedding_mode_supported()

    # Built by the same constructor the checkup CLI uses, so the two run the check
    # registry against the same backend configuration.
    client = vector.build_embedding_client()
    if client is not None:
        if in_clear := embedding_service.unencrypted():  # said before anything is sent
            logger.warning("%s; use https outside a trusted network", in_clear)
        await _use_embedding_client(client)
        # Learn what is behind /embed before anything derives a vector from it, so
        # the first node or block written in this process carries the backend's
        # identity rather than this server's configured guess at it. A backend that
        # cannot say stays unknown and the write keys fall back to what they were.
        #
        # Bounded: the answer is optional, and a backend whose host drops packets
        # would otherwise hold the database and the transport closed for the whole
        # embedding timeout (30 s by default), long enough for a client to give up
        # on the server. A probe cut off here learns nothing, so the first write
        # path that needs the identity asks again (every one calls refresh). The local
        # service is not asked before it is found: it has only begun to be looked for.
        try:
            if embedding_service.mode() != embedding_service.LOCAL:
                await asyncio.wait_for(
                    generation.refresh(vector._embedding_client), STARTUP_IDENTITY_PROBE_SECONDS
                )
        except asyncio.TimeoutError:
            logger.info(
                "Embedding backend identity: no answer within %.0f s at startup; "
                "it is asked again when it is first needed",
                STARTUP_IDENTITY_PROBE_SECONDS,
            )
        _log_vector_fallback_trade()
    else:
        why = embedding_service.state()["reason"]
        logger.info("Embedding disabled (mode=none), using FTS5 + keyword only%s", f": {why}" if why else "")

    await init_db()

    # The vendored run_mcp_server installs this itself, but this server has its
    # own main loop (it also serves HTTP) and therefore never goes through it —
    # so the filter has to be installed here, exactly as mcp_utils documents for
    # custom loops. Without it every kernel handshake probe (cloto/*) logs a
    # 31-line pydantic ValidationError for a method the MCP schema does not know,
    # which is noise, not a fault: the probe is answered correctly either way.
    # The sibling servers in clotohub-servers got this in a1386b7; this repo was
    # extracted before that and never received the port. It sits outside the
    # bug-268 try below: installing a logging filter cannot fail, and the
    # structural test pins the call at function-body level, unnested.
    install_mgp_validation_filter()

    # bug-268: everything past init_db runs inside the try so the finally's
    # close_db() reaches every failure path. aiosqlite runs each connection on
    # a NON-daemon worker thread; a startup failure that skipped close_db left
    # that thread blocking interpreter exit — the process stayed alive with no
    # MCP port bound, systemd counted it active, and Restart=always never
    # fired (measured in production, 2026-08-31: the bug-267 guard raised and
    # the outage was invisible until a manual kill).
    calibration_task: asyncio.Task | None = None
    update_task: asyncio.Task | None = None
    try:
        if acl.is_active() and acl.active_config().per_subject_clients:
            await _assert_no_reserved_agent_ids()

        # Vector-similarity threshold startup guard (v2.4.24): restore persisted
        # thresholds, or (re)calibrate on first run / embedding-dimension change even when
        # AUTO_CALIBRATE is off. A stale threshold from a prior embedding model (e.g. a
        # silent jina 768d -> bge-m3 1024d swap) is a known recall-contamination cause.
        #
        # bug-258: scheduled, not awaited. Awaiting here held the transport closed for
        # the whole guard — and a recalibration is minutes of real embedding calls
        # (median-of-K multiplied it by the draw count, and it runs once per agent), so
        # a scoring-version bump turned every deploy into a multi-minute full outage
        # (measured: 3.5 minutes for two agents on a 2400-row corpus). Binding first is
        # safe because the guard's values only ever ARRIVE through it: until it lands,
        # the in-memory gates are simply unset and recall runs on the same heuristic
        # fallback it uses when calibration fails or has never run. A stale sidecar is
        # never consulted at recall time — _restore_calibration_state is the only
        # reader — so serving during the window cannot apply a gate measured on the
        # wrong scoring function.
        #
        # Where nothing is configured the same task waits for the user's agreement to the
        # embedding model (_embedding_in_use), so that agreeing needs no restart.
        if serve is not None:
            await ensure_calibrated_on_startup(False, False, measure=False)
        elif vector._embedding_client is not None or not config.EMBEDDING_CONFIGURED:
            calibration_task = _schedule_startup_calibration()

        # One outbound GET per process start, on a task nothing awaits (see
        # _schedule_startup_update_check). CPERSONA_UPDATE_CHECK=false, or an install
        # another program manages, makes run_startup_check a no-op rather than skipping
        # the schedule here, so there is one place that decides what "disabled" means.
        if serve is None:
            update_task = _schedule_startup_update_check()

        if serve is not None:
            # Not started: a task is written down, and the next service does it.
            tasks._task_queue = tasks.MemoryTaskQueue() if TASK_QUEUE_ENABLED else None
        elif TASK_QUEUE_ENABLED:
            tasks._task_queue = tasks.MemoryTaskQueue()
            await tasks._task_queue.start()
            # Records stored without a vector (the backend was not up yet, or the
            # store was filled while embedding was off) are filled in the
            # background, a bounded run at a time. A read of the queue, a count on
            # the partial indexes of rows without a vector, and one queued task at
            # most: nothing is queued when every record has its vector.
            await vector_backfill.queue_vector_backfill("startup")
            # docs/BLOCK_REACH_DESIGN.md §7: turning block construction on starts
            # a bounded backfill of the existing corpus. Two statements and a
            # no-op unless the deployment opted in, so it is awaited here rather
            # than scheduled — and it queues one task, whose own bounds decide how
            # much of the corpus a run does.
            await blocks.queue_backfill()
        else:
            logger.info("Task queue disabled")
        if serve is None:
            # Stops the block change log when the block index file is off, and queues
            # the file's build when it is on and due (docs/BLOCK_CANDIDATES_CONTRACT.md §3).
            await block_index.on_startup()
            # Stops the vector change log when no vector index file is left to read it
            # (docs/CONTIGUOUS_INDEX_DESIGN.md §5): an operator who deleted the files
            # should not keep paying a row per update and delete.
            await vector_index.on_startup()

        # Note the database for `cpersona dashboard`, which a terminal or a desktop
        # shortcut runs without the MCP client's configuration (known_stores.py).
        # A local service notes the settings it runs with too: the dashboard starts
        # the service with them when none is running. A service a relay started for
        # itself alone serves a store that is not a path, which is never noted.
        transport = config.transport()
        noted = transport == "local-service"
        # A store that has a model now is told again, should it lose the model later.
        told = None if vector._embedding_client is None else False
        known_stores.remember(config.DB_PATH, service.store_settings() if noted else None, told=told)

        if serve is not None:
            await _serve_in_process(serve)
        elif transport == "streamable-http":
            await _run_http_server()
        elif transport == "local-service":
            await _run_local_service()
        else:
            raise ValueError(f"Unknown transport: {transport}")
    finally:
        # bug-258: a calibration still in flight at shutdown is abandoned, not
        # awaited — its embedding round-trips would hold the shutdown open for
        # minutes, and an interrupted calibration leaves exactly the state it
        # started from (the sidecar write is the last step).
        if calibration_task is not None and not calibration_task.done():
            calibration_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await calibration_task
        # Same treatment, weaker justification needed: the check is bounded at
        # three seconds, so this only matters for a shutdown inside that window.
        if update_task is not None and not update_task.done():
            update_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await update_task
        # Each step runs whatever the one before it raised, and leaves nothing
        # behind in the module that held it: a stopped queue or a closed client
        # left set is what the next main() in the same process (a host that
        # restarts the server, a test) would pick up.
        try:
            if tasks._task_queue:
                await tasks._task_queue.stop()
        finally:
            tasks._task_queue = None
            # A vector fill waiting in memory is let go once the queue has stopped,
            # so a run that parked while the queue finished it leaves no parked
            # sweep for the next start to find (a run's queue row stays for it).
            # It cancels a timer and raises nothing.
            vector_backfill.stop()
            try:
                await close_db()
            finally:
                client, vector._embedding_client = vector._embedding_client, None
                if client:
                    await client.close()


def serve():
    """Start the server in this process (the transport the environment names)."""
    asyncio.run(main())


def run():
    """Kept for callers that import it (the repository's root ``server.py``);
    the command's choices live in :mod:`cpersona.entry`."""
    from cpersona.entry import run as entry_run

    entry_run()


if __name__ == "__main__":
    run()
