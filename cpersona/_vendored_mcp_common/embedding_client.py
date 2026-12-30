"""Shared embedding client for Cloto MCP servers.

Extracted from cpersona/server.py:146-301 in CScheduler v0.2 to allow
multiple MCP servers (CPersona, CScheduler, ...) to share a single
embedding implementation while talking to the same embedding HTTP server
(default port 8401) or an OpenAI-compatible API.

Each server owns its own EmbeddingClient instance; configuration is
injected via constructor arguments — env-var reading is the caller's
responsibility so that BC fallbacks (e.g. CPERSONA_EMBEDDING_*) live in
the relevant server's startup code.
"""

import hashlib
import ipaddress
import logging
import math
import re
import socket
import struct
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)

DEFAULT_CACHE_SIZE = 256
DEFAULT_CACHE_TTL = 300  # seconds
DEFAULT_TIMEOUT_SECS = 30

# Limits on what an embedding backend is allowed to hand back. The backend sits
# outside this process's authentication boundary, so its response is parsed as
# untrusted input: a malformed one must fail the call, never travel far enough to
# be packed into a caller's storage.
#
# The values are chosen to sit far above real traffic so that no legitimate
# response is refused. The largest batch any known caller issues is 32 texts and
# the widest model in use is 1024-dimensional, which is ~2.6 MB of JSON; the
# budgets below leave more than an order of magnitude of headroom above that.
DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024 * 1024  # 64 MiB
DEFAULT_MAX_DIMENSION = 16384
DEFAULT_MAX_BATCH_SIZE = 512


class EmbeddingResponseError(ValueError):
    """An embedding backend returned something that must not be used.

    Deliberately a :class:`ValueError`. Every caller of :meth:`EmbeddingClient.embed`
    already treats ``ValueError`` as "this call produced nothing", so a rejection
    here reaches them through the failure path they already have — as ``None`` plus
    an :class:`EmbedOutcome` carrying the reason — rather than as a new exception
    type they would have to learn to catch.
    """


def _decode_json(response) -> object:
    """Parse a backend body, mapping a nesting overflow to a rejection.

    The JSON decoder answers nesting deeper than the interpreter's recursion limit
    with RecursionError. A body like that is a few dozen kilobytes, far inside the
    byte budget, and RecursionError is not in any failure boundary's except tuple,
    so it escaped the client and aborted the caller's store or recall instead of
    reaching it as a failed call.
    """
    try:
        return response.json()
    except RecursionError:
        raise EmbeddingResponseError(
            "embedding response is nested deeper than the parser can follow"
        ) from None


@dataclass(frozen=True)
class EmbedOutcome:
    """What one :meth:`EmbeddingClient.embed_with_outcome` call did.

    ``embed()`` collapses "no backend configured" and "the backend was there and
    failed" into the same ``None``, which is enough to fall back on and not enough
    to tell a user what to fix. A caller that wants to report the difference reads
    this instead; the return value of ``embed()`` is unchanged, so no existing
    caller has to.

    - ``attempted`` — a request was actually issued. False for an unconfigured
      client and for a cache hit, so a caller can tell a served-from-cache success
      apart from a round trip.
    - ``ok`` — usable embeddings came back (a cache hit is ``ok`` without being
      ``attempted``).
    - ``error`` — safe evidence for why this call produced nothing, when that is
      knowable. Present for a failed request and for a misconfigured mode; absent
      when there is simply no backend to call, because that is not a failure.

    The evidence is built from the client's own configuration and the exception
    type, never from request headers, so an API key cannot travel in it. The
    endpoint keeps its scheme, host and path and loses any userinfo and query
    string, which is where a credential would be if one were in a URL at all.
    """

    attempted: bool
    ok: bool
    error: str | None = None


# What a failure boundary turns into a failed outcome instead of letting it reach the
# caller. httpx.InvalidURL is not a RequestError: httpx raises it while building the
# request from a configured URL it cannot parse (a port that is not a number), so
# without it a typo in the endpoint escaped every call instead of failing each one.
_REQUEST_FAILURES = (
    httpx.RequestError,
    httpx.HTTPStatusError,
    httpx.InvalidURL,
    ValueError,
    KeyError,
)


def _safe_endpoint(url: str) -> str:
    """Strip credentials and query parameters from a URL before it is reported."""
    if not url:
        return "<unset>"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparsable>"
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        # A port that is not a number, or not one in range. This runs inside the
        # failure boundaries' except handlers, so raising here would replace the
        # failure being reported with this one and carry it out of the boundary.
        # The authority after any userinfo still names the host and the bad port.
        host = parts.netloc.rpartition("@")[2]
        port = None
    if port:
        host = f"{host}:{port}"
    return urlunsplit((parts.scheme, host, parts.path, "", "")) or "<unset>"


# A URL as it appears inside free text: a scheme, then everything up to whitespace or
# a quote. httpx quotes the URL in its messages and percent-encodes spaces and quotes
# inside it, so the match ends where the URL does.
_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")


def _redact_one_url(match: re.Match) -> str:
    url = match.group(0)
    try:
        parts = urlsplit(url)
        if (
            parts.username is None
            and parts.password is None
            and not parts.query
            and not parts.fragment
        ):
            return url
        return _safe_endpoint(url)
    except ValueError:
        return "<unparsable>"


def redact_urls(text: str, *configured: str) -> str:
    """Strip userinfo and query from every URL inside ``text``.

    Replacing only the configured spelling of an endpoint is not enough: httpx
    quotes its own normalised form of the request URL in its messages -- host
    lower-cased, a default port dropped, userinfo and query percent-encoded -- so
    a credential configured in any other spelling passed straight through. Every
    URL in the text is cleaned structurally instead. The configured strings, when
    given, are replaced first, so a spelling the pattern cannot delimit (a raw
    space or quote) is still caught where it appears verbatim.
    """
    for url in configured:
        if url:
            text = text.replace(url, _safe_endpoint(url))
    return _URL_IN_TEXT.sub(_redact_one_url, text)


class _RedactURLFilter(logging.Filter):
    """Pass every record, with the URLs in its message stripped of credentials."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a malformed record is the handler's to report
            return True
        cleaned = redact_urls(message)
        if cleaned != message:
            record.msg = cleaned
            record.args = None
        return True


def install_httpx_log_redaction() -> None:
    """Keep endpoint credentials out of httpx's own request log line.

    httpx logs every request at INFO as ``HTTP Request: POST <url> ...`` with the
    URL exactly as sent, userinfo and query included, on success as well as on
    failure. A host that logs at INFO (as a server's basicConfig usually does)
    therefore wrote a credential configured in the endpoint URL into every line,
    through a logger none of this client's sanitising reaches. The filter sits on
    the ``httpx`` logger itself, which is the logger those records are emitted on,
    so it applies whatever handlers the host installs. Idempotent.
    """
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(f, _RedactURLFilter) for f in httpx_logger.filters):
        httpx_logger.addFilter(_RedactURLFilter())


def elsewhere(url: str) -> bool | None:
    """Whether ``url`` names a machine other than this one; None where it names none.

    This machine is ``localhost``, a loopback address, and the unspecified address
    (``0.0.0.0``, ``::``), where a connection goes to this machine too and which a
    server that listens on it reports as its own. Decided from the text, without asking
    a name server, so any other name is another machine. The URL is read as the client
    that sends the requests reads it, so that the two cannot take one text for two hosts.
    """
    try:
        host = httpx.URL(url or "").host
    except httpx.InvalidURL:
        return None
    if not host:
        return None
    if host in ("localhost", "localhost."):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            # The short and the hexadecimal spellings a connection takes (127.1).
            address = ipaddress.ip_address(socket.inet_aton(host))
        except (OSError, UnicodeError):
            return True
    # An IPv4 address written as IPv6 is that IPv4 address.
    address = getattr(address, "ipv4_mapped", None) or address
    return not (address.is_loopback or address.is_unspecified)


def _bearer(key: str) -> str:
    """The ``Authorization`` value that carries ``key``.

    A key a header cannot carry (a line break at its end, a character outside ASCII)
    is refused here, by a message without it: the HTTP library's own refusal quotes
    the whole header, and that text would go into the log and the reported outcome.
    """
    if key and not (key.isascii() and key.isprintable() and key == key.strip()):
        raise ValueError("the configured key has characters an HTTP header cannot carry")
    return f"Bearer {key}"


class _BearerAuth(httpx.Auth):
    """The key of a self-hosted server, on every request the client sends.

    On the client and not at each call, because callers send requests of their own
    through it to the routes beside ``/embed`` (an index service's), and a server that
    asks for the key asks for it on all of them. As the client's ``auth`` it also
    stands before a name and password in the URL.
    """

    def __init__(self, key: str):
        self._key = key

    def auth_flow(self, request):
        request.headers["Authorization"] = _bearer(self._key)
        yield request


@dataclass(frozen=True)
class TokenInfo:
    """Where the backend's embedding window closes on one text.

    - ``count`` — tokens in the whole text, special tokens included.
    - ``window`` — tokens the backend embeds, special tokens included.
    - ``truncated`` — the text runs past the window.
    - ``window_end_char`` — ``text[:window_end_char]`` is what the vector
      represents; equal to ``len(text)`` when nothing was cut.
    """

    count: int
    window: int
    truncated: bool
    window_end_char: int


@dataclass(frozen=True)
class BackendIdentity:
    """What produced a backend's vectors, and the token standing for it.

    - ``fingerprint`` — what a caller stores beside a vector. Two vectors may be
      compared when their fingerprints are equal.
    - ``fields`` — the components the backend established: its provider, model,
      dimensions, window, pooling, whether it normalises, and the digests of the
      files it loaded. Every one of them changes the numbers.
    - ``incomplete`` — the components it could not establish. Non-empty exactly
      when ``fingerprint`` is None.

    A ``fingerprint`` of None means **unknown, never unchanged**. A backend that
    cannot name its own graph — a remote API, a runtime whose weights this
    process cannot read — reports None rather than a fingerprint over the half it
    knows, and a caller that receives None keeps whatever policy it had before it
    could ask. Reading None as "the model did not change" is the mistake this
    type exists to make hard: it is how vectors from two different models end up
    compared to each other.
    """

    fingerprint: str | None
    fields: dict
    incomplete: tuple[str, ...]


def _sibling_route(embed_url: str, route: str) -> str | None:
    """A route beside a configured ``/embed`` URL, keeping its query.

    Only an ``/embed`` URL has siblings this process can name. Anything else
    returns None rather than a guess: deriving a path from one this client was
    not pointed at would send the request somewhere nobody configured.
    """
    try:
        parts = urlsplit(embed_url)
    except ValueError:
        return None
    path = parts.path.rstrip("/")
    if not path.endswith("/embed"):
        return None
    return urlunsplit(parts._replace(path=path[: -len("embed")] + route))


def _count_tokens_url(embed_url: str) -> str | None:
    """The ``/count_tokens`` route beside a configured ``/embed`` URL, keeping its query."""
    return _sibling_route(embed_url, "count_tokens")


def _capabilities_url(embed_url: str) -> str | None:
    """The ``/capabilities`` route beside a configured ``/embed`` URL, keeping its query."""
    return _sibling_route(embed_url, "capabilities")


def _validate_identity(raw: object) -> BackendIdentity:
    """Refuse a capability report that is malformed or contradicts itself.

    This report decides whether a caller keeps or rebuilds every vector it has
    stored, so the contradiction that matters is checked rather than trusted: a
    report that carries a fingerprint while admitting it could not establish part
    of its identity is refused outright, as is one that establishes everything and
    still declines to name itself. Accepting the first would let a backend that
    does not know what it is be compared as though it did; accepting the second
    would leave a caller unable to tell "complete" from "unknown".
    """
    if not isinstance(raw, dict):
        raise EmbeddingResponseError(f"capability report is {_describe(raw)}, expected an object")

    fields = raw.get("identity")
    if not isinstance(fields, dict):
        raise EmbeddingResponseError(
            f"capability report names its identity as {_describe(fields)}, expected an object"
        )

    incomplete = raw.get("incomplete", [])
    if not isinstance(incomplete, list) or not all(isinstance(name, str) for name in incomplete):
        raise EmbeddingResponseError(
            "capability report does not name what it could not establish as a list of strings"
        )

    fingerprint = raw.get("fingerprint")
    if fingerprint is not None and (not isinstance(fingerprint, str) or not fingerprint):
        raise EmbeddingResponseError(
            f"capability report's fingerprint is {_describe(fingerprint)}, "
            "expected a non-empty string or null"
        )

    if fingerprint is not None and incomplete:
        raise EmbeddingResponseError(
            f"capability report carries a fingerprint while naming {len(incomplete)} "
            "component(s) it could not establish"
        )
    if fingerprint is None and not incomplete:
        raise EmbeddingResponseError(
            "capability report carries no fingerprint and names nothing it could not "
            "establish, so it says neither what it is nor what it is missing"
        )

    return BackendIdentity(
        fingerprint=fingerprint, fields=dict(fields), incomplete=tuple(incomplete)
    )


def _is_int(value: object) -> bool:
    # bool is a subclass of int; JSON `true` is not a count.
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_token_info(raw: object, texts: list[str]) -> list[TokenInfo]:
    """Refuse a report that is malformed or contradicts itself.

    The report decides where a caller splits stored text, so a wrong offset does not
    fail loudly — it silently places the tail of a record outside every node. Each
    entry therefore has to agree with its own text and with itself.
    """
    if not isinstance(raw, list):
        raise EmbeddingResponseError(f"token_info is {_describe(raw)}, expected a list")
    if len(raw) != len(texts):
        raise EmbeddingResponseError(f"token_info has {len(raw)} entries for {len(texts)} texts")
    out = []
    for position, (entry, text) in enumerate(zip(raw, texts)):
        if not isinstance(entry, dict):
            raise EmbeddingResponseError(
                f"token_info[{position}] is {_describe(entry)}, expected an object"
            )
        count, window, truncated, end = (
            entry.get("count"),
            entry.get("window"),
            entry.get("truncated"),
            entry.get("window_end_char"),
        )
        typed = _is_int(count) and _is_int(window) and _is_int(end)
        if not (typed and isinstance(truncated, bool)):
            raise EmbeddingResponseError(f"token_info[{position}] has a missing or mistyped field")
        if count < 0 or window < 1 or not 0 <= end <= len(text):
            raise EmbeddingResponseError(f"token_info[{position}] is out of range")
        if truncated != (count > window) or (not truncated and end != len(text)):
            raise EmbeddingResponseError(f"token_info[{position}] contradicts itself")
        out.append(TokenInfo(count=count, window=window, truncated=truncated, window_end_char=end))
    return out


def _describe(value: object) -> str:
    """Name a rejected value by type without quoting it back into the message."""
    return type(value).__name__


class EmbeddingClient:
    """Client for computing vector embeddings via HTTP or OpenAI-compatible API.

    Includes a TTL-based LRU cache for single-text queries (recall dedup).

    ``api_key`` goes as a bearer token to whichever server ``mode`` names, the
    ``http_url`` one included: a caller that resolves it from a key meant for another
    provider must leave that key out under ``mode="http"``.
    """

    def __init__(
        self,
        mode: str,
        http_url: str = "",
        api_key: str = "",
        api_url: str = "",
        model: str = "",
        cache_size: int = DEFAULT_CACHE_SIZE,
        cache_ttl: int = DEFAULT_CACHE_TTL,
        timeout: int = DEFAULT_TIMEOUT_SECS,
        expected_dimension: int = 0,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_dimension: int = DEFAULT_MAX_DIMENSION,
        max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
        transport: httpx.AsyncBaseTransport | None = None,
        query_prefix: str = "",
        document_prefix: str = "",
        send_input_type: bool = False,
    ):
        self.mode = mode
        self._http_url = http_url
        self._api_key = api_key
        self._api_url = api_url
        self._model = model
        self._query_prefix = query_prefix or ""
        self._document_prefix = document_prefix or ""
        self._send_input_type = bool(send_input_type)
        self._client = None
        # How requests are sent, when not to the host the URL names: a resident
        # service is found through its record (resident_client.ResidentTransport).
        self._transport = transport
        #: What the last embedding request came to, for showing whether the backend
        #: answers. A caller reads the outcome it was given, never this one, which
        #: may be another call's. None until a request has been made.
        self.last_outcome: EmbedOutcome | None = None
        # LRU cache: key=text_hash, value=(embedding, timestamp)
        self._cache: OrderedDict[str, tuple[list[float], float]] = OrderedDict()
        if cache_size < 0:
            # A negative size made every cache write evict the entry it had just
            # stored and then pop an empty cache, a KeyError raised after the request
            # had succeeded and outside the failure boundary, so every single-text
            # embed failed. Size 0 already means no caching.
            logger.warning("Embedding cache size %d is negative; caching is off", cache_size)
            cache_size = 0
        self._cache_size = cache_size
        self._cache_ttl = cache_ttl
        self._timeout = timeout
        self.cache_hits = 0
        self.cache_misses = 0
        self._max_response_bytes = max_response_bytes
        self._max_dimension = max_dimension
        self._max_batch_size = max_batch_size
        # The width this client will accept. A caller that knows the model states it
        # here; otherwise the first valid response fixes it for the life of the
        # instance, so a backend that silently changes model mid-process is caught
        # rather than writing two incompatible vector widths into one store. A
        # restart re-learns it, which is the intended way to change models.
        self._expected_dimension = expected_dimension

    async def initialize(self):
        """Create persistent HTTP client."""
        install_httpx_log_redaction()
        # A server on this machine is never asked through a proxy the environment names
        # (HTTP_PROXY, ALL_PROXY, the system's): the proxy would read the texts and the
        # key, which have no reason to leave this machine. One elsewhere may be reachable
        # through the proxy only, so the environment decides there.
        here = [httpx.URL(url) for url in (self._http_url, self._api_url) if elsewhere(url) is False]
        # Nothing from the environment (a proxy, a .netrc) has a say in a connection
        # the transport was made for.
        self._client = httpx.AsyncClient(
            timeout=self._timeout,
            transport=self._transport,
            trust_env=self._transport is None,
            mounts={f"all://{url.netloc.decode('ascii')}": None for url in here},
            auth=_BearerAuth(self._api_key) if self.mode == "http" and self._api_key else None,
            # The answer to a redirect is a failed request: the texts and the key go to
            # the configured server and to none it names.
            follow_redirects=False,
        )
        logger.info(
            "EmbeddingClient initialized (mode=%s, cache=%d, ttl=%ds, timeout=%ds)",
            self.mode,
            self._cache_size,
            self._cache_ttl,
            self._timeout,
        )

    async def close(self):
        """Close HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    def _effective_cache_scope(self, input_type: str | None) -> str:
        """Cache namespace for ``input_type``.

        - Returns ``""`` when ``input_type`` is ``None``, or under default symmetric
          settings (both prefixes empty and ``send_input_type=False``), keeping
          default-mode cache hit behavior 100% identical to prior releases.
        - Returns ``"typed"`` when query and document share the same non-empty prefix
          with ``send_input_type=False``, so query/document share a cache slot while
          never colliding with untyped (``input_type=None``) unprefixed calls.
        - Returns ``input_type`` otherwise.
        """
        if not input_type:
            return ""
        if not self._query_prefix and not self._document_prefix and not self._send_input_type:
            return ""
        if self._query_prefix == self._document_prefix and not self._send_input_type:
            return "typed"
        return input_type

    def _cache_key(self, text: str, input_type: str | None = None) -> str:
        digest = hashlib.sha256(text.encode()).hexdigest()[:16]
        scope = self._effective_cache_scope(input_type)
        if not scope:
            return digest
        # Structured prefix with colon cannot collide with bare 16-hex unscoped keys.
        return f"{scope}:{digest}"

    def _cache_get(self, text: str, input_type: str | None = None) -> list[float] | None:
        """Look up a single text in cache. Returns embedding or None."""
        key = self._cache_key(text, input_type)
        entry = self._cache.get(key)
        if entry is None:
            return None
        embedding, ts = entry
        if time.monotonic() - ts > self._cache_ttl:
            del self._cache[key]
            return None
        # Move to end (most recently used)
        self._cache.move_to_end(key)
        return embedding

    def _cache_put(self, text: str, embedding: list[float], input_type: str | None = None) -> None:
        """Store a single text→embedding in cache."""
        key = self._cache_key(text, input_type)
        self._cache[key] = (embedding, time.monotonic())
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)

    def _apply_input_type(self, texts: list[str], input_type: str | None) -> list[str]:
        if input_type is None:
            return texts
        if input_type not in ("query", "document"):
            raise ValueError(f"unsupported input_type: {input_type!r}")
        prefix = self._query_prefix if input_type == "query" else self._document_prefix
        if not prefix:
            return texts
        return [prefix + t for t in texts]

    async def embed(
        self, texts: list[str], *, input_type: str | None = None
    ) -> list[list[float]] | None:
        """Compute embeddings with LRU cache for single-text queries.

        Cache is used only for single-text calls (the common recall path).
        Batch calls bypass cache to avoid complexity.

        Returns ``None`` for every unsuccessful case, as it always has. A caller
        that needs to know *which* unsuccessful case it was calls
        :meth:`embed_with_outcome` instead — this method delegates to it and
        discards the second value.
        """
        if input_type is not None and _accepts_input_type(self.embed_with_outcome):
            result, _ = await self.embed_with_outcome(texts, input_type=input_type)
        else:
            result, _ = await self.embed_with_outcome(texts)
        return result

    async def capabilities(self) -> BackendIdentity | None:
        """What the backend is, for deciding whether stored vectors still compare.

        Returns None when that is not known: no backend, a mode with no such route,
        a server that predates the report, or a failed request. None means unknown
        and must never be read as "unchanged".
        :meth:`capabilities_with_outcome` says which case it was.
        """
        result, _ = await self.capabilities_with_outcome()
        return result

    async def capabilities_with_outcome(self) -> tuple["BackendIdentity | None", EmbedOutcome]:
        """:meth:`capabilities`, plus what happened.

        The report comes from the server's ``/capabilities`` route, next to
        ``/embed`` on the same host; only ``mode=http`` has one. Over HTTP the
        request carries texts and the server picks the model, so the name never
        crosses the wire and a caller that falls back to its own configuration
        reads two different models as one. In ``api`` mode there is nothing to ask:
        the model this client sends is the model that answered.

        Deliberately not cached. The answer changes when the backend is redeployed
        under the same URL, and a remembered one would describe a process that has
        since gone — which is the state this call exists to detect.
        """
        if self.mode != "http" or not self._client:
            unsupported = self.mode != "none" and self._client
            error = f"mode={self.mode} has no capability report" if unsupported else None
            return None, EmbedOutcome(attempted=False, ok=False, error=error)
        url = _capabilities_url(self._http_url)
        if url is None:
            return None, EmbedOutcome(
                attempted=False,
                ok=False,
                error=f"mode=http / {_safe_endpoint(self._http_url)} does not end in /embed, "
                "so the capability route cannot be derived from it",
            )
        try:
            response = await self._client.get(url)
            response.raise_for_status()
            return _validate_identity(self._parse_within_budget(response)), EmbedOutcome(
                attempted=True, ok=True
            )
        except _REQUEST_FAILURES as e:
            safe = _safe_endpoint(url)
            # Either configured form of the URL can appear in the exception text, and
            # both carry the same userinfo and query string -- and so does httpx's own
            # normalised spelling of it, which redact_urls cleans as well.
            detail = redact_urls(str(e), url, self._http_url)
            hint = ""
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:
                hint = " (the server predates the capability report)"
            evidence = f"mode=http / GET {safe} failed: {type(e).__name__}: {detail}{hint}"
            logger.warning("Capability request failed: %s", evidence)
            return None, EmbedOutcome(attempted=True, ok=False, error=evidence)

    async def count_tokens(
        self, texts: list[str], *, input_type: str | None = None
    ) -> list[TokenInfo] | None:
        """How much of each text the backend's embedding window covers.

        Returns one :class:`TokenInfo` per text, or ``None`` when that is not known:
        no backend, a backend that cannot see its own tokens, a backend that predates
        the report, or a failed request. ``None`` means unknown and must never be read
        as "the text fits". :meth:`count_tokens_with_outcome` says which case it was.
        """
        result, _ = await self.count_tokens_with_outcome(texts, input_type=input_type)
        return result

    async def count_tokens_with_outcome(
        self, texts: list[str], *, input_type: str | None = None
    ) -> tuple[list[TokenInfo] | None, EmbedOutcome]:
        """:meth:`count_tokens`, plus what happened.

        ``ok`` is true only when a report came back. The report comes from the
        server's ``/count_tokens`` route, next to ``/embed`` on the same host; only
        ``mode=http`` has one. It runs no model, so a caller can ask before deciding
        how to store a long text without paying for an embedding.
        """
        if input_type is not None and input_type not in ("query", "document"):
            raise ValueError(f"unsupported input_type: {input_type!r}")
        if self.mode != "http" or not self._client:
            unsupported = self.mode != "none" and self._client
            error = f"mode={self.mode} has no token report" if unsupported else None
            return None, EmbedOutcome(attempted=False, ok=False, error=error)
        url = _count_tokens_url(self._http_url)
        if url is None:
            return None, EmbedOutcome(
                attempted=False,
                ok=False,
                error=f"mode=http / {_safe_endpoint(self._http_url)} does not end in /embed, "
                "so the token report route cannot be derived from it",
            )
        prefix = ""
        if input_type == "query":
            prefix = self._query_prefix
        elif input_type == "document":
            prefix = self._document_prefix
        prepared = [prefix + t for t in texts] if prefix else texts
        payload: dict[str, object] = {"texts": prepared}
        if self._send_input_type and input_type is not None:
            payload["input_type"] = input_type
        try:
            response = await self._client.post(url, json=payload)
            response.raise_for_status()
            data = self._parse_within_budget(response)
            if not isinstance(data, dict):
                raise EmbeddingResponseError(
                    f"token report is {_describe(data)}, expected an object"
                )
            raw = data.get("token_info")
            if raw is None:
                return None, EmbedOutcome(
                    attempted=True,
                    ok=False,
                    error=(
                        f"mode=http / POST {_safe_endpoint(url)} reports that its provider "
                        "cannot see its tokens"
                    ),
                )
            validated = _validate_token_info(raw, prepared)
            if prefix:
                plen = len(prefix)
                validated = [
                    TokenInfo(
                        count=ti.count,
                        window=ti.window,
                        truncated=ti.truncated,
                        window_end_char=max(0, ti.window_end_char - plen),
                    )
                    for ti in validated
                ]
            return validated, EmbedOutcome(attempted=True, ok=True)
        except _REQUEST_FAILURES as e:
            safe = _safe_endpoint(url)
            # Either configured form of the URL can appear in the exception text, and
            # both carry the same userinfo and query string -- and so does httpx's own
            # normalised spelling of it, which redact_urls cleans as well. The log gets
            # the cleaned line too: httpx puts the request URL in its own message.
            detail = redact_urls(str(e), url, self._http_url)
            hint = ""
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:
                hint = " (the server predates the token report)"
            evidence = f"mode=http / POST {safe} failed: {type(e).__name__}: {detail}{hint}"
            logger.warning("Token count request failed: %s", evidence)
            return None, EmbedOutcome(attempted=True, ok=False, error=evidence)

    async def embed_with_outcome(
        self, texts: list[str], *, input_type: str | None = None
    ) -> tuple[list[list[float]] | None, EmbedOutcome]:
        """:meth:`embed`, plus what happened — see :class:`EmbedOutcome`.

        The outcome describes *this* call and is returned to *this* caller rather
        than stored on the client, so concurrent embeds cannot read each other's
        result, and a caller never has to re-issue a request to find out why the
        first one failed.
        """
        if input_type is not None and _accepts_input_type(self._embed):
            result, outcome = await self._embed(texts, input_type=input_type)
        else:
            result, outcome = await self._embed(texts)
        if outcome.attempted:
            self.last_outcome = outcome
        return result, outcome

    async def _embed(
        self, texts: list[str], *, input_type: str | None = None
    ) -> tuple[list[list[float]] | None, EmbedOutcome]:
        if input_type is not None and input_type not in ("query", "document"):
            raise ValueError(f"unsupported input_type: {input_type!r}")
        if self.mode == "none" or not self._client:
            return None, EmbedOutcome(attempted=False, ok=False)

        # Single-text cache path (scoped by effective input_type)
        if len(texts) == 1:
            cached = self._cache_get(texts[0], input_type)
            if cached is not None:
                self.cache_hits += 1
                return [cached], EmbedOutcome(attempted=False, ok=True)
            self.cache_misses += 1

        prepared = self._apply_input_type(texts, input_type)
        try:
            if self.mode == "http":
                result = await self._embed_via_http(prepared, input_type=input_type)
            elif self.mode == "api":
                result = await self._embed_via_api(prepared)
            else:
                logger.warning("Unknown embedding mode: %s", self.mode)
                return None, EmbedOutcome(
                    attempted=False,
                    ok=False,
                    error=f"mode={self.mode} is not a supported embedding mode",
                )
        except _REQUEST_FAILURES as e:
            # bug-425: build the evidence first and log that, rather than logging the
            # exception and sanitising only the value handed back. httpx puts the
            # request URL inside its own message, so an endpoint configured with
            # credentials in the userinfo or the query string reached the log verbatim
            # while the returned error was already clean -- the sanitiser existed and
            # this one line went around it.
            evidence = self._failure_evidence(e)
            logger.warning("Embedding request failed: %s", evidence)
            return None, EmbedOutcome(attempted=True, ok=False, error=evidence)

        if not result:
            # A 2xx that carried no usable embeddings. Reported as a failure because
            # that is what it is for the caller, and because a health check that
            # re-probed the endpoint would see the same 2xx and call it healthy.
            #
            # `result` is returned unchanged rather than normalized to None: an empty
            # `embeddings` list used to reach the caller as `[]` and a missing key as
            # `None`, and both are falsy, so no caller can distinguish them — but
            # substituting one for the other would still be a behaviour change, and
            # this method's whole claim is that it makes none.
            return result, EmbedOutcome(
                attempted=True,
                ok=False,
                error=(
                    f"mode={self.mode} / POST {_safe_endpoint(self._endpoint())} "
                    f"returned no embeddings"
                ),
            )

        # Cache single-text results
        if len(texts) == 1 and len(result) == 1:
            self._cache_put(texts[0], result[0], input_type)

        return result, EmbedOutcome(attempted=True, ok=True)

    # ------------------------------------------------------------------
    # Response boundary
    #
    # The backend is outside this process's authentication boundary, so its
    # response is validated in a fixed order before any of it reaches a caller:
    # byte budget, then parse, then shape, then batch cardinality, then
    # dimension, then finite numbers, then dimension consistency. The order
    # matters — each step is what makes the next one safe to attempt.
    # ------------------------------------------------------------------

    def _parse_within_budget(self, response) -> object:
        """Steps 1-2: refuse an oversized body, then parse it.

        The declared length is checked first, so a backend that announces a huge
        body is refused on its own word. The received length is checked too, since
        a declaration can be absent or false.

        Known limit: httpx has already buffered the body by the time this runs, so
        this bounds what gets *parsed* (where a JSON document becomes a much larger
        Python object graph), not what gets *received*. Bounding the receive side
        means streaming the response, which changes the request path; it is not
        done here.
        """
        limit = self._max_response_bytes
        if limit <= 0:
            return _decode_json(response)

        declared = None
        headers = getattr(response, "headers", None)
        if headers is not None:
            try:
                raw_declared = headers.get("Content-Length")
            except AttributeError:
                raw_declared = None
            if raw_declared is not None:
                try:
                    declared = int(raw_declared)
                except (TypeError, ValueError):
                    declared = None
        if declared is not None and declared > limit:
            raise EmbeddingResponseError(
                f"embedding response declares {declared} bytes, over the {limit}-byte budget"
            )

        body = getattr(response, "content", None)
        if isinstance(body, (bytes, bytearray)) and len(body) > limit:
            raise EmbeddingResponseError(
                f"embedding response is {len(body)} bytes, over the {limit}-byte budget"
            )

        return _decode_json(response)

    def _validate_batch(self, raw: object, expected_count: int) -> list[list[float]]:
        """Steps 3-7: shape, cardinality, dimension, finite numbers, consistency.

        Returns the vectors as plain lists of floats. Raises
        :class:`EmbeddingResponseError` — a ``ValueError`` — for anything a caller
        must not store.

        An empty batch is not a rejection: it is the "a 2xx carried no embeddings"
        case that ``embed_with_outcome`` already reports as a failure with its own
        wording, and re-reporting it here would change which message a user reads.
        """
        if raw is None or raw == []:
            return raw  # type: ignore[return-value]

        if not isinstance(raw, list):
            raise EmbeddingResponseError(
                f"embedding response is {_describe(raw)}, expected a list of vectors"
            )

        if len(raw) > self._max_batch_size > 0:
            raise EmbeddingResponseError(
                f"embedding response carries {len(raw)} vectors, over the "
                f"{self._max_batch_size}-vector cap"
            )

        # One vector per input text. A short list is the dangerous case: zip() pairs
        # it silently against the inputs, so the wrong text keeps the wrong vector.
        if expected_count and len(raw) != expected_count:
            raise EmbeddingResponseError(
                f"embedding response carries {len(raw)} vectors for {expected_count} texts"
            )

        validated: list[list[float]] = []
        for position, vector in enumerate(raw):
            validated.append(self._validate_vector(vector, position))

        return validated

    def _validate_vector(self, vector: object, position: int) -> list[float]:
        """One vector: shape, width, and every element finite and numeric."""
        if not isinstance(vector, list):
            raise EmbeddingResponseError(
                f"embedding {position} is {_describe(vector)}, expected a list of numbers"
            )

        width = len(vector)
        if width == 0:
            raise EmbeddingResponseError(f"embedding {position} is empty")
        if width > self._max_dimension > 0:
            raise EmbeddingResponseError(
                f"embedding {position} has {width} dimensions, over the "
                f"{self._max_dimension}-dimension cap"
            )

        expected = self._expected_dimension
        if expected and width != expected:
            raise EmbeddingResponseError(
                f"embedding {position} has {width} dimensions, expected {expected}"
            )

        out: list[float] = []
        for index, value in enumerate(vector):
            # bool is a subclass of int, so JSON `true` would pass a bare numeric
            # check and pack as 1.0. Refuse it as the non-number it is.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise EmbeddingResponseError(
                    f"embedding {position}[{index}] is {_describe(value)}, expected a number"
                )
            # JSON has no integer ceiling, so a body may carry an int with more
            # digits than float64 can hold. `float()` answers that with
            # OverflowError, an ArithmeticError, which is not in the failure
            # boundary's except tuple and so escaped it — the caller's store path
            # aborted instead of storing the row without a vector. The verdict is
            # the same one a non-finite element gets: not a usable number.
            try:
                number = float(value)
            except OverflowError:
                raise EmbeddingResponseError(
                    f"embedding {position}[{index}] does not fit in float64"
                ) from None
            if not math.isfinite(number):
                raise EmbeddingResponseError(f"embedding {position}[{index}] is not finite")
            # Finite in float64 is not enough: these are stored as float32, where
            # 1e300 becomes inf. `pack_embedding` is the packer that will run, so
            # ask it rather than a constant — and it raises OverflowError, which is
            # not a ValueError and would otherwise escape every caller's except.
            try:
                struct.pack("<f", number)
            except OverflowError:
                raise EmbeddingResponseError(
                    f"embedding {position}[{index}] does not fit in float32"
                ) from None
            out.append(number)

        # Learn the width from the first response this client accepts, so a backend
        # that changes model mid-process is refused rather than mixing two widths
        # into one store.
        if not self._expected_dimension:
            self._expected_dimension = width

        return out

    def _endpoint(self) -> str:
        """The URL this client posts to under its current mode."""
        return self._api_url if self.mode == "api" else self._http_url

    def _failure_evidence(self, exc: Exception) -> str:
        """One safe line naming the mode, the endpoint and the failure.

        The exception text is included because it is what distinguishes a refused
        connection from a timeout from a 500, which is the whole value of the
        evidence. Every URL inside it is stripped of userinfo and query first
        (:func:`redact_urls`), whatever spelling httpx rendered it in, so a credential
        embedded in a configured URL does not re-enter through the message.
        """
        raw = self._endpoint()
        safe = _safe_endpoint(raw)
        detail = redact_urls(str(exc), raw)
        return f"mode={self.mode} / POST {safe} failed: {type(exc).__name__}: {detail}"

    async def _embed_via_http(
        self, texts: list[str], *, input_type: str | None = None
    ) -> list[list[float]] | None:
        """Call the embedding server's HTTP endpoint."""
        payload: dict[str, object] = {"texts": texts}
        if self._send_input_type and input_type is not None:
            payload["input_type"] = input_type
        response = await self._client.post(
            self._http_url,
            json=payload,
        )
        response.raise_for_status()
        data = self._parse_within_budget(response)
        if not isinstance(data, dict):
            raise EmbeddingResponseError(
                f"embedding response is {_describe(data)}, expected an object"
            )
        return self._validate_batch(data.get("embeddings"), len(texts))

    async def _embed_via_api(self, texts: list[str]) -> list[list[float]] | None:
        """Call OpenAI-compatible embedding API directly."""
        import numpy as np

        response = await self._client.post(
            self._api_url,
            headers={
                "Authorization": _bearer(self._api_key),
                "Content-Type": "application/json",
            },
            json={"model": self._model, "input": texts},
        )
        response.raise_for_status()
        data = self._parse_within_budget(response)
        if not isinstance(data, dict):
            raise EmbeddingResponseError(
                f"embedding response is {_describe(data)}, expected an object"
            )
        items = data["data"]
        if not isinstance(items, list):
            raise EmbeddingResponseError(
                f"embedding response `data` is {_describe(items)}, expected a list"
            )
        # Each item carries `index`, documented as its position in the input list;
        # arrival order is not promised. Appending in arrival order therefore hands
        # one text another text's vector whenever a backend answers out of order,
        # and nothing downstream can see it: the count still matches, every vector
        # is still well-formed, and the wrong vector is stored and searched for that
        # text with no signal. Place by the index instead, and refuse a response
        # whose indices are not exactly 0..n-1 — without them the correspondence
        # cannot be established at all, and guessing it is what caused this.
        raw: list[object] = [None] * len(items)
        claimed: set[int] = set()
        for position, item in enumerate(items):
            if not isinstance(item, dict):
                raise EmbeddingResponseError(
                    f"embedding {position} is {_describe(item)}, expected an object"
                )
            slot = item.get("index")
            # bool is an int subclass, so JSON `true` would otherwise index slot 1.
            if isinstance(slot, bool) or not isinstance(slot, int):
                raise EmbeddingResponseError(
                    f"embedding {position} has index {_describe(slot)}, expected an integer"
                )
            if not 0 <= slot < len(items) or slot in claimed:
                raise EmbeddingResponseError(
                    f"embedding indices are not exactly 0..{len(items) - 1}: "
                    f"item at position {position} carries index {slot}"
                )
            claimed.add(slot)
            raw[slot] = item["embedding"]
        # Every index is unique and inside the range, and there are as many items as
        # slots, so no slot is left unfilled and no `None` reaches the validator.
        embeddings = self._validate_batch(raw, len(texts))

        # L2-normalize for consistent cosine similarity via dot product. Every
        # element is already known to be a finite number, so the norm cannot come
        # back as NaN and quietly turn a whole vector into NaN by division.
        result = []
        for emb in embeddings:
            vec = np.array(emb, dtype=np.float32)
            norm = np.linalg.norm(vec)
            if norm > 1e-9:
                vec = vec / norm
            result.append(vec.tolist())

        return result

    @staticmethod
    def pack_embedding(embedding: list[float]) -> bytes:
        """Pack a float list into a BLOB (little-endian float32)."""
        return struct.pack(f"<{len(embedding)}f", *embedding)

    @staticmethod
    def unpack_embedding(blob: bytes) -> list[float]:
        """Unpack a BLOB into a float list."""
        n = len(blob) // 4
        return list(struct.unpack(f"<{n}f", blob))


def _accepts_input_type(fn) -> bool:
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    p = params.get("input_type")
    if p is not None and p.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    ):
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


async def call_embed(client, texts: list[str], *, input_type: str | None = None):
    """Invoke ``client.embed`` with ``input_type`` when supported, else 1-arg fallback."""
    fn = client.embed
    if input_type is not None and _accepts_input_type(fn):
        return await fn(texts, input_type=input_type)
    return await fn(texts)


async def call_embed_with_outcome(client, texts: list[str], *, input_type: str | None = None):
    """Invoke ``client.embed_with_outcome`` with ``input_type`` when supported, else 1-arg fallback."""
    fn = client.embed_with_outcome
    if input_type is not None and _accepts_input_type(fn):
        return await fn(texts, input_type=input_type)
    return await fn(texts)


async def call_count_tokens(client, texts: list[str], *, input_type: str | None = None):
    """Invoke ``client.count_tokens`` with ``input_type`` when supported, else 1-arg fallback."""
    fn = client.count_tokens
    if input_type is not None and _accepts_input_type(fn):
        return await fn(texts, input_type=input_type)
    return await fn(texts)
