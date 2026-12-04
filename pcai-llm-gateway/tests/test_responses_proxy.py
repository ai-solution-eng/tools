"""Responses passthrough (/v1/responses) — route, refusals, ledger, served-id.

Harness: the test_proxy.py pattern (in-process httpx2.MockTransport upstream,
monkeypatched db handles, no live Postgres). What is asserted here is the
CONTRACT of the passthrough, not the upstream's behaviour:

  * the wire body names the SERVED id (learned from /models), not the pool name
    — SGLang validates /v1/responses strictly (live finding, 2026-12-03);
  * stateful fields and hosted tools are refused up front, never half-served;
  * the ledger settles once from the upstream's own usage (JSON and SSE);
  * control-plane gates still apply (ACL, registration, breaker, request id);
  * the relay is byte-faithful and an incomplete stream still bills the estimate.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_proxy as rp
from pcai_llm.api.auth import KeyRecord
from pcai_llm.core import context_window
from pcai_llm.routing.router import Endpoint, Pool, Router

MODEL = "test-model"
SERVED = "served-model-id"
BASE = "http://fake-upstream/v1"


class FakeDB:
    """Budget engine stub: no budgets configured, low window counters."""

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


def _key(allowed_models: list[str] | None = None) -> KeyRecord:
    return KeyRecord(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="k",
        key_prefix="hllm-XX",
        scopes=["proxy"],
        allowed_models=allowed_models or [],
        rate_limit_rpm=1000,
        rate_limit_tpm=1_000_000,
        max_concurrent=0,
        expires_at=None,
    )


def _install(
    monkeypatch: pytest.MonkeyPatch,
    handler,
    allowed_models: list[str] | None = None,
    endpoints: list[Endpoint] | None = None,
):
    """Wire fake auth + fake db + mock upstream; return (TestClient, FakeDB)."""
    key = _key(allowed_models)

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

    mock_router = Router.with_mock(handler)
    mock_router.set_endpoints(
        MODEL,
        endpoints or [Endpoint(id="ep1", model_name=MODEL, base_url=BASE)],
    )
    monkeypatch.setattr(rp, "model_router", mock_router)

    app = FastAPI()
    app.include_router(rp.router)
    return TestClient(app, raise_server_exceptions=False), fake_db


def _usage_row(fake_db: FakeDB, status: str = "ok") -> tuple:
    rows = [row for row in fake_db.settled if len(row) > 8 and row[8] == status]
    assert rows, f"no settled row with status={status!r}: {fake_db.settled!r}"
    return rows[-1]


def _responses_json(model: str = SERVED, prompt: int = 11, completion: int = 5, cached: int = 2):
    return {
        "id": "resp_1",
        "object": "response",
        "model": model,
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}],
        "usage": {
            "input_tokens": prompt,
            "output_tokens": completion,
            "input_tokens_details": {"cached_tokens": cached},
        },
    }


def _sse_stream(prompt: int = 12, completion: int = 9, cached: int = 3) -> bytes:
    events = [
        'data: {"type": "response.created", "response": {"id": "resp_1"}}',
        "",
        'data: {"type": "response.output_text.delta", "delta": "OK"}',
        "",
        'data: {"type": "response.completed", "response": {"id": "resp_1", "usage": '
        + json.dumps(
            {
                "input_tokens": prompt,
                "output_tokens": completion,
                "input_tokens_details": {"cached_tokens": cached},
            }
        )
        + "}}",
        "",
        "data: [DONE]",
        "",
    ]
    return ("\n".join(events) + "\n").encode()


@pytest.fixture(autouse=True)
def _fresh_context_window():
    context_window.forget_all()
    rp._SERVED_ID_WARNED.clear()
    yield
    context_window.forget_all()
    rp._SERVED_ID_WARNED.clear()


# ---------------------------------------------------------------------------
# happy path: served id on the wire, relayed bytes, settled usage
# ---------------------------------------------------------------------------


def test_responses_relays_and_settles_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        return httpx2.Response(200, json=_responses_json(model=body["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, fake_db = _install(monkeypatch, handler)

    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 200, r.text
    assert r.json()["output"][0]["content"][0]["text"] == "OK"

    # The wire body names the SERVED id, never the pool name.
    assert json.loads(seen[0].content)["model"] == SERVED
    # Control-plane metadata rides the response.
    assert r.headers["x-pcai-served-model"] == MODEL
    assert r.headers["x-request-id"]

    row = _usage_row(fake_db)
    assert row[1] == MODEL
    assert row[2] == "responses"
    assert (row[3], row[4], row[6]) == (11, 5, 2)


def test_responses_falls_back_to_pool_name_when_served_id_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    tc, _ = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 200, r.text
    assert json.loads(seen[0].content)["model"] == MODEL


# ---------------------------------------------------------------------------
# refusals: stateful + hosted tools, never a half-working route
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "param"),
    [
        ({"previous_response_id": "resp_prev"}, "previous_response_id"),
        ({"background": True}, "background"),
        ({"store": True}, "store"),
    ],
)
def test_responses_refuses_stateful_fields(monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any], param: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("a refused request must never reach the upstream")

    tc, fake_db = _install(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "hi", **extra},
        headers={"Authorization": "Bearer hllm-x"},
    )
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "responses_stateful_unsupported"
    assert detail["param"] == param
    assert fake_db.settled == [], "a pre-admission refusal must not write a ledger row"


@pytest.mark.parametrize(
    "tools",
    [
        [{"type": "web_search"}],
        [{"type": "web_search_preview"}],
        [{"type": "computer_use_preview"}],
        [{"type": "web_search_2025_08_26"}],
        [{"type": "COMPUTER_USE"}],
        [{"type": ["x"]}],
        [{"name": "no-type"}],
        [42],
        {"type": "web_search"},
    ],
)
def test_responses_refuses_every_non_client_executed_tool_shape(monkeypatch: pytest.MonkeyPatch, tools: Any) -> None:
    """ALLOWLIST, not denylist: hosted tools execute on the upstream under the
    gateway's credential, and OpenAI keeps adding types/dated variants."""

    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("a refused request must never reach the upstream")

    tc, _ = _install(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "hi", "tools": tools},
        headers={"Authorization": "Bearer hllm-x"},
    )
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "responses_tool_unsupported"


def test_responses_allows_function_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    tc, _ = _install(monkeypatch, handler)
    tools = [
        {"type": "function", "name": "f", "parameters": {"type": "object", "properties": {}}},
        {
            "type": "custom",
            "name": "grammar",
            "format": {"type": "grammar", "syntax": "lark", "definition": "start: /[a-z]+/"},
        },
    ]
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "hi", "tools": tools},
        headers={"Authorization": "Bearer hllm-x"},
    )
    assert r.status_code == 200, r.text
    assert json.loads(seen[0].content)["tools"] == tools


# ---------------------------------------------------------------------------
# control plane: registration, ACL, upstream errors, transport failure
# ---------------------------------------------------------------------------


def test_responses_unknown_model_404(monkeypatch: pytest.MonkeyPatch) -> None:
    tc, _ = _install(monkeypatch, lambda request: httpx2.Response(200, json={}))
    r = tc.post("/v1/responses", json={"model": "nope", "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 404


def test_responses_acl_denied_403(monkeypatch: pytest.MonkeyPatch) -> None:
    tc, _ = _install(monkeypatch, lambda request: httpx2.Response(200, json={}), allowed_models=["other"])
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 403


def test_responses_upstream_error_relayed_and_settled_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, json={"error": {"message": "boom"}})

    tc, fake_db = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 500
    assert r.json()["error"]["message"] == "boom"
    row = _usage_row(fake_db, status="error")
    assert (row[3], row[4]) == (0, 0)


def test_responses_no_healthy_upstream_503_settles_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("no endpoint is healthy")

    tc, fake_db = _install(monkeypatch, handler)
    pool = rp.model_router.pool(MODEL)
    pool.endpoints[0].cooldown_until = time.monotonic() + 60
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 503, r.text
    row = _usage_row(fake_db, status="error")
    assert (row[3], row[4]) == (0, 0)


def test_responses_transport_failure_502(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("upstream down")

    tc, fake_db = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 502
    _usage_row(fake_db, status="error")


def test_responses_retries_on_a_different_endpoint_with_its_own_served_id(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx2.Request] = []
    base2 = "http://second-upstream/v1"

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if request.url.host == "fake-upstream":
            raise httpx2.ConnectError("first endpoint down")
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, "served-first")
    context_window.remember_served_id(base2, "served-second")
    tc, fake_db = _install(
        monkeypatch,
        handler,
        endpoints=[
            Endpoint(id="ep1", model_name=MODEL, base_url=BASE, priority=0),
            Endpoint(id="ep2", model_name=MODEL, base_url=base2, priority=1),
        ],
    )
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 200, r.text
    assert json.loads(seen[-1].content)["model"] == "served-second"
    _usage_row(fake_db, status="error")  # the failed attempt settled its own zero-token row
    _usage_row(fake_db, status="ok")


def test_responses_404_does_not_cool_the_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 404 is a model-NAME mismatch (stale served id), not an endpoint fault:
    cooling the endpoint would take chat traffic down with it."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/models"):
            return httpx2.Response(200, json={"data": [{"id": "relearned"}]})
        return httpx2.Response(404, json={"error": {"message": "The model 'x' does not exist"}})

    context_window.remember_served_id(BASE, "stale-id")
    tc, fake_db = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 404
    assert rp.model_router.pool(MODEL).pick() is not None
    _usage_row(fake_db, status="error")


def test_responses_rejects_a_non_chat_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("a non-chat pool must be refused before the upstream")

    tc, _ = _install(monkeypatch, handler)
    monkeypatch.setattr(rp, "serves_chat", lambda model: False)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 400
    assert "not a chat endpoint" in r.text


def test_responses_json_without_usage_bills_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 2xx with no usable usage must not be a FREE ledger row (the stream twin
    already bills the estimate)."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"id": "resp_x", "object": "response", "output": []})

    tc, fake_db = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "x" * 40}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 200, r.text
    row = _usage_row(fake_db, status="ok")
    assert row[3] > 0, "a 2xx without usage must not settle zero tokens"
    assert row[19] == "token_estimate"


def test_refresh_served_id_relearns_after_forget() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/models"
        return httpx2.Response(200, json={"data": [{"id": "fresh-id"}]})

    context_window.remember_served_id(BASE, "stale-id")
    context_window.forget_served_id(BASE)
    assert context_window.served_id(BASE) is None
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    try:
        learned = asyncio.run(context_window.refresh_served_id(client, BASE, {}))
    finally:
        asyncio.run(client.aclose())
    assert learned == "fresh-id"
    assert context_window.served_id(BASE) == "fresh-id"


# ---------------------------------------------------------------------------
# streaming: byte-faithful relay + usage from response.completed
# ---------------------------------------------------------------------------


def test_responses_stream_relays_bytes_and_settles_completed_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _sse_stream(prompt=12, completion=9, cached=3)

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/responses"
        return httpx2.Response(200, content=payload, headers={"content-type": "text/event-stream"})

    tc, fake_db = _install(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "hi", "stream": True},
        headers={"Authorization": "Bearer hllm-x"},
    )
    assert r.status_code == 200, r.text
    assert r.content == payload, "the SSE stream must be relayed byte-for-byte"
    assert r.headers["content-type"].startswith("text/event-stream")
    row = _usage_row(fake_db)
    assert (row[3], row[4], row[6]) == (12, 9, 3)


def test_responses_stream_incomplete_event_is_success_with_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """response.incomplete is a TERMINAL SUCCESS (max_output_tokens / content
    filter), not a cut stream: its usage is real spend and must not be
    labelled an error."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        payload = (
            b'data: {"type": "response.incomplete", "response": {"id": "r", "usage": '
            b'{"input_tokens": 40, "output_tokens": 25}}}\n\n'
        )
        return httpx2.Response(200, content=payload, headers={"content-type": "text/event-stream"})

    tc, fake_db = _install(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "hi", "stream": True},
        headers={"Authorization": "Bearer hllm-x"},
    )
    assert r.status_code == 200, r.text
    row = _usage_row(fake_db, status="ok")
    assert (row[3], row[4]) == (40, 25)


def test_responses_stream_holds_concurrency_slot_until_body_consumed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler returns long before the body is consumed: the slot must be
    released by the GENERATOR's finally, not by the route (a long stream would
    otherwise bypass max_concurrent)."""
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=_sse_stream(), headers={"content-type": "text/event-stream"})

    mock_router = Router.with_mock(handler)
    monkeypatch.setattr(rp, "model_router", mock_router)
    pool = Pool(endpoints=[Endpoint(id="ep1", model_name=MODEL, base_url=BASE)])

    async def fake_report(*args: Any, **kwargs: Any) -> None:
        return None

    async def fake_settle(*args: Any, **kwargs: Any) -> None:
        calls.append("settle")

    monkeypatch.setattr(pool, "report", fake_report)
    monkeypatch.setattr(rp, "settle", fake_settle)
    release = lambda: calls.append("release")  # test seam

    async def run() -> None:
        resp = await rp._forward_responses_stream(
            pool,
            pool.endpoints[0],
            {"model": MODEL, "input": "hi", "stream": True},
            _key(),
            MODEL,
            5,
            "rid",
            time.monotonic(),
            rp._GateOutcome(),
            1.0,
            release,
        )
        assert calls == [], "the slot must be held until the body is consumed"
        async for _chunk in resp.body_iterator:
            pass
        assert "release" in calls and "settle" in calls
        assert calls.index("release") <= calls.index("settle"), "the sync release runs before the shielded settle"

    asyncio.run(run())


def test_responses_announces_offpeak_billing_header(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    tc, _ = _install(monkeypatch, handler)
    monkeypatch.setattr(rp.offpeak, "effective_for", lambda model, base: 0.5)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers={"Authorization": "Bearer hllm-x"})
    assert r.status_code == 200, r.text
    assert r.headers["x-pcai-billing"] == "offpeak-0.5"


def test_responses_stream_without_terminal_event_bills_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b'data: {"type": "response.created", "response": {"id": "resp_1"}}\n\n'

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=payload, headers={"content-type": "text/event-stream"})

    tc, fake_db = _install(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "some text to estimate", "stream": True},
        headers={"Authorization": "Bearer hllm-x", "Accept": "text/event-stream"},
    )
    assert r.status_code == 200
    row = _usage_row(fake_db, status="error")
    assert row[3] > 0, "an incomplete stream must still bill the prompt estimate"


# ---------------------------------------------------------------------------
# pure helpers: estimator, usage guard, SSE parser, served-id card reader
# ---------------------------------------------------------------------------


def test_estimate_responses_tokens_counts_input_instructions_and_tools() -> None:
    bare = rp._estimate_responses_tokens({"input": "x" * 40})
    richer = rp._estimate_responses_tokens(
        {
            "instructions": "be terse",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "x" * 400}]}],
            "tools": [{"type": "function", "name": "f", "parameters": {"type": "object"}}],
        }
    )
    assert bare > 0
    assert richer > bare + 50
    # Non-ASCII is never under-charged (one token per char, the repo's rule).
    assert rp._estimate_responses_tokens({"input": "\u4f60\u597d"}) >= 2


def test_responses_usage_guard_never_invents_spend() -> None:
    assert rp._responses_usage(None) == (0, 0, 0)
    assert rp._responses_usage({}) == (0, 0, 0)
    assert rp._responses_usage({"usage": "nope"}) == (0, 0, 0)
    assert rp._responses_usage({"usage": {"input_tokens": -1, "output_tokens": True}}) == (0, 0, 0)
    assert rp._responses_usage(
        {"usage": {"input_tokens": 3, "output_tokens": 4, "input_tokens_details": {"cached_tokens": 2}}}
    ) == (3, 4, 2)


def test_sse_usage_parser_survives_arbitrary_chunk_boundaries() -> None:
    payload = _sse_stream(prompt=7, completion=8, cached=1)
    parser = rp._ResponsesSseUsage()
    for index in range(len(payload)):
        parser.feed(payload[index : index + 1])
    assert parser.completed is True
    assert parser.usage == (7, 8, 1)


def test_sse_usage_parser_ignores_noise_and_never_raises() -> None:
    parser = rp._ResponsesSseUsage()
    parser.feed(b": keep-alive\n\ndata: not-json\n\ndata: [DONE]\n\n")
    assert parser.completed is False
    assert parser.usage is None


def test_read_served_id_accepts_both_card_shapes() -> None:
    assert context_window.read_served_id({"data": [{"id": "served"}]}) == "served"
    assert context_window.read_served_id({"models": {"served": {}}}) == "served"
    assert context_window.read_served_id({"data": [{"id": ""}]}) is None
    assert context_window.read_served_id({"data": "nope"}) is None
    assert context_window.read_served_id(None) is None


def test_read_served_id_refuses_to_guess_on_multi_model_cards() -> None:
    """A card listing a base model + LoRA adapters cannot say which one the pool
    was registered for: guessing would send (and bill) the wrong model."""
    card = {"data": [{"id": "base"}, {"id": "adapter"}]}
    assert context_window.read_served_id(card) is None
    assert context_window.read_served_id({"data": [{"id": "base"}, {"id": "base"}]}) == "base"


def test_probe_learns_served_id_alongside_the_window() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/models"
        return httpx2.Response(200, json={"data": [{"id": "served-from-card", "max_model_len": 4096}]})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    try:
        limit = asyncio.run(context_window.probe(client, BASE, {}))
    finally:
        asyncio.run(client.aclose())
    assert limit == 4096
    assert context_window.served_id(BASE) == "served-from-card"
    context_window.forget_all()
    assert context_window.served_id(BASE) is None
