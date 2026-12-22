"""Responses passthrough — Slice A parity (resolution, cache, fit, affinity).

The chat path resolves a NAME through agents -> cascade/alias -> model groups,
gates the request on the model's context window, serves repeated deterministic
requests from the exact-match response cache, and pins a conversation to an
endpoint. /v1/responses did none of that: it went straight from the body's
`model` to a pool lookup, so `auto` and agent names 404'd and a 200k-token
input reached the upstream to be 400'd there.

These tests pin the ported behaviour against the SAME helpers the chat path
uses (no second implementation of any of them), plus the two Responses-specific
adapters: the item-array -> messages view and the `max_output_tokens` clamp.

Harness: the test_responses_proxy.py pattern (in-process MockTransport upstream,
monkeypatched db handles, no live Postgres).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_proxy as rp
from pcai_llm.api.auth import KeyRecord
from pcai_llm.config import settings
from pcai_llm.core import agents as agents_mod
from pcai_llm.core import cascade as cascade_mod
from pcai_llm.core import context_window, response_cache, stickiness
from pcai_llm.core import model_groups as model_groups_mod
from pcai_llm.routing.router import Endpoint, Router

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


def _install(monkeypatch: pytest.MonkeyPatch, handler, endpoints: list[Endpoint] | None = None):
    key = _key()

    import pcai_llm.api.auth as auth_mod

    async def fake_authenticate(plaintext: str) -> KeyRecord:
        return key

    monkeypatch.setattr(auth_mod, "authenticate", fake_authenticate)

    fake_db = FakeDB()
    import pcai_llm.core.budgets as budgets_mod
    import pcai_llm.core.costs as costs_mod

    monkeypatch.setattr(budgets_mod, "db", fake_db)
    monkeypatch.setattr(cascade_mod, "db", fake_db)
    monkeypatch.setattr(costs_mod, "db", fake_db)

    mock_router = Router.with_mock(handler)
    mock_router.set_endpoints(MODEL, endpoints or [Endpoint(id="ep1", model_name=MODEL, base_url=BASE)])
    monkeypatch.setattr(rp, "model_router", mock_router)

    app = FastAPI()
    app.include_router(rp.router)
    return TestClient(app, raise_server_exceptions=False), fake_db, key


def _responses_json(model: str = SERVED, prompt: int = 11, completion: int = 5) -> dict[str, Any]:
    return {
        "id": "resp_1",
        "object": "response",
        "model": model,
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}],
        "usage": {"input_tokens": prompt, "output_tokens": completion},
    }


def _rows(fake_db: FakeDB, status: str) -> list[tuple]:
    return [row for row in fake_db.settled if len(row) > 8 and row[8] == status]


def _async_returns(value: Any):
    """A stand-in for an async helper that always answers `value`."""

    async def _inner(*args: Any, **kwargs: Any) -> Any:
        return value

    return _inner


@pytest.fixture(autouse=True)
def _fresh_context_window():
    context_window.forget_all()
    rp._SERVED_ID_WARNED.clear()
    yield
    context_window.forget_all()
    rp._SERVED_ID_WARNED.clear()


AUTH = {"Authorization": "Bearer hllm-x"}


# ---------------------------------------------------------------------------
# the two Responses-specific adapters (pure)
# ---------------------------------------------------------------------------


def test_responses_messages_maps_a_string_input() -> None:
    assert rp._responses_messages({"input": "hello"}) == [{"role": "user", "content": "hello"}]


def test_responses_messages_maps_role_items_and_drops_tool_plumbing() -> None:
    body = {
        "input": [
            {"role": "user", "content": "weather?"},
            {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": "{}"},
            {"role": "assistant", "content": "sure"},
            {"role": "", "content": "ignored"},
            "junk",
        ]
    }
    # Only ROLE-bearing items map; tool plumbing carries no user text, and the
    # thread key is seeded from the first USER message.
    assert rp._responses_messages(body) == [
        {"role": "user", "content": "weather?"},
        {"role": "assistant", "content": "sure"},
    ]
    assert rp._responses_messages({"input": [{"content": "no role"}]}) == []
    assert rp._responses_messages({}) == []


def test_clamp_lowers_max_output_tokens_to_fit_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp, "_pool_context_limit", lambda name: 4096)
    out = rp._clamp_responses_output({"max_output_tokens": 8000}, MODEL, est_prompt=1000)
    # window - prompt - safety margin, and never above what was asked for
    assert 0 < out["max_output_tokens"] < 8000


def test_clamp_is_a_noop_without_a_known_window_or_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp, "_pool_context_limit", lambda name: None)
    body = {"max_output_tokens": 8000}
    assert rp._clamp_responses_output(body, MODEL, est_prompt=1000) is body
    # an unlearned window with an operator ceiling still clamps to the ceiling
    monkeypatch.setattr(settings, "max_tokens_ceiling", {MODEL: 500})
    assert rp._clamp_responses_output({"max_output_tokens": 8000}, MODEL, 10)["max_output_tokens"] <= 500
    # ...and a value already inside the ceiling is left alone (same object)
    small = {"max_output_tokens": 100}
    assert rp._clamp_responses_output(small, MODEL, 10) is small


# ---------------------------------------------------------------------------
# resolution: alias -> cascade, agent -> pinned model, group -> member
# ---------------------------------------------------------------------------


def test_auto_resolves_through_the_profile_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """`auto` used to 404 here: the route went straight to a pool lookup."""

    async def _order(key_id: uuid.UUID) -> list[str]:
        return [MODEL]

    monkeypatch.setattr(cascade_mod, "profile_order_for_key", _order)
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, _db, _key_rec = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": "auto", "input": "hi"}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert len(seen) == 1, "auto must resolve to a registered model and serve"
    assert json.loads(seen[0].content)["model"] == SERVED


def test_agent_name_resolves_to_its_pinned_model(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = agents_mod.Agent(
        id=uuid.uuid4(),
        name="my-agent",
        description="",
        servers=(),
        model=MODEL,
        system_prompt="",
        enabled=True,
        offered=True,
    )

    async def _for_key(key_id: uuid.UUID) -> list[agents_mod.Agent]:
        return [agent]

    monkeypatch.setattr(agents_mod, "for_key", _for_key)
    monkeypatch.setattr(agents_mod, "pick", lambda agents, name: agent if name == "my-agent" else None)
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, _db, _key_rec = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": "my-agent", "input": "hi"}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert len(seen) == 1, "the agent's pinned model must serve"


def test_agent_not_offered_by_the_profile_is_403(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = agents_mod.Agent(
        id=uuid.uuid4(),
        name="my-agent",
        description="",
        servers=(),
        model=MODEL,
        system_prompt="",
        enabled=True,
        offered=False,
    )

    async def _for_key(key_id: uuid.UUID) -> list[agents_mod.Agent]:
        return [agent]

    monkeypatch.setattr(agents_mod, "for_key", _for_key)
    monkeypatch.setattr(agents_mod, "pick", lambda agents, name: agent if name == "my-agent" else None)

    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("a refused agent request must never reach the upstream")

    tc, fake_db, _key_rec = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": "my-agent", "input": "hi"}, headers=AUTH)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["type"] == "agent_not_offered"
    assert fake_db.settled == [], "a pre-admission refusal writes no ledger row"


def test_group_name_resolves_to_a_member(monkeypatch: pytest.MonkeyPatch) -> None:
    group = model_groups_mod.ModelGroup(name="grp", model_type="chat", policy="load", members=(MODEL,), description="")
    monkeypatch.setattr(rp, "_groups_load", _async_returns({"grp": group}))
    monkeypatch.setattr(rp, "_group_by_name", lambda name: group if name == "grp" else None)
    monkeypatch.setattr(rp, "_eligible_members", lambda g, k: [MODEL])
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, _db, _key_rec = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": "grp", "input": "hi"}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert len(seen) == 1, "a group must resolve to a member pool before serving"


# ---------------------------------------------------------------------------
# context fit + output clamp
# ---------------------------------------------------------------------------


def test_context_fit_refuses_an_oversized_prompt_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp, "_pool_context_limit", lambda name: 500)

    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("an oversized prompt must be refused before the upstream")

    tc, fake_db, _key_rec = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "x" * 8000}, headers=AUTH)
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "context_length_exceeded"
    assert fake_db.settled == []


def test_the_clamped_cap_reaches_the_wire_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp, "_pool_context_limit", lambda name: 4096)
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, _db, _key_rec = _install(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "x" * 4000, "max_output_tokens": 8000},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    assert 0 < seen[0]["max_output_tokens"] < 8000


# ---------------------------------------------------------------------------
# server-side tool relay (Slice D) — the route wiring, not the loop itself
# ---------------------------------------------------------------------------


def test_the_relay_executes_tools_and_returns_the_final_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """X-PCAI-Execute-Tools: the GATEWAY runs the tool loop, so one client
    request comes back as the model's final answer with the tool already
    executed. The loop's own semantics are pinned in
    tests/test_responses_relay_loop.py; this pins the route wiring."""
    from pcai_llm.mcpf import federation

    async def _grants(key_id: uuid.UUID) -> set[tuple[str, str]]:
        return {("logsearch", "search_logs")}

    async def _denies(key_id: uuid.UUID) -> set[tuple[str, str]]:
        return set()

    monkeypatch.setattr(federation, "load_grants", _grants)
    monkeypatch.setattr(federation, "load_denies", _denies)

    async def _catalog(key, relay_grants, requested_servers=None, denies=None):
        # denies kwarg (audit 2026-12-22 P3): _relay_catalog accepts the caller's
        # already-loaded deny set so scope mode does not read it twice.
        return (
            [
                {
                    "server": "logsearch",
                    "tool": "search_logs",
                    "description": "read a value",
                    "inputSchema": {"type": "object", "properties": {"city": {"type": "string"}}},
                }
            ],
            {("logsearch", "search_logs")},
        )

    monkeypatch.setattr(rp, "_relay_catalog", _catalog)

    executed: list[tuple[str, str, dict]] = []

    async def _executor(key, request_id, *, grants=None, served_model="", pin_verdicts=None):
        async def execute(server: str, tool: str, arguments: dict):
            executed.append((server, tool, arguments))
            return True, {"temp_f": 41}

        return execute

    monkeypatch.setattr(rp, "_relay_executor", _executor)

    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        seen.append(body)
        if len(seen) == 1:
            return httpx2.Response(
                200,
                json={
                    "id": "resp_1",
                    "object": "response",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_1",
                            "call_id": "call_1",
                            "name": "logsearch__search_logs",
                            "arguments": '{"city": "Boston"}',
                            "status": "completed",
                        }
                    ],
                    "usage": {"input_tokens": 10, "output_tokens": 4},
                },
            )
        return httpx2.Response(
            200,
            json={
                "id": "resp_2",
                "object": "response",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "41F in Boston"}],
                    }
                ],
                "usage": {"input_tokens": 30, "output_tokens": 6},
            },
        )

    context_window.remember_served_id(BASE, SERVED)
    tc, fake_db, _key_rec = _install(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "what is it in Boston?"},
        headers={**AUTH, "x-pcai-execute-tools": "1"},
    )
    assert r.status_code == 200, r.text
    assert executed == [("logsearch", "search_logs", {"city": "Boston"})], "the gateway must execute the call"
    assert len(seen) == 2, "one call per loop iteration"
    items = seen[1]["input"]
    assert any(i.get("type") == "function_call_output" for i in items), "the result rides back up"
    assert r.json()["output"][0]["content"][0]["text"] == "41F in Boston"
    assert r.headers["x-pcai-relay"] == "iterations=2"
    assert _rows(fake_db, "ok"), "the relayed turn settles once"


def test_a_streamed_relay_request_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("a refused stream must never reach the upstream")

    tc, fake_db, _key_rec = _install(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "hi", "stream": True},
        headers={**AUTH, "x-pcai-execute-tools": "1"},
    )
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "relay_stream_unsupported"
    assert fake_db.settled == []


# ---------------------------------------------------------------------------
# gateway-side conversation state: store / previous_response_id (2026-12-04)
# ---------------------------------------------------------------------------


def test_store_true_saves_the_output_items(monkeypatch: pytest.MonkeyPatch) -> None:
    from pcai_llm.core import responses_store

    saved: dict[str, Any] = {}

    async def _save(key_id, response_id, model, output, ttl_s=86400):
        saved.update(id=response_id, model=model, output=output)

    monkeypatch.setattr(responses_store, "save", _save)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, _db, _key_rec = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi", "store": True}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert saved.get("id") == "resp_1", "the gateway must hold the response it said it stored"
    assert saved.get("output"), "the output items are what a resume replays"


def test_previous_response_id_prepends_the_stored_items(monkeypatch: pytest.MonkeyPatch) -> None:
    from pcai_llm.core import responses_store

    async def _load(key_id, response_id):
        assert response_id == "resp_prev"
        return [
            {"role": "user", "content": "first"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]},
        ]

    monkeypatch.setattr(responses_store, "load", _load)
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, _db, _key_rec = _install(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "second", "previous_response_id": "resp_prev"},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    items = seen[0]["input"]
    assert items[0]["content"] == "first", "the stored turn is replayed first"
    assert items[-1]["content"] == "second", "the new turn comes last"
    assert "previous_response_id" not in seen[0], "the field must not reach an upstream that 400s it"


def test_an_unknown_previous_response_id_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    from pcai_llm.core import responses_store

    async def _load(key_id, response_id):
        return None

    monkeypatch.setattr(responses_store, "load", _load)

    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("an unknown prior response must not reach the upstream")

    tc, fake_db, _key_rec = _install(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "hi", "previous_response_id": "resp_nope"},
        headers=AUTH,
    )
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["code"] == "previous_response_not_found"
    assert fake_db.settled == []


def test_the_decision_model_is_consulted_when_routing_this_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gap this closes: with `decision_mode: active` and a decision model
    configured, `routing` on /v1/responses must ask THAT model - not silently
    fall back to the heuristics while the chat route uses d3-turbo. A different
    quality of decision that still looks like it works is the worst outcome."""
    from pcai_llm.core import routing_config

    asked: list[str] = []

    async def _settings() -> dict[str, Any]:
        return {
            "mode": "active",
            "model": "d3-turbo",
            "prompt": "",
            "min_confidence": 0.6,
            "timeout_ms": 2500,
            "switch_margin": 0.1,
            "cost_weight": "none",
            "modalities": {},
            "cards": {},
        }

    monkeypatch.setattr(routing_config, "decision_settings", _settings)

    def _caller(model, policy, **kwargs):
        asked.append(model)

        async def _call(state, instructions, candidates, timeout_ms, images=None):
            return {
                "answers": {
                    "answer": {
                        "type": "choice",
                        "choice": candidates[0],
                        "confidence": 0.99,
                        "probabilities": {candidates[0]: 0.99},
                    }
                }
            }

        return _call

    monkeypatch.setattr(rp, "_decision_caller", _caller)

    async def _order(key_id: uuid.UUID) -> list[str]:
        return [MODEL]

    # The handler calls its OWN imported reference, not the cascade module's.
    monkeypatch.setattr(rp, "profile_order_for_key", _order)

    # The resolver gates on the PROFILE's routing policy; this key is opted in.
    async def _profile_policy(user_id: uuid.UUID) -> tuple[str, str]:
        return "active", ""

    from pcai_llm.core import model_routing

    monkeypatch.setattr(model_routing, "profile_routing_config", _profile_policy)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, _db, _key_rec = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": "routing", "input": "hi"}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert asked == ["d3-turbo"], "the configured decision model must be asked, not bypassed"


# ---------------------------------------------------------------------------
# exact-match response cache
# ---------------------------------------------------------------------------


def _install_cache(monkeypatch: pytest.MonkeyPatch, handler) -> tuple[TestClient, FakeDB, dict[str, bytes]]:
    store: dict[str, bytes] = {}
    monkeypatch.setattr(response_cache, "mode", lambda: "active")

    async def _lookup(key_id: uuid.UUID, model: str, req_hash: str) -> bytes | None:
        return store.get(req_hash)

    async def _store(key_id: uuid.UUID, model: str, req_hash: str, body: bytes) -> None:
        store[req_hash] = body

    monkeypatch.setattr(response_cache, "lookup", _lookup)
    monkeypatch.setattr(response_cache, "store", _store)
    tc, fake_db, _key_rec = _install(monkeypatch, handler)
    return tc, fake_db, store


def test_a_cache_hit_skips_the_upstream_and_ledgers_cache_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, fake_db, store = _install_cache(monkeypatch, handler)
    body = {"model": MODEL, "input": "hi", "temperature": 0}

    first = tc.post("/v1/responses", json=body, headers=AUTH)
    assert first.status_code == 200, first.text
    assert len(calls) == 1 and len(store) == 1, "a miss must serve AND store the final bytes"

    second = tc.post("/v1/responses", json=body, headers=AUTH)
    assert second.status_code == 200, second.text
    assert len(calls) == 1, "a hit must not call the upstream at all"
    assert second.headers["x-cache"] == "HIT"
    assert second.content == first.content
    hits = _rows(fake_db, "cache_hit")
    assert hits, "a hit writes a cache_hit ledger row (served from our store, billed zero)"


def test_a_streaming_request_is_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """`eligible()` rejects streams: the cache stores whole JSON bodies only."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=b'data: {"type": "response.completed"}\n\n',
            headers={"content-type": "text/event-stream"},
        )

    context_window.remember_served_id(BASE, SERVED)
    tc, _fake_db, store = _install_cache(monkeypatch, handler)
    r = tc.post(
        "/v1/responses",
        json={"model": MODEL, "input": "hi", "temperature": 0, "stream": True},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    assert store == {}, "a streamed answer must never be stored as a cached body"


# ---------------------------------------------------------------------------
# session affinity
# ---------------------------------------------------------------------------


def test_affinity_prefers_the_pinned_endpoint_and_refreshes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "session_affinity_enabled", True)
    seen: list[httpx2.Request] = []
    pins: list[tuple[str, str]] = []

    async def _get_pin(key_id: uuid.UUID, session: str, ttl: int) -> str:
        return "ep2"

    async def _set_pin(key_id: uuid.UUID, session: str, endpoint_id: str) -> None:
        pins.append((session, endpoint_id))

    async def _drop_pin(key_id: uuid.UUID, session: str) -> None:  # pragma: no cover - not hit here
        return None

    monkeypatch.setattr(stickiness, "get_endpoint_pin", _get_pin)
    monkeypatch.setattr(stickiness, "set_endpoint_pin", _set_pin)
    monkeypatch.setattr(stickiness, "drop_endpoint_pin", _drop_pin)

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    endpoints = [
        Endpoint(id="ep1", model_name=MODEL, base_url="http://one/v1"),
        Endpoint(id="ep2", model_name=MODEL, base_url="http://two/v1"),
    ]
    tc, _db, _key_rec = _install(monkeypatch, handler, endpoints=endpoints)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert str(seen[0].url).startswith("http://two/v1"), "the pinned endpoint must serve"
    assert pins and pins[-1][1] == "ep2", "a 2xx must refresh the pin for the serving endpoint"


def test_affinity_pin_is_dropped_when_no_endpoint_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A whole pool in cooldown is the one failure a pin cannot recover from:
    the next turn must re-pick fresh instead of preferring a dead endpoint.
    (Found by the cross-verify review — the chat path drops it at this seam.)"""
    import time as _time

    monkeypatch.setattr(settings, "session_affinity_enabled", True)
    dropped: list[str] = []

    async def _get_pin(key_id: uuid.UUID, session: str, ttl: int) -> str:
        return "ep1"

    async def _set_pin(key_id: uuid.UUID, session: str, endpoint_id: str) -> None:  # pragma: no cover
        return None

    async def _drop_pin(key_id: uuid.UUID, session: str) -> None:
        dropped.append(session)

    monkeypatch.setattr(stickiness, "get_endpoint_pin", _get_pin)
    monkeypatch.setattr(stickiness, "set_endpoint_pin", _set_pin)
    monkeypatch.setattr(stickiness, "drop_endpoint_pin", _drop_pin)

    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("no endpoint is healthy: nothing may reach the upstream")

    # TWO cooling endpoints: endpoint pin reads/writes are skipped for a
    # single-endpoint pool (a pin cannot change its pick(), 2026-12-20), so
    # the dead-pool pin drop is a multi-endpoint behaviour.
    cooling = [
        Endpoint(id="ep1", model_name=MODEL, base_url=BASE, cooldown_until=_time.monotonic() + 600),
        Endpoint(id="ep2", model_name=MODEL, base_url=BASE, cooldown_until=_time.monotonic() + 600),
    ]
    tc, fake_db, _key_rec = _install(monkeypatch, handler, endpoints=cooling)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers=AUTH)
    assert r.status_code == 503, r.text
    assert dropped, "the dead pool's pin must be dropped so the next turn re-picks"
    assert _rows(fake_db, "error"), "the refusal is still visible in the ledger"
