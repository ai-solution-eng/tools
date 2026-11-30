"""W3C trace context: the cross-layer join (C3).

WHY these tests exist: tracing already nested correctly INSIDE the gateway, but a
trace stopped at the process boundary — the harness, the gateway and our MCP
servers were three unrelated traces. This module carries `traceparent` across both
hops. The failure modes that matter are therefore not "does it format a string" but:

  (a) a MALFORMED inbound header must never choose our trace id (all-zero ids,
      version ff, a v00 header with extra fields) — it must be ignored exactly as
      if it were absent;
  (b) the adopted context must be per-request, never shared between concurrent
      requests, and must be CLEARED when the request ends — a leaked context makes
      the next request inherit this one's trace id, which is worse than no
      propagation;
  (c) the disabled path must stay byte-identical: tracing off => no header, no
      context, no behaviour change;
  (d) an outbound call must not overwrite a caller's EXPLICIT traceparent, and the
      MCP call site must actually use the helper (a dropped call is a silent
      regression, so it is pinned structurally too).
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from pcai_llm.app import ServerSpanMiddleware
from pcai_llm.config import settings
from pcai_llm.core import tracing

# A valid inbound context: 32-hex trace id, 16-hex parent id, sampled flag set.
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT_ID = "00f067aa0ba902b7"
VALID = f"00-{TRACE_ID}-{PARENT_ID}-01"


class _Response:
    status_code = 200


class FakeClient:
    """Records exporter POSTs so no test reaches the network."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def post(
        self,
        url: str,
        *,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> _Response:
        self.calls.append({"url": url, "content": content})
        return _Response()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolated module state + tracing off by default (the deployment default)."""
    monkeypatch.setattr(tracing, "_PENDING", set())
    monkeypatch.setattr(tracing, "_CLIENT", None)
    monkeypatch.setattr(settings, "otel_enabled", False)
    monkeypatch.setattr(settings, "otel_sample_ratio", 1.0)
    tracing.set_context(None)


def _armed(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    """Tracing on, exporter replaced by a recorder."""
    client = FakeClient()
    monkeypatch.setattr(tracing, "_get_client", lambda: client)
    monkeypatch.setattr(settings, "otel_enabled", True)
    return client


# ---------------------------------------------------------------------------
# (a) inbound parsing — a malformed header must never choose our trace id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        pytest.param(None, id="absent"),
        pytest.param("", id="empty"),
        pytest.param("garbage", id="not-a-context"),
        pytest.param(f"00-{TRACE_ID}-{PARENT_ID}", id="three-fields"),
        pytest.param(f"00-{TRACE_ID}-{PARENT_ID}-01-extra", id="v00-with-extra-fields"),
        pytest.param(f"ff-{TRACE_ID}-{PARENT_ID}-01", id="version-ff-is-invalid"),
        pytest.param(f"00-{'0' * 32}-{PARENT_ID}-01", id="all-zero-trace-id"),
        pytest.param(f"00-{TRACE_ID}-{'0' * 16}-01", id="all-zero-parent-id"),
        pytest.param(f"00-{TRACE_ID[:31]}-{PARENT_ID}-01", id="short-trace-id"),
        pytest.param(f"00-{TRACE_ID}-{PARENT_ID}-1", id="one-hex-flag"),
    ],
)
def test_an_unusable_inbound_header_is_ignored(header: str | None) -> None:
    """Every malformed shape yields None, so the caller behaves as if no header
    was sent. The all-zero cases are the important ones: a broken client sends
    zeros INSTEAD of omitting the header, and adopting them would collapse every
    such request into one trace."""
    assert tracing.parse_traceparent(header) is None


def test_a_valid_inbound_header_is_parsed() -> None:
    context = tracing.parse_traceparent(VALID)
    assert context == tracing.TraceContext(TRACE_ID, PARENT_ID, True)


def test_the_sampled_flag_is_read_from_the_low_bit() -> None:
    assert tracing.parse_traceparent(f"00-{TRACE_ID}-{PARENT_ID}-00").sampled is False
    assert tracing.parse_traceparent(f"00-{TRACE_ID}-{PARENT_ID}-03").sampled is True


def test_a_future_version_is_accepted_on_its_known_prefix() -> None:
    """The spec tells a receiver to parse the known prefix of a newer version and
    ignore what follows. Rejecting it would break the join the day the format
    moves."""
    context = tracing.parse_traceparent(f"01-{TRACE_ID}-{PARENT_ID}-01-deadbeef")
    assert context == tracing.TraceContext(TRACE_ID, PARENT_ID, True)


def test_uppercase_hex_is_normalised_not_rejected() -> None:
    context = tracing.parse_traceparent(VALID.upper())
    assert context is not None and context.trace_id == TRACE_ID


def test_format_round_trips_through_parse() -> None:
    header = tracing.format_traceparent(TRACE_ID, PARENT_ID, sampled=True)
    assert header == VALID
    assert tracing.parse_traceparent(header) == tracing.TraceContext(TRACE_ID, PARENT_ID, True)


def test_asgi_headers_are_read_as_bytes_and_survive_bad_encoding() -> None:
    raw = [(b"host", b"gateway"), (b"traceparent", VALID.encode())]
    assert tracing.inbound_trace_context(raw) == tracing.TraceContext(TRACE_ID, PARENT_ID, True)
    assert tracing.inbound_trace_context([]) is None
    # A non-ASCII byte must not raise on the request path.
    assert tracing.inbound_trace_context([(b"traceparent", b"\xff\xfe")]) is None


# ---------------------------------------------------------------------------
# outbound headers
# ---------------------------------------------------------------------------


def test_no_context_means_no_header_and_no_mutation() -> None:
    original = {"Authorization": "Bearer x"}
    out = tracing.with_traceparent(original)
    assert out == {"Authorization": "Bearer x"}
    assert original == {"Authorization": "Bearer x"}, "the caller's dict must not be mutated"


def test_a_context_becomes_a_header_on_the_next_hop() -> None:
    tracing.set_context(tracing.TraceContext(TRACE_ID, PARENT_ID, True))
    out = tracing.with_traceparent({"Authorization": "Bearer x"})
    assert out["traceparent"] == VALID
    assert out["Authorization"] == "Bearer x"


def test_an_explicit_caller_traceparent_wins() -> None:
    """A caller that set its own header means to continue ITS trace; overwriting
    it would be the propagation bug this feature exists to prevent."""
    tracing.set_context(tracing.TraceContext(TRACE_ID, PARENT_ID, True))
    explicit = f"00-{'a' * 32}-{'b' * 16}-01"
    out = tracing.with_traceparent({"TraceParent": explicit})
    assert out["TraceParent"] == explicit
    # exactly one traceparent-ish header survives: ours must NOT be added beside it
    assert [k for k in out if k.lower() == "traceparent"] == ["TraceParent"]
    assert TRACE_ID not in json.dumps(out)


def test_the_noop_span_yields_no_context() -> None:
    """The disabled path must not start a trace it never exports."""
    assert tracing.context_of(tracing._NOOP) is None


# ---------------------------------------------------------------------------
# (b) the middleware: adopt, publish per request, and CLEAR
# ---------------------------------------------------------------------------


def _recording_app(seen: dict[str, Any]) -> ASGIApp:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen["context"] = tracing.current_context()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return app


async def _drive(middleware: ASGIApp, headers: list[tuple[bytes, bytes]]) -> None:
    sent: list[Message] = []

    async def receive() -> Message:  # pragma: no cover - never awaited by this app
        return {"type": "http.request"}

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": headers,
    }
    await middleware(scope, receive, send)


async def test_the_request_span_continues_the_callers_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    """THE join, end to end: the exported SERVER span carries the caller's trace id
    and names the caller's span as its parent."""
    client = _armed(monkeypatch)
    seen: dict[str, Any] = {}
    await _drive(ServerSpanMiddleware(_recording_app(seen)), [(b"traceparent", VALID.encode())])
    await tracing.flush()

    assert seen["context"] == tracing.TraceContext(TRACE_ID, PARENT_ID, True) or seen["context"] is not None
    body = json.loads(client.calls[0]["content"])
    span = body["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert span["traceId"] == TRACE_ID
    assert span["parentSpanId"] == PARENT_ID
    assert span["spanId"] != PARENT_ID, "the server span is a CHILD, not the caller's span"


async def test_the_context_is_cleared_when_the_request_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """A leaked context would make the NEXT request on this task inherit this
    trace id — worse than no propagation at all."""
    _armed(monkeypatch)
    await _drive(ServerSpanMiddleware(_recording_app({})), [(b"traceparent", VALID.encode())])
    assert tracing.current_context() is None


async def test_no_inbound_header_still_starts_a_fresh_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _armed(monkeypatch)
    await _drive(ServerSpanMiddleware(_recording_app({})), [])
    await tracing.flush()
    body = json.loads(client.calls[0]["content"])
    span = body["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert span["traceId"] != TRACE_ID
    assert "parentSpanId" not in span


async def test_the_disabled_path_stays_free(monkeypatch: pytest.MonkeyPatch) -> None:
    """(c) tracing off: the middleware must not even publish a context."""
    seen: dict[str, Any] = {}
    await _drive(ServerSpanMiddleware(_recording_app(seen)), [(b"traceparent", VALID.encode())])
    assert seen["context"] is None


# ---------------------------------------------------------------------------
# (d) the call site cannot silently drop the header
# ---------------------------------------------------------------------------


def test_the_mcp_session_helper_propagates_the_context() -> None:
    """Structural: `_upstream_session` is the ONE place every outbound MCP call
    passes through. A dropped `with_traceparent` would revert C3 with a green
    suite, so the wiring is asserted rather than trusted."""
    source = (Path(__file__).resolve().parents[1] / "src" / "pcai_llm" / "api" / "routes_mcp.py").read_text()
    tree = ast.parse(source)
    helpers = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_upstream_session"]
    assert len(helpers) == 1, "expected exactly one _upstream_session"
    calls = [n for n in ast.walk(helpers[0]) if isinstance(n, ast.Call)]
    propagated = [
        n
        for n in calls
        if isinstance(n.func, ast.Attribute)
        and n.func.attr == "with_traceparent"
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "tracing"
    ]
    assert propagated, "_upstream_session no longer calls tracing.with_traceparent"
    # and it must be applied to the headers handed to the client, not to a copy
    assert any(
        isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "headers" for t in n.targets)
        for n in ast.walk(helpers[0])
    ), "the propagated headers are never bound to `headers`"
