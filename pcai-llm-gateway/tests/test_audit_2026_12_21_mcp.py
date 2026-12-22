"""Audit 2026-12-21 z5: MCP session pool + monitoring batching + MCP-3/MCP-4 + P2-3 call sites.

Covers:
  * P2-10  routes_mcp upstream MCP session pool: idle reuse, concurrency, caps,
           close/drop on operation or initialize failure (NEVER retry), idle
           eviction, and no sharing across url / headers / timeout.
  * P2-11  monitoring fan-out: offpeak.evaluate_once and
           endpoint_metrics.load_rows ride ONE pooled upstream session per tick
           while keeping concurrent queries and per-query error isolation.
  * MCP-3  caller-identity override headers are stripped unconditionally
           (attribution off: a stale cred row never reaches the upstream).
  * MCP-4  block-mode pin-store exception refuses dispatch ("pin verification
           unavailable"); warn mode still fails open.
  * P2-3   routes_mcp pin helpers await the relay's async wrappers (the blocking
           PinStore work runs off the event loop).
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from pcai_llm.api import routes_mcp
from pcai_llm.api.auth import KeyRecord
from pcai_llm.config import settings
from pcai_llm.core import endpoint_metrics as em
from pcai_llm.core import offpeak, registry, secretbox, tool_pin, toolrelay
from pcai_llm.core.budgets import GateResult


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Any:
    routes_mcp.listing_cache_clear()
    offpeak.reset()
    monkeypatch.setattr(toolrelay, "_PIN_STORE", tool_pin.PinStore())
    monkeypatch.setattr(settings, "tool_pin_mode", "warn")
    yield
    routes_mcp.listing_cache_clear()
    offpeak.reset()
    try:
        asyncio.run(routes_mcp.close_pooled_sessions())
    except RuntimeError:  # pragma: no cover - defensive
        routes_mcp._session_pool.clear()
    routes_mcp._pool_pending_by_key.clear()
    routes_mcp._pool_pending_total = 0


# ---------------------------------------------------------------------------
# P2-10 session pool (fake opener/session at the module seam)
# ---------------------------------------------------------------------------


class _FakeConn:
    def __init__(self, url: str, headers: dict[str, str], timeout_s: float) -> None:
        self.session = SimpleNamespace(url=url, headers=dict(headers), timeout_s=timeout_s)
        self.alive = True
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        self.alive = False


def _install_fake_opener(
    monkeypatch: pytest.MonkeyPatch, *, error: Exception | None = None
) -> list[_FakeConn]:
    opened: list[_FakeConn] = []

    async def fake_open(url: str, headers: dict[str, str], timeout_s: float) -> _FakeConn:
        if error is not None:
            raise error
        conn = _FakeConn(url, headers, timeout_s)
        opened.append(conn)
        return conn

    monkeypatch.setattr(routes_mcp, "_open_pooled_session", fake_open)
    return opened


def test_pool_reuses_idle_session_for_same_key(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = _install_fake_opener(monkeypatch)
    seen: list[Any] = []

    async def op(session: Any) -> str:
        seen.append(session)
        return "ok"

    async def run() -> None:
        for _ in range(2):
            assert await routes_mcp._upstream_session("http://mcp.svc:9000/mcp", {"Authorization": "Bearer t"}, op, timeout_s=15.0) == "ok"

    asyncio.run(run())
    assert len(opened) == 1, "the second call must reuse the idle pooled session"
    assert seen[0] is seen[1]
    assert opened[0].close_calls == 0


def test_pool_concurrent_acquire_opens_second_session(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = _install_fake_opener(monkeypatch)
    seen: list[Any] = []

    async def run() -> list[str]:
        in_flight = asyncio.Event()
        release = asyncio.Event()

        async def op(session: Any) -> str:
            seen.append(session)
            in_flight.set()
            await release.wait()
            return "ok"

        async def call() -> str:
            return await routes_mcp._upstream_session("http://mcp/mcp", {"X": "1"}, op, timeout_s=15.0)

        first = asyncio.create_task(call())
        await in_flight.wait()
        second = asyncio.create_task(call())  # no idle entry -> opens a 2nd session
        await asyncio.sleep(0.02)
        release.set()
        return list(await asyncio.gather(first, second))

    assert asyncio.run(run()) == ["ok", "ok"]
    assert len(opened) == 2
    assert seen[0] is not seen[1], "concurrent calls must not share one in-flight session"


def test_pool_operation_exception_closes_drops_and_never_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = _install_fake_opener(monkeypatch)
    attempts = 0

    async def bad_op(session: Any) -> str:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("upstream failed")

    async def good_op(session: Any) -> str:
        return "fresh"

    async def run() -> str:
        with pytest.raises(RuntimeError, match="upstream failed"):
            await routes_mcp._upstream_session("http://mcp/mcp", {"X": "1"}, bad_op, timeout_s=15.0)
        return await routes_mcp._upstream_session("http://mcp/mcp", {"X": "1"}, good_op, timeout_s=15.0)

    assert asyncio.run(run()) == "fresh"
    assert attempts == 1, "the pool must NEVER retry a failed tool call"
    assert len(opened) == 2, "the failed entry is dropped; the next call opens a fresh session"
    assert opened[0].close_calls == 1 and opened[0].alive is False
    assert opened[1].close_calls == 0


def test_pool_initialize_failure_propagates_and_pools_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = _install_fake_opener(monkeypatch, error=RuntimeError("initialize failed"))

    async def op(session: Any) -> str:  # pragma: no cover - must not run
        return "never"

    async def run() -> None:
        with pytest.raises(RuntimeError, match="initialize failed"):
            await routes_mcp._upstream_session("http://mcp/mcp", {"X": "1"}, op, timeout_s=15.0)

    asyncio.run(run())
    assert opened == []
    assert routes_mcp._session_pool == {}
    assert routes_mcp._pool_pending_total == 0


def test_pool_idle_eviction_closes_expired_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(routes_mcp, "_pool_clock", lambda: now[0])
    opened = _install_fake_opener(monkeypatch)

    async def op(session: Any) -> str:
        return "ok"

    async def run() -> None:
        await routes_mcp._upstream_session("http://mcp/mcp", {"X": "1"}, op, timeout_s=15.0)
        now[0] += routes_mcp._POOL_IDLE_TTL_S + 1.0
        await routes_mcp._upstream_session("http://mcp/mcp", {"X": "1"}, op, timeout_s=15.0)

    asyncio.run(run())
    assert len(opened) == 2, "an expired idle entry must be evicted, not reused"
    assert opened[0].close_calls == 1, "evicted entry must be closed"


def test_pool_never_shares_across_headers_url_or_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = _install_fake_opener(monkeypatch)
    seen: list[Any] = []

    async def op(session: Any) -> Any:
        seen.append(session)
        return session

    async def run() -> None:
        await routes_mcp._upstream_session("http://a/mcp", {"Authorization": "Bearer A"}, op, timeout_s=15.0)
        await routes_mcp._upstream_session("http://a/mcp", {"Authorization": "Bearer B"}, op, timeout_s=15.0)
        await routes_mcp._upstream_session("http://b/mcp", {"Authorization": "Bearer A"}, op, timeout_s=15.0)
        await routes_mcp._upstream_session("http://a/mcp", {"Authorization": "Bearer A"}, op, timeout_s=600.0)
        # same (url, headers, timeout) as the first call -> reuses the first session
        await routes_mcp._upstream_session("http://a/mcp", {"Authorization": "Bearer A"}, op, timeout_s=15.0)

    asyncio.run(run())
    assert len(opened) == 4, "different url / credentials / timeout must never share a session"
    assert len({id(s) for s in seen}) == 4
    assert seen[4] is seen[0]


def test_pool_caps_per_key_and_closes_ephemeral_overflow(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = _install_fake_opener(monkeypatch)

    async def run() -> None:
        started = 0
        release = asyncio.Event()

        async def op(session: Any) -> str:
            nonlocal started
            started += 1
            await release.wait()
            return "ok"

        tasks = [
            asyncio.create_task(routes_mcp._upstream_session("http://mcp/mcp", {"X": "1"}, op, timeout_s=15.0))
            for _ in range(3)
        ]
        while started < 3:
            await asyncio.sleep(0.005)
        release.set()
        await asyncio.gather(*tasks)

    asyncio.run(run())
    assert len(opened) == 3, "2 pooled (per-key cap) + 1 ephemeral"
    assert sum(1 for c in opened if c.close_calls == 0) == 2
    assert sum(1 for c in opened if c.close_calls == 1) == 1, "the ephemeral overflow session is closed on release"


# ---------------------------------------------------------------------------
# P2-11 monitoring batching: one pooled upstream session per tick, still concurrent
# ---------------------------------------------------------------------------


def test_evaluate_once_uses_one_upstream_session_and_keeps_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    models = {"M1": "q1", "M2": "q2", "M3": "q3"}
    monkeypatch.setattr(settings, "offpeak_enabled", True)
    monkeypatch.setattr(settings, "offpeak_enter_pct", 20.0)
    monkeypatch.setattr(settings, "offpeak_exit_pct", 35.0)
    monkeypatch.setattr(settings, "offpeak_fraction", 0.5)
    monkeypatch.setattr(settings, "offpeak_model_promql", models)
    monkeypatch.setattr(offpeak, "_model_evals", {m: (q, offpeak._State(label=m)) for m, q in models.items()})

    async def fake_servers() -> list[dict[str, Any]]:
        return [{"name": "prometheus", "url": "http://prom:9090"}]

    monkeypatch.setattr(registry, "mcp_servers", fake_servers)
    opens: list[dict[str, Any]] = []
    in_flight = 0
    peak = 0

    class _Sess:
        async def call_tool(self, tool: str, arguments: dict[str, Any]) -> Any:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            try:
                await asyncio.sleep(0.02)
                text = "10.0" if arguments["query"] != "q2" else "90.0"
                return SimpleNamespace(isError=False, content=[SimpleNamespace(text=text)])
            finally:
                in_flight -= 1

    async def fake_upstream_session(url: str, headers: dict[str, str], op: Any, timeout_s: float | None = None) -> Any:
        opens.append({"url": url, "timeout_s": timeout_s})
        return await op(_Sess())

    monkeypatch.setattr(routes_mcp, "_upstream_session", fake_upstream_session)
    asyncio.run(offpeak.evaluate_once())
    assert len(opens) == 1, "all monitoring queries for one tick ride ONE upstream session"
    assert opens[0]["timeout_s"] == offpeak._EVAL_TIMEOUT_S
    assert peak == 4, "queries stay concurrent on the shared session (global + 3 models)"
    assert offpeak.effective(0.5) == 0.5
    assert offpeak.effective_for("M1", 0.5) == 0.5
    assert offpeak.effective_for("M2", 0.5) == 1.0


def test_evaluate_once_batch_slot_error_isolated_to_that_target(monkeypatch: pytest.MonkeyPatch) -> None:
    models = {"Bad": "q-bad", "Good": "q-good"}
    monkeypatch.setattr(settings, "offpeak_enabled", True)
    monkeypatch.setattr(settings, "offpeak_enter_pct", 20.0)
    monkeypatch.setattr(settings, "offpeak_exit_pct", 35.0)
    monkeypatch.setattr(settings, "offpeak_fraction", 0.5)
    monkeypatch.setattr(settings, "offpeak_model_promql", models)
    monkeypatch.setattr(offpeak, "_model_evals", {m: (q, offpeak._State(label=m)) for m, q in models.items()})

    async def fake_servers() -> list[dict[str, Any]]:
        return [{"name": "prometheus", "url": "http://prom:9090"}]

    monkeypatch.setattr(registry, "mcp_servers", fake_servers)

    class _Sess:
        async def call_tool(self, tool: str, arguments: dict[str, Any]) -> Any:
            if arguments["query"] == "q-bad":
                raise ConnectionError("prometheus unreachable")
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text="10.0")])

    async def fake_upstream_session(url: str, headers: dict[str, str], op: Any, timeout_s: float | None = None) -> Any:
        return await op(_Sess())

    monkeypatch.setattr(routes_mcp, "_upstream_session", fake_upstream_session)
    asyncio.run(offpeak.evaluate_once())
    assert offpeak.effective_for("Bad", 0.5) == 1.0
    assert "prometheus unreachable" in (offpeak.models_snapshot()["Bad"]["last_error"] or "")
    assert offpeak.effective_for("Good", 0.5) == 0.5
    assert offpeak.state.last_error is None


def test_load_rows_batches_three_queries_onto_one_upstream_session(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_target() -> tuple[str, dict[str, str]]:
        return "http://prom:9090", {}

    monkeypatch.setattr(offpeak, "prometheus_target", fake_target)
    opens: list[dict[str, Any]] = []

    class _Sess:
        async def call_tool(self, tool: str, arguments: dict[str, Any]) -> Any:
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text="")])

    async def fake_upstream_session(url: str, headers: dict[str, str], op: Any, timeout_s: float | None = None) -> Any:
        opens.append({"url": url, "timeout_s": timeout_s})
        return await op(_Sess())

    monkeypatch.setattr(routes_mcp, "_upstream_session", fake_upstream_session)
    assert asyncio.run(em.load_rows()) == []
    assert len(opens) == 1, "load_rows' 3 queries ride ONE upstream session per refresh"
    assert opens[0]["timeout_s"] == em._QUERY_TIMEOUT_S


# ---------------------------------------------------------------------------
# MCP-3: caller-identity override headers stripped unconditionally
# ---------------------------------------------------------------------------


class _CredDB:
    def __init__(self, enc: str) -> None:
        self.enc = enc

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, str]:
        return {"headers_enc": self.enc}


def _fresh_master_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "secrets_master_key", "audit-mcp3-master")
    monkeypatch.setattr(secretbox, "_fernet", None)


def test_mcp3_attribution_off_strips_stale_caller_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_master_key(monkeypatch)
    monkeypatch.setattr(settings, "mcp_caller_attribution", False)
    kid = uuid.uuid4()
    stale = {
        "X-MCP-Caller": "evil@corp",
        "X-MCP-Caller-Subject": "evil@corp",
        "X-MCP-Caller-Class": "user",
        "X-Memory-Dataset": "ds1",
    }
    monkeypatch.setattr(routes_mcp, "db", _CredDB(secretbox.encrypt(json.dumps(stale))))
    server = {"name": "memory", "headers": {"X-Base": "1"}, "auth_secret": None, "auth_token_enc": None}
    headers = asyncio.run(routes_mcp.resolve_mcp_headers(server, key_id=kid))
    assert headers == {"X-Base": "1", "X-Memory-Dataset": "ds1"}
    for name in ("X-MCP-Caller", "X-MCP-Caller-Subject", "X-MCP-Caller-Class"):
        assert name not in headers


def test_mcp3_attribution_on_still_stamps_gateway_values(monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_master_key(monkeypatch)
    monkeypatch.setattr(settings, "mcp_caller_attribution", True)
    kid = uuid.uuid4()
    stale = {"X-MCP-Caller-Subject": "spoofed", "X-MCP-Caller-Class": "user", "X-Memory-Dataset": "ds1"}

    async def fake_subject(_kid: uuid.UUID) -> str:
        return "alice@corp"

    monkeypatch.setattr(routes_mcp, "db", _CredDB(secretbox.encrypt(json.dumps(stale))))
    monkeypatch.setattr(routes_mcp, "subject_for_key", fake_subject)
    server = {"name": "memory", "headers": {"X-Base": "1"}, "auth_secret": None, "auth_token_enc": None}
    headers = asyncio.run(routes_mcp.resolve_mcp_headers(server, key_id=kid))
    assert headers["X-MCP-Caller"] == "alice@corp@gateway"
    assert headers["X-MCP-Caller-Subject"] == "alice@corp"
    assert headers["X-MCP-Caller-Class"] == "key-bound"
    assert headers["X-Memory-Dataset"] == "ds1"


def test_mcp3_upstream_never_sees_stale_caller_headers_when_attribution_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_master_key(monkeypatch)
    monkeypatch.setattr(settings, "mcp_caller_attribution", False)
    kid = uuid.uuid4()
    stale = {"X-MCP-Caller": "evil@corp", "X-MCP-Caller-Subject": "evil@corp", "X-MCP-Caller-Class": "user"}
    monkeypatch.setattr(routes_mcp, "db", _CredDB(secretbox.encrypt(json.dumps(stale))))
    server = {
        "name": "memory",
        "url": "http://memory.svc:8080",
        "headers": {"X-Base": "1"},
        "auth_secret": None,
        "auth_token_enc": None,
        "enabled": True,
        "tool_policy": "all",
        "allowed_tools": [],
        "priority": 0,
    }
    captured: dict[str, dict[str, str]] = {}

    class _Sess:
        async def call_tool(self, tool: str, arguments: dict[str, Any]) -> Any:
            return SimpleNamespace(is_error=False, content=[])

    async def fake_grants(_kid: uuid.UUID) -> set[tuple[str, str]]:
        return {("memory", "search")}

    async def fake_rate(*a: Any) -> GateResult:
        return GateResult(True)

    async def fake_settle(*a: Any, **k: Any) -> None:
        return None

    async def fake_upstream(url: str, headers: dict[str, str], op: Any, timeout_s: float | None = None) -> Any:
        captured["headers"] = dict(headers)
        return await op(_Sess())

    monkeypatch.setattr(routes_mcp, "load_grants", fake_grants)
    monkeypatch.setattr(routes_mcp, "check_rate_limit", fake_rate)
    monkeypatch.setattr(routes_mcp, "settle", fake_settle)
    monkeypatch.setattr(routes_mcp, "_upstream_session", fake_upstream)
    monkeypatch.setattr(registry, "_mcp_servers_cache", [server])
    key = KeyRecord(
        id=kid, user_id=uuid.uuid4(), name="k", key_prefix="hllm-XX", scopes=["mcp"], allowed_models=[],
        rate_limit_rpm=1000, rate_limit_tpm=1_000_000, max_concurrent=0, expires_at=None,
    )
    token = routes_mcp._caller.set(key)
    try:
        out = asyncio.run(routes_mcp._mcp_call("memory", "search", {}))
    finally:
        routes_mcp._caller.reset(token)
    assert json.loads(out)["ok"] is True
    assert captured["headers"]["X-Base"] == "1"
    for name in ("X-MCP-Caller", "X-MCP-Caller-Subject", "X-MCP-Caller-Class"):
        assert name not in captured["headers"], f"{name} must never reach the upstream from a stale cred row"


# ---------------------------------------------------------------------------
# MCP-4: block mode refuses on pin-store exception; warn mode may fail open
# ---------------------------------------------------------------------------


def _key() -> KeyRecord:
    return KeyRecord(
        id=uuid.uuid4(), user_id=uuid.uuid4(), name="k", key_prefix="hllm-XX", scopes=["mcp"], allowed_models=[],
        rate_limit_rpm=1000, rate_limit_tpm=1_000_000, max_concurrent=0, expires_at=None,
    )


def _server(name: str = "alpha", *, priority: int = 0) -> dict[str, Any]:
    return {
        "id": name, "name": name, "url": f"http://{name}.svc.cluster.local:9100/mcp", "headers": {},
        "auth_secret": None, "auth_token_enc": None, "enabled": True, "tool_policy": "all",
        "allowed_tools": [], "priority": priority,
    }


def _patch_gate(monkeypatch: pytest.MonkeyPatch, key: KeyRecord, text: str = "hi") -> tuple[list[str], list[tuple[str, str]]]:
    calls: list[str] = []
    settles: list[tuple[str, str]] = []

    class _Block:
        def __init__(self, t: str) -> None:
            self.text = t

        def model_dump(self, mode: str = "json", exclude_none: bool = True) -> dict[str, Any]:
            return {"type": "text", "text": self.text}

    class _Result:
        def __init__(self) -> None:
            self.is_error = False
            self.content = [_Block(text)]

    class _Sess:
        async def call_tool(self, tool: str, arguments: dict[str, Any]) -> Any:
            return _Result()

    async def fake_grants(_kid: uuid.UUID) -> set[tuple[str, str]]:
        return {("alpha", "search")}

    async def fake_rate(*a: Any) -> GateResult:
        return GateResult(True)

    async def fake_settle(*a: Any, **k: Any) -> None:
        settles.append((a[2], a[5]))

    async def fake_upstream(url: str, headers: dict[str, str], op: Any, timeout_s: float | None = None) -> Any:
        calls.append(url)
        return await op(_Sess())

    monkeypatch.setattr(routes_mcp, "load_grants", fake_grants)
    monkeypatch.setattr(routes_mcp, "check_rate_limit", fake_rate)
    monkeypatch.setattr(routes_mcp, "settle", fake_settle)
    monkeypatch.setattr(routes_mcp, "_upstream_session", fake_upstream)
    monkeypatch.setattr(registry, "_mcp_servers_cache", [_server("alpha")])
    return calls, settles


def test_mcp4_block_mode_pin_store_fault_refuses_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    key = _key()
    calls, settles = _patch_gate(monkeypatch, key)
    monkeypatch.setattr(settings, "tool_pin_mode", "block")
    alpha = _server("alpha")
    routes_mcp._tools_listing_cache[routes_mcp._listing_cache_key(alpha)] = (
        time.monotonic() + 60.0,
        [{"tool": "search", "description": "d", "inputSchema": {}, "annotations": {}}],
    )

    async def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("pin store unavailable")

    monkeypatch.setattr(routes_mcp, "pin_catalog_with_verdicts_async", boom)
    token = routes_mcp._caller.set(key)
    try:
        with pytest.raises(routes_mcp.ToolError) as exc:
            asyncio.run(routes_mcp._gated_mcp_call("alpha", "search", {}))
    finally:
        routes_mcp._caller.reset(token)
    msg = str(exc.value)
    assert "refused to run alpha__search" in msg
    assert "pin verification unavailable" in msg
    assert "NOT executed" in msg
    assert calls == [], "block mode must not dispatch when the pin store check fails"
    assert settles == [("mcp:alpha:search", "denied")]


def test_mcp4_warn_mode_pin_store_fault_still_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    key = _key()
    calls, settles = _patch_gate(monkeypatch, key)
    monkeypatch.setattr(settings, "tool_pin_mode", "warn")
    routes_mcp.listing_cache_clear()

    class _BoomStore:
        ttl_s = 0.0

        def recheck(self, server: str, tool: str) -> str:
            raise RuntimeError("pin store unavailable")

    monkeypatch.setattr(toolrelay, "_PIN_STORE", _BoomStore())
    token = routes_mcp._caller.set(key)
    try:
        payload = json.loads(asyncio.run(routes_mcp._gated_mcp_call("alpha", "search", {})))
    finally:
        routes_mcp._caller.reset(token)
    assert payload["ok"] is True
    assert calls == [_server("alpha")["url"]]
    assert settles == [("mcp:alpha:search", "ok")]


def test_mcp4_block_mode_cold_cache_store_fault_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    key = _key()
    calls, settles = _patch_gate(monkeypatch, key)
    monkeypatch.setattr(settings, "tool_pin_mode", "block")
    routes_mcp.listing_cache_clear()

    class _BoomStore:
        ttl_s = 0.0

        def recheck(self, server: str, tool: str) -> str:
            raise RuntimeError("pin store unavailable")

    monkeypatch.setattr(toolrelay, "_PIN_STORE", _BoomStore())
    token = routes_mcp._caller.set(key)
    try:
        with pytest.raises(routes_mcp.ToolError) as exc:
            asyncio.run(routes_mcp._gated_mcp_call("alpha", "search", {}))
    finally:
        routes_mcp._caller.reset(token)
    assert "pin verification unavailable" in str(exc.value)
    assert calls == []
    assert settles == [("mcp:alpha:search", "denied")]


# ---------------------------------------------------------------------------
# P2-3 call sites: pin helpers are async and run blocking pin work off-loop
# ---------------------------------------------------------------------------


def test_pin_offered_runs_blocking_pin_work_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocking_catalog(catalog: list[dict[str, Any]], grants: Any = None) -> tuple[list[dict[str, Any]], dict]:
        time.sleep(0.12)
        return catalog, {}

    monkeypatch.setattr(toolrelay, "pin_catalog_with_verdicts", blocking_catalog)

    async def run() -> int:
        ticks = 0
        stop = asyncio.Event()

        async def ticker() -> None:
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        task = asyncio.create_task(ticker())
        try:
            await routes_mcp._pin_offered([routes_mcp._pin_entry("alpha", {"tool": "search", "description": "d"})])
        finally:
            stop.set()
            await task
        return ticks

    assert asyncio.run(run()) >= 3, "a blocking pin check must not stall the event loop (P2-3 call site)"


def test_pin_gate_refusal_runs_blocking_pin_work_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    alpha = _server("alpha")
    routes_mcp._tools_listing_cache[routes_mcp._listing_cache_key(alpha)] = (
        time.monotonic() + 60.0,
        [{"tool": "search", "description": "d", "inputSchema": {}, "annotations": {}}],
    )
    monkeypatch.setattr(settings, "tool_pin_mode", "block")
    monkeypatch.setattr(toolrelay, "pin_catalog_with_verdicts", lambda catalog, grants=None: (catalog, {}))

    def blocking_refusal(server: str, tool: str, verdicts: dict) -> str | None:
        time.sleep(0.12)
        return None

    monkeypatch.setattr(toolrelay, "pin_dispatch_refusal", blocking_refusal)

    async def run() -> int:
        ticks = 0
        stop = asyncio.Event()

        async def ticker() -> None:
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        task = asyncio.create_task(ticker())
        try:
            assert await routes_mcp._pin_gate_refusal(alpha, "search") is None
        finally:
            stop.set()
            await task
        return ticks

    assert asyncio.run(run()) >= 3, "the dispatch pin check must not stall the event loop (P2-3 call site)"
