"""Regression tests for AUDIT-2026-12-21 z3-sec-api (API security) fixes.

Pins:
* P2-1 — the GLOBAL request-body cap (app.RequestBodyCapMiddleware): a
  declared oversized body 413s BEFORE the handler, a chunked oversized body
  413s from the counting receive, a normal <cap body still reaches pydantic
  validation, streaming (SSE) responses pass through byte-identical, and a
  GET with no body never pulls the receive channel. Covered at BOTH levels:
  the middleware contract (raw-ASGI drive, the test_backend_hardening
  pattern) and the real create_app() stack (POST /v1/enroll — the
  unauthenticated pydantic door the audit called out).
* P3 /metrics — the mount is gated on metrics_enabled AND metrics_public
  (env PCAI_LLM_METRICS_PUBLIC): enabled-but-not-public -> 404, both -> 200.
* P3 McpServerUpsert — url <= 2048 and auth_token <= 4096 at the pydantic
  layer (422 on the wire).
* P3 VALID_SCOPES — the inert "admin" scope is gone: it is refused at the
  wire (400) and proxy/mcp still validate.

Suite convention (tests/conftest.py): no live Postgres and NO NETWORK — db
calls are monkeypatched; create_app()-level tests never touch a route that
needs the DB (the refusals fire before any db call, or the db IS faked).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from pcai_llm.api import routes_admin, routes_enroll
from pcai_llm.app import RequestBodyCapMiddleware, create_app
from pcai_llm.config import settings

# ---------------------------------------------------------------------------
# raw-ASGI drive harness (the middleware contract is the unit under test —
# same pattern as the DurationHeaderMiddleware tests in test_backend_hardening:
# what is under test is the middleware, not the HTTP client's framing)
# ---------------------------------------------------------------------------


async def _drive_asgi(
    app: Any,
    *,
    method: str,
    path: str,
    chunks: list[dict[str, Any]],
    headers: list[tuple[str, str]],
    recv_log: list[int] | None = None,
) -> tuple[int | None, bytes, dict[str, str]]:
    """Run ONE http scope through the app with a scripted receive channel.

    Returns (status, body_bytes, response_headers). 'chunks' are the
    http.request messages the inner app will see (empty = no body); once the
    queue empties, receive answers http.disconnect. 'recv_log', when given,
    records one entry per receive call (the GET-never-reads-the-body pin).
    """
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    queue = list(chunks)

    async def receive() -> dict[str, Any]:
        if recv_log is not None:
            recv_log.append(1)
        if queue:
            return queue.pop(0)
        return {"type": "http.disconnect"}

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
        "headers": [
            (k.encode() if isinstance(k, str) else k, v.encode() if isinstance(v, str) else v)
            for k, v in headers
        ],
    }
    await app(scope, receive, send)

    status: int | None = None
    resp_headers: dict[str, str] = {}
    body = b""
    for m in sent:
        if m["type"] == "http.response.start":
            status = m["status"]
            resp_headers = {k.decode().lower(): v.decode() for k, v in m.get("headers", [])}
        elif m["type"] == "http.response.body":
            body += m.get("body", b"")
    return status, body, resp_headers


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


class _Echo(BaseModel):
    """MODULE-LEVEL on purpose: this module has 'from __future__ import
    annotations', so FastAPI resolves the route annotation with
    get_type_hints against the function's MODULE globals — a class defined
    inside _mini_app would be unresolvable and FastAPI would classify the
    body parameter as a QUERY param (422 'Field required' before the cap
    middleware ever sees a body)."""

    code: str


def _mini_app() -> FastAPI:
    """The middleware contract surface: a pydantic-body route (the /v1/enroll
    shape) and a bodyless GET (the /health shape). The streaming route is
    mounted by _mini_wrapped (a raw ASGI frame streamer, the /metrics-mount
    shape — FastAPI handlers cannot return raw frames)."""
    app = FastAPI()

    @app.post("/echo")
    async def echo(body: _Echo) -> dict[str, str]:
        return {"echo": body.code}

    @app.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    return app


def _mini_wrapped() -> Any:
    """The mini app UNDER the cap middleware, with a genuine raw-frame
    streaming route: the RESPONSE side of the cap layer is exercised exactly
    like the real SSE surfaces (start frame + more_body frames)."""
    from starlette.routing import Mount

    app = _mini_app()

    async def stream_app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        await send({"type": "http.response.body", "body": b'data: {"chunk": 1}\n\n', "more_body": True})
        await send({"type": "http.response.body", "body": b'data: {"chunk": 2}\n\n', "more_body": False})

    # Mount takes NO methods kwarg in this starlette (Route does): the path
    # prefix match is enough — stream_app itself never inspects the method.
    app.router.routes.append(Mount("/sse", app=stream_app))
    return RequestBodyCapMiddleware(app)


# ---------------------------------------------------------------------------
# 1. The middleware contract (P2-1)
# ---------------------------------------------------------------------------


def test_declared_oversize_is_413_before_the_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Content-Length over the cap 413s with JSON BEFORE the app runs: the
    body is VALID JSON and WOULD validate (200) if the cap ever let it
    through — so 413 here proves pre-handler refusal, not a parse failure."""
    monkeypatch.setattr(settings, "max_body_bytes", 100)
    app = RequestBodyCapMiddleware(_mini_app())
    payload = json.dumps({"code": "y" * 150}).encode()
    status, body, headers = _run(
        _drive_asgi(
            app,
            method="POST",
            path="/echo",
            chunks=[{"type": "http.request", "body": payload, "more_body": False}],
            headers=[
                ("content-type", "application/json"),
                ("content-length", str(len(payload))),
            ],
        )
    )
    assert status == 413
    assert headers["content-type"] == "application/json"
    detail = json.loads(body)["detail"]
    assert detail.startswith("request body too large")
    assert f"{len(payload)} bytes exceeds limit 100" in detail


def test_chunked_oversize_is_413_from_the_counting_receive(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Content-Length (chunked shape): the counting receive raises 413 the
    moment the accumulated body passes the cap. The chunks are VALID JSON as
    a whole — an uncapped stack would answer 200, so 413 is the cap firing."""
    monkeypatch.setattr(settings, "max_body_bytes", 100)
    app = RequestBodyCapMiddleware(_mini_app())
    chunks = [
        {"type": "http.request", "body": b'{"code": "' + b"y" * 60, "more_body": True},
        {"type": "http.request", "body": b"y" * 60 + b'"}', "more_body": False},
    ]
    status, body, _ = _run(
        _drive_asgi(
            app,
            method="POST",
            path="/echo",
            chunks=chunks,
            headers=[("content-type", "application/json")],  # NO content-length
        )
    )
    assert status == 413
    assert b"exceeds limit 100" in body


def test_body_under_cap_reaches_validation_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    """The normal case is UNTOUCHED: a <cap JSON body reaches the pydantic
    handler and round-trips (the 'normal body still reaches validation'
    pin)."""
    monkeypatch.setattr(settings, "max_body_bytes", 10_000)
    app = RequestBodyCapMiddleware(_mini_app())
    payload = json.dumps({"code": "small"}).encode()
    status, body, _ = _run(
        _drive_asgi(
            app,
            method="POST",
            path="/echo",
            chunks=[{"type": "http.request", "body": payload, "more_body": False}],
            headers=[
                ("content-type", "application/json"),
                ("content-length", str(len(payload))),
            ],
        )
    )
    assert status == 200
    assert json.loads(body)["echo"] == "small"


def test_body_exactly_at_cap_still_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cap is INCLUSIVE at the boundary ('> cap' refuses; '== cap' does
    not) — the same semantics the _json_body accumulator mirrors. A 10-byte
    body with a declared 10 is NOT capped (the route 422s the non-JSON body:
    the distinction under test is 413-vs-not-413)."""
    monkeypatch.setattr(settings, "max_body_bytes", 10)
    app = RequestBodyCapMiddleware(_mini_app())
    status, _, _ = _run(
        _drive_asgi(
            app,
            method="POST",
            path="/echo",
            chunks=[{"type": "http.request", "body": b"x" * 10, "more_body": False}],
            headers=[
                ("content-type", "application/json"),
                ("content-length", "10"),
            ],
        )
    )
    assert status == 422  # validation ran — NOT a 413
    assert status != 413


def test_streaming_response_passes_through_byte_identical(monkeypatch: pytest.MonkeyPatch) -> None:
    """SSE-style streaming: the cap layer never touches the RESPONSE side —
    start frame + multiple more_body frames pass through intact, even under a
    tiny request cap (the request carries no body at all)."""
    monkeypatch.setattr(settings, "max_body_bytes", 64)
    app = _mini_wrapped()
    # Drive a path UNDER the mount: Mount('/sse') 307-redirects an exact
    # '/sse' to '/sse/' (starlette trailing-slash handling) — the frames are
    # the contract, the mount path is not.
    status, body, headers = _run(
        _drive_asgi(app, method="GET", path="/sse/stream", chunks=[], headers=[])
    )
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert body == b'data: {"chunk": 1}\n\ndata: {"chunk": 2}\n\n'


def test_get_without_body_never_pulls_the_receive_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """A GET with no body is unaffected: the handler answers WITHOUT the
    middleware ever reading a single byte (the wrapper must not eagerly
    consume the body)."""
    monkeypatch.setattr(settings, "max_body_bytes", 32 * 1024 * 1024)
    app = RequestBodyCapMiddleware(_mini_app())
    recv_log: list[int] = []
    status, body, _ = _run(
        _drive_asgi(app, method="GET", path="/ping", chunks=[], headers=[], recv_log=recv_log)
    )
    assert status == 200
    assert json.loads(body)["ok"] is True
    assert recv_log == [], "a bodyless GET must never pull the receive channel"


def test_non_http_scopes_pass_through_untouched() -> None:
    """lifespan/websocket scopes bypass the wrapper (the /metrics mount and
    any streamable-http session see the real scope)."""
    seen: list[str] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        seen.append(scope["type"])

    async def send(message: Any) -> None:
        pass

    async def receive() -> Any:
        return {"type": "lifespan.startup"}

    wrapped = RequestBodyCapMiddleware(inner)

    async def go() -> None:
        await wrapped({"type": "lifespan"}, receive, send)
        await wrapped({"type": "websocket", "path": "/x", "headers": []}, receive, send)

    _run(go())
    assert seen == ["lifespan", "websocket"]


def test_cap_is_read_per_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """settings.max_body_bytes is read PER REQUEST (the tests monkeypatch it;
    a deployment that tunes the setting needs no restart for this layer)."""
    app = RequestBodyCapMiddleware(_mini_app())
    payload = json.dumps({"code": "y" * 150}).encode()
    headers = [
        ("content-type", "application/json"),
        ("content-length", str(len(payload))),
    ]
    chunks = [{"type": "http.request", "body": payload, "more_body": False}]

    monkeypatch.setattr(settings, "max_body_bytes", 10_000)
    status, _, _ = _run(_drive_asgi(app, method="POST", path="/echo", chunks=chunks, headers=headers))
    assert status == 200

    monkeypatch.setattr(settings, "max_body_bytes", 100)
    status, _, _ = _run(_drive_asgi(app, method="POST", path="/echo", chunks=chunks, headers=headers))
    assert status == 413


def test_malformed_content_length_is_not_pre_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The existing convention (routes_proxy._guard_body_size): a MALFORMED
    Content-Length is not refused by the pre-check — let the body read surface
    it. (uvicorn rejects it at the protocol layer in production anyway.)"""
    monkeypatch.setattr(settings, "max_body_bytes", 10_000)
    app = RequestBodyCapMiddleware(_mini_app())
    payload = json.dumps({"code": "ok"}).encode()
    status, _, _ = _run(
        _drive_asgi(
            app,
            method="POST",
            path="/echo",
            chunks=[{"type": "http.request", "body": payload, "more_body": False}],
            headers=[
                ("content-type", "application/json"),
                ("content-length", "not-a-number"),
            ],
        )
    )
    assert status == 200


# ---------------------------------------------------------------------------
# 2. The real app stack: POST /v1/enroll (the unauthenticated pydantic door)
#    + /metrics gating
# ---------------------------------------------------------------------------


def test_enroll_declared_oversize_is_413_on_the_real_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """P2-1 at the wire: >cap bytes to the UNAUTHENTICATED POST /v1/enroll is
    413 BEFORE the handler (no db fake is wired: if the cap ever let the body
    through, the handler would die on the absent DB with a 503, not 413)."""
    monkeypatch.setattr(settings, "max_body_bytes", 128)
    tc = TestClient(create_app(), raise_server_exceptions=False)
    payload = json.dumps({"code": "enroll-" + "z" * 200, "name": "A"}).encode()
    r = tc.post("/v1/enroll", content=payload, headers={"content-type": "application/json"})
    assert r.status_code == 413
    detail = r.json()["detail"]
    assert f"{len(payload)} bytes exceeds limit 128" in detail


def test_enroll_chunked_oversize_is_413_on_the_real_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same door, CHUNKED framing (no Content-Length): the counting receive
    413s mid-stream on the real create_app() stack (driven raw-ASGI, since
    the fork's TestClient does not stream iterator bodies)."""
    monkeypatch.setattr(settings, "max_body_bytes", 128)
    app = create_app()
    payload = b'{"code": "enroll-' + b"z" * 300 + b'", "name": "A"}'
    chunks = [
        {"type": "http.request", "body": payload[:100], "more_body": True},
        {"type": "http.request", "body": payload[100:], "more_body": False},
    ]
    status, body, _ = _run(
        _drive_asgi(
            app,
            method="POST",
            path="/v1/enroll",
            chunks=chunks,
            headers=[("content-type", "application/json")],
        )
    )
    assert status == 413
    assert b"exceeds limit 128" in body


def test_enroll_small_body_reaches_validation_not_413(monkeypatch: pytest.MonkeyPatch) -> None:
    """The normal case at the wire: a small enroll body is NOT capped —
    (a) a wrong-TYPE body reaches pydantic and 422s (validation ran),
    (b) a well-formed-shape body reaches the HANDLER and dies at the format
    gate (400) — both are past-the-cap proofs; a cap leak would be 413."""
    monkeypatch.setattr(routes_enroll, "_redeem_attempts", {})  # isolate the per-IP throttle
    tc = TestClient(create_app(), raise_server_exceptions=False)
    r = tc.post("/v1/enroll", json={"code": 5, "name": "A"})
    assert r.status_code == 422
    r2 = tc.post("/v1/enroll", json={"code": "not-a-code", "name": "A"})
    assert r2.status_code == 400


def test_health_get_unaffected_on_the_real_app() -> None:
    """The bodyless GET door (kubelet probes ride it) is untouched by the cap."""
    tc = TestClient(create_app(), raise_server_exceptions=False)
    assert tc.get("/health").status_code == 200


def test_metrics_not_mounted_when_enabled_but_not_public(monkeypatch: pytest.MonkeyPatch) -> None:
    """P3 /metrics: metrics_enabled alone no longer exposes the surface —
    without the explicit metrics_public declaration it 404s (fail-closed)."""
    monkeypatch.setattr(settings, "metrics_enabled", True)
    monkeypatch.setattr(settings, "metrics_public", False, raising=False)
    tc = TestClient(create_app(), raise_server_exceptions=False)
    assert tc.get("/metrics").status_code == 404


def test_metrics_mounted_when_enabled_and_public(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both flags on (the chart posture once Z7 wires PCAI_LLM_METRICS_PUBLIC):
    the mount is served as before."""
    monkeypatch.setattr(settings, "metrics_enabled", True)
    monkeypatch.setattr(settings, "metrics_public", True, raising=False)
    tc = TestClient(create_app(), raise_server_exceptions=False)
    assert tc.get("/metrics").status_code == 200


def test_metrics_not_mounted_when_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The chart default (metrics.enabled=false): unmounted, as before."""
    monkeypatch.setattr(settings, "metrics_enabled", False)
    monkeypatch.setattr(settings, "metrics_public", True, raising=False)
    tc = TestClient(create_app(), raise_server_exceptions=False)
    assert tc.get("/metrics").status_code == 404


# ---------------------------------------------------------------------------
# 3. McpServerUpsert length caps (P3)
# ---------------------------------------------------------------------------


def test_mcp_server_upsert_url_cap() -> None:
    routes_admin.McpServerUpsert(name="s", url="h" * 2048)  # boundary: allowed
    with pytest.raises(ValidationError):
        routes_admin.McpServerUpsert(name="s", url="h" * 2049)


def test_mcp_server_upsert_auth_token_cap() -> None:
    routes_admin.McpServerUpsert(name="s", url="http://x/v1", auth_token="t" * 4096)
    routes_admin.McpServerUpsert(name="s", url="http://x/v1", auth_token=None)
    routes_admin.McpServerUpsert(name="s", url="http://x/v1", auth_token="")
    with pytest.raises(ValidationError):
        routes_admin.McpServerUpsert(name="s", url="http://x/v1", auth_token="t" * 4097)


# ---------------------------------------------------------------------------
# 4. VALID_SCOPES: the inert "admin" scope is gone (P3)
# ---------------------------------------------------------------------------


def test_admin_scope_no_longer_valid() -> None:
    assert routes_admin.VALID_SCOPES == {"proxy", "mcp"}
    routes_admin._check_scopes(["proxy", "mcp"])  # the real vocabulary still validates
    with pytest.raises(HTTPException) as ei:
        routes_admin._check_scopes(["admin"])
    assert ei.value.status_code == 400
    assert "admin" in str(ei.value.detail)
    # the allowed-list in the message is now proxy/mcp only
    assert "mcp" in str(ei.value.detail) and "proxy" in str(ei.value.detail)


def test_admin_scope_rejected_at_the_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    """POST /admin/keys with scopes:["admin"] is a 400 — _check_scopes runs
    FIRST in the handler, so this needs no db fake (the refusal precedes any
    db call)."""
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    tc = TestClient(create_app(), raise_server_exceptions=False)
    r = tc.post(
        "/admin/keys",
        json={"user_id": str(uuid.uuid4()), "name": "k", "scopes": ["admin"]},
        headers={"Authorization": "Bearer admin-secret-123"},
    )
    assert r.status_code == 400
    assert "admin" in r.json()["detail"]
