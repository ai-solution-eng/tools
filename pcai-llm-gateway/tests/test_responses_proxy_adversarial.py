"""Adversarial verification for /v1/responses — written from the CONTRACT, not the code.

The route is a stateless passthrough (2026-12-03): the wire body must name the
SERVED id per endpoint, stateful fields and hosted tools are refused up front,
the ledger settles exactly once from upstream usage, SSE bytes are relayed
faithfully, and the control-plane headers/ledger describe what actually
happened. This file attacks those guarantees from angles the primary test file
does not: retry with per-endpoint served ids, settle-once under retries and
failures, SSE framing edges (split events, CR/CRLF, no terminal event), error
relay, header visibility, body-shape edges and resource lifecycle.

Harness: the tests/test_proxy.py + tests/test_responses_proxy.py pattern —
in-process httpx2.MockTransport upstream, FakeDB ledger stub, monkeypatched
auth/budget/cascade/cost handles, FastAPI + TestClient.

No test here is xfailed: every gap this file found during the verification
wave was fixed in the implementation (CR/CRLF framing, never-started-generator
finalize, truthy-store refusal, true cross-endpoint retry, tool allowlist,
estimate billing for a 2xx without usage). If a future gap appears, encode it
as xfail(strict=True) with the file:line in the reason — an XPASS is the
signal to remove the marker, not noise.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from pcai_llm.api import routes_proxy as rp
from pcai_llm.api.auth import KeyRecord
from pcai_llm.config import settings
from pcai_llm.core import context_window
from pcai_llm.routing.router import Endpoint, Router

MODEL = "test-model"
SERVED = "served-model-id"
BASE = "http://fake-upstream/v1"
BASE_B = "http://fake-upstream-b/v1"
AUTH = {"Authorization": "Bearer hllm-x"}

# The hosted-tool vocabulary the passthrough must refuse (design fact: only
# client-executed function tools may be relayed).
HOSTED_TOOLS = (
    "web_search",
    "web_search_preview",
    "file_search",
    "computer_use",
    "image_generation",
    "code_interpreter",
    "local_shell",
    "mcp",
)


# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------


class FakeDB:
    """Ledger/budget stub: no budgets configured, low rate-window counters."""

    def __init__(self) -> None:
        self.settled: list[tuple] = []

    async def fetch(self, sql: str, *args: Any):
        return []

    async def fetchrow(self, sql: str, *args: Any):
        if "profiles" in sql:
            return None
        return {"requests": 1, "tokens": 10}

    async def execute(self, sql: str, *args: Any):
        self.settled.append(args)
        return "INSERT 0 1"


def _key(allowed_models: list[str] | None = None, max_concurrent: int = 0) -> KeyRecord:
    return KeyRecord(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="k",
        key_prefix="hllm-XX",
        scopes=["proxy"],
        allowed_models=allowed_models or [],
        rate_limit_rpm=1000,
        rate_limit_tpm=1_000_000,
        max_concurrent=max_concurrent,
        expires_at=None,
    )


class Upstream:
    """MockTransport handler that records every upstream request."""

    def __init__(self, respond) -> None:
        self._respond = respond
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self._respond(request, len(self.requests))

    @property
    def calls(self) -> int:
        return len(self.requests)

    def bodies(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]

    def hosts(self) -> list[str | None]:
        return [request.url.host for request in self.requests]


def _install(
    monkeypatch: pytest.MonkeyPatch,
    handler,
    *,
    endpoints: list[Endpoint] | None = None,
    allowed_models: list[str] | None = None,
    max_concurrent: int = 0,
    patch_auth: bool = True,
):
    """Wire fake auth + fake db + mock upstream; return (TestClient, FakeDB, Router, KeyRecord)."""
    key = _key(allowed_models, max_concurrent)
    if patch_auth:
        import pcai_llm.api.auth as auth_mod

        async def fake_authenticate(plaintext: str) -> KeyRecord:
            return key

        monkeypatch.setattr(auth_mod, "authenticate", fake_authenticate)

    fake_db = FakeDB()
    import pcai_llm.core.budgets as budgets_mod
    import pcai_llm.core.cascade as cascade_mod
    import pcai_llm.core.costs as costs_mod

    monkeypatch.setattr(budgets_mod, "db", fake_db)
    monkeypatch.setattr(cascade_mod, "db", fake_db)
    monkeypatch.setattr(costs_mod, "db", fake_db)

    router = Router.with_mock(handler)
    router.set_endpoints(
        MODEL,
        endpoints if endpoints is not None else [Endpoint(id="ep1", model_name=MODEL, base_url=BASE)],
    )
    monkeypatch.setattr(rp, "model_router", router)

    app = FastAPI()
    app.include_router(rp.router)
    return TestClient(app, raise_server_exceptions=False), fake_db, router, key


def _ledger_rows(fake_db: FakeDB) -> list[tuple]:
    """Only usage_ledger INSERTs — rate-window refunds also ride FakeDB.execute."""
    return [row for row in fake_db.settled if len(row) > 8]


def _post(tc: TestClient, body: dict, **kwargs: Any):
    return tc.post("/v1/responses", json=body, headers=AUTH, **kwargs)


@pytest.fixture(autouse=True)
def _fresh_process_state():
    context_window.forget_all()
    rp._SERVED_ID_WARNED.clear()
    rp._in_flight.clear()
    yield
    context_window.forget_all()
    rp._SERVED_ID_WARNED.clear()
    rp._in_flight.clear()


def _responses_json(prompt: int = 11, completion: int = 5, cached: int = 2) -> dict:
    return {
        "id": "resp_1",
        "object": "response",
        "model": SERVED,
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}],
        "usage": {
            "input_tokens": prompt,
            "output_tokens": completion,
            "input_tokens_details": {"cached_tokens": cached},
        },
    }


def _completed_event(prompt: int = 12, completion: int = 9, cached: int = 3, *, nested: bool = True) -> dict:
    usage = {
        "input_tokens": prompt,
        "output_tokens": completion,
        "input_tokens_details": {"cached_tokens": cached},
    }
    if nested:
        return {"type": "response.completed", "response": {"id": "resp_1", "usage": usage}}
    return {"type": "response.completed", "usage": usage}


def _sse(*events: Any, terminator: bytes = b"\n\n") -> bytes:
    parts: list[bytes] = []
    for event in events:
        if isinstance(event, (dict, list)):
            event = json.dumps(event)
        if isinstance(event, str):
            event = event.encode()
        parts.append(b"data: " + event)
    return terminator.join(parts) + terminator


def _async_chunks(chunks: list[bytes]) -> AsyncIterator[bytes]:
    async def _gen() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    return _gen()


class RecordingResponse(httpx2.Response):
    """An httpx2.Response that counts aclose() so leak assertions are observable."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.close_calls = 0
        super().__init__(*args, **kwargs)

    async def aclose(self) -> None:
        self.close_calls += 1
        await super().aclose()


def _sse_response(payload: bytes) -> httpx2.Response:
    return httpx2.Response(200, content=payload, headers={"content-type": "text/event-stream"})


def _make_request(body: dict) -> Request:
    """A real Starlette Request over an in-memory body (for direct route calls)."""
    raw = json.dumps(body).encode()
    sent = [False]

    async def receive():
        if not sent[0]:
            sent[0] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/responses",
        "raw_path": b"/v1/responses",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/json")],
        "client": ("test", 1),
        "server": ("test", 80),
    }
    return Request(scope, receive)


# ---------------------------------------------------------------------------
# 1. served-id rewrite on the retry path (per endpoint, not per pool)
# ---------------------------------------------------------------------------


def test_json_retry_uses_the_retry_endpoints_served_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transport failure on ep1 must be retried on ep2 with EP2's served id.

    The cache is keyed by base_url: reusing ep1's id on ep2 is the exact
    SGLang strict-validation 404 this rewrite exists to avoid.
    """
    context_window.remember_served_id(BASE, "served-primary")
    context_window.remember_served_id(BASE_B, "served-standby")
    # threshold=1 trips ep1's breaker on the first connect error, so pick()
    # deterministically returns the standby (priority 1) instead of the failed
    # primary (priority 0).
    monkeypatch.setattr(settings, "endpoint_failure_threshold", 1)

    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        if request.url.host == "fake-upstream":
            raise httpx2.ConnectError("primary down")
        return httpx2.Response(200, json=_responses_json(prompt=4, completion=2, cached=1))

    upstream = Upstream(respond)
    endpoints = [
        Endpoint(id="ep1", model_name=MODEL, base_url=BASE, priority=0),
        Endpoint(id="ep2", model_name=MODEL, base_url=BASE_B, priority=1),
    ]
    tc, fake_db, _, _ = _install(monkeypatch, upstream, endpoints=endpoints)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 200, r.text
    assert upstream.hosts() == ["fake-upstream", "fake-upstream-b"]
    assert [body["model"] for body in upstream.bodies()] == ["served-primary", "served-standby"]
    assert r.headers["x-pcai-served-model"] == MODEL, "the header names the POOL name, never the served id"
    assert r.headers["x-pcai-endpoint"] == "ep2", "the retry actually served; the header must say so"

    rows = _ledger_rows(fake_db)
    assert [row[8] for row in rows] == ["error", "ok"], "one error row for the failed attempt, one ok row"
    assert (rows[0][3], rows[0][4]) == (0, 0)
    assert (rows[1][3], rows[1][4], rows[1][6]) == (4, 2, 1)
    assert rows[0][10] == rows[1][10] == r.headers["x-request-id"], "one request id across the retry"


def test_stream_retry_uses_the_retry_endpoints_served_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """The streaming twin: the retry attempt must name ep2's served id too."""
    context_window.remember_served_id(BASE, "served-primary")
    context_window.remember_served_id(BASE_B, "served-standby")
    monkeypatch.setattr(settings, "endpoint_failure_threshold", 1)

    payload = _sse(_completed_event(prompt=6, completion=3, cached=2))

    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        if request.url.host == "fake-upstream":
            raise httpx2.ConnectError("primary down")
        return _sse_response(payload)

    upstream = Upstream(respond)
    endpoints = [
        Endpoint(id="ep1", model_name=MODEL, base_url=BASE, priority=0),
        Endpoint(id="ep2", model_name=MODEL, base_url=BASE_B, priority=1),
    ]
    tc, fake_db, _, _ = _install(monkeypatch, upstream, endpoints=endpoints)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": True})

    assert r.status_code == 200, r.text
    assert r.content == payload, "the retried stream is relayed byte-for-byte"
    assert [body["model"] for body in upstream.bodies()] == ["served-primary", "served-standby"]
    assert r.headers["x-pcai-endpoint"] == "ep2"

    rows = _ledger_rows(fake_db)
    assert [row[8] for row in rows] == ["error", "ok"]
    assert (rows[-1][3], rows[-1][4], rows[-1][6]) == (6, 3, 2)


def test_retry_falls_back_to_the_pool_name_when_only_the_retry_endpoint_is_unlearned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The served-id cache is per endpoint: ep2's miss must not reuse ep1's id."""
    context_window.remember_served_id(BASE, "served-primary")  # ep2 deliberately unlearned
    monkeypatch.setattr(settings, "endpoint_failure_threshold", 1)

    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        if request.url.host == "fake-upstream":
            raise httpx2.ConnectError("primary down")
        return httpx2.Response(200, json=_responses_json())

    upstream = Upstream(respond)
    endpoints = [
        Endpoint(id="ep1", model_name=MODEL, base_url=BASE, priority=0),
        Endpoint(id="ep2", model_name=MODEL, base_url=BASE_B, priority=1),
    ]
    tc, _, _, _ = _install(monkeypatch, upstream, endpoints=endpoints)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 200, r.text
    assert [body["model"] for body in upstream.bodies()] == ["served-primary", MODEL]


def test_transport_failure_retries_on_the_healthy_peer_when_pick_returns_the_failed_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One connect error on the primary must fail over to the healthy standby.

    With the DEFAULT breaker threshold (5) a single failure does not cool the
    primary down, so a retry that simply re-ran pool.pick() would re-pick it and
    give up; the retry must exclude the endpoint that just failed.
    """

    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        if request.url.host == "fake-upstream":
            raise httpx2.ConnectError("primary down")
        return httpx2.Response(200, json=_responses_json())

    upstream = Upstream(respond)
    endpoints = [
        Endpoint(id="ep1", model_name=MODEL, base_url=BASE, priority=0),
        Endpoint(id="ep2", model_name=MODEL, base_url=BASE_B, priority=1),
    ]
    tc, _, _, _ = _install(monkeypatch, upstream, endpoints=endpoints)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 200, "a healthy standby must serve the retry"
    assert upstream.calls == 2, "the standby must actually be attempted"


def test_two_failed_transport_attempts_settle_one_error_row_each(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both attempts fail: 502, two failed attempts, two error rows, no ok row."""
    monkeypatch.setattr(settings, "endpoint_failure_threshold", 1)

    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        raise httpx2.ConnectError("everywhere down")

    upstream = Upstream(respond)
    endpoints = [
        Endpoint(id="ep1", model_name=MODEL, base_url=BASE, priority=0),
        Endpoint(id="ep2", model_name=MODEL, base_url=BASE_B, priority=1),
    ]
    tc, fake_db, _, _ = _install(monkeypatch, upstream, endpoints=endpoints)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 502, r.text
    assert upstream.calls == 2
    rows = _ledger_rows(fake_db)
    assert [row[8] for row in rows] == ["error", "error"], "one error row per failed attempt, no invented ok"
    assert all((row[3], row[4]) == (0, 0) for row in rows)


# ---------------------------------------------------------------------------
# 2. settle-once on admitted requests
# ---------------------------------------------------------------------------


def test_json_success_settles_exactly_one_ledger_row(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 200, r.text
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1, f"exactly one ledger row per admitted JSON call: {fake_db.settled!r}"
    row = rows[0]
    assert (row[1], row[2]) == (MODEL, "responses")
    assert (row[3], row[4], row[6], row[8]) == (11, 5, 2, "ok")
    assert row[10] == r.headers["x-request-id"]


def test_stream_success_settles_exactly_one_ledger_row(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _sse(_completed_event(prompt=7, completion=4, cached=1))
    upstream = Upstream(lambda request, n: _sse_response(payload))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": True})

    assert r.status_code == 200
    assert r.content == payload
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1, f"exactly one ledger row per admitted stream: {fake_db.settled!r}"
    assert (rows[0][3], rows[0][4], rows[0][6], rows[0][8]) == (7, 4, 1, "ok")


# ---------------------------------------------------------------------------
# 3. refusals: before admission => no upstream call, no ledger row
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "expected_code"),
    [
        ({"previous_response_id": "resp_prev"}, "responses_stateful_unsupported"),
        ({"background": True}, "responses_stateful_unsupported"),
        ({"store": True}, "responses_stateful_unsupported"),
        *[({"tools": [{"type": tool}]}, "responses_tool_unsupported") for tool in HOSTED_TOOLS],
    ],
)
def test_unsupported_features_are_refused_before_upstream_and_ledger(
    monkeypatch: pytest.MonkeyPatch, extra: dict, expected_code: str
) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", **extra})

    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["code"] == expected_code
    assert detail["type"] == "invalid_request_error"
    assert upstream.calls == 0, "a refused request must never reach the upstream"
    assert _ledger_rows(fake_db) == [], "a pre-admission refusal must not write a ledger row"


@pytest.mark.parametrize("body", [{"model": MODEL}, {"input": "hi"}, {}])
def test_missing_required_fields_are_400_before_upstream(monkeypatch: pytest.MonkeyPatch, body: dict) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, body)

    assert r.status_code == 400, r.text
    assert upstream.calls == 0
    assert _ledger_rows(fake_db) == []


@pytest.mark.parametrize("raw", [b"", b"{", b"[]", b"null", b"42"])
def test_non_object_or_invalid_json_body_is_400(monkeypatch: pytest.MonkeyPatch, raw: bytes) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = tc.post(
        "/v1/responses",
        content=raw,
        headers={**AUTH, "content-type": "application/json"},
    )

    assert r.status_code == 400, f"{raw!r} must be a 400: {r.text}"
    assert upstream.calls == 0
    assert _ledger_rows(fake_db) == []


def test_acl_denied_is_403_without_upstream_or_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream, allowed_models=["other"])

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 403
    assert upstream.calls == 0
    assert _ledger_rows(fake_db) == []


def test_unregistered_model_is_404_without_upstream_or_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": "not-registered", "input": "hi"})

    assert r.status_code == 404
    assert upstream.calls == 0
    assert _ledger_rows(fake_db) == []


def test_no_healthy_upstream_is_503_without_an_upstream_call(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    endpoint = Endpoint(id="ep1", model_name=MODEL, base_url=BASE)
    endpoint.cooldown_until = time.monotonic() + 60.0
    tc, _, _, _ = _install(monkeypatch, upstream, endpoints=[endpoint])

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 503
    assert upstream.calls == 0, "no endpoint may be called when the pool is empty"


def test_no_bearer_is_401_and_never_reaches_the_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, _, _, _ = _install(monkeypatch, upstream, patch_auth=False)

    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"})

    assert r.status_code == 401
    assert upstream.calls == 0


def test_budget_gate_refusal_settles_one_row_and_never_calls_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    from pcai_llm.core.budgets import GateResult

    async def refused(*args: Any, **kwargs: Any) -> GateResult:
        return GateResult(False, "month budget exceeded")

    monkeypatch.setattr(rp, "check_budgets", refused)
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 429, r.text
    assert upstream.calls == 0
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1 and rows[0][8] == "budget_exceeded"


def test_rate_limit_refusal_settles_one_row_and_never_calls_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    from pcai_llm.core.budgets import GateResult

    async def refused(*args: Any, **kwargs: Any) -> GateResult:
        return GateResult(False, "RPM limit 1000 exceeded (1001 this minute)")

    monkeypatch.setattr(rp, "check_rate_limit", refused)
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 429, r.text
    assert "retry-after" in {name.lower() for name in r.headers}
    assert upstream.calls == 0
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1 and rows[0][8] == "rate_limited"


def test_gate_refusal_does_not_release_another_requests_concurrency_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused request never took a slot, so it must not give one away."""
    from pcai_llm.core.budgets import GateResult

    async def refused(*args: Any, **kwargs: Any) -> GateResult:
        return GateResult(False, "month budget exceeded")

    monkeypatch.setattr(rp, "check_budgets", refused)
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, _, _, key = _install(monkeypatch, upstream, max_concurrent=1)
    rp._in_flight[key.id] = 1  # a concurrent stream of the same key owns the only slot

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 429
    assert rp._in_flight.get(key.id) == 1, "the refused request stole the in-flight slot"


# ---------------------------------------------------------------------------
# 4. SSE edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["one-byte", "inside-completed", "inside-usage"])
def test_completed_event_split_across_chunk_boundaries_settles_usage(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """response.completed must settle usage however the transport chunks it."""
    payload = _sse(
        {"type": "response.created", "response": {"id": "resp_1"}},
        _completed_event(prompt=5, completion=4, cached=1),
        "[DONE]",
    )
    if mode == "one-byte":
        chunks = [payload[index : index + 1] for index in range(len(payload))]
    elif mode == "inside-completed":
        marker = payload.index(b'"type": "response.completed"')
        chunks = [payload[: marker + 3], payload[marker + 3 : marker + 40], payload[marker + 40 :]]
    else:
        marker = payload.index(b'"usage"')
        chunks = [payload[: marker + 2], payload[marker + 2 : marker + 6], payload[marker + 6 :]]

    upstream = Upstream(lambda request, n: _sse_response(b""))  # replaced below
    upstream._respond = lambda request, n: httpx2.Response(
        200, content=_async_chunks(chunks), headers={"content-type": "text/event-stream"}
    )
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": True})

    assert r.status_code == 200
    assert r.content == payload, "the relay must be byte-faithful regardless of chunking"
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1
    assert (rows[0][3], rows[0][4], rows[0][6], rows[0][8]) == (5, 4, 1, "ok")


def test_completed_event_with_crlf_framing_settles_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """CRLF is spec-legal SSE framing and must parse."""
    payload = b"data: " + json.dumps(_completed_event(prompt=6, completion=2)).encode() + b"\r\n\r\n"
    upstream = Upstream(lambda request, n: _sse_response(payload))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": True})

    assert r.status_code == 200
    assert r.content == payload
    rows = _ledger_rows(fake_db)
    assert (rows[0][3], rows[0][4], rows[0][8]) == (6, 2, "ok")


def test_completed_event_with_cr_only_framing_settles_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """SSE admits CRLF, LF and CR endings (audit C-7 twin): a CR-only stream
    must still expose its terminal event."""
    payload = b"data: " + json.dumps(_completed_event(prompt=6, completion=2)).encode() + b"\r\r"
    upstream = Upstream(lambda request, n: _sse_response(payload))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": True})

    assert r.status_code == 200
    rows = _ledger_rows(fake_db)
    assert (rows[0][3], rows[0][4], rows[0][8]) == (6, 2, "ok"), (
        "a CR-only terminal event must settle real usage, not the estimate"
    )


def test_completed_event_without_usage_settles_zeros_and_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """Documented posture: missing usage reads as zeros, the row is still ok."""
    payload = _sse({"type": "response.completed", "response": {"id": "resp_1"}})
    upstream = Upstream(lambda request, n: _sse_response(payload))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": True})

    assert r.status_code == 200
    rows = _ledger_rows(fake_db)
    assert (rows[0][3], rows[0][4], rows[0][8]) == (0, 0, "ok")


def test_completed_event_with_top_level_usage_settles_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """A terminal event that carries usage OUTSIDE 'response' is still read."""
    payload = _sse(_completed_event(prompt=8, completion=1, cached=0, nested=False))
    upstream = Upstream(lambda request, n: _sse_response(payload))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": True})

    assert r.status_code == 200
    rows = _ledger_rows(fake_db)
    assert (rows[0][3], rows[0][4], rows[0][8]) == (8, 1, "ok")


def test_non_json_data_lines_are_ignored_and_completed_still_settles(monkeypatch: pytest.MonkeyPatch) -> None:
    """Comments, invalid JSON and delta events must not stop the terminal scan."""
    completed = json.dumps(_completed_event(prompt=9, completion=3, cached=2)).encode()
    payload = (
        b": keep-alive\n\n"
        b"data: not-json\n\n"
        b'data: {"type": "response.output_text.delta", "delta": "OK"}\n\n'
        b"data: " + completed + b"\n\n"
        b"data: [DONE]\n\n"
    )
    upstream = Upstream(lambda request, n: _sse_response(payload))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": True})

    assert r.status_code == 200
    assert r.content == payload, "noise is relayed untouched"
    rows = _ledger_rows(fake_db)
    assert (rows[0][3], rows[0][4], rows[0][6], rows[0][8]) == (9, 3, 2, "ok")


def test_stream_without_terminal_event_bills_the_documented_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 200 stream that never completes must bill the prompt estimate as error.

    The estimate must cover instructions, tool schemas and non-ASCII text — an
    incomplete stream is the one path where the ledger has no upstream truth.
    """
    payload = _sse({"type": "response.created", "response": {"id": "resp_1"}})
    upstream = Upstream(lambda request, n: _sse_response(payload))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)
    body = {
        "model": MODEL,
        "input": "\u4f60\u597d\u4e16\u754c" * 5,  # non-ASCII: >= 1 token/char
        "instructions": "be terse",
        "tools": [{"type": "function", "name": "f", "parameters": {"type": "object"}}],
        "stream": True,
    }

    r = _post(tc, body)

    assert r.status_code == 200
    assert r.content == payload
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1
    row = rows[0]
    assert row[8] == "error", "an unterminated stream is not a success"
    assert row[3] == rp._responses_prompt_tokens(body), "the ledger bills the documented prompt estimate"
    assert row[3] >= len(body["input"]), "non-ASCII is never under-charged"
    assert row[4] == 0


def test_stream_ending_with_done_only_is_error_and_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"data: [DONE]\n\n"
    upstream = Upstream(lambda request, n: _sse_response(payload))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)
    body = {"model": MODEL, "input": "hello there", "stream": True}

    r = _post(tc, body)

    assert r.status_code == 200
    rows = _ledger_rows(fake_db)
    assert rows[0][8] == "error"
    assert rows[0][3] == rp._responses_prompt_tokens(body)


def test_stream_terminal_line_without_newline_is_not_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec-conforming edge (documented, not a defect): SSE discards a final
    line that never got its line terminator, so the event is not dispatched and
    the stream bills the estimate. SGLang terminates events, so this is a
    robustness note rather than a live failure."""
    payload = b"data: " + json.dumps(_completed_event(prompt=6, completion=2)).encode()
    upstream = Upstream(lambda request, n: _sse_response(payload))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)
    body = {"model": MODEL, "input": "hello there", "stream": True}

    r = _post(tc, body)

    assert r.status_code == 200
    rows = _ledger_rows(fake_db)
    assert rows[0][8] == "error"
    assert rows[0][3] == rp._responses_prompt_tokens(body)


# ---------------------------------------------------------------------------
# 5. non-2xx upstream responses: relayed, settled once, never retried
# ---------------------------------------------------------------------------


def test_stream_non_2xx_is_relayed_and_settled_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 503 in STREAM mode is a body/status answer, not a stream: relay + settle."""
    body_bytes = b'{"error": {"message": "overloaded"}}'
    upstream = Upstream(
        lambda request, n: httpx2.Response(503, content=body_bytes, headers={"content-type": "application/json"})
    )
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": True})

    assert r.status_code == 503
    assert r.content == body_bytes, "the upstream error body is relayed untouched"
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers["x-request-id"]
    assert upstream.calls == 1, "a 5xx answer must NOT be retried (only transport failures are)"
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1 and rows[0][8] == "error"
    assert (rows[0][3], rows[0][4]) == (0, 0)


@pytest.mark.parametrize("status", [400, 429, 500])
def test_json_non_2xx_is_relayed_without_retry(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(status, json={"error": {"message": "upstream says no"}}))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == status
    assert r.json()["error"]["message"] == "upstream says no"
    assert upstream.calls == 1, "a non-2xx answer is terminal for this route"
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1 and rows[0][8] == "error"


def test_json_2xx_non_json_body_settles_zero_usage_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 2xx without parseable JSON is still a served call: ok row, zero usage."""
    upstream = Upstream(
        lambda request, n: httpx2.Response(200, content=b"not-json", headers={"content-type": "text/plain"})
    )
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 200
    assert r.content == b"not-json"
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1
    assert (rows[0][3], rows[0][4], rows[0][8]) == (0, 0, "ok")


def test_json_garbage_usage_never_invents_spend(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "id": "resp_1",
        "object": "response",
        "usage": {"input_tokens": "12", "output_tokens": None, "input_tokens_details": {"cached_tokens": True}},
    }
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=payload))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 200
    rows = _ledger_rows(fake_db)
    assert (rows[0][3], rows[0][4], rows[0][6], rows[0][8]) == (0, 0, 0, "ok")


def test_stream_read_error_mid_stream_settles_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """An upstream read failure after bytes flowed must still write one error row."""

    async def failing_body() -> AsyncIterator[bytes]:
        yield b'data: {"type": "response.created"}\n\n'
        raise httpx2.ReadError("connection reset")

    upstream = Upstream(
        lambda request, n: RecordingResponse(200, content=failing_body(), headers={"content-type": "text/event-stream"})
    )
    tc, fake_db, _, _ = _install(monkeypatch, upstream)
    body = {"model": MODEL, "input": "hello there", "stream": True}

    r = _post(tc, body)  # the ASGI server decides the client-facing status

    assert r.status_code in (200, 500), r.text
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1, f"exactly one settle for a broken stream: {fake_db.settled!r}"
    assert rows[0][8] == "error"
    assert rows[0][3] == rp._responses_prompt_tokens(body)
    assert rp._in_flight == {}, "a broken stream must release its concurrency slot"


# ---------------------------------------------------------------------------
# 6. headers: control-plane visibility, no upstream leakage
# ---------------------------------------------------------------------------


def _gate_with_visibility():
    async def fake_gates(*args: Any, **kwargs: Any):
        return rp._GateOutcome(
            warn_level=95,
            rate_headers={
                "X-RateLimit-Remaining-Requests": "7",
                "X-RateLimit-Remaining-Tokens": "1234",
            },
        )

    return fake_gates


def test_json_headers_name_the_pool_request_and_gate_visibility(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp, "_run_gates", _gate_with_visibility())
    context_window.remember_served_id(BASE, SERVED)
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, _, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 200
    assert json.loads(upstream.requests[0].content)["model"] == SERVED
    assert r.headers["x-pcai-served-model"] == MODEL, "the header is the POOL name, not the served id"
    assert r.headers["x-pcai-endpoint"] == "ep1"
    assert r.headers["x-request-id"] == upstream.requests[0].headers["x-request-id"]
    assert r.headers["x-ratelimit-remaining-requests"] == "7"
    assert r.headers["x-ratelimit-remaining-tokens"] == "1234"
    assert r.headers["x-budget-warning"] == "95% of a period budget consumed"


def test_stream_headers_carry_request_id_and_gate_visibility(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp, "_run_gates", _gate_with_visibility())
    payload = _sse(_completed_event())
    upstream = Upstream(lambda request, n: _sse_response(payload))
    tc, _, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": True})

    assert r.status_code == 200
    assert r.headers["x-pcai-served-model"] == MODEL
    assert r.headers["x-pcai-endpoint"] == "ep1"
    assert r.headers["x-request-id"] == upstream.requests[0].headers["x-request-id"]
    assert r.headers["x-ratelimit-remaining-requests"] == "7"
    assert r.headers["x-budget-warning"] == "95% of a period budget consumed"


def test_upstream_response_headers_are_not_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hop-by-hop hygiene: upstream response headers (and their request id) stay upstream."""
    upstream = Upstream(
        lambda request, n: httpx2.Response(
            200,
            json=_responses_json(),
            headers={"X-Upstream-Secret": "leak", "X-Request-ID": "attacker-controlled"},
        )
    )
    tc, _, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 200
    assert "x-upstream-secret" not in {name.lower() for name in r.headers}
    assert r.headers["x-request-id"] != "attacker-controlled"


def test_upstream_bearer_credential_is_attached_by_reference_and_not_echoed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PCAI_LLM_UPSTREAM_KEY__MY_SECRET", "s3cret")
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    endpoints = [
        Endpoint(id="ep1", model_name=MODEL, base_url=BASE, api_key_secret="my_secret"),
    ]
    tc, _, _, _ = _install(monkeypatch, upstream, endpoints=endpoints)

    r = _post(tc, {"model": MODEL, "input": "hi"})

    assert r.status_code == 200
    assert upstream.requests[0].headers["authorization"] == "Bearer s3cret"
    assert "authorization" not in {name.lower() for name in r.headers}


@pytest.mark.parametrize("stream", [False, True])
def test_offpeak_billing_header_matches_the_ledger_fraction(monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    """X-PCAI-Billing announces the discounted fraction, and the row stores it."""
    from pcai_llm.core import offpeak

    monkeypatch.setattr(offpeak.state, "enabled", True)
    monkeypatch.setattr(offpeak.state, "active", True)
    payload = _sse(_completed_event(prompt=3, completion=1))
    upstream = Upstream(
        lambda request, n: _sse_response(payload) if stream else httpx2.Response(200, json=_responses_json())
    )
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": stream})

    assert r.status_code == 200, r.text
    assert r.headers["x-pcai-billing"] == "offpeak-0.5"
    row = _ledger_rows(fake_db)[0]
    assert row[11] == 0.5, "the ledger stores the same fraction the header announced"


# ---------------------------------------------------------------------------
# 7. body-shape edges (characterise, do not assume)
# ---------------------------------------------------------------------------


def test_input_empty_string_is_relayed(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, _, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": ""})

    assert r.status_code == 200, r.text
    assert upstream.bodies()[0]["input"] == ""


def test_model_non_string_is_coerced_then_treated_as_unregistered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Characterisation: the route str()s 'model', so 123 is a 404 (not a 400).

    Defensible (the route is a passthrough and the ACL/pool lookup operate on
    the string form), but a strict request validator would 400 instead.
    """
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": 123, "input": "hi"})

    assert r.status_code == 404
    assert upstream.calls == 0
    assert _ledger_rows(fake_db) == []


@pytest.mark.parametrize("tools", ["web_search", {"type": "web_search"}, 7, ["not-a-dict"]])
def test_malformed_or_hosted_tools_are_refused_before_upstream(monkeypatch: pytest.MonkeyPatch, tools: Any) -> None:
    """The tool guard is an ALLOWLIST: only client-executed tools may be relayed.

    A non-list 'tools' (or a non-dict entry) is a 400 here, never a blind relay:
    the hosted-tool refusal must not be shape-dependent.
    """
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "tools": tools})

    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "responses_tool_unsupported"
    assert r.json()["detail"]["param"] == "tools"
    assert upstream.calls == 0
    assert _ledger_rows(fake_db) == []


def test_store_false_and_background_false_are_allowed_and_relayed(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, _, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "store": False, "background": False})

    assert r.status_code == 200, r.text
    sent = upstream.bodies()[0]
    assert sent["store"] is False and sent["background"] is False


@pytest.mark.parametrize("previous_response_id", ["", None])
def test_falsy_previous_response_id_is_allowed(monkeypatch: pytest.MonkeyPatch, previous_response_id: Any) -> None:
    """Correct: falsy means 'no resumption requested', so nothing is promised.

    An empty-string id is the client's own invalid value; the upstream owns
    that error and the route must not pretend to resume a conversation.
    """
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, _, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "previous_response_id": previous_response_id})

    assert r.status_code == 200, r.text
    assert upstream.bodies()[0]["previous_response_id"] == previous_response_id


@pytest.mark.parametrize("store", [1, "true"])
def test_truthy_non_boolean_store_is_refused(monkeypatch: pytest.MonkeyPatch, store: Any) -> None:
    """The refusal is truthiness-based: a JSON 1 (or the string "true") is a
    truthy store request, and relaying it would produce the same lying 200 the
    refusal exists to prevent."""
    upstream = Upstream(lambda request, n: httpx2.Response(200, json=_responses_json()))
    tc, fake_db, _, _ = _install(monkeypatch, upstream)

    r = _post(tc, {"model": MODEL, "input": "hi", "store": store})

    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "responses_stateful_unsupported"
    assert upstream.bodies() == []
    assert len(_ledger_rows(fake_db)) == 0


# ---------------------------------------------------------------------------
# 8. resource / lifecycle
# ---------------------------------------------------------------------------


def test_stream_holds_the_concurrency_slot_until_the_body_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    """max_concurrent must bound long-lived streams: the slot belongs to the generator."""
    payload = _sse(_completed_event(prompt=3, completion=1))
    upstream = Upstream(lambda request, n: _sse_response(payload))
    _, _, _, key = _install(monkeypatch, upstream, max_concurrent=1)
    body = {"model": MODEL, "input": "hi", "stream": True}

    async def scenario() -> None:
        first = await rp.responses_passthrough(_make_request(body), key=key)
        assert rp._in_flight.get(key.id) == 1, "the returned stream must still hold its slot"
        with pytest.raises(Exception) as refused:
            await rp.responses_passthrough(_make_request(body), key=key)
        assert getattr(refused.value, "status_code", None) == 429
        iterator = first.body_iterator
        async for _chunk in iterator:
            pass
        assert rp._in_flight == {}, "the slot is released when the body is done"

    asyncio.run(scenario())


def test_stream_closed_before_first_chunk_still_settles_and_closes_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disconnect in the http.response.start window must not lose the row:
    the response-layer backstop finalizes even when the body generator never
    pulled a chunk."""
    responses: list[RecordingResponse] = []

    async def _blocked() -> AsyncIterator[bytes]:
        yield b'data: {"type": "response.created"}\n\n'
        await asyncio.Event().wait()  # never produces the terminal event

    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        response = RecordingResponse(200, content=_blocked(), headers={"content-type": "text/event-stream"})
        responses.append(response)
        return response

    _, fake_db, _, key = _install(monkeypatch, Upstream(respond), max_concurrent=1)
    body = {"model": MODEL, "input": "hello there", "stream": True}

    async def scenario() -> None:
        response = await rp.responses_passthrough(_make_request(body), key=key)
        sent: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        async def receive() -> dict[str, Any]:
            return {"type": "http.disconnect"}

        # Drive the real ASGI path: the disconnect cancels the stream task while
        # it waits on the upstream, and the finally must still finalize.
        await response(
            {"type": "http", "method": "POST", "path": "/v1/responses", "headers": []},
            receive,
            send,
        )

    asyncio.run(scenario())

    rows = _ledger_rows(fake_db)
    assert len(rows) == 1, "upstream spend must be ledgered even if the client vanished"
    assert rows[0][8] == "error"
    assert rows[0][3] == rp._responses_prompt_tokens(body)
    assert responses, "the upstream request was already sent"
    assert responses[0].close_calls >= 1, "the upstream response must be closed"


def test_response_backstop_finalizes_a_never_started_generator(monkeypatch: pytest.MonkeyPatch) -> None:
    """The never-started branch: Starlette sent http.response.start but the
    generator's first __anext__ never ran (a cancellation in that window runs
    no generator body at all, so the generator's finally cannot be the only
    hook that settles and closes)."""
    from starlette.responses import StreamingResponse as _StarletteStreamingResponse

    calls: list[str] = []

    async def finalize() -> None:
        calls.append("finalize")

    async def body() -> AsyncIterator[bytes]:
        yield b"never"

    response = rp._ResponsesStreamingResponse(
        body(),
        status_code=200,
        media_type="text/event-stream",
        finalize=finalize,
        was_started=lambda: False,
    )

    async def scenario() -> None:
        async def _noop(self, scope, receive, send):  # the generator is never pulled
            return None

        monkeypatch.setattr(_StarletteStreamingResponse, "__call__", _noop)

        async def send(message: dict[str, Any]) -> None:
            return None

        async def receive() -> dict[str, Any]:
            return {"type": "http.disconnect"}

        await response({"type": "http", "method": "POST", "path": "/", "headers": []}, receive, send)

    asyncio.run(scenario())
    assert calls == ["finalize"]


def test_stream_generator_close_mid_stream_settles_once_and_closes_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Client disconnect after bytes flowed: one error row, upstream closed, slot freed."""
    chunks = [b'data: {"type": "response.created"}\n\n', b"data: [DONE]\n\n"]
    responses: list[RecordingResponse] = []

    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        response = RecordingResponse(200, content=_async_chunks(chunks), headers={"content-type": "text/event-stream"})
        responses.append(response)
        return response

    _, fake_db, _, key = _install(monkeypatch, Upstream(respond), max_concurrent=1)
    body = {"model": MODEL, "input": "hello there", "stream": True}

    async def scenario() -> bytes:
        response = await rp.responses_passthrough(_make_request(body), key=key)
        iterator = response.body_iterator
        first = await iterator.__anext__()
        await iterator.aclose()
        return first

    first = asyncio.run(scenario())

    assert first.startswith(b"data: ")
    rows = _ledger_rows(fake_db)
    assert len(rows) == 1, f"a mid-stream close settles exactly once: {fake_db.settled!r}"
    assert rows[0][8] == "error"
    assert rows[0][3] == rp._responses_prompt_tokens(body)
    assert responses[0].close_calls >= 1, "the upstream response must be closed on disconnect"
    assert rp._in_flight == {}, "the concurrency slot must be released on disconnect"


def test_json_upstream_response_is_closed_on_success_and_error(monkeypatch: pytest.MonkeyPatch) -> None:
    responses: list[RecordingResponse] = []
    state = {"status": 200}

    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        if state["status"] == 200:
            chunks = [json.dumps(_responses_json()).encode()]
            media = "application/json"
        else:
            chunks = [b'{"error": {"message": "boom"}}']
            media = "application/json"
        response = RecordingResponse(state["status"], content=_async_chunks(chunks), headers={"content-type": media})
        responses.append(response)
        return response

    tc, fake_db, _, _ = _install(monkeypatch, Upstream(respond))

    assert _post(tc, {"model": MODEL, "input": "hi"}).status_code == 200
    state["status"] = 500
    assert _post(tc, {"model": MODEL, "input": "hi"}).status_code == 500

    assert all(response.close_calls >= 1 for response in responses), "every upstream response is closed"
    assert all(response.is_closed for response in responses)
    assert [row[8] for row in _ledger_rows(fake_db)] == ["ok", "error"]


def test_stream_upstream_response_is_closed_on_success_and_non_2xx(monkeypatch: pytest.MonkeyPatch) -> None:
    responses: list[RecordingResponse] = []
    payload = _sse(_completed_event(prompt=2, completion=1))
    state = {"status": 200}

    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        chunks = [payload] if state["status"] == 200 else [b'{"error": "overloaded"}']
        response = RecordingResponse(
            state["status"],
            content=_async_chunks(chunks),
            headers={"content-type": "text/event-stream" if state["status"] == 200 else "application/json"},
        )
        responses.append(response)
        return response

    tc, fake_db, _, _ = _install(monkeypatch, Upstream(respond))

    assert _post(tc, {"model": MODEL, "input": "hi", "stream": True}).status_code == 200
    state["status"] = 503
    assert _post(tc, {"model": MODEL, "input": "hi", "stream": True}).status_code == 503

    assert all(response.close_calls >= 1 for response in responses), "every upstream response is closed"
    assert [row[8] for row in _ledger_rows(fake_db)] == ["ok", "error"]


@pytest.mark.parametrize("stream", [False, True])
def test_transport_failure_releases_the_concurrency_slot(monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        raise httpx2.ConnectError("upstream down")

    tc, _, _, _ = _install(monkeypatch, Upstream(respond), max_concurrent=1)

    r = _post(tc, {"model": MODEL, "input": "hi", "stream": stream})

    assert r.status_code == 502, r.text
    assert rp._in_flight == {}, "the 502 path must release the slot it took at admission"


def test_json_slot_is_released_after_success_and_after_upstream_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = {"status": 200}

    def respond(request: httpx2.Request, n: int) -> httpx2.Response:
        if state["status"] == 200:
            return httpx2.Response(200, json=_responses_json())
        return httpx2.Response(500, json={"error": "boom"})

    tc, _, _, _ = _install(monkeypatch, Upstream(respond), max_concurrent=1)

    assert _post(tc, {"model": MODEL, "input": "hi"}).status_code == 200
    assert rp._in_flight == {}
    state["status"] = 500
    assert _post(tc, {"model": MODEL, "input": "hi"}).status_code == 500
    assert rp._in_flight == {}
