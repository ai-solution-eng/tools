"""Responses passthrough — Slice B (guardrails) + Slice C (canonical capture).

Guardrails run on the SAME runners the chat path uses (`run_pre_call` /
`run_post_call`); what is new is the adapter that writes a masked text back
into a Responses item array, and the decision to REFUSE a streamed request when
a post_call guard is attached (the route relays upstream SSE bytes and cannot
inspect them mid-flight, and streaming an unfiltered answer past a compliance
guard is worse than refusing).

Canonical capture is INPUT-only, exactly like the chat path: the store
converges on the client's next full-history turn.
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
from pcai_llm.core import canonical, context_window, guardrails
from pcai_llm.core import cascade as cascade_mod
from pcai_llm.routing.router import Endpoint, Router

MODEL = "test-model"
SERVED = "served-model-id"
BASE = "http://fake-upstream/v1"
AUTH = {"Authorization": "Bearer hllm-x"}


class FakeDB:
    def __init__(self) -> None:
        self.settled: list[tuple] = []

    async def fetch(self, sql: str, *args: Any):
        return []

    async def fetchrow(self, sql: str, *args: Any):
        # A profile lookup must read as "no profile" (cascade reads
        # row["model_order"]); the rate-window upsert asserts a RETURNING row,
        # so everything else answers with the window counters a real upsert
        # would.
        if "profiles" in sql:
            return None
        return {"requests": 1, "tokens": 10}

    async def execute(self, sql: str, *args: Any):
        self.settled.append(args)
        return "INSERT 0 1"


def _key() -> KeyRecord:
    return KeyRecord(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="k",
        key_prefix="hllm-XX",
        scopes=["proxy"],
        allowed_models=[],
        rate_limit_rpm=1000,
        rate_limit_tpm=1_000_000,
        max_concurrent=0,
        expires_at=None,
    )


def _install(monkeypatch: pytest.MonkeyPatch, handler):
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
    mock_router.set_endpoints(MODEL, [Endpoint(id="ep1", model_name=MODEL, base_url=BASE)])
    monkeypatch.setattr(rp, "model_router", mock_router)

    app = FastAPI()
    app.include_router(rp.router)
    return TestClient(app, raise_server_exceptions=False), fake_db, key


def _responses_json(text: str = "OK", model: str = SERVED) -> dict[str, Any]:
    return {
        "id": "resp_1",
        "object": "response",
        "model": model,
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        ],
        "usage": {"input_tokens": 11, "output_tokens": 5},
    }


def _guard(mode: str, keywords: list[str], action: str = "block") -> guardrails.GuardrailSpec:
    return guardrails.GuardrailSpec(
        id=uuid.uuid4(),
        name=f"g-{mode}-{action}",
        mode=mode,
        engine="blocklist",
        config={"keywords": keywords, "action": action},
        enabled=True,
    )


def _guards(monkeypatch: pytest.MonkeyPatch, guards: list[guardrails.GuardrailSpec]) -> None:
    async def _for_model(model: str) -> list[guardrails.GuardrailSpec]:
        return guards

    monkeypatch.setattr(guardrails, "guardrails_for_model", _for_model)


def _rows(fake_db: FakeDB, status: str) -> list[tuple]:
    return [row for row in fake_db.settled if len(row) > 8 and row[8] == status]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    context_window.forget_all()
    rp._SERVED_ID_WARNED.clear()
    # Canonical capture is fire-and-forget and would touch the real pool; the
    # capture test turns it back on for itself.
    monkeypatch.setattr(settings, "canonical_conversations", False)


def test_pre_call_block_blocks_before_the_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    _guards(monkeypatch, [_guard("pre_call", ["secret"])])

    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("a blocked request must never reach the upstream")

    tc, fake_db, _k = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "tell me the secret"}, headers=AUTH)
    assert r.status_code == 400, r.text
    assert "blocked by guardrail" in r.json()["detail"]
    rows = _rows(fake_db, "guardrail_blocked")
    assert rows, "a policy block is a ledgered outcome, not a silent refusal"


def test_pre_call_mask_rewrites_the_input_on_the_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    _guards(monkeypatch, [_guard("pre_call", ["secret"], action="mask")])
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, _db, _k = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "the secret is out"}, headers=AUTH)
    assert r.status_code == 200, r.text
    sent = seen[0]["input"]
    assert "secret" not in sent.lower(), "the masked text is what the upstream must see"
    assert "[REDACTED]" in sent


def test_post_call_mask_rewrites_the_answer_and_names_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    _guards(monkeypatch, [_guard("post_call", ["OK"], action="mask")])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, json=_responses_json(text="this OK is fine", model=json.loads(request.content)["model"])
        )

    context_window.remember_served_id(BASE, SERVED)
    tc, _db, _k = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers=AUTH)
    assert r.status_code == 200, r.text
    text = r.json()["output"][0]["content"][0]["text"]
    assert "OK" not in text, "the masked answer is what the caller receives"
    assert r.headers.get("x-pcai-guardrail-modified"), "the mask is announced, like the chat path"


def test_post_call_block_returns_400_and_ledgers(monkeypatch: pytest.MonkeyPatch) -> None:
    _guards(monkeypatch, [_guard("post_call", ["OK"])])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=_responses_json(model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, fake_db, _k = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers=AUTH)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "guardrail_blocked"
    assert _rows(fake_db, "guardrail_blocked"), "a post-call block is ledgered"


def test_a_streamed_request_with_a_post_call_guard_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Relaying upstream SSE bytes means the answer cannot be inspected before
    it reaches the client. Refusing beats streaming an unfiltered answer past a
    compliance guard."""
    _guards(monkeypatch, [_guard("post_call", ["OK"], action="mask")])

    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - must not run
        raise AssertionError("a refused stream must never reach the upstream")

    tc, fake_db, _k = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi", "stream": True}, headers=AUTH)
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "guardrail_stream_unsupported"
    assert fake_db.settled == [], "the refusal happens before admission"


def test_no_guardrails_leaves_the_answer_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    _guards(monkeypatch, [])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=_responses_json(text="OK", model=json.loads(request.content)["model"]))

    context_window.remember_served_id(BASE, SERVED)
    tc, _db, _k = _install(monkeypatch, handler)
    r = tc.post("/v1/responses", json={"model": MODEL, "input": "hi"}, headers=AUTH)
    assert r.status_code == 200
    assert r.json()["output"][0]["content"][0]["text"] == "OK"
    assert "x-pcai-guardrail-modified" not in r.headers


def test_canonical_capture_stores_the_responses_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store is INPUT-only and reads a chat message list; the item array is
    captured through its role-bearing view."""
    saved: dict[str, Any] = {}

    async def _load_row(db_: Any, key_id: uuid.UUID, thread_id: str) -> tuple[list[dict], int]:
        return [], 0

    async def _save(
        db_: Any,
        key_id: uuid.UUID,
        thread_id: str,
        messages: list[dict],
        iterations: int,
        *,
        append_from: int | None = None,
    ) -> None:
        # P1-3 append-only store: canonical.save now takes keyword-only
        # append_from (None = replace). This capture test only reads `messages`.
        saved["thread"] = thread_id
        saved["messages"] = messages
        saved["append_from"] = append_from

    monkeypatch.setattr(canonical, "load_row", _load_row)
    monkeypatch.setattr(canonical, "save", _save)
    monkeypatch.setattr(settings, "canonical_conversations", True)
    monkeypatch.setattr(settings, "canonical_skip_title_requests", False)

    body = {
        "model": MODEL,
        "input": [
            {"role": "user", "content": "weather?"},
            {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": "{}"},
        ],
    }
    import asyncio

    asyncio.run(rp._capture_chat_canonical(_key(), {"messages": rp._responses_messages(body)}, ""))
    assert saved.get("thread"), "a user-seeded conversation must be fingerprinted and stored"
    assert saved["messages"] == [{"role": "user", "content": "weather?"}], (
        "tool plumbing carries no user text and must not enter the canonical row"
    )
