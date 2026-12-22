"""Dependency-free OTLP/HTTP tracing: request, model-call and tool spans.

WHY hand-rolled: the OpenTelemetry SDK is NOT a dependency of this gateway and
must not become one (the fleet builds images without network access, and the
SDK drags a large transitive tree for what this deployment actually needs — a
server span per HTTP request plus generation/tool spans, exported as
OTLP/HTTP JSON). The wire format is
therefore built HERE, on top of the httpx2 client the gateway already ships.
The constraints that shaped it:

1. OFF MEANS FREE. `settings.otel_enabled` defaults to False; when it is off
   `enabled()` is one attribute read, `start_span()` returns a shared
   NoopSpan singleton, and the ASGI middleware is a straight pass-through —
   no span object, no attribute dict, no task, no HTTP client construction.

2. FIRE AND FORGET. `Span.end()` never awaits and never raises: the export is
   an `asyncio.create_task` POST with a short timeout, and EVERY exception is
   swallowed to debug. A collector that is down, slow or misconfigured must
   never add latency to (or fail) a gateway request — observability does not
   get to spend the request path's error budget. `flush()` is the shutdown
   and test drain for the in-flight exports.

3. SAMPLING IS PER-TRACE AND DETERMINISTIC. The decision is
   `sha256(trace_id) < ratio * 2**64`, so the SAME trace id always makes the
   same decision: a child span created with its parent's trace id can never be
   sampled differently from its parent, which is what keeps a partial trace
   coherent instead of a random subset of hops.

4. NO SECRETS, NO HIGH CARDINALITY. Callers pass explicit attributes; the
   app-level span carries method, PATH (never the query string — a query can
   hold an API key, a prompt, or a token) and status/duration only. The
   exporter adds nothing beyond `service.name`.

The wire shape is the OTLP/HTTP JSON protobuf mapping — one resourceSpans
entry per span (one POST per span, which keeps the exporter stateless and is
fine at this span volume):

    POST {otel_endpoint}/v1/traces
    {"resourceSpans":[{"resource":{"attributes":[{"key":"service.name",
      "value":{"stringValue":NAME}}]},"scopeSpans":[{"scope":{"name":
      "pcai_llm"},"spans":[{"traceId":32hex,"spanId":16hex,...}]}]}]}
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from typing import Any, NamedTuple
from urllib.parse import urlparse

from ..config import settings
from . import metrics

log = logging.getLogger(__name__)

# OTLP/HTTP JSON conventions (opentelemetry-proto): span kind 2 = SERVER,
# status code 1 = OK, 2 = ERROR, 0 = UNSET.
_SPAN_KIND_SERVER = 2
_STATUS_OK = 1
_STATUS_ERROR = 2

_TRACES_PATH = "/v1/traces"
_SCOPE_NAME = "pcai_llm"

# Export budget: a collector is in-cluster, so 2s is generous. It bounds the
# background task, NOT the request — nothing waits on it.
_HTTP_TIMEOUT_S = 2.0

# Attribute values are strings on the wire (stringValue). Cap the length so one
# pathological attribute cannot turn into a multi-megabyte POST.
_ATTR_VALUE_LIMIT = 1024

# One shared AsyncClient (connection reuse across exports). Lazily created so
# the disabled path never even imports httpx2.
_CLIENT: Any = None

# Strong references to in-flight export tasks: asyncio only holds a WEAK
# reference to a task, so a fire-and-forget task can be garbage-collected
# mid-flight ("Task was destroyed but it is pending") without this set.
_PENDING: set[asyncio.Task[None]] = set()

# Hard cap on in-flight export tasks (audit P2-14). At sampleRatio 1.0 a turn
# emits 10-40 spans, each its own task + HTTP POST; if the collector is slow or
# down every task hangs for up to _HTTP_TIMEOUT_S, so an uncapped _PENDING grew
# without bound. At the cap a span is DROPPED and counted (no task, no POST) —
# observability must never become an unbounded memory leak on the request path.
_PENDING_MAX = 2048


# ---------------------------------------------------------------------------
# gates
# ---------------------------------------------------------------------------


def enabled() -> bool:
    """True when tracing is switched on.

    Deliberately a LIVE read of settings (not a value cached at import): the
    flag is a deployment knob, and tests flip it after import. One attribute
    read is the whole cost of the disabled path.
    """
    return bool(settings.otel_enabled)


def should_sample(trace_id: str, ratio: float | None = None) -> bool:
    """Deterministic per-trace sampling decision.

    Hash-based, so the decision depends ONLY on the trace id (plus the ratio):
    repeated calls with the same trace id always agree, which is what makes a
    child span inherit its parent's sampling without any propagation state.
    ratio is clamped by comparison, not arithmetic: <= 0 drops everything,
    >= 1 keeps everything.
    """
    if ratio is None:
        ratio = settings.otel_sample_ratio
    if ratio >= 1.0:
        return True
    if ratio <= 0.0:
        return False
    digest = hashlib.sha256(trace_id.encode("utf-8", "replace")).digest()
    return int.from_bytes(digest[:8], "big") < ratio * float(1 << 64)


def new_trace_id() -> str:
    """A W3C-shaped trace id: 16 random bytes, 32 lowercase hex chars."""
    return secrets.token_hex(16)


def new_span_id() -> str:
    """A W3C-shaped span id: 8 random bytes, 16 lowercase hex chars."""
    return secrets.token_hex(8)


# ---------------------------------------------------------------------------
# W3C trace context — the cross-layer join (C3, 2026-11-24)
# ---------------------------------------------------------------------------
#
# WHY this exists: every span in this module nests correctly INSIDE the
# gateway, but a trace stopped dead at the process boundary. A harness calling
# the gateway, the gateway calling one of OUR MCP servers, and the MCP server's
# own work were three unrelated traces in the backend, so "what did this user
# turn actually do, end to end" could not be answered from one view. This
# carries the W3C Trace Context across both hops:
#
#     harness --traceparent--> gateway --traceparent--> MCP server
#
# The header is the W3C format (REC trace-context-1): four dash-separated
# fields, version "-" trace-id "-" parent-id "-" flags, with a 32-hex
# LOWERCASE trace id, a 16-hex parent id, and 2 hex flags whose low bit is the
# sampled flag.
#
# WHAT IS DELIBERATELY STRICT ON THE INBOUND SIDE: an all-zero trace id or
# parent id is invalid by the spec (and is what a broken client sends instead
# of omitting the header); version ff is reserved and invalid; and a version-00
# header carrying EXTRA fields is invalid. Accepting any of those would let a
# malformed header choose our trace id. A FUTURE version (01..fe) is accepted
# on its known prefix — that is what the spec asks of a receiver — and the
# fields after it are ignored.
#
# SAMPLING STAYS OURS: an adopted trace id goes through should_sample() like
# any other, so a caller cannot force us to export by claiming sampled=1. When
# our ratio drops the trace we export nothing AND propagate nothing — a
# sampled-out hop is silent by design (constraint 3 at the top of this module).

# Version, trace id, parent id, flags, and (for future versions) the rest.
_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})((?:-[0-9a-f]+)*)$")
_ZERO_TRACE_ID = "0" * 32
_ZERO_SPAN_ID = "0" * 16
_TRACEPARENT_SAMPLED = 0x01


class TraceContext(NamedTuple):
    """One hop's W3C context: the trace it belongs to, the span that is the
    PARENT of the next hop, and whether that trace is sampled."""

    trace_id: str
    span_id: str
    sampled: bool


def parse_traceparent(value: str | None) -> TraceContext | None:
    """Parse an inbound traceparent header. PURE, never raises.

    None means "no usable inbound context" — absent, malformed, or carrying an
    invalid all-zero id. The caller then behaves exactly as it did before this
    feature existed, which is the only safe default for a propagation header.
    """
    if not value:
        return None
    match = _TRACEPARENT_RE.match(value.strip().lower())
    if not match:
        return None
    version, trace_id, span_id, flags, extra = match.groups()
    if version == "ff":  # the spec reserves ff as invalid
        return None
    if version == "00" and extra:  # a v00 header is exactly four fields
        return None
    if trace_id == _ZERO_TRACE_ID or span_id == _ZERO_SPAN_ID:
        return None
    try:
        sampled = bool(int(flags, 16) & _TRACEPARENT_SAMPLED)
    except ValueError:  # pragma: no cover - the regex already fixed 2 hex chars
        return None
    return TraceContext(trace_id, span_id, sampled)


def format_traceparent(trace_id: str, span_id: str, *, sampled: bool = True) -> str:
    """The outbound header value for one hop. PURE."""
    return f"00-{trace_id}-{span_id}-{'01' if sampled else '00'}"


# The in-flight request's context. A ContextVar, NOT a module attribute: the
# value is per-request and per-task, and a global would let two concurrent
# requests read each other's trace id — exactly the corruption a propagation
# feature must not introduce.
_current_context: ContextVar[TraceContext | None] = ContextVar("otel_trace_context", default=None)


def current_context() -> TraceContext | None:
    """The in-flight request's context, or None. Never raises."""
    return _current_context.get()


def set_context(context: TraceContext | None) -> Any:
    """Publish the in-flight context; returns the token reset_context needs."""
    return _current_context.set(context)


def reset_context(token: Any) -> None:
    """Undo set_context. Never raises — this runs in a finally block."""
    try:
        _current_context.reset(token)
    except (ValueError, RuntimeError):  # pragma: no cover - a foreign token
        _current_context.set(None)


def context_of(span: Span) -> TraceContext | None:
    """The context a live span represents, or None for the Noop stand-in.

    Read defensively with getattr: NoopSpan deliberately sets NO attributes
    (its __init__ is empty so the disabled path allocates nothing), so assuming
    a Span shape here would raise on every request in the default deployment.
    """
    trace_id = getattr(span, "trace_id", None)
    span_id = getattr(span, "span_id", None)
    if not trace_id or not span_id:
        return None
    return TraceContext(str(trace_id), str(span_id), True)


def inbound_trace_context(raw_headers: Iterable[tuple[bytes, bytes]]) -> TraceContext | None:
    """The inbound context from raw ASGI headers, or None. Never raises.

    ASGI header names are lowercase bytes. The value is decoded latin-1 so one
    stray non-ASCII byte yields an unusable header rather than a
    UnicodeDecodeError on the request path.
    """
    try:
        for name, value in raw_headers:
            if name.lower() == b"traceparent":
                return parse_traceparent(value.decode("latin-1"))
    except Exception:  # pragma: no cover - a malformed header container
        return None
    return None


def with_traceparent(headers: Mapping[str, str]) -> dict[str, str]:
    """`headers` plus this request's traceparent. PURE.

    An EXPLICIT traceparent already in `headers` WINS: a caller that set one
    means to continue ITS trace, and overwriting it would be the propagation
    bug this function exists to avoid. Returns a new dict — never mutates the
    caller's, which is a shared auth-header dict at the MCP call sites.
    """
    out = dict(headers)
    context = _current_context.get()
    if context is None:
        return out
    if any(name.lower() == "traceparent" for name in out):
        return out
    out["traceparent"] = format_traceparent(context.trace_id, context.span_id, sampled=context.sampled)
    return out


# ---------------------------------------------------------------------------
# spans
# ---------------------------------------------------------------------------


class Span:
    """A live span. Created by start_span(); ALWAYS closed with end().

    end() is idempotent and never raises: the first call builds the OTLP
    payload and schedules the POST, later calls are no-ops. Attributes given at
    start are merged with the ones given at end (end wins), because status and
    duration are only known when the work finishes.
    """

    __slots__ = (
        "attributes",
        "ended",
        "name",
        "parent_span_id",
        "span_id",
        "start_ns",
        "trace_id",
    )

    def __init__(
        self,
        name: str,
        trace_id: str,
        span_id: str,
        start_ns: int,
        attributes: Mapping[str, Any] | None = None,
        parent_span_id: str | None = None,
    ) -> None:
        self.name = name
        self.trace_id = trace_id
        self.span_id = span_id
        self.start_ns = start_ns
        self.attributes: dict[str, Any] = dict(attributes or {})
        self.parent_span_id = parent_span_id
        self.ended = False

    def end(self, extra_attrs: Mapping[str, Any] | None = None, *, error: bool = False) -> None:
        """Close the span and schedule the export. Never raises, never awaits."""
        if self.ended:
            return
        self.ended = True
        attrs = dict(self.attributes)
        if extra_attrs:
            attrs.update(extra_attrs)
        payload = _payload(
            name=self.name,
            trace_id=self.trace_id,
            span_id=self.span_id,
            start_ns=self.start_ns,
            end_ns=time.time_ns(),
            attributes=attrs,
            error=error,
            parent_span_id=self.parent_span_id,
        )
        try:
            _submit(payload)
        except Exception:  # a span must never break the caller's finally block
            log.debug("tracing: could not schedule span export", exc_info=True)


class NoopSpan(Span):
    """The disabled / unsampled stand-in: a shared singleton that records nothing.

    Subclasses Span so call sites type-check against one return type while the
    disabled path allocates exactly zero objects.
    """

    __slots__ = ()

    def __init__(self) -> None:
        pass

    def end(self, extra_attrs: Mapping[str, Any] | None = None, *, error: bool = False) -> None:
        return None


_NOOP = NoopSpan()


def start_span(
    name: str,
    attributes: Mapping[str, Any] | None = None,
    *,
    trace_id: str | None = None,
    parent_span_id: str | None = None,
    start_ns: int | None = None,
) -> Span:
    """Start a span, or return the shared NoopSpan when tracing is off/unsampled.

    trace_id is optional: pass a parent span's trace id to make this a CHILD of
    the same trace (and inherit the parent's deterministic sampling decision).
    parent_span_id records the parent so the backend can NEST the child under
    it; it does not influence sampling — the trace id decides that.
    """
    if not settings.otel_enabled:
        return _NOOP
    tid = trace_id or new_trace_id()
    if not should_sample(tid):
        return _NOOP
    return Span(
        name,
        tid,
        new_span_id(),
        start_ns if start_ns is not None else time.time_ns(),
        attributes,
        parent_span_id=parent_span_id,
    )


# ---------------------------------------------------------------------------
# OTLP/HTTP JSON exporter
# ---------------------------------------------------------------------------


def _attr_value(value: Any) -> dict[str, Any]:
    """Map one attribute value to its OTLP/JSON value object.

    Numeric attributes go on the wire as NUMBERS, not strings: Langfuse reads
    token counts from `intValue` and files a stringified count into its
    metadata catch-all instead of the usage column. bool is tested BEFORE int
    because bool is a subclass of int in Python. Everything else stays
    stringValue — the shape this exporter has always emitted, so existing
    collectors see no change.
    """
    if isinstance(value, bool):
        return {"stringValue": "true" if value else "false"}
    if isinstance(value, int):
        # OTLP/JSON encodes int64 as a string.
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)[:_ATTR_VALUE_LIMIT]}


def _payload(
    *,
    name: str,
    trace_id: str,
    span_id: str,
    start_ns: int,
    end_ns: int,
    attributes: Mapping[str, Any],
    error: bool,
    parent_span_id: str | None = None,
) -> dict[str, Any]:
    """The documented OTLP/HTTP JSON body for ONE span.

    parentSpanId is omitted (not null) when absent: an absent parent makes the
    span the root of its trace, and an explicit null is not valid OTLP.
    """
    span: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "kind": _SPAN_KIND_SERVER,
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": [{"key": str(key), "value": _attr_value(value)} for key, value in attributes.items()],
        "status": {"code": _STATUS_ERROR if error else _STATUS_OK},
    }
    if parent_span_id:
        span["parentSpanId"] = parent_span_id
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": str(settings.otel_service_name)}}]
                },
                "scopeSpans": [{"scope": {"name": _SCOPE_NAME}, "spans": [span]}],
            }
        ]
    }


def _get_client() -> Any:
    """The shared exporter client (created on first export, never when off).

    Built through routing.router.upstream_client, NOT httpx2.AsyncClient: the
    L-1 rule (audit 2026-10-29) is that every client talking to an in-cluster
    service pins trust_env=False, so ambient HTTP_PROXY/NO_PROXY can neither
    reroute span exports through a host the gateway does not control nor crash
    construction (a bracketed-IPv6 NO_PROXY raises inside AsyncClient.__init__).
    tests/test_trust_env.py enforces the single-factory rule repo-wide.
    """
    global _CLIENT
    if _CLIENT is None:
        import httpx2

        from ..routing.router import upstream_client

        _CLIENT = upstream_client(timeout=httpx2.Timeout(_HTTP_TIMEOUT_S))
    return _CLIENT


def _traces_url() -> str:
    """{otel_endpoint}/v1/traces, tolerating a trailing slash in the config."""
    return settings.otel_endpoint.rstrip("/") + _TRACES_PATH


def _submit(payload: dict[str, Any]) -> None:
    """Schedule one export as a background task (no-op without a running loop).

    get_running_loop() BEFORE building the coroutine: create_task() would
    otherwise leave an un-awaited coroutine behind on the no-loop path (a
    RuntimeWarning whenever a span is closed outside a loop, e.g. at
    interpreter shutdown).
    """
    if len(_PENDING) >= _PENDING_MAX:
        # Backpressure (audit P2-14): drop the span and make it countable.
        # Never blocks or awaits: a slow collector must not grow _PENDING or
        # add latency to the request that produced the span.
        metrics.observe_trace_span_dropped("pending_full")
        log.debug("tracing: export backlog full (%d in flight); dropping span", _PENDING_MAX)
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # no running loop (sync context, interpreter shutdown)
        metrics.observe_trace_span_dropped("no_loop")
        log.debug("tracing: no running event loop; dropping span")
        return
    task = loop.create_task(_export(payload))
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)


def _export_headers() -> dict[str, str]:
    """Request headers for the OTLP POST: content-type plus configured extras.

    settings.otel_headers follows the OpenTelemetry convention — a
    comma-separated list of Key=Value pairs, the same shape as
    OTEL_EXPORTER_OTLP_HEADERS, e.g.

        Authorization=Basic <base64>,x-langfuse-ingestion-version=4

    Parsed here rather than stored as a dict so the deployment knob stays a
    single env var. An empty setting returns content-type alone, which is
    exactly today's behaviour.
    """
    headers = {"content-type": "application/json"}
    for pair in (settings.otel_headers or "").split(","):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        key, _, value = pair.partition("=")
        key = key.strip()
        if key:
            headers[key] = value.strip()
    return headers


async def _export(payload: dict[str, Any]) -> None:
    """POST one OTLP/JSON batch. EVERY failure is swallowed to debug.

    This runs detached from the request that produced the span, so there is no
    caller to raise to — and no caller that should care: a dropped span is a
    missing data point, never a failed request.
    """
    url = _traces_url()
    try:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        client = _get_client()
        await client.post(
            url,
            content=body,
            headers=_export_headers(),
            timeout=_HTTP_TIMEOUT_S,
        )
    except Exception:
        # host:port, never the resolved URL (audit P3, 2026-11-10): an
        # otel_endpoint can embed basic-auth credentials
        # (http://user:secret@collector:4318) and a log line must never
        # carry them. urlparse().netloc still CONTAINS the userinfo, so the
        # hostname is re-derived from the parsed parts.
        parsed = urlparse(url)
        safe_host = parsed.hostname or ""
        if parsed.port:
            safe_host = f"{safe_host}:{parsed.port}"
        log.debug("tracing: OTLP export to %s failed", safe_host, exc_info=True)


async def flush(timeout: float = _HTTP_TIMEOUT_S + 1.0) -> None:
    """Await in-flight exports (shutdown + tests). Never raises, never hangs."""
    pending = [task for task in _PENDING if not task.done()]
    if not pending:
        return
    try:
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout)
    except TimeoutError:
        log.debug("tracing: %d span export(s) still in flight at flush timeout", len(pending))
    except Exception:  # pragma: no cover - a drain must never break shutdown
        log.debug("tracing: flush failed", exc_info=True)


async def aclose() -> None:
    """Close the shared exporter client (shutdown). Never raises."""
    global _CLIENT
    client, _CLIENT = _CLIENT, None
    if client is None:
        return
    try:
        await client.aclose()
    except Exception:
        log.debug("tracing: exporter client close failed", exc_info=True)
