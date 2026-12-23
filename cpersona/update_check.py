"""Is the code answering this request the release its users are meant to run?

A memory server is installed once and then left alone — that is the point of
it — so the process that answers today's recall can be many releases behind the
one the operator believes they installed, and nothing in the running system
says so. Worse, a release can be *withdrawn* after it is installed (PEP 592
yank), and the running process is the last place that finds out. This module is
the answer to both questions, and nothing else: it reads the package index once
per process start, decides what the running version's situation is, and hands
that verdict to the surfaces the operator already reads (``recall`` and
``check_health``) plus one tool that answers on demand (``check_update``).

Three rules shape every line here, in this order:

1. **It never delays a request.** The fetch happens in a startup background
   task, bounded by :data:`TIMEOUT_SECONDS` end to end. Every other entry point
   — ``do_recall``, ``check_health``, ``check_update`` without ``refresh`` —
   READS the in-memory verdict and cannot reach the network. A version notice
   that costs a recall its latency would be a worse defect than the staleness
   it reports.
2. **It never fails loudly.** A network outage, a proxy, an air-gapped host, a
   500, a body that is not JSON, a schema that changed: all of them are the
   same answer, ``state="unknown"``, logged at debug. The server's job is
   memory, and an update check that can break a startup is a liability nobody
   asked for.
3. **It never updates anything by itself.** ``apply`` is an explicit argument
   on an explicit tool call, it runs an argv list (never a shell string), and a
   restart is always required afterwards — this process cannot become the new
   version, and pretending otherwise would be the one failure mode that
   silently serves half of each.

Why a dependency-free PEP 440 subset (:func:`_parse_version`) rather than
``packaging``: this package's dependency list is short on purpose and each
entry is argued for in ``pyproject.toml``. Adding a runtime dependency so the
server can tell you it is out of date inverts the trade. The subset is the part
of the grammar PyPI actually publishes for this project — epoch, release,
a/b/rc pre-releases, post, dev, local — and an unparseable string is simply not
a candidate, which is the safe direction: it can hide a newer release, never
invent one.

The comparison is against ``cpersona.__version__`` — the version of the code
that is running — not the installed distribution's metadata, for the reason
``maintenance_handlers._server_version`` states: on the clone path a checkout
serves every request while an older distribution sits in site-packages, and
asking the metadata answers for the wrong one.
"""

from __future__ import annotations

import asyncio
import collections
import errno
import importlib.util
import json
import logging
import os
import posixpath
import re
import sys
from datetime import datetime, timezone

import httpx

from cpersona import __version__
from cpersona import acl
from cpersona import config
from cpersona._vendored_mcp_common import fileperms

logger = logging.getLogger(__name__)

# The JSON form of the simple index (PEP 691). The HTML form would need an HTML
# parser to answer the same questions, and the JSON form is the one that
# publishes `yanked` as a field rather than as a link attribute.
INDEX_URL = "https://pypi.org/simple/cpersona/"
INDEX_ACCEPT = "application/vnd.pypi.simple.v1+json"
PROJECT_NAME = "cpersona"
# Where each release's notes live. A notice names the notes of the release it
# offers, because what an upgrade asks of the person (a plugin to install, a
# setting to check first) is written there, and the running code was released
# before it and cannot know.
RELEASE_NOTES_URL = "https://github.com/Cloto-dev/cpersona/releases/tag/v{version}"

# End-to-end budget for the whole check: DNS, connect, transfer and parse. It is
# spent by a background task, so nothing waits on it — the bound exists so a
# hung endpoint cannot keep a task (and its socket) alive for the life of the
# process. Small, because there is nothing to salvage by waiting: a slow index
# is the same answer as an unreachable one.
TIMEOUT_SECONDS = 3.0

#: Ceiling on the index document, because the deadline above bounds elapsed time
#: and nothing else: a body arrives as fast as the link allows, so time is not a
#: proxy for bytes. Sized from the measurement rather than a guess -- the URL is
#: pinned to one package, and that package's own index measured 60,089 bytes,
#: while the indexes of packages a decade into their release history measure a
#: few megabytes. A mebibyte is therefore ~17x today's document with room for an
#: order of magnitude more releases, and reaching it costs a notice, not a
#: failure: an unusable index already answers "unknown".
MAX_INDEX_BYTES = 1024 * 1024

# A yank reason is untrusted text written by whoever published the release. It
# is truncated and it is NEVER interpolated into a command — the command is
# built from constants and a validated version string (see `detect_install`).
YANK_REASON_MAX_CHARS = 200

CACHE_FILENAME = "update-check.json"

# States. `unknown` is "we do not know" (no fetch has succeeded); `unlisted` is
# a positive finding — the running version is not on the index at all, which is
# what a development checkout looks like and is NOT a yank.
STATE_DISABLED = "disabled"
STATE_UNKNOWN = "unknown"
STATE_UNLISTED = "unlisted"
STATE_OK = "ok"
STATE_NEWER = "newer"
STATE_YANKED = "yanked"

# Notice kinds — the three things worth telling a calling agent about.
KIND_NEWER = "newer"
KIND_YANKED = "yanked"
KIND_PRERELEASE_FINAL = "prerelease_final"

# Same bound, and the same reason, as health.ADVISORY_SESSION_CAP: the key space
# is client-supplied, and eviction only forgets that a session was already told,
# so the worst case is telling one session twice.
NOTICE_SESSION_CAP = 256

# --- Module state (per process) ---------------------------------------------
#
# Concurrency: the mutators contain no `await` between read and write, so they
# run atomically between awaits under the asyncio single thread — the same
# argument health.py makes for its own module state, and the reason there is no
# Lock here. `apply` relies on the same property to claim its single slot.

_verdict: dict | None = None
_checked_at: str | None = None
_told_sessions: dict[str, None] = {}
_notice_emitted: bool = False
# The running `apply`, kept so a second one can be refused and so the task is
# not garbage-collected while its caller is gone (see `apply`).
_apply_task: asyncio.Task | None = None

# Test seam: an httpx transport used instead of a real connection. Set by the
# suite (httpx.MockTransport) so every path below — including the client's own
# timeout plumbing and the JSON decode — runs for real against fixture bytes.
# Production leaves it None and never assigns it.
_transport: httpx.BaseTransport | None = None


# ---------------------------------------------------------------------------
# PEP 440 subset
# ---------------------------------------------------------------------------

_VERSION_RE = re.compile(
    r"""^\s*v?
    (?:(?P<epoch>\d+)!)?
    (?P<release>\d+(?:\.\d+)*)
    (?:[-_.]?(?P<pre_l>a|b|c|rc|alpha|beta|pre|preview)[-_.]?(?P<pre_n>\d+)?)?
    (?:-(?P<post_n1>\d+)|[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>\d+)?)?
    (?:[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>\d+)?)?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?
    \s*$""",
    re.VERBOSE | re.IGNORECASE,
)

_PRE_LETTERS = {"a": "a", "alpha": "a", "b": "b", "beta": "b", "c": "rc", "rc": "rc", "pre": "rc", "preview": "rc"}
_PRE_RANK = {"a": 0, "b": 1, "rc": 2}


class ParsedVersion:
    """A comparable version, plus the two facts the callers ask it for.

    ``key`` is a plain tuple of tuples of ints, so ordering is ordinary tuple
    comparison with no sentinel objects to get wrong. The three sub-keys encode
    PEP 440's ordering rules numerically:

    - ``pre``: ``(-1, 0, 0)`` for a dev release of an otherwise final version
      (``1.0.dev1`` sorts BELOW ``1.0a1``), ``(0, rank, n)`` for a/b/rc, and
      ``(1, 0, 0)`` for "no pre-release", which is what makes ``1.0`` sort
      above every ``1.0rcN``.
    - ``post``: ``(0, 0)`` absent, ``(1, n)`` present — a post-release is
      NEWER than the release it post-dates, which is why post counts as final.
    - ``dev``: ``(1, 0)`` absent, ``(0, n)`` present — a dev release is older
      than the release it leads to.

    The local segment is dropped: ``1.0+local`` is the same upstream release as
    ``1.0``, and it is never a candidate to upgrade *to*.
    """

    __slots__ = ("key", "release", "is_prerelease", "text")

    def __init__(self, key: tuple, release: tuple[int, ...], is_prerelease: bool, text: str):
        self.key = key
        self.release = release
        self.is_prerelease = is_prerelease
        self.text = text


def _parse_version(text: str) -> ParsedVersion | None:
    """Parse a version string, or return None if it is outside the subset.

    None is not an error condition: an unparseable string is dropped from the
    candidate set, so the worst it can do is hide a release that exists. The
    opposite failure — inventing an ordering for a string nobody understands —
    is the one that would tell an operator to "upgrade" to something else.
    """
    if not isinstance(text, str):
        return None
    match = _VERSION_RE.match(text)
    if match is None:
        return None
    epoch = int(match.group("epoch") or 0)
    release = tuple(int(part) for part in match.group("release").split("."))
    # Trailing zeros carry no meaning in PEP 440 (1.0 == 1.0.0), and leaving
    # them in would make the two sort as different versions.
    trimmed = list(release)
    while len(trimmed) > 1 and trimmed[-1] == 0:
        trimmed.pop()
    release = tuple(trimmed)

    pre_letter = match.group("pre_l")
    pre = None
    if pre_letter:
        normalized = _PRE_LETTERS[pre_letter.lower()]
        pre = (_PRE_RANK[normalized], int(match.group("pre_n") or 0))

    post = None
    if match.group("post_n1") is not None:
        post = int(match.group("post_n1"))
    elif match.group("post_l") is not None:
        post = int(match.group("post_n2") or 0)

    # `1.0.dev` with no number is a legal dev release (== `1.0.dev0`), so the
    # segment's presence is read off the letter group, never off the number.
    dev = int(match.group("dev_n") or 0) if match.group("dev_l") else None

    if pre is None and post is None and dev is not None:
        pre_key = (-1, 0, 0)
    elif pre is None:
        pre_key = (1, 0, 0)
    else:
        pre_key = (0, pre[0], pre[1])
    post_key = (0, 0) if post is None else (1, post)
    dev_key = (1, 0) if dev is None else (0, dev)

    key = (epoch, release, pre_key, post_key, dev_key)
    return ParsedVersion(key, release, pre is not None or dev is not None, text)


def _final_of(parsed: ParsedVersion) -> tuple:
    """The sort key of the plain final release with the same release tuple."""
    return (parsed.key[0], parsed.release, (1, 0, 0), (0, 0), (1, 0))


# ---------------------------------------------------------------------------
# Index reading
# ---------------------------------------------------------------------------


def _version_of_filename(filename: str) -> str | None:
    """The version a distribution filename belongs to, or None.

    Wheels put the version in the second dash-separated field
    (``cpersona-2.5.10-py3-none-any.whl``); an sdist is ``name-version`` plus
    the archive suffix. Anything else — a signature, an unknown packaging
    format — is not a file whose yank status can be attributed to a version,
    so it is dropped rather than guessed at.
    """
    if not isinstance(filename, str):
        return None
    if filename.endswith(".whl"):
        parts = filename[: -len(".whl")].split("-")
        return parts[1] if len(parts) >= 3 else None
    for suffix in (".tar.gz", ".zip", ".tar.bz2"):
        if filename.endswith(suffix):
            stem = filename[: -len(suffix)]
            name, sep, version = stem.rpartition("-")
            return version if sep and name else None
    return None


def _is_yanked(value) -> bool:
    """PEP 592/691: ``yanked`` is ``false``, ``true``, or a reason string.

    An empty reason string is still a yank. Reading truthiness alone would make
    ``"yanked": ""`` — a withdrawal whose publisher gave no reason — read as a
    healthy file, which is the one direction this must not fail in.
    """
    return value is True or isinstance(value, str)


def _yank_reason(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()[:YANK_REASON_MAX_CHARS]
    return None


def _decide(payload: dict, running: str) -> dict:
    """Turn one index document into the verdict this module serves.

    The order of the branches is the order of urgency, and it is deliberate:
    an unlisted version is not judged at all (a checkout is not "up to date"
    and is certainly not yanked), a withdrawn running version outranks the
    existence of a newer one, and only then does a newer final become news.
    """
    running_parsed = _parse_version(running)
    if running_parsed is None:
        # The running version is ours and should always parse; if it does not,
        # every comparison below would be against a version nobody can order.
        return _verdict_dict(STATE_UNKNOWN, running, None, None, None)

    versions = payload.get("versions") or []
    raw_files = payload.get("files") or []
    if not isinstance(versions, list) or not isinstance(raw_files, list):
        # Everything below this line already drops a value it cannot read --
        # `_parse_version` and `_version_of_filename` both refuse a non-string --
        # so these two are the only shapes the decision takes on trust. A rule
        # this module states for the fetch holds here too: a document whose
        # schema changed gets the same answer as an outage, not an exception out
        # of a background task. Note that the failure is not only the raised
        # one: a bare string for `versions` iterates as characters, and the
        # verdict that falls out of that is "unlisted", which reads as a
        # development checkout rather than as an index nobody can read.
        return _verdict_dict(STATE_UNKNOWN, running, None, None, None)

    candidates: dict[tuple, ParsedVersion] = {}
    for raw in versions:
        parsed = _parse_version(raw)
        if parsed is not None:
            candidates.setdefault(parsed.key, parsed)

    files = [f for f in raw_files if isinstance(f, dict)]
    running_files = []
    for entry in files:
        version = _version_of_filename(entry.get("filename", ""))
        parsed = _parse_version(version) if version else None
        if parsed is None:
            continue
        candidates.setdefault(parsed.key, parsed)
        if parsed.key == running_parsed.key:
            running_files.append(entry)

    if running_parsed.key not in candidates:
        # A development checkout, a private build, a version pulled entirely.
        # No notice: nothing here can tell the operator what they should be
        # running instead, and "upgrade to the newest release" is wrong advice
        # for someone running a tree that is ahead of it.
        return _verdict_dict(STATE_UNLISTED, running, None, None, None)

    newer = None
    for parsed in candidates.values():
        if parsed.is_prerelease or parsed.key <= running_parsed.key:
            continue
        if newer is None or parsed.key > newer.key:
            newer = parsed
    available = newer.text if newer is not None else None

    if running_files and all(_is_yanked(entry.get("yanked")) for entry in running_files):
        # EVERY file, not any: a release whose wheel was yanked and whose sdist
        # was not is still installable as published, and calling that "withdrawn"
        # would send an operator to replace something that is fine.
        reason = None
        for entry in running_files:
            reason = reason or _yank_reason(entry.get("yanked"))
        return _verdict_dict(STATE_YANKED, running, KIND_YANKED, available, reason)

    if newer is not None:
        # A pre-release's own final is a newer final, so this branch already
        # covers it; naming it separately is for the message, which can then
        # say "the final of the version you are running" instead of implying a
        # feature release. Only when that final is the NEWEST thing available —
        # if a later line exists, the later line is the honest recommendation.
        kind = KIND_NEWER
        if running_parsed.is_prerelease and newer.key == _final_of(running_parsed):
            kind = KIND_PRERELEASE_FINAL
        return _verdict_dict(STATE_NEWER, running, kind, available, None)

    return _verdict_dict(STATE_OK, running, None, None, None)


def _verdict_dict(state: str, running: str, kind: str | None, available: str | None, reason: str | None) -> dict:
    return {
        "state": state,
        "running": running,
        "kind": kind,
        "available": available,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Cache sidecar
# ---------------------------------------------------------------------------


def cache_path() -> str:
    """The verdict cache, beside the database.

    Same placement rule as the alias ledger (``config.alias_ledger_path``): the
    server writes this file, and the database's directory is the one directory
    a deployment has already granted it. Read at call time rather than frozen
    at import so a test — and an operator who moves the database — gets the
    path that is actually in force.
    """
    return os.path.join(os.path.dirname(config.DB_PATH) or ".", CACHE_FILENAME)


def _read_cache(running: str) -> dict | None:
    """The cached verdict if it is fresh AND about this version, else None.

    A cache written by a different running version is ignored rather than
    migrated: its verdict answers "is 2.5.9 current", and after an upgrade that
    question is not the one being asked. Any read failure — missing, truncated,
    not JSON, a dict shape from a future release — is a miss, silently: a cache
    is an optimisation, and an optimisation that can break a startup is not one.
    """
    try:
        with open(cache_path(), encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            return None
        if payload.get("running") != running:
            return None
        verdict = payload.get("verdict")
        fetched_at = payload.get("fetched_at")
        if not isinstance(verdict, dict) or not isinstance(fetched_at, str):
            return None
        age = (_now() - datetime.fromisoformat(fetched_at)).total_seconds()
        if age < 0 or age > config.UPDATE_CHECK_INTERVAL_SECONDS:
            return None
        return {"verdict": verdict, "fetched_at": fetched_at}
    except Exception as exc:  # noqa: BLE001 — every failure is the same miss
        logger.debug("update check: cache unreadable (%s)", exc)
        return None


def _write_cache(verdict: dict, fetched_at: str) -> None:
    """Persist the verdict. A failure here is logged and otherwise ignored:
    the in-memory answer is already correct, and the only cost is one extra
    request on the next start."""
    try:
        path = cache_path()
        directory = os.path.dirname(path)
        if directory:
            fileperms.makedirs_private(directory)
        with fileperms.open_private(path, "w", encoding="utf-8") as handle:
            json.dump({"fetched_at": fetched_at, "running": verdict["running"], "verdict": verdict}, handle)
    except Exception as exc:  # noqa: BLE001
        logger.debug("update check: cache not written (%s)", exc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------


async def _fetch_index() -> dict | None:
    """The index document, or None if anything at all went wrong.

    The deadline is applied twice on purpose. httpx's own timeout covers the
    phases it knows about (connect, read, write, pool); ``asyncio.timeout``
    covers the whole call, including the parse and any transport that does not
    honour the first one. The promise this function makes to its caller is a
    wall-clock bound, and a bound that holds only for the failure modes one
    library models is not that promise.
    """
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            async with httpx.AsyncClient(
                timeout=TIMEOUT_SECONDS, transport=_transport, follow_redirects=True
            ) as client:
                async with client.stream(
                    "GET", INDEX_URL, headers={"Accept": INDEX_ACCEPT}
                ) as response:
                    response.raise_for_status()
                    # The declared length is read to refuse EARLIER, never to
                    # admit: a body that announces itself over the cap is turned
                    # away before a byte of it is read, and one that announces
                    # nothing, or lies low, still meets the running total below.
                    # The key-set fetch skips this step because there the header
                    # is written by the party that fetch exists to survive; here
                    # it costs one comparison and saves the whole read.
                    declared = response.headers.get("content-length")
                    if declared is not None and declared.isdigit() and int(declared) > MAX_INDEX_BYTES:
                        logger.debug(
                            "update check: index declares %s bytes, over the %d cap",
                            declared,
                            MAX_INDEX_BYTES,
                        )
                        return None
                    # bug-357, the shape already fixed on the key-set fetch: read
                    # the body incrementally and stop, so the bound is on what we
                    # agree to RECEIVE rather than on what we agree to parse. A
                    # buffered read has already made the allocation by the time
                    # any size check could run, at a size chosen by whoever
                    # answers at the index URL. Declared Content-Length is not
                    # consulted -- it may be absent or untrue, and the bytes are
                    # what has to be bounded either way.
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_INDEX_BYTES:
                            logger.debug(
                                "update check: index over %d bytes, not read further",
                                MAX_INDEX_BYTES,
                            )
                            return None
                payload = json.loads(bytes(body))
        return payload if isinstance(payload, dict) else None
    except Exception as exc:  # noqa: BLE001 — silence is the contract (rule 2)
        logger.debug("update check: index unavailable (%s)", exc)
        return None


def _superseded_by(fetched_at: str | None) -> bool:
    """Did a fresher answer land while this one was being obtained?

    The comparison is against when the fetch was ISSUED, not when it returned.
    Stamping on return would make the slow answer look like the newer one, which
    is exactly backwards: the verdict describes the index as of the moment it
    was asked about, and a response that has been in flight for three seconds
    describes an older index than one issued and answered since.

    Unparseable stamps answer False. A stamp this module did not write can only
    come from a cache file, and refusing to store on one nobody can order would
    freeze the verdict rather than correct it.
    """
    if fetched_at is None or _checked_at is None:
        return False
    try:
        return datetime.fromisoformat(_checked_at) > datetime.fromisoformat(fetched_at)
    except ValueError:
        return False


def _store(verdict: dict, fetched_at: str | None) -> dict:
    global _verdict, _checked_at, _notice_emitted
    if _superseded_by(fetched_at):
        # bug-375: the startup fetch and an explicit refresh can be in flight at
        # once, and the slower of them used to win by finishing last. Returning
        # the standing verdict rather than the one just computed keeps the two
        # callers agreeing about what the server reports.
        return _verdict if _verdict is not None else verdict
    changed = _verdict is None or _verdict.get("kind") != verdict.get("kind") or _verdict.get(
        "available"
    ) != verdict.get("available")
    _verdict = verdict
    _checked_at = fetched_at
    if changed:
        # A different verdict is news again, even to a session that was told
        # the last one. Re-arming here rather than on every store keeps a
        # repeated `refresh` of the same answer from re-notifying every session.
        _notice_emitted = False
        _told_sessions.clear()
    return verdict


async def refresh() -> dict:
    """Fetch now, update the cache and the in-memory verdict, return it.

    The one entry point that reaches the network on demand — ``check_update``'s
    ``refresh=true``. Everything else reads :func:`current`.
    """
    if not config.UPDATE_CHECK_ENABLED:
        return _verdict_dict(STATE_DISABLED, __version__, None, None, None)
    # Stamped before the await: see _superseded_by for why the issue time and
    # not the arrival time is what orders two answers.
    fetched_at = _now().isoformat()
    payload = await _fetch_index()
    verdict = _decide(payload, __version__) if payload is not None else None
    if verdict is None or verdict["state"] == STATE_UNKNOWN:
        # A failed fetch -- or a document nobody can read, which rule 2 makes the
        # same answer -- learned nothing about the index, so it must not replace
        # what a completed check found: `unknown` means "no check has completed",
        # and storing it over a known verdict drops a yank warning the moment the
        # host goes offline. Nor is it ordered against a fresher answer, so a late
        # failure would otherwise erase one (bug-375's race, on this branch). It
        # is not cached either: an outage is not an answer worth a day.
        if _verdict is not None:
            return _verdict
        return _store(_verdict_dict(STATE_UNKNOWN, __version__, None, None, None), None)
    if not _superseded_by(fetched_at):
        # The cache file is checked separately because it is written first, and
        # a stale write there would outlive the process that declined it.
        _write_cache(verdict, fetched_at)
    return _store(verdict, fetched_at)


async def run_startup_check() -> dict:
    """The startup background task's whole body: cache, else one fetch.

    Scheduled — never awaited — by ``server.main``, for the reason the
    calibration guard is (bug-258): nothing the serving path needs comes from
    here, so holding the transport closed for a network round-trip would trade
    a real outage for a cosmetic notice.
    """
    if not config.UPDATE_CHECK_ENABLED:
        if config.UPDATE_CHECK_LEFT_TO_MANAGER:
            logger.debug("update check: %s", disabled_reason())
        else:
            logger.debug("update check: disabled by CPERSONA_UPDATE_CHECK")
        return _verdict_dict(STATE_DISABLED, __version__, None, None, None)
    cached = _read_cache(__version__)
    if cached is not None:
        return _store(cached["verdict"], cached["fetched_at"])
    return await refresh()


# ---------------------------------------------------------------------------
# Readers (no I/O of any kind)
# ---------------------------------------------------------------------------


def disabled_reason() -> str:
    """Why the check is off: the setting, or the program that manages this install."""
    by = (
        f"this install is managed by {config.MANAGED_BY}"
        if config.UPDATE_CHECK_LEFT_TO_MANAGER
        else "CPERSONA_UPDATE_CHECK=false"
    )
    return f"update checking is disabled ({by})"


def current() -> dict:
    """The verdict as it stands, with no fetch and no side effect.

    ``state`` is ``disabled`` when the feature is off and ``unknown`` when no
    check has completed — two different facts that a single "no news" answer
    would flatten into one, leaving an operator unable to tell a silent server
    from a switched-off one.
    """
    if not config.UPDATE_CHECK_ENABLED:
        return {**_verdict_dict(STATE_DISABLED, __version__, None, None, None), "checked_at": None, "enabled": False}
    if _verdict is None:
        return {**_verdict_dict(STATE_UNKNOWN, __version__, None, None, None), "checked_at": None, "enabled": True}
    return {**_verdict, "checked_at": _checked_at, "enabled": True}


def notice(session_key: str = "", declared: bool = False) -> dict | None:
    """The ``update`` payload for a recall response, or None.

    None whenever there is nothing to say — the key is absent from the response
    rather than present and empty, because every recall pays for every key it
    carries and a `false` on the other 99% of calls is a response-shape change
    that says nothing.

    Once, then silent. The degraded-recall advisory downgrades to a short
    reminder because an outage is happening NOW and the reader may need telling
    again; a release that exists will still exist tomorrow, and repeating it on
    every recall would be the crying-wolf cost with none of the urgency. With a
    declared ``session_key`` the "once" is per session (every session hears it
    once); without one it is per process, which is the honest substitute when
    there is nobody to key on — the same split ``health.maybe_advisory`` makes,
    for the same reason.
    """
    global _notice_emitted
    if not config.UPDATE_CHECK_ENABLED:
        return None
    verdict = _verdict
    if not verdict or not verdict.get("kind"):
        return None
    # A keyless caller of the local service still has a bucket of its own (its
    # connection's, session.CONNECTION), so it is told once per connection, as each
    # stdio process was.
    if declared or session_key.startswith("connection:"):
        if session_key in _told_sessions:
            return None
        _remember_told(session_key)
    else:
        if _notice_emitted:
            return None
        _notice_emitted = True
    install = _for_caller(detect_install(verdict.get("available")))
    payload = {
        "kind": verdict["kind"],
        "running": verdict["running"],
        "available": verdict.get("available"),
        "install": {
            "method": install["method"],
            "command": install["command"],
            "restart_required": True,
        },
        "message": describe(verdict, install),
    }
    notes = release_notes_url(verdict.get("available"))
    if notes:
        payload["release_notes"] = notes
    if verdict["kind"] == KIND_YANKED:
        payload["reason"] = verdict.get("reason")
    return payload


def _remember_told(session_key: str) -> None:
    _told_sessions[session_key] = None
    while len(_told_sessions) > NOTICE_SESSION_CAP:
        _told_sessions.pop(next(iter(_told_sessions)))


def health_issues(whole_store: bool = False) -> list[dict]:
    """``check_health`` issues for the verdict, in that surface's issue shape.

    Read-only and fetch-free by construction: it reads the same module state
    every other reader does. The severities differ because the two findings are
    different kinds of fact — a newer release is an observation (``info``, and
    info never moves ``status``), while a running version whose files were all
    withdrawn is a defect the operator is expected to act on (``warn``).

    Neither carries ``repairable``: that key belongs to the fix contract of a
    registry check, and no ``check_health(fix=true)`` run can install software.
    The repair is named in the hint instead.

    ``whole_store`` is check_health's own call with no agent_id (bug-1002).
    """
    if not config.UPDATE_CHECK_ENABLED:
        return []
    verdict = _verdict
    if not verdict or not verdict.get("kind"):
        return []
    install = _for_caller(detect_install(verdict.get("available")), whole_store)
    common = {
        # NOT a registry check name, and the only issue on this surface that no
        # probe in cpersona.checks produced: it describes the process, not the
        # stored data. So `check_health(checks=["update_status"])` is rejected
        # (the registry has no such name) and `get_session_findings` does not
        # carry it — that channel reports findings about stored state, and a
        # version is not stored state.
        "check": "update_status",
        "running": verdict["running"],
        "available": verdict.get("available"),
        "install_method": install["method"],
        "hint": f"{install['command'] or install['note']} — then restart the server",
    }
    notes = release_notes_url(verdict.get("available"))
    if notes:
        common["release_notes"] = notes
    if verdict["kind"] == KIND_YANKED:
        return [
            {
                **common,
                "type": "version_yanked",
                "severity": "warn",
                "yank_reason": verdict.get("reason"),
                "detail": describe(verdict, install),
            }
        ]
    return [
        {
            **common,
            "type": "update_available",
            "severity": "info",
            "detail": describe(verdict, install),
        }
    ]


_HOST_PATHS_NOTE = (
    "the command names paths on the server's host, so check_update shows it to a "
    "caller with read access to every agent"
)


def _for_caller(install: dict, whole_store: bool = False) -> dict:
    """``install`` as the caller of this recall or check_health may see it (bug-1002).

    A pip or checkout command spells out this interpreter's and this checkout's
    paths, and where the server's files are is the operator's view: check_update,
    which shows it, takes read on every agent, while recall and an agent-scoped
    check_health take read on one. Such a caller is told the method, and where the
    command is, instead. With no ACL the process serves one operator, who keeps it.
    A whole-store check_health is the operator's view already: under an ACL the
    guard admits it only on read on every agent, and the dashboard runs it, with
    no principal, only for a viewer who reads every agent.
    """
    if install["method"] not in (METHOD_PIP, METHOD_CHECKOUT):
        return install
    if whole_store or acl.caller_holds_every_agent(acl.PERM_READ):
        return install
    return {**install, "command": "", "note": _HOST_PATHS_NOTE}


def describe(verdict: dict, install: dict) -> str:
    """One sentence a calling agent can pass on to a person, plus the command."""
    running = verdict.get("running")
    available = verdict.get("available")
    kind = verdict.get("kind")
    if kind == KIND_YANKED:
        reason = verdict.get("reason")
        head = (
            f"The running release of {PROJECT_NAME} ({running}) has been YANKED on PyPI"
            + (f": {reason}." if reason else " (no reason given).")
        )
        tail = (
            f" A yanked release is one its publisher withdrew; {available} is the newest available release."
            if available
            else " No newer release is available yet — check the project's releases before reinstalling."
        )
    elif kind == KIND_PRERELEASE_FINAL:
        head = f"{PROJECT_NAME} {running} is a pre-release and its final, {available}, is published."
        tail = ""
    else:
        head = f"A newer {PROJECT_NAME} release is available: {available} (running {running})."
        tail = ""
    notes = release_notes_url(available)
    read = (
        f" Read the release notes of {available} first, for what changed and any step to take by hand: {notes}."
        if notes
        else ""
    )
    action = install["command"] or install["note"]
    # A managed install may well be updated automatically, by the program that manages it.
    lead = "To update" if install["method"] == METHOD_MANAGED else "Updating is never automatic"
    return f"{head}{tail}{read} {lead}: {action}. The server must be restarted afterwards."


def release_notes_url(version: object) -> str | None:
    """The notes of one release, or None when the version cannot be put in a URL.

    The version arrived over the network, so it is admitted only in the grammar of
    a version, the same check a command built from it has to pass.
    """
    if not isinstance(version, str) or not _SAFE_VERSION.match(version):
        return None
    return RELEASE_NOTES_URL.format(version=version)


# ---------------------------------------------------------------------------
# Install-method detection and the opt-in apply
# ---------------------------------------------------------------------------

# What a version string may contain before it is allowed into an argv element.
# Not a validator for PEP 440 — the parse above is that — but the answer to a
# different question: could this string, which arrived over the network, do
# anything other than name a version? Everything is rejected that is not in the
# grammar of a version, so no quoting rule anywhere downstream has to hold.
_SAFE_VERSION = re.compile(r"^[0-9A-Za-z.+!-]+$")

METHOD_UVX = "uvx"
METHOD_PIP = "pip"
METHOD_CHECKOUT = "checkout"
METHOD_MANAGED = "managed"
METHOD_UNKNOWN = "unknown"

# uv unpacks each cached environment under `<cache>/archive-v0/<hash>`, so a
# process whose prefix is one of those directories was launched by uvx. Matched
# on the `archive-v0` parent alone: the cache root above it is whatever
# UV_CACHE_DIR names, and by default `%LOCALAPPDATA%\uv\cache` on Windows, so no
# directory name above `archive-v0` can be relied on.
_UV_ARCHIVE_DIR = "archive-v0"


def _launched_by_uvx(prefix: str) -> bool:
    # Split on both separators: a Windows prefix is spelled with backslashes,
    # and the parent has to be read the same way wherever the check runs.
    parts = [part for part in re.split(r"[\\/]", prefix) if part]
    return len(parts) >= 2 and parts[-2] == _UV_ARCHIVE_DIR


_SITE_MARKERS = ("site-packages", "dist-packages")

_UVX_NOTE = (
    "relaunch with `uvx {spec}` — uv reuses the environment it already cached for the "
    "current arguments, so the launch arguments in your MCP client config are what has "
    "to change (`uvx {project}@latest`, or `uvx --refresh {project}`, picks up a new "
    "release; restarting with the same pinned arguments does not)"
)


# bug-1028: the PATHEXT extensions tried on Windows when PATHEXT is unset.
_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"


def _is_full_path(entry: str, path=os.path) -> bool:
    """bug-1028: does this PATH entry name a folder without a working directory's help?

    An empty or relative entry is resolved against the working directory. On
    Windows so is a root-relative entry such as ``\\tools``, against the drive of
    the working directory, and ``isabs`` accepts that form before Python 3.13:
    under Windows rules the entry must also start with a drive or a UNC share.
    ``path`` is the path module whose rules apply.
    """
    return path.isabs(entry) and (path is posixpath or bool(path.splitdrive(entry)[0]))


def _find_executable(name: str, pathext: str | None = None) -> str | None:
    """bug-1028: the absolute path of ``name`` in the PATH entries, or None.

    Not ``shutil.which``: on Windows it searches the working directory before
    PATH, and so does the OS for a bare name it is asked to run, so a program in
    the directory the server was started from would run in place of the one on
    PATH. Only the entries :func:`_is_full_path` accepts are searched.
    ``pathext`` is the PATHEXT list on Windows (read from the environment when
    not given), whose extensions are tried in turn, and empty elsewhere, where
    the name is taken as it is.
    """
    if pathext is None:
        pathext = (os.environ.get("PATHEXT") or _DEFAULT_PATHEXT) if os.name == "nt" else ""
    names = [name + ext for ext in pathext.split(";") if ext] or [name]
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if not _is_full_path(entry):
            continue
        for candidate in names:
            path = os.path.join(entry, candidate)
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    return None


def _installer_prefix() -> list[str]:
    """The argv that installs into THIS interpreter's environment.

    ``python -m pip`` when pip is importable here. Environments created by uv
    (``uv venv``, ``uv sync``) ship without pip, and in those ``python -m pip``
    fails with "No module named pip" — so when pip is absent and ``uv`` is on
    PATH, the install goes through ``uv pip install --python <this python>``,
    which targets the same environment. If neither is available the pip form is
    returned anyway: it fails with a message naming the missing tool, which is
    the honest answer, rather than a silent no-op.

    bug-970: ``-P`` keeps the working directory off pip's import path, which
    ``-m`` would otherwise search first for ``pip`` itself.
    """
    if importlib.util.find_spec("pip") is not None:
        return [sys.executable, "-P", "-m", "pip", "install"]
    uv = _find_executable("uv")
    if uv:
        return [uv, "pip", "install", "--python", sys.executable]
    return [sys.executable, "-P", "-m", "pip", "install"]


def _package_dir() -> str | None:
    """The directory this package was imported from, or None if there is none."""
    path = globals().get("__file__")
    if not isinstance(path, str) or not path:
        return None
    return os.path.dirname(os.path.abspath(path))


_COMMIT_ID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


def _head_is_detached(repo_dir: str) -> bool:
    """Is this working tree parked on a commit rather than a branch?

    Answered by reading the HEAD file, never by running git: this is called
    while rendering a ``recall`` notice and a ``check_health`` report, and
    neither may pay for a subprocess. A HEAD that is a commit id is detached; a
    symbolic ``ref:`` line is a branch. ``.git`` may be a file naming the git
    directory (a linked worktree or a submodule), and HEAD is per-worktree, so
    it is read from there.

    Anything unreadable answers False, which keeps the pull form: ``apply``
    asks git itself before running it, so a wrong guess here costs a command
    that reports what it finds, never an install.
    """
    git_path = os.path.join(repo_dir, ".git")
    try:
        if os.path.isfile(git_path):
            with open(git_path, encoding="utf-8") as handle:
                line = handle.readline(4096).strip()
            if not line.startswith("gitdir:"):
                return False
            git_dir = line[len("gitdir:") :].strip()
            if not os.path.isabs(git_dir):
                git_dir = os.path.join(repo_dir, git_dir)
        else:
            git_dir = git_path
        with open(os.path.join(git_dir, "HEAD"), encoding="utf-8") as handle:
            head = handle.read(256).strip()
    except (OSError, ValueError):
        return False
    return bool(_COMMIT_ID.match(head))


def detect_install(available: str | None = None) -> dict:
    """How this process was installed, and the command that would update it.

    Returns ``{method, command, argv_steps, note, restart_required}``.
    ``argv_steps`` is empty for every method :func:`apply` refuses to run, so
    "is there something to execute" is one question with one answer rather than
    a method check repeated at each call site.

    The order is what makes it correct. A uvx launch is ALSO inside a
    site-packages directory (uv builds a real environment), so asking "am I in
    site-packages" first would classify every uvx process as pip and hand its
    operator a `pip install --upgrade` that succeeds, changes a cached
    environment, and is discarded on the next launch. An install another program
    manages (``config.MANAGED_BY``) comes before both: however that program built
    the environment, a command run by hand would leave it different from the one
    the program keeps.
    """
    if config.MANAGED_BY:
        return {
            "method": METHOD_MANAGED,
            "command": "",
            "argv_steps": [],
            "note": (
                f"update CPersona through {config.MANAGED_BY}, which manages this install; no command "
                "is offered, because one run by hand would change the environment that program keeps"
            ),
            "restart_required": True,
        }

    package_dir = _package_dir()
    version_ok = isinstance(available, str) and bool(_SAFE_VERSION.match(available))
    spec = f"{PROJECT_NAME}=={available}" if version_ok else PROJECT_NAME
    uvx_spec = f"{PROJECT_NAME}@{available}" if version_ok else f"{PROJECT_NAME}@latest"

    if _launched_by_uvx(sys.prefix):
        return {
            "method": METHOD_UVX,
            "command": f"uvx {uvx_spec}",
            "argv_steps": [],
            "note": _UVX_NOTE.format(spec=uvx_spec, project=PROJECT_NAME),
            "restart_required": True,
        }

    if package_dir is None:
        return {
            "method": METHOD_UNKNOWN,
            "command": "",
            "argv_steps": [],
            "note": (
                "this process's install location could not be determined, so no update "
                f"command is offered; reinstall {PROJECT_NAME} the way it was installed"
            ),
            "restart_required": True,
        }

    if not any(marker in package_dir for marker in _SITE_MARKERS):
        # An editable install or a clone served through the root shim: the
        # source of truth is the working tree, so pip alone would not move it.
        repo_dir = os.path.dirname(package_dir)
        steps = [
            ["git", "-C", repo_dir, "pull"],
            [*_installer_prefix(), repo_dir],
        ]
        # Built HERE rather than in `apply` because `version_ok` is the one gate
        # that keeps a string that arrived over the network out of text that
        # reads as a command, and one gate is easier to keep than two.
        detached_command = " && ".join(
            [
                f"git -C {repo_dir} fetch --tags",
                f"git -C {repo_dir} checkout v{available}"
                if version_ok
                else f"git -C {repo_dir} checkout <the release tag>",
                " ".join([*_installer_prefix(), repo_dir]),
            ]
        )
        pull_command = " && ".join(" ".join(step) for step in steps)
        return {
            "method": METHOD_CHECKOUT,
            # Spelled with the directory in both halves rather than `pip install .`
            # so the command means the same thing wherever it is pasted — and so
            # the text shown is exactly the argv executed below, with nothing
            # carried by an unstated working directory. A tree parked at a tag is
            # shown the tag form instead: `git pull` refuses on a detached HEAD
            # and the `&&` then skips the install, so the pull form is a command
            # that cannot work there (and `apply` refuses that tree anyway).
            "command": detached_command if _head_is_detached(repo_dir) else pull_command,
            "argv_steps": steps,
            "note": "",
            "restart_required": True,
            # Internal (dropped by `_public_install`): what `apply` needs to
            # tell an operator whose tree is not on a branch what to run
            # instead.
            "repo_dir": repo_dir,
            "detached_command": detached_command,
        }

    steps = [[*_installer_prefix(), "--upgrade", spec]]
    return {
        "method": METHOD_PIP,
        "command": " ".join(steps[0]),
        "argv_steps": steps,
        "note": "",
        "restart_required": True,
    }


APPLY_OUTPUT_TAIL_LINES = 40

#: How much of a step's output is read at a time, and the ceiling on how much of
#: one unterminated line is kept. Not a tuning knob: it exists so the reader
#: above holds a bounded amount whatever the child writes.
_STREAM_CHUNK_BYTES = 65536


async def apply() -> dict:
    """Run the detected update command. Never called except by an explicit
    ``check_update(apply=true)``.

    Refused in an install another program manages, whatever the setting: that
    program is the one that updates it. Refused outright elsewhere unless the
    operator set ``CPERSONA_UPDATE_CHECK=apply``
    (``config.UPDATE_APPLY_ALLOWED``): the call can come from anyone who
    reaches the tool, and the install changes what every one of them runs.

    Past that, refuses rather than improvises in four cases, each of which
    would otherwise produce a command that appears to work:

    - nothing newer is known — there is no version to install, and installing
      "the latest" from a stale verdict is a different operation than the one
      the caller asked for;
    - ``uvx`` — the environment this process runs in is a cache entry keyed by
      the launch arguments, so a successful install here is discarded on the
      next launch and the operator is left believing they upgraded;
    - ``unknown`` — an install we cannot name is one we cannot safely replace;
    - a checkout that is not on a branch — ``git pull`` has nothing to
      fast-forward from a detached HEAD and stops with "You are not currently
      on a branch", which is true but does not tell the operator what to do
      next. This one is a check on the repository's STATE, not on the install
      method, which is why it lives here and not in the empty ``argv_steps``
      that answers "is there something to execute": state cannot be read
      without running a command, and :func:`detect_install` runs none on
      purpose — it is also called while rendering a ``recall`` notice and a
      ``check_health`` report, and neither may pay for a subprocess. (It reads
      the HEAD file to choose the command it SHOWS; this probe asks git itself
      before anything is run.)

    A probe that cannot answer (no git, not a repository) is NOT a refusal: it
    proceeds, and the ``git pull`` step reports what it finds. Refusing on a
    failed probe would turn "we could not tell" into "you may not", and the
    step that follows already answers honestly.

    Executed as an argv list through ``create_subprocess_exec``: no shell, so
    no metacharacter in any string (the version came off the network) can
    become a second command. Output is merged and tailed rather than returned
    whole — a pip resolution log is longer than the answer to "did it work".

    No deadline, unlike the index fetch, and for the opposite reason: a
    dependency resolution legitimately takes minutes, so a bound tight enough to
    protect a caller would kill honest installs, and killing an install partway
    through is worse than a slow answer. This is the one call on this surface
    that can take a long time, which is why it is opt-in.

    Single-flight per process. Two installers over one environment are not
    safe, and a call can be cancelled (a client's request timeout) while its
    child keeps running -- the child is never killed, for the reason above. So
    the run lives in a task that outlives a cancelled caller, a second apply is
    refused until that task has finished, and cancelling still means "start
    nothing more": the step already running completes, the next never starts.
    """
    global _apply_task
    if config.MANAGED_BY:
        install = _public_install(detect_install())
        return {"applied": False, "reason": install["note"], "install": install}
    if not config.UPDATE_APPLY_ALLOWED:
        # Before the single-flight claim and before any probe: nothing is
        # started, not even the question git answers about the checkout.
        return {
            "applied": False,
            "reason": (
                "installing through this tool is not enabled on this server: it runs only "
                "when the server was started with CPERSONA_UPDATE_CHECK=apply. Run the "
                "command in `install` yourself, or set that value and restart the server"
            ),
            "install": _public_install(detect_install(current().get("available"))),
        }
    if _apply_task is not None and not _apply_task.done():
        return {
            "applied": False,
            "reason": (
                "an update is already running in this process (an earlier apply, "
                "possibly one whose call was cancelled); wait for it to finish, "
                "then check again"
            ),
            "install": _public_install(detect_install(current().get("available"))),
        }
    # Claimed with no await between the check above and this assignment, so
    # two calls cannot both pass the check.
    stop = asyncio.Event()
    _apply_task = asyncio.ensure_future(_apply(stop))
    _apply_task.add_done_callback(_consume_result)
    try:
        return await asyncio.shield(_apply_task)
    except asyncio.CancelledError:
        stop.set()
        raise


def _consume_result(task: asyncio.Task) -> None:
    # Retrieve the outcome so a run whose caller was cancelled does not log
    # "exception was never retrieved"; nobody is left to report it to.
    if not task.cancelled():
        task.exception()


async def _apply(stop: asyncio.Event) -> dict:
    verdict = current()
    install = detect_install(verdict.get("available"))
    if not verdict.get("available"):
        return {
            "applied": False,
            "reason": f"nothing newer to install (state={verdict['state']})",
            "install": _public_install(install),
        }
    if not install["argv_steps"]:
        return {
            "applied": False,
            "reason": f"apply is not available for a {install['method']} install",
            "install": _public_install(install),
        }
    if install["method"] == METHOD_CHECKOUT and await _on_branch(install["repo_dir"]) is False:
        return {
            "applied": False,
            "reason": (
                "this checkout is not on a branch (detached HEAD), so there is nothing "
                "for `git pull` to fast-forward; check the release out by tag instead, "
                f"then restart: {install['detached_command']}"
            ),
            "install": _public_install(install),
        }

    output: list[str] = []
    exit_code = 0
    for step in install["argv_steps"]:
        if stop.is_set():
            break
        exit_code, text = await _run_step(step)
        output.append(f"$ {' '.join(step)}")
        output.extend(text.splitlines())
        if exit_code != 0:
            break
    return {
        "applied": exit_code == 0,
        "exit_code": exit_code,
        "output_tail": output[-APPLY_OUTPUT_TAIL_LINES:],
        "restart_required": True,
        "install": _public_install(install),
    }


async def _on_branch(repo_dir: str) -> bool | None:
    """Is this working tree on a branch? ``None`` when the question could not
    be asked at all.

    ``git symbolic-ref -q HEAD`` answers in the exit code and nothing else:
    ``0`` on a branch, ``1`` when HEAD is not a symbolic ref (a detached
    checkout — ``-q`` keeps that expected case off stderr), ``128`` when the
    directory is not a repository, ``127`` from :func:`_run_step` when git is
    not on PATH. Only the first two are answers; everything else is "could not
    tell", and the caller proceeds on it rather than inventing a refusal.

    The three-valued return is the whole point: a ``bool`` would have to fold
    "not a repository" into one of the two answers, and either choice is a lie
    that changes what ``apply`` does.
    """
    code, _ = await _run_step(["git", "-C", repo_dir, "symbolic-ref", "-q", "HEAD"])
    if code == 0:
        return True
    if code == 1:
        return False
    return None


def _step_dir() -> str:
    """bug-970: where a step runs: the user's home directory, or the root of the
    filesystem when there is none. Never the server's own working directory, which
    may be a project nobody vetted."""
    home = os.path.expanduser("~")
    return home if os.path.isdir(home) else os.path.abspath(os.sep)


async def _run_step(argv: list[str]) -> tuple[int, str]:
    """One argv step; returns (exit code, merged output).

    A step that cannot start at all (no git on PATH) returns a non-zero code
    and the reason as output, rather than raising: the caller asked what
    happened, and an exception here would answer with a stack trace in a field
    that promises a command's output.
    """
    try:
        # bug-1028: a bare name runs by the path found in PATH alone, never by
        # the OS lookup, which on Windows searches the server's own working
        # directory before PATH.
        program = argv[0] if os.path.dirname(argv[0]) else _find_executable(argv[0])
        if program is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), argv[0])
        process = await asyncio.create_subprocess_exec(
            program,
            *argv[1:],
            # Never the server's own stdin: under the stdio transport fd 0 is
            # the client's JSON-RPC stream, and a step that prompts (pip asking
            # for index credentials) would consume requests meant for the
            # server. An empty stdin turns any prompt into an immediate EOF.
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            # bug-792: an empty stdin does not stop a prompt that opens the
            # controlling terminal itself, as git does for credentials and ssh
            # for a passphrase or a host key, and nothing bounds a step, so an
            # apply could wait forever on a prompt nobody sees. git and pip are
            # told not to prompt, so a step that needs credentials fails at once
            # with its own message, and the step runs in a session of its own,
            # which has no controlling terminal for anything else to open.
            # bug-970: PYTHONSAFEPATH (beside -P) and a fixed directory keep a
            # `python -m` step from importing what the server's directory holds.
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "PIP_NO_INPUT": "1", "PYTHONSAFEPATH": "1"},
            cwd=_step_dir(),
            start_new_session=True,
        )
    except Exception as exc:  # noqa: BLE001
        return 127, f"could not run {argv[0]!r}: {exc}"
    # bug-383: only the tail is ever returned, so only the tail is held. Reading
    # the whole stream and slicing afterwards made APPLY_OUTPUT_TAIL_LINES a cap
    # on the answer and not on the cost of producing it -- a step writing tens of
    # megabytes was buffered whole to hand back forty lines. The ring is filled
    # from fixed-size reads rather than readline() because a stream reader raises
    # on a line longer than its own limit, and a step that writes without
    # newlines is exactly the case this bound is for.
    tail: collections.deque = collections.deque(maxlen=APPLY_OUTPUT_TAIL_LINES)
    pending = b""
    while True:
        chunk = await process.stdout.read(_STREAM_CHUNK_BYTES)
        if not chunk:
            break
        pending += chunk
        if b"\n" in pending:
            *lines, pending = pending.split(b"\n")
            tail.extend(lines)
        elif len(pending) > _STREAM_CHUNK_BYTES:
            # A single line longer than anything that can be shown. Keeping its
            # end rather than its start is what the tail means everywhere else
            # here, and it is what keeps this loop bounded at all.
            pending = pending[-_STREAM_CHUNK_BYTES:]
    if pending:
        tail.append(pending)
    await process.wait()
    # Splitting on a newline never lands inside a multi-byte character, so
    # decoding after the join is the same text as decoding before the split.
    return process.returncode or 0, b"\n".join(tail).decode("utf-8", "replace")


def _public_install(install: dict) -> dict:
    """The install description as tools return it — argv_steps stays internal."""
    return {
        "method": install["method"],
        "command": install["command"],
        "note": install["note"],
        "restart_required": True,
    }


def _reset() -> None:
    """Test-only: restore module state to its initial values."""
    global _verdict, _checked_at, _notice_emitted, _transport, _apply_task
    _verdict = None
    _apply_task = None
    _checked_at = None
    _notice_emitted = False
    _told_sessions.clear()
    _transport = None
