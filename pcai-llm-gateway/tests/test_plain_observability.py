"""Plain-path observability + single-endpoint pin skip (gateway hygiene, 2026-12-20).

A1 — plain-path timing split (the benchmark could not tell gateway pre-work
from upstream queueing on /v1/chat/completions):

* `gateway_plain_pre_upstream_seconds{model}` — ONE observation per plain
  stream, just before the FIRST upstream send, labelled by the model the
  first attempt serves (a failover hop keeps the first clock / label).
* `X-PCAI-Upstream-TTFT-Ms` — first upstream send -> first SSE data byte,
  emitted only when the TTFT peek timed that byte (no header on non-stream
  responses, error bodies, or with the gate disabled).
* ONE rich `proxy request_id=...` access line from `_StreamLedger.finish()`
  after settle + pin: pre_upstream_ms, upstream_first_data_ms, stream_ms,
  settle_ms, pin_ms, total_ms, endpoint_id, with latency_ms retained. The
  non-stream call sites keep the exact legacy line shape.

A2 — endpoint-affinity pin DB ops are a pure no-op for a single-endpoint
pool, so the chat (streaming + non-streaming) and /responses paths skip the
`get_endpoint_pin` SELECT and the `set`/`drop` writes there; a two-endpoint
pool keeps reading and refreshing the pin (group pins are never gated).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_proxy
from pcai_llm.api.auth import KeyRecord
from pcai_llm.config import settings
from pcai_llm.core import budgets as budgets_mod
from pcai_llm.core import cascade as cascade_mod
from pcai_llm.core import costs as costs_mod
from pcai_llm.core import metrics, stickiness
from pcai_llm.routing.router import Endpoint, Router

MODEL = "test-model"
FB_MODEL = "fb-model"
SESSION = "sess-1"
AUTH = {"Authorization": "Bearer hllm-x"}
PROMPT = [{"role": "user", "content": "hello"}]

SSE_BODY = (
    b'data: {"id":"c","choices":[{"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
    b'data: {"id":"c","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
    b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}\n\n'
    b"data: [DONE]\n\n"
)


class FakeDB:
    """Budget/rate stubs PLUS an in-memory model_stickiness table."""

    def __init__(self) -> None:
        self.sticky: dict[tuple[Any, str], tuple[str, float]] = {}
        self.settled: list[tuple] = []

    async def fetch(self, sql: str, *args: Any):
        return []

    async def fetchrow(self, sql: str, *args: Any):
        if "FROM model_stickiness" in sql:
            row = self.sticky.get((args[0], args[1]))
            if row is None:
                return None
            return {"model": row[0], "age_s": row[1]}
        if "profiles" in sql:
            return None
        return {"requests": 1, "tokens": 10}

    async def execute(self, sql: str, *args: Any):
        if "INSERT INTO model_stickiness" in sql:
            self.sticky[(args[0], args[1])] = (args[2], 0.0)
            return "OK"
        if "DELETE FROM model_stickiness" in sql:
            self.sticky.pop((args[0], args[1]), None)
            return "OK"
        self.settled.append((sql, args))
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


def _endpoint(ep_id: str, *, model: str = MODEL, priority: int = 0) -> Endpoint:
    return Endpoint(id=ep_id, model_name=model, base_url=f"http://{ep_id}/v1", priority=priority)


def _wire_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    endpoints: list[Endpoint],
    affinity: bool = False,
    fb_endpoints: list[Endpoint] | None = None,
    fail: frozenset[str] = frozenset(),
):
    """Fake auth + FakeDB + mock router; returns (client, fake_db, router, seen, key)."""
    key = _key()

    import pcai_llm.api.auth as auth_mod

    async def fake_authenticate(plaintext: str) -> KeyRecord:
        return key

    monkeypatch.setattr(auth_mod, "authenticate", fake_authenticate)

    fake_db = FakeDB()
    monkeypatch.setattr(budgets_mod, "db", fake_db)
    monkeypatch.setattr(cascade_mod, "db", fake_db)
    monkeypatch.setattr(costs_mod, "db", fake_db)
    monkeypatch.setattr(stickiness, "db", fake_db)
    monkeypatch.setattr(settings, "session_affinity_enabled", affinity)

    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        payload = json.loads(request.content or b"{}")
        served = str(payload.get("model") or "")
        seen.append({"url": str(request.url), "model": served})
        if served in fail:
            return httpx2.Response(500, json={"error": "boom"})
        if payload.get("stream"):
            return httpx2.Response(200, content=SSE_BODY, headers={"content-type": "text/event-stream"})
        return httpx2.Response(
            200,
            json={
                "id": "cmpl-1",
                "object": "chat.completion",
                "model": served,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16},
            },
        )

    mock_router = Router.with_mock(handler)
    mock_router.set_endpoints(MODEL, endpoints)
    if fb_endpoints is not None:
        mock_router.set_endpoints(FB_MODEL, fb_endpoints)
    monkeypatch.setattr(routes_proxy, "model_router", mock_router)

    app = FastAPI()
    app.include_router(routes_proxy.router)
    tc = TestClient(app, raise_server_exceptions=False)
    return tc, fake_db, mock_router, seen, key


class _PinSpies:
    """Record endpoint-pin DB calls (installed over the stickiness functions)."""

    def __init__(self) -> None:
        self.get_calls: list[tuple[Any, str, int]] = []
        self.set_calls: list[tuple[Any, str, str]] = []
        self.drop_calls: list[tuple[Any, str]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _get(key_id: Any, session: str, ttl: int) -> str | None:
            self.get_calls.append((key_id, session, ttl))
            return None

        async def _set(key_id: Any, session: str, endpoint_id: str) -> None:
            self.set_calls.append((key_id, session, endpoint_id))

        async def _drop(key_id: Any, session: str) -> None:
            self.drop_calls.append((key_id, session))

        monkeypatch.setattr(stickiness, "get_endpoint_pin", _get)
        monkeypatch.setattr(stickiness, "set_endpoint_pin", _set)
        monkeypatch.setattr(stickiness, "drop_endpoint_pin", _drop)


def _proxy_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == "pcai_llm.api.routes_proxy" and "proxy request_id=" in rec.getMessage()
    ]


def _field(line: str, name: str) -> int:
    m = re.search(rf" {re.escape(name)}=(-?\d+)", line)
    assert m is not None, f"{name} missing from {line!r}"
    return int(m.group(1))


def _hist_count(hist: Any, **labels: str) -> float:
    """Observed-sample count for one labelled histogram child (as test_metrics)."""
    for family in hist.collect():
        for sample in family.samples:
            if sample.name.endswith("_count") and sample.labels == labels:
                return sample.value
    return 0.0


def _stream_chat_post(tc: TestClient, session: str = SESSION):
    return tc.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": PROMPT, "stream": True},
        headers={**AUTH, "X-PCAI-Session": session},
    )


# ---------------------------------------------------------------------------
# A1 — header + histogram unit surface
# ---------------------------------------------------------------------------


def test_relay_headers_emits_upstream_ttft_only_when_provided() -> None:
    base = routes_proxy._relay_headers({"X-Request-ID": "r1"}, "r1")
    assert "X-PCAI-Upstream-TTFT-Ms" not in base
    out = routes_proxy._relay_headers({"X-Request-ID": "r1"}, "r1", upstream_ttft_ms=123.6)
    assert out["X-PCAI-Upstream-TTFT-Ms"] == "124"
    clamped = routes_proxy._relay_headers({}, "r1", upstream_ttft_ms=-3.2)
    assert clamped["X-PCAI-Upstream-TTFT-Ms"] == "0"


def test_plain_pre_upstream_helper_drops_invalid_values() -> None:
    pytest.importorskip("prometheus_client")
    before = _hist_count(metrics.PLAIN_PRE_UPSTREAM, model="obs-guard")
    for bad in (-0.001, float("nan")):
        metrics.observe_plain_pre_upstream("obs-guard", bad)
    assert _hist_count(metrics.PLAIN_PRE_UPSTREAM, model="obs-guard") == before
    metrics.observe_plain_pre_upstream("obs-guard", 0.25)
    assert _hist_count(metrics.PLAIN_PRE_UPSTREAM, model="obs-guard") == before + 1


# ---------------------------------------------------------------------------
# A1 — plain streaming end to end: histogram + header + rich access line
# ---------------------------------------------------------------------------


def test_plain_stream_observes_pre_upstream_header_and_rich_access_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pytest.importorskip("prometheus_client")
    caplog.set_level(logging.INFO, logger="pcai_llm.api.routes_proxy")
    tc, _db, _router, _seen, _key = _wire_env(
        monkeypatch, endpoints=[_endpoint("ep1", priority=0), _endpoint("ep2", priority=1)]
    )
    before_pre = _hist_count(metrics.PLAIN_PRE_UPSTREAM, model=MODEL)
    before_ttft = _hist_count(metrics.TTFT, model=MODEL)
    r = tc.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": PROMPT, "stream": True},
        headers=dict(AUTH),
    )
    assert r.status_code == 200, r.text
    assert "data:" in r.text
    assert _hist_count(metrics.PLAIN_PRE_UPSTREAM, model=MODEL) == before_pre + 1
    # gateway_ttft_seconds still fires on the first byte: the new histogram is
    # the pre-work half of the SAME request, not a replacement.
    assert _hist_count(metrics.TTFT, model=MODEL) == before_ttft + 1

    header = r.headers.get("x-pcai-upstream-ttft-ms")
    assert header is not None, "streaming response must carry X-PCAI-Upstream-TTFT-Ms"
    assert header.isdigit() and int(header) >= 0

    rid = r.headers["x-request-id"]
    lines = [line for line in _proxy_lines(caplog) if f"request_id={rid}" in line]
    assert len(lines) == 1, f"expected ONE access line after settle+pin, got {lines!r}"
    line = lines[0]
    assert "status=ok" in line and "latency_ms=" in line, "legacy grep fields must remain"
    assert "endpoint_id=ep1" in line
    pre = _field(line, "pre_upstream_ms")
    first = _field(line, "upstream_first_data_ms")
    stream = _field(line, "stream_ms")
    settle = _field(line, "settle_ms")
    pin = _field(line, "pin_ms")
    total = _field(line, "total_ms")
    assert all(v >= 0 for v in (pre, first, stream, settle, pin, total))
    # total = handler start -> after settle+pin, so it covers each part. Each
    # field is independently rounded to int ms, so the rounded parts can sum to
    # up to ~2.5 ms OVER total (observed: +1..3 under full-suite load) - allow
    # the rounding in both directions instead of assuming the parts never
    # exceed total (perf round 2: this was a 1 ms flake in full-suite runs).
    assert -5 <= total - (pre + first + stream + settle + pin) <= 10, line


def test_streaming_gate_disabled_omits_header_but_still_logs_first_data_ms(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pcai_llm.api.routes_proxy")
    monkeypatch.setattr(settings, "failover_ttft_s", 0.0)
    tc, _db, _router, _seen, _key = _wire_env(monkeypatch, endpoints=[_endpoint("ep1")])
    r = tc.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": PROMPT, "stream": True},
        headers=dict(AUTH),
    )
    assert r.status_code == 200, r.text
    assert "data:" in r.text
    assert "x-pcai-upstream-ttft-ms" not in {k.lower() for k in r.headers}
    rid = r.headers["x-request-id"]
    lines = [line for line in _proxy_lines(caplog) if f"request_id={rid}" in line]
    assert len(lines) == 1
    line = lines[0]
    # _observe_ttft stamps the first byte when the peek never ran.
    assert "pre_upstream_ms=" in line and "upstream_first_data_ms=" in line
    assert "endpoint_id=ep1" in line


def test_non_stream_access_line_keeps_legacy_shape(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pcai_llm.api.routes_proxy")
    tc, _db, _router, _seen, _key = _wire_env(
        monkeypatch, endpoints=[_endpoint("ep1", priority=0), _endpoint("ep2", priority=1)]
    )
    r = tc.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": PROMPT},
        headers=dict(AUTH),
    )
    assert r.status_code == 200, r.text
    assert "x-pcai-upstream-ttft-ms" not in {k.lower() for k in r.headers}
    rid = r.headers["x-request-id"]
    lines = [line for line in _proxy_lines(caplog) if f"request_id={rid}" in line]
    assert len(lines) == 1
    assert re.fullmatch(
        r"proxy request_id=\w+ key_prefix=hllm-XX model=test-model endpoint=ep1 status=ok latency_ms=\d+",
        lines[0],
    ), f"non-stream line must stay byte-identical: {lines[0]!r}"


async def test_stream_finish_times_pin_refresh_after_settle_and_logs_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """finish(): settle -> timed _on_complete await -> total -> ONE line."""
    caplog.set_level(logging.INFO, logger="pcai_llm.api.routes_proxy")
    fake_db = FakeDB()
    monkeypatch.setattr(budgets_mod, "db", fake_db)
    monkeypatch.setattr(costs_mod, "db", fake_db)
    calls: list[str] = []

    async def on_complete() -> None:
        await asyncio.sleep(0.02)
        calls.append("pin")

    now = time.monotonic()
    ledger = routes_proxy._StreamLedger(
        _key(),
        MODEL,
        10,
        "rid-pin-timing",
        now,
        on_complete=on_complete,
        endpoint_id="ep9",
        send_started=now + 0.005,
        pre_upstream_ms=5.0,
        first_data_at=now + 0.03,
    )
    ledger.completed = True
    await ledger.finish()
    assert calls == ["pin"], "finish() must await the pin refresh before logging"
    lines = [line for line in _proxy_lines(caplog) if "request_id=rid-pin-timing" in line]
    assert len(lines) == 1, f"ONE line after settle+pin, got {lines!r}"
    pin = _field(lines[0], "pin_ms")
    total = _field(lines[0], "total_ms")
    assert pin >= 10, f"pin refresh was not timed around the await: {lines[0]}"
    assert total >= pin, "total_ms must be measured AFTER the pin refresh"
    assert _field(lines[0], "pre_upstream_ms") == 5
    assert _field(lines[0], "upstream_first_data_ms") == 25
    assert "endpoint_id=ep9" in lines[0]


# ---------------------------------------------------------------------------
# A2 — single-endpoint pools skip endpoint-pin DB ops; multi-endpoint keep them
# ---------------------------------------------------------------------------


def test_single_endpoint_stream_skips_endpoint_pin_db_ops(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spies = _PinSpies()
    spies.install(monkeypatch)
    caplog.set_level(logging.INFO, logger="pcai_llm.api.routes_proxy")
    tc, fake_db, _router, _seen, _key = _wire_env(monkeypatch, endpoints=[_endpoint("ep1")], affinity=True)
    r = _stream_chat_post(tc)
    assert r.status_code == 200, r.text
    assert "data:" in r.text
    # The affinity key IS active; the single-endpoint pool makes the ep: pin a
    # no-op, so the SELECT and the UPSERT/DELETE must not run.
    assert stickiness.affinity_key(SESSION)
    assert spies.get_calls == []
    assert spies.set_calls == []
    assert spies.drop_calls == []
    assert fake_db.sticky == {}
    rid = r.headers["x-request-id"]
    line = next(line for line in _proxy_lines(caplog) if f"request_id={rid}" in line)
    assert "endpoint_id=ep1" in line and "pin_ms=" in line


def test_two_endpoint_stream_reads_and_refreshes_endpoint_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    spies = _PinSpies()
    spies.install(monkeypatch)
    tc, _db, _router, _seen, key = _wire_env(
        monkeypatch,
        endpoints=[_endpoint("ep1", priority=0), _endpoint("ep2", priority=1)],
        affinity=True,
    )
    r = _stream_chat_post(tc)
    assert r.status_code == 200, r.text
    assert "data:" in r.text
    akey = stickiness.affinity_key(SESSION)
    assert len(spies.get_calls) == 1 and spies.get_calls[0][1] == akey
    assert spies.set_calls == [(key.id, akey, "ep1")], "completed stream must refresh the serving ep pin"
    assert spies.drop_calls == []


def test_single_endpoint_non_stream_skips_endpoint_pin_db_ops(monkeypatch: pytest.MonkeyPatch) -> None:
    spies = _PinSpies()
    spies.install(monkeypatch)
    tc, fake_db, _router, _seen, _key = _wire_env(monkeypatch, endpoints=[_endpoint("ep1")], affinity=True)
    r = tc.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": PROMPT},
        headers={**AUTH, "X-PCAI-Session": SESSION},
    )
    assert r.status_code == 200, r.text
    assert spies.get_calls == []
    assert spies.set_calls == []
    assert spies.drop_calls == []
    assert fake_db.sticky == {}


def test_two_endpoint_non_stream_reads_and_refreshes_endpoint_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    spies = _PinSpies()
    spies.install(monkeypatch)
    tc, _db, _router, _seen, key = _wire_env(
        monkeypatch,
        endpoints=[_endpoint("ep1", priority=0), _endpoint("ep2", priority=1)],
        affinity=True,
    )
    r = tc.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": PROMPT},
        headers={**AUTH, "X-PCAI-Session": SESSION},
    )
    assert r.status_code == 200, r.text
    akey = stickiness.affinity_key(SESSION)
    assert len(spies.get_calls) == 1 and spies.get_calls[0][1] == akey
    assert spies.set_calls == [(key.id, akey, "ep1")]
    assert spies.drop_calls == []


async def test_stream_failover_observes_pre_upstream_once_under_first_model(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pytest.importorskip("prometheus_client")
    caplog.set_level(logging.INFO, logger="pcai_llm.api.routes_proxy")
    _tc, _db, mock_router, seen, key = _wire_env(
        monkeypatch,
        endpoints=[_endpoint("ep1")],
        fb_endpoints=[_endpoint("ep2", model=FB_MODEL)],
        fail=frozenset({MODEL}),
    )
    before_model = _hist_count(metrics.PLAIN_PRE_UPSTREAM, model=MODEL)
    before_fb = _hist_count(metrics.PLAIN_PRE_UPSTREAM, model=FB_MODEL)
    pool = mock_router.pool(MODEL)
    assert pool is not None
    ep = pool.pick()
    assert ep is not None
    resp = await routes_proxy._stream_chat(
        pool,
        ep,
        f"{ep.base_url}/chat/completions",
        {"model": MODEL, "messages": PROMPT, "stream": True},
        {},
        key,
        MODEL,
        10,
        "req-fb-obs",
        time.monotonic(),
        fallback_chain=[FB_MODEL],
    )
    payload = b"".join([chunk async for chunk in resp.body_iterator])
    assert b"[DONE]" in payload
    assert seen[-1]["model"] == FB_MODEL
    assert _hist_count(metrics.PLAIN_PRE_UPSTREAM, model=MODEL) == before_model + 1
    assert _hist_count(metrics.PLAIN_PRE_UPSTREAM, model=FB_MODEL) == before_fb, (
        "the failover hop must not observe a second sample under the fallback model"
    )
    assert resp.headers.get("x-pcai-fallback") == MODEL
    header = resp.headers.get("x-pcai-upstream-ttft-ms")
    assert header is not None and header.isdigit()
    lines = [line for line in _proxy_lines(caplog) if "proxy request_id=req-fb-obs" in line and "status=ok" in line]
    assert len(lines) == 1, f"expected ONE ok access line, got {lines!r}"
    assert "endpoint_id=ep2" in lines[0], "the line must name the SERVING endpoint"
    assert "pre_upstream_ms=" in lines[0] and "upstream_first_data_ms=" in lines[0]


# ---------------------------------------------------------------------------
# B2 integration — the need_order condition at the chat resolve_cascade call
# ---------------------------------------------------------------------------


def test_need_order_skipped_only_for_plain_pinned_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain pinned chat request never reads the key's profile ordering; an
    alias request and a pinned RELAY request still do (both consume
    Resolution.order downstream: alias expansion/tail, relay mid-loop budget
    failover). Reviewer P2-2: unit-tests resolve_cascade, this pins the actual
    condition at routes_proxy's call site."""
    tc, _fake_db, _router, _seen, _key = _wire_env(monkeypatch, endpoints=[_endpoint("ep1")])
    reads: list[Any] = []

    async def _spy(key_id: Any) -> list[str]:
        reads.append(key_id)
        return []

    monkeypatch.setattr(cascade_mod, "profile_order_for_key", _spy)

    r = tc.post("/v1/chat/completions", json={"model": MODEL, "messages": PROMPT}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert reads == [], "plain pinned chat must not read the profile ordering"

    r = tc.post("/v1/chat/completions", json={"model": "auto", "messages": PROMPT}, headers=AUTH)
    assert r.status_code == 404, r.text  # alias without an ordering
    assert len(reads) == 1, "alias requests always read the ordering"

    reads.clear()
    r = tc.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": PROMPT},
        headers={**AUTH, "X-PCAI-Execute-Tools": "1"},
    )
    assert len(reads) == 1, "pinned relay requests keep need_order=True (mid-loop budget failover)"
