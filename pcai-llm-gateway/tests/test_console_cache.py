"""Console read cache: module contract + admin Usage/Traces integration.

core/console_cache.py caches the main console window levels (24h / 7d / max)
in a shared Postgres table instead of process memory. Pinned here:

  * the level vocabulary and window math (validate_level / level_window /
    infer_level / make_key);
  * get_or_compute: disabled kill switch, fresh hit, stale/miss recompute,
    refresh=1 bypass, loader-exception propagation (HTTPException 400), DB
    read/write faults swallowed with the live payload still served, and
    pydantic/FastAPI response serialization parity (UUID/datetime/Decimal match
    the live wire values/types, not merely the same instant/number);
  * the prefetch pass (refresh stale/missing, skip a row another replica
    refreshed within half-TTL, isolate per-key failures, re-raise cancellation)
    and the start/stop loop (no-op when disabled, immediate pass, exit when
    the TTL flips to 0);
  * admin integration: level= on /usage, /usage/summary, /usage/timeseries
    and /traces caches exactly the main-level JSON shapes; refresh=1 requeries;
    CSV and group_by stay live; level+since/until and bad levels are 400s;
    non-level legacy requests keep the old live payload with NO cache-table
    access; the X-PCAI-Cache* headers report hit/miss/refresh/disabled/bypass;
  * housekeeping prunes console_cache rows older than 7 days (error-swallowed)
    and the DDL is present in SCHEMA_SQL.

No live Postgres: fake DBs behind console_cache.db / routes_admin.db.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient

from pcai_llm.api import routes_admin as ra
from pcai_llm.config import settings
from pcai_llm.core import console_cache, housekeeping, traces

ADMIN_H = {"Authorization": "Bearer admin-secret"}


@pytest.fixture(autouse=True)
def _isolate_console_cache(monkeypatch: pytest.MonkeyPatch):
    """Default TTL 300 + clean task/prefetch state for every test."""
    monkeypatch.setattr(settings, "console_cache_refresh_s", 300)
    monkeypatch.setattr(console_cache, "_prefetch_loaders", {})
    monkeypatch.setattr(console_cache, "_task", None)
    yield
    task = console_cache._task
    if task is not None and not task.done():
        task.cancel()
    console_cache._task = None


# ---------------------------------------------------------------------------
# shared fakes
# ---------------------------------------------------------------------------


class CacheFakeDB:
    """In-memory console_cache table keyed by cache_key.

    fetchrow answers the SELECT, execute answers the upsert; any other SQL is a
    test failure (the module only ever issues those two statements).
    """

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.reads: list[str] = []
        self.writes: list[tuple[str, str]] = []
        self.fail_read = False
        self.fail_write = False

    def seed(self, key: str, payload: Any, age_s: float = 0.0) -> None:
        self.rows[key] = {
            "payload": json.dumps(payload, separators=(",", ":")),
            "computed_at": datetime.now(UTC) - timedelta(seconds=age_s),
        }

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        assert "console_cache" in sql and "cache_key = $1" in sql, sql
        key = args[0]
        self.reads.append(key)
        if self.fail_read:
            raise RuntimeError("cache read failed")
        row = self.rows.get(key)
        if row is None:
            return None
        computed_at = row["computed_at"]
        age_s = (datetime.now(UTC) - computed_at).total_seconds()
        return {"payload": row["payload"], "computed_at": computed_at, "age_s": age_s}

    async def execute(self, sql: str, *args: Any) -> str:
        assert "INSERT INTO console_cache" in sql and "ON CONFLICT (cache_key)" in sql, sql
        key, body = args
        self.writes.append((key, body))
        if self.fail_write:
            raise RuntimeError("cache write failed")
        self.rows[key] = {"payload": body, "computed_at": datetime.now(UTC)}
        return "INSERT 0 1"


class AdminRouteFakeDB:
    """Fake for routes_admin.db: answers the diagnostic SQL, never the cache."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.totals: dict[str, Any] = {"requests": 0, "total_tokens": 0, "cost_usd": 0.0}
        self.ledger_rows: list[dict[str, Any]] = []
        self.group_rows: list[dict[str, Any]] = []
        self.timeseries_rows: list[dict[str, Any]] = []
        self.oldest: Any = None

    def _record(self, sql: str, args: tuple[Any, ...]) -> None:
        assert "console_cache" not in sql, "the route's db must never touch the cache table; console_cache.db owns it"
        self.calls.append((sql, args))

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self._record(sql, args)
        if "count(*) FILTER (WHERE status <> 'routing')" in sql:
            return self.totals
        return None

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self._record(sql, args)
        if "date_trunc($3" in sql:
            return self.timeseries_rows
        if "GROUPING SETS ((model)" in sql or "AS generations" in sql:
            return []
        if "GROUP BY k.name, u.name, l.model" in sql:
            return []
        if "GROUP BY" in sql:
            return self.group_rows
        return self.ledger_rows

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self._record(sql, args)
        return self.oldest

    async def execute(self, sql: str, *args: Any) -> str:
        raise AssertionError("admin usage/traces read routes must not execute writes")


class TracesFake:
    """Records core.traces.recent calls and replays canned trace rows."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.rows: list[dict[str, Any]] = []
        self.fail = False

    async def recent(
        self,
        *,
        user_id: Any = None,
        key_id: Any = None,
        since: Any = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self.calls.append({"user_id": user_id, "key_id": key_id, "since": since, "limit": limit})
        if self.fail:
            raise RuntimeError("traces query failed")
        return self.rows


@pytest.fixture
def admin_api(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret")
    cache = CacheFakeDB()
    route_db = AdminRouteFakeDB()
    monkeypatch.setattr(console_cache, "db", cache)
    monkeypatch.setattr(ra, "db", route_db)
    app = FastAPI()
    app.include_router(ra.router)
    tc = TestClient(app, raise_server_exceptions=False)
    return tc, cache, route_db


@pytest.fixture
def traces_api(monkeypatch: pytest.MonkeyPatch, admin_api):
    tc, cache, _route_db = admin_api
    fake = TracesFake()
    monkeypatch.setattr(traces, "recent", fake.recent)
    return tc, cache, fake


def _cache_db(monkeypatch: pytest.MonkeyPatch) -> CacheFakeDB:
    fake = CacheFakeDB()
    monkeypatch.setattr(console_cache, "db", fake)
    return fake


def _ledger_row() -> dict[str, Any]:
    return {
        "id": uuid.UUID(int=1),
        "key_id": uuid.UUID(int=2),
        "model": "m1",
        "endpoint": "ep",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "status": "ok",
        "latency_ms": 12,
        "request_id": "req-1",
        "ts": datetime(2026, 12, 16, 9, 0, tzinfo=UTC),
        "cached_tokens": 0,
        "cost_usd": 0.01,
        "billing_fraction": 1.0,
        "billable_units": None,
        "unit_kind": None,
        "key_name": "k",
        "key_prefix": "pk",
        "user_name": "u",
        "tenant_name": "t",
        "bound_via": "admin-console",
        "subject": "alice",
        "subject_idp": "keycloak",
    }


def _cacheable_body(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != "cache"}


def _without_window(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k not in ("cache", "window")}


def _parse_iso(value: str) -> datetime:
    # Python 3.11+ fromisoformat accepts the trailing Z natively.
    return datetime.fromisoformat(value)


def _json_semantics(obj: Any) -> Any:
    """Normalize ISO-8601 strings so `Z` and `+00:00` compare equal.

    Legacy helper: after the 2026-12-16 pydantic-serializer fix the cache stores
    exactly what FastAPI emits, so `Z`/`+00:00` should no longer differ; this
    keeps comparisons semantic if a future route serializes through another
    path (and is harmless for the exact raw-text parity test below).
    """
    if isinstance(obj, dict):
        return {k: _json_semantics(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_semantics(v) for v in obj]
    if isinstance(obj, str) and len(obj) >= 20 and obj[4] == "-" and obj[7] == "-" and obj[10] in "T ":
        try:
            return _parse_iso(obj)
        except ValueError:
            return obj
    return obj


# ---------------------------------------------------------------------------
# vocabulary and window math
# ---------------------------------------------------------------------------


def test_levels_are_the_three_main_windows() -> None:
    assert console_cache.LEVELS == {
        "24h": timedelta(hours=24),
        "7d": timedelta(days=7),
        "max": timedelta(days=366),
    }


def test_enabled_and_ttl_follow_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "console_cache_refresh_s", 300)
    assert console_cache.enabled() is True and console_cache.ttl_s() == 300
    monkeypatch.setattr(settings, "console_cache_refresh_s", 0)
    assert console_cache.enabled() is False and console_cache.ttl_s() == 0
    monkeypatch.setattr(settings, "console_cache_refresh_s", -5)
    assert console_cache.enabled() is False and console_cache.ttl_s() == 0


def test_validate_level_normalizes_and_names_the_set() -> None:
    assert console_cache.validate_level("24h") == "24h"
    assert console_cache.validate_level(" 7D ") == "7d"
    assert console_cache.validate_level("MAX") == "max"
    with pytest.raises(ValueError) as exc:
        console_cache.validate_level("1h")
    assert str(exc.value) == "level must be one of ['24h', '7d', 'max']"


def test_level_window_is_utc_aware_and_spans_the_level() -> None:
    for name, span in console_cache.LEVELS.items():
        before = datetime.now(UTC)
        since, until = console_cache.level_window(name)
        after = datetime.now(UTC)
        assert since.tzinfo is not None and until.tzinfo is not None
        assert since.utcoffset() == timedelta(0) and until.utcoffset() == timedelta(0)
        assert until - since == span
        assert before - timedelta(seconds=1) <= until <= after + timedelta(seconds=1)
    with pytest.raises(ValueError):
        console_cache.level_window("bogus")


def test_infer_level_matches_the_main_levels_with_slack() -> None:
    now = datetime.now(UTC)
    assert console_cache.infer_level(now - timedelta(hours=24), None) == "24h"
    # +/-120s slack: a client that computed "24h ago" a moment before the call
    assert console_cache.infer_level(now - timedelta(hours=24) + timedelta(seconds=90), None) == "24h"
    assert console_cache.infer_level(now - timedelta(hours=24) - timedelta(seconds=90), None) == "24h"
    assert console_cache.infer_level(now - timedelta(days=7), None) == "7d"
    assert console_cache.infer_level(now - timedelta(days=7) - timedelta(seconds=90), None) == "7d"
    assert console_cache.infer_level(now - timedelta(days=366), None) == "max"
    # +/-120s slack (client clock / request latency on a legacy Max request)
    assert console_cache.infer_level(now - timedelta(days=366) - timedelta(seconds=90), None) == "max"
    # a genuinely wider range is NEVER silently narrowed to the 366d cache level
    assert console_cache.infer_level(now - timedelta(days=366, hours=12), None) is None


def test_infer_level_rejects_non_main_windows_and_any_explicit_until() -> None:
    now = datetime.now(UTC)
    assert console_cache.infer_level(None, None) is None
    assert console_cache.infer_level(now - timedelta(days=30), None) is None
    assert console_cache.infer_level(now - timedelta(hours=3), None) is None
    assert console_cache.infer_level(now - timedelta(days=90), None) is None
    assert console_cache.infer_level(now - timedelta(days=365), None) is None
    assert console_cache.infer_level(now - timedelta(days=367), None) is None
    # ANY explicit until (even one equal to now) disables inference: a pinned
    # custom range must stay live even when its length matches a main level.
    assert console_cache.infer_level(now - timedelta(hours=24), now) is None
    assert console_cache.infer_level(now - timedelta(hours=24), now - timedelta(hours=1)) is None


def test_infer_level_tolerates_a_naive_since_as_utc() -> None:
    now = datetime.now(UTC)
    naive = (now - timedelta(hours=24)).replace(tzinfo=None)
    assert console_cache.infer_level(naive, None) == "24h"


def test_make_key_is_deterministic_and_param_order_independent() -> None:
    k1 = console_cache.make_key("usage_ledger", "24h", limit=100, user_id="", key_id="abc")
    k2 = console_cache.make_key("usage_ledger", "24h", key_id="abc", user_id="", limit=100)
    assert k1 == k2 == 'usage_ledger:24h:{"key_id":"abc","limit":100,"user_id":""}'
    assert console_cache.make_key("usage_summary", "7d") == "usage_summary:7d:{}"
    # non-JSON values stringify instead of raising
    uid = uuid.UUID(int=1)
    assert str(uid) in console_cache.make_key("x", "max", uid=uid)


# ---------------------------------------------------------------------------
# get_or_compute: disabled / hit / miss / stale / refresh / fault fallback
# ---------------------------------------------------------------------------


def test_get_or_compute_disabled_never_touches_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "console_cache_refresh_s", 0)
    fake = _cache_db(monkeypatch)
    calls: list[int] = []

    async def loader() -> dict[str, Any]:
        calls.append(1)
        return {"v": 1}

    payload, meta = asyncio.run(console_cache.get_or_compute("k", loader, level="24h"))
    assert payload == {"v": 1} and calls == [1]
    assert fake.reads == [] and fake.writes == []
    assert meta == {
        "enabled": False,
        "level": "24h",
        "hit": False,
        "refreshed": False,
        "cached_at": None,
        "age_s": None,
        "ttl_s": 0,
    }
    # refresh=1 does not change the disabled contract either
    payload2, meta2 = asyncio.run(console_cache.get_or_compute("k", loader, refresh=True, level="24h"))
    assert payload2 == {"v": 1} and meta2 == meta
    assert fake.reads == [] and fake.writes == []


def test_get_or_compute_miss_then_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _cache_db(monkeypatch)
    calls: list[int] = []

    async def loader() -> dict[str, Any]:
        calls.append(1)
        return {"n": len(calls), "rows": [{"id": 1}]}

    payload, meta = asyncio.run(console_cache.get_or_compute("ns:24h:{}", loader, level="24h"))
    assert payload == {"n": 1, "rows": [{"id": 1}]}
    assert calls == [1] and fake.reads == ["ns:24h:{}"]
    assert len(fake.writes) == 1 and fake.writes[0][0] == "ns:24h:{}"
    assert json.loads(fake.writes[0][1]) == payload  # compact JSON stored
    assert meta["enabled"] is True and meta["hit"] is False and meta["refreshed"] is True
    assert meta["level"] == "24h" and meta["age_s"] == 0.0 and meta["ttl_s"] == 300
    assert meta["cached_at"] is not None

    # the just-stored row is fresh -> hit, loader not called, no new write
    payload2, meta2 = asyncio.run(console_cache.get_or_compute("ns:24h:{}", loader, level="24h"))
    assert calls == [1]
    assert payload2 == payload
    assert len(fake.writes) == 1
    assert meta2["enabled"] is True and meta2["hit"] is True and meta2["refreshed"] is False
    assert isinstance(meta2["age_s"], float) and meta2["age_s"] == round(meta2["age_s"], 1)
    assert 0.0 <= meta2["age_s"] < 2.0
    assert meta2["cached_at"] is not None and meta2["ttl_s"] == 300


def test_stale_row_recomputes_and_overwrites(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _cache_db(monkeypatch)
    fake.seed("k", {"old": True}, age_s=301)  # ttl 300 -> stale
    calls: list[int] = []

    async def loader() -> dict[str, Any]:
        calls.append(1)
        return {"new": True}

    payload, meta = asyncio.run(console_cache.get_or_compute("k", loader, level="24h"))
    assert payload == {"new": True} and calls == [1]
    assert meta["hit"] is False and meta["refreshed"] is True and meta["age_s"] == 0.0
    assert len(fake.writes) == 1
    payload2, meta2 = asyncio.run(console_cache.get_or_compute("k", loader, level="24h"))
    assert payload2 == {"new": True} and meta2["hit"] is True and calls == [1]


def test_fresh_hit_at_exact_ttl_boundary_and_decoded_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    """age_s <= ttl is a hit; a driver that already decoded jsonb or hands back
    a computed_at string is accepted (the module must not assume asyncpg)."""

    class RowDB:
        def __init__(self, row: dict[str, Any]) -> None:
            self.row = row
            self.writes = 0

        async def fetchrow(self, sql: str, *args: Any) -> Any:
            return self.row

        async def execute(self, *args: Any, **kwargs: Any) -> str:
            self.writes += 1
            return "INSERT 0 1"

    async def loader() -> Any:
        raise AssertionError("a fresh hit must not run the loader")

    row = {
        "payload": {"already": ["decoded"]},
        "computed_at": "2026-12-16T00:00:00+00:00",
        "age_s": 300.0,
    }
    fake = RowDB(row)
    monkeypatch.setattr(console_cache, "db", fake)
    payload, meta = asyncio.run(console_cache.get_or_compute("k", loader, level="24h"))
    assert payload == {"already": ["decoded"]}
    assert meta["hit"] is True and meta["age_s"] == 300.0
    assert meta["cached_at"] == "2026-12-16T00:00:00+00:00"
    assert fake.writes == 0

    # one tick past the boundary is stale -> loader runs
    calls: list[int] = []

    async def counting_loader() -> dict[str, Any]:
        calls.append(1)
        return {"fresh": True}

    fake.row = {"payload": '{"old": true}', "computed_at": "2026-12-16T00:00:00+00:00", "age_s": 300.1}
    payload2, meta2 = asyncio.run(console_cache.get_or_compute("k", counting_loader, level="24h"))
    assert payload2 == {"fresh": True} and calls == [1]
    assert meta2["hit"] is False and meta2["refreshed"] is True and fake.writes == 1


def test_refresh_true_skips_the_read_and_overwrites(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _cache_db(monkeypatch)
    fake.seed("k", {"old": True}, age_s=1)  # fresh row, but refresh=1 ignores it
    calls: list[int] = []

    async def loader() -> dict[str, Any]:
        calls.append(1)
        return {"fresh": True}

    payload, meta = asyncio.run(console_cache.get_or_compute("k", loader, refresh=True, level="7d"))
    assert payload == {"fresh": True} and calls == [1]
    assert fake.reads == [], "refresh=True must bypass the cache read entirely"
    assert len(fake.writes) == 1
    assert meta["enabled"] is True and meta["hit"] is False and meta["refreshed"] is True
    assert meta["level"] == "7d" and meta["age_s"] == 0.0


def test_loader_exception_propagates_and_nothing_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _cache_db(monkeypatch)

    async def loader() -> Any:
        raise HTTPException(400, "window needs more than 2000 points at bucket 'hour'")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(console_cache.get_or_compute("k", loader, level="24h"))
    assert exc.value.status_code == 400
    assert "coarser bucket" not in str(exc.value.detail) and "2000 points" in str(exc.value.detail)
    assert fake.writes == [], "a failed loader must not poison the cache with a partial entry"


def test_read_failure_falls_back_to_live_and_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _cache_db(monkeypatch)
    fake.fail_read = True
    calls: list[int] = []

    async def loader() -> dict[str, Any]:
        calls.append(1)
        return {"ok": True}

    payload, meta = asyncio.run(console_cache.get_or_compute("k", loader, level="24h"))
    assert payload == {"ok": True} and calls == [1]
    assert len(fake.writes) == 1
    assert meta["enabled"] is True and meta["hit"] is False and meta["refreshed"] is True


def test_write_failure_still_returns_the_live_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _cache_db(monkeypatch)
    fake.fail_write = True
    calls: list[int] = []

    async def loader() -> dict[str, Any]:
        calls.append(1)
        return {"ok": True}

    payload, meta = asyncio.run(console_cache.get_or_compute("k", loader, level="24h"))
    assert payload == {"ok": True} and calls == [1]
    assert meta["enabled"] is True and meta["hit"] is False and meta["refreshed"] is True
    assert meta["cached_at"] is not None
    # both failures at once: still live, still no exception
    fake.fail_read = True
    payload2, meta2 = asyncio.run(console_cache.get_or_compute("k", loader, level="24h"))
    assert payload2 == {"ok": True} and meta2["refreshed"] is True and calls == [1, 1]


def test_payload_serialization_matches_fastapi_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _cache_db(monkeypatch)
    uid = uuid.uuid4()
    when = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

    async def loader() -> dict[str, Any]:
        return {"user_id": uid, "ts": when, "list": [{"k": uid}], "n": 1}

    _payload, _meta = asyncio.run(console_cache.get_or_compute("k", loader, level="24h"))
    stored = json.loads(fake.writes[0][1])
    assert stored == {
        "user_id": str(uid),
        # pydantic JSON mode (what FastAPI uses for this annotated route) writes
        # a UTC datetime with `Z`; the old jsonable_encoder form was `+00:00`.
        "ts": "2026-12-16T12:00:00Z",
        "list": [{"k": str(uid)}],
        "n": 1,
    }
    # a hit returns the SAME strings FastAPI would have emitted (no UUID/datetime
    # object survives the JSONB round trip)
    cached, meta = asyncio.run(console_cache.get_or_compute("k", loader, level="24h"))
    assert meta["hit"] is True
    assert cached == stored


# ---------------------------------------------------------------------------
# prefetch pass and start/stop loop
# ---------------------------------------------------------------------------


def test_prefetch_refreshes_missing_and_stale_but_skips_fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _cache_db(monkeypatch)
    fake.seed("fresh", {"age": "fresh"}, age_s=10)  # <= 150 (half TTL) -> skip
    fake.seed("stale", {"age": "old"}, age_s=200)  # > 150 -> refresh
    calls: list[str] = []

    for key in ("fresh", "stale", "missing"):

        def _make(k: str):
            async def loader() -> dict[str, Any]:
                calls.append(k)
                return {"key": k}

            return loader

        console_cache.register_prefetch(key, _make(key))

    refreshed = asyncio.run(console_cache._prefetch_pass())
    assert refreshed == 2
    assert sorted(calls) == ["missing", "stale"], "the fresh key must not reload"
    assert {k for k, _ in fake.writes} == {"missing", "stale"}
    assert fake.rows["stale"]["payload"] == json.dumps({"key": "stale"}, separators=(",", ":"))
    assert fake.rows["fresh"]["payload"] == json.dumps({"age": "fresh"}, separators=(",", ":"))


def test_prefetch_is_a_noop_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "console_cache_refresh_s", 0)
    fake = _cache_db(monkeypatch)
    calls: list[int] = []

    async def loader() -> dict[str, Any]:
        calls.append(1)
        return {}

    console_cache.register_prefetch("k", loader)
    assert asyncio.run(console_cache._prefetch_pass()) == 0
    assert calls == [] and fake.reads == [] and fake.writes == []


def test_prefetch_isolates_per_key_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _cache_db(monkeypatch)

    async def boom() -> dict[str, Any]:
        raise RuntimeError("query failed")

    async def ok() -> dict[str, Any]:
        return {"ok": True}

    console_cache.register_prefetch("a-boom", boom)
    console_cache.register_prefetch("b-ok", ok)
    assert asyncio.run(console_cache._prefetch_pass()) == 1
    assert [k for k, _ in fake.writes] == ["b-ok"]
    assert [k for k, _ in fake.writes] == ["b-ok"]


def test_prefetch_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    _cache_db(monkeypatch)

    async def cancelled() -> dict[str, Any]:
        raise asyncio.CancelledError

    console_cache.register_prefetch("k", cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(console_cache._prefetch_pass())


def test_start_is_a_noop_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "console_cache_refresh_s", 0)

    async def run() -> None:
        await console_cache.start()
        assert console_cache._task is None, "kill switch must not spawn the prefetcher"
        await console_cache.stop()  # idempotent no-op

    asyncio.run(run())
    assert console_cache._task is None


def test_start_prefetches_immediately_and_stop_cancels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "console_cache_refresh_s", 1)
    fake = _cache_db(monkeypatch)
    calls: list[int] = []

    async def loader() -> dict[str, Any]:
        calls.append(1)
        return {"warm": True}

    console_cache.register_prefetch("k1", loader)

    async def run() -> None:
        await console_cache.start()
        task = console_cache._task
        assert task is not None and not task.done()
        await console_cache.start()  # idempotent: already-running task kept
        assert console_cache._task is task
        for _ in range(100):
            if fake.rows:
                break
            await asyncio.sleep(0.01)
        assert calls == [1], "the prefetch pass runs immediately on start"
        assert [k for k, _ in fake.writes] == ["k1"]
        await console_cache.stop()
        assert console_cache._task is None
        await console_cache.stop()  # idempotent

    asyncio.run(run())


def test_loop_exits_when_the_ttl_turns_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """The kill switch is honored without waiting out the old TTL: a pass that
    flips refresh_s to 0 exits the loop before sleeping."""
    monkeypatch.setattr(settings, "console_cache_refresh_s", 1)
    fake = _cache_db(monkeypatch)
    calls: list[int] = []

    async def loader() -> dict[str, Any]:
        calls.append(1)
        monkeypatch.setattr(settings, "console_cache_refresh_s", 0)
        return {"warm": True}

    console_cache.register_prefetch("k1", loader)

    async def run() -> None:
        task = asyncio.create_task(console_cache._loop())
        await asyncio.wait_for(task, timeout=2.0)
        assert task.done() and not task.cancelled()

    asyncio.run(run())
    assert calls == [1]
    assert [k for k, _ in fake.writes] == ["k1"]
    assert console_cache._task is None


def test_reset_cancels_the_task_but_keeps_registered_loaders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "console_cache_refresh_s", 300)
    _cache_db(monkeypatch)

    async def loader() -> dict[str, Any]:
        return {}

    console_cache.register_prefetch("keep-me", loader)

    async def run() -> None:
        await console_cache.start()
        task = console_cache._task
        assert task is not None and not task.done()
        console_cache.reset()
        assert console_cache._task is None
        assert "keep-me" in console_cache._prefetch_loaders
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# admin integration: /admin/usage/summary
# ---------------------------------------------------------------------------


def test_summary_level_cache_miss_then_hit_then_refresh(admin_api) -> None:
    tc, cache, route_db = admin_api
    r1 = tc.get("/admin/usage/summary", params={"level": "24h"}, headers=ADMIN_H)
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert cache.reads == ["usage_summary:24h:{}"]
    assert [k for k, _ in cache.writes] == ["usage_summary:24h:{}"]
    assert len(route_db.calls) == 5, "totals + by_model + by_key + by_key_model + oldest MIN"
    assert b1["cache"]["enabled"] is True and b1["cache"]["level"] == "24h"
    assert b1["cache"]["hit"] is False and b1["cache"]["refreshed"] is True
    assert b1["cache"]["age_s"] == 0.0 and b1["cache"]["ttl_s"] == 300
    assert b1["cache"]["cached_at"]
    # exact payload keys; the window block carries NO cache keys
    assert set(b1) == {"totals", "by_model", "by_key", "by_key_model", "window", "cache"}
    assert set(b1["window"]) == {"since", "until", "default_days", "max_days", "oldest_ts"}
    since_dt = datetime.fromisoformat(b1["window"]["since"])
    until_dt = datetime.fromisoformat(b1["window"]["until"])
    assert until_dt - since_dt == timedelta(hours=24)

    r2 = tc.get("/admin/usage/summary", params={"level": "24h"}, headers=ADMIN_H)
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert len(route_db.calls) == 5, "a cache hit must not re-run any summary SQL"
    assert b2["cache"]["enabled"] is True and b2["cache"]["hit"] is True
    assert b2["cache"]["refreshed"] is False and b2["cache"]["level"] == "24h"
    assert 0.0 <= b2["cache"]["age_s"] < 2.0 and b2["cache"]["ttl_s"] == 300
    assert _cacheable_body(b2) == _cacheable_body(b1)

    r3 = tc.get("/admin/usage/summary", params={"level": "24h", "refresh": "1"}, headers=ADMIN_H)
    assert r3.status_code == 200, r3.text
    b3 = r3.json()
    assert len(route_db.calls) == 10 and len(cache.writes) == 2
    assert b3["cache"]["hit"] is False and b3["cache"]["refreshed"] is True
    assert b3["cache"]["age_s"] == 0.0
    # refresh recomputes the window from a NEW now(): everything except the
    # window block must match the first payload, and the window still spans 24h.
    assert _without_window(b3) == _without_window(b1)
    assert _parse_iso(b3["window"]["until"]) - _parse_iso(b3["window"]["since"]) == timedelta(hours=24)


def test_summary_legacy_since_only_24h_is_inferred_and_cached(admin_api) -> None:
    tc, cache, route_db = admin_api
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    r = tc.get("/admin/usage/summary", params={"since": since}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cache"]["level"] == "24h" and body["cache"]["enabled"] is True
    assert cache.reads == ["usage_summary:24h:{}"]
    assert len(route_db.calls) == 5
    # canonicalized to the level window, not the caller's exact since
    delta = datetime.fromisoformat(body["window"]["until"]) - datetime.fromisoformat(body["window"]["since"])
    assert delta == timedelta(hours=24)
    # second call with the same since-only shape is a hit
    r2 = tc.get("/admin/usage/summary", params={"since": since}, headers=ADMIN_H)
    assert r2.status_code == 200 and len(route_db.calls) == 5
    assert r2.json()["cache"]["hit"] is True


def test_summary_custom_until_never_uses_the_cache(admin_api) -> None:
    tc, cache, route_db = admin_api
    now = datetime.now(UTC)
    since = (now - timedelta(hours=24)).isoformat()
    r = tc.get(
        "/admin/usage/summary",
        params={"since": since, "until": now.isoformat()},
        headers=ADMIN_H,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert "cache" not in body, "a pinned custom range is never a main level"
    assert cache.reads == [] and cache.writes == []
    assert len(route_db.calls) == 5
    assert body["window"]["since"] == since


def test_summary_default_30d_window_is_live_and_unchanged(admin_api) -> None:
    tc, cache, route_db = admin_api
    r = tc.get("/admin/usage/summary", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"totals", "by_model", "by_key", "by_key_model", "window"}
    assert set(body["window"]) == {"since", "until", "default_days", "max_days", "oldest_ts"}
    assert body["window"]["default_days"] == 30
    assert cache.reads == [] and cache.writes == [], "legacy windows must never touch the cache table"
    assert len(route_db.calls) == 5


def test_summary_level_validation_400s(admin_api) -> None:
    tc, cache, route_db = admin_api
    r = tc.get("/admin/usage/summary", params={"level": "1h"}, headers=ADMIN_H)
    assert r.status_code == 400
    assert r.json()["detail"] == "level must be one of ['24h', '7d', 'max']"
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    for params in ({"level": "24h", "since": since}, {"level": "24h", "until": since}):
        bad = tc.get("/admin/usage/summary", params=params, headers=ADMIN_H)
        assert bad.status_code == 400
        assert "level cannot be combined with since/until" in bad.json()["detail"]
    assert cache.reads == [] and cache.writes == [] and route_db.calls == []


def test_summary_cache_disabled_kill_switch(admin_api, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "console_cache_refresh_s", 0)
    tc, cache, route_db = admin_api
    r1 = tc.get("/admin/usage/summary", params={"level": "24h"}, headers=ADMIN_H)
    assert r1.status_code == 200, r1.text
    assert r1.json()["cache"] == {
        "enabled": False,
        "level": "24h",
        "hit": False,
        "refreshed": False,
        "cached_at": None,
        "age_s": None,
        "ttl_s": 0,
    }
    assert cache.reads == [] and cache.writes == []
    assert len(route_db.calls) == 5
    r2 = tc.get("/admin/usage/summary", params={"level": "24h"}, headers=ADMIN_H)
    assert r2.status_code == 200 and len(route_db.calls) == 10, "disabled = every call live"


# ---------------------------------------------------------------------------
# admin integration: /admin/usage/timeseries
# ---------------------------------------------------------------------------


def test_timeseries_level_cache_and_payload_shape(admin_api) -> None:
    tc, cache, route_db = admin_api
    start = console_cache.level_window("24h")[0].replace(minute=0, second=0, microsecond=0)
    naive_bucket = (start + timedelta(hours=1)).replace(tzinfo=None)
    route_db.timeseries_rows = [
        {
            "bucket": naive_bucket,
            "user_id": uuid.UUID(int=7),
            "user_name": "andrew",
            "input_uncached": 12,
            "output": 3,
        }
    ]
    expected_key = console_cache.make_key("usage_timeseries", "24h", bucket="auto", dimension="user", limit=50)
    r1 = tc.get("/admin/usage/timeseries", params={"level": "24h"}, headers=ADMIN_H)
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert cache.reads == [expected_key]
    assert [k for k, _ in cache.writes] == [expected_key]
    assert len(route_db.calls) == 1
    assert b1["cache"]["hit"] is False and b1["cache"]["refreshed"] is True
    assert b1["cache"]["level"] == "24h" and b1["cache"]["enabled"] is True
    assert set(b1["window"]) == {"since", "until"}
    assert b1["bucket"] == "hour" and b1["dimension"] == "user"
    assert len(b1["series"]) == 1 and sum(b1["series"][0]["input_uncached"]) == 12
    assert len(b1["t"]) == len(b1["series"][0]["input_uncached"])
    assert b1["users_total"] == b1["users_shown"] == 1 and b1["truncated"] == 0

    r2 = tc.get("/admin/usage/timeseries", params={"level": "24h"}, headers=ADMIN_H)
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert len(route_db.calls) == 1, "a cache hit must not re-run the timeseries SQL"
    assert b2["cache"]["hit"] is True and b2["cache"]["refreshed"] is False
    assert 0.0 <= b2["cache"]["age_s"] < 2.0
    assert _cacheable_body(b2) == _cacheable_body(b1)

    r3 = tc.get("/admin/usage/timeseries", params={"level": "24h", "refresh": "1"}, headers=ADMIN_H)
    assert r3.status_code == 200 and len(route_db.calls) == 2 and len(cache.writes) == 2
    b3 = r3.json()
    assert b3["cache"]["refreshed"] is True and b3["cache"]["hit"] is False
    assert _without_window(b3) == _without_window(b1)
    assert _parse_iso(b3["window"]["until"]) - _parse_iso(b3["window"]["since"]) == timedelta(hours=24)


def test_timeseries_cache_key_uses_clamped_limit_and_named_params(admin_api) -> None:
    tc, cache, _route_db = admin_api
    r = tc.get(
        "/admin/usage/timeseries",
        params={"level": "24h", "bucket": "hour", "dimension": "model", "limit": 5000},
        headers=ADMIN_H,
    )
    assert r.status_code == 200, r.text
    assert cache.reads == [
        console_cache.make_key("usage_timeseries", "24h", bucket="hour", dimension="model", limit=200)
    ]
    assert r.json()["dimension"] == "model" and r.json()["bucket"] == "hour"


def test_timeseries_validates_before_cache_and_400s(admin_api) -> None:
    tc, cache, route_db = admin_api
    r = tc.get("/admin/usage/timeseries", params={"level": "24h", "bucket": "minute"}, headers=ADMIN_H)
    assert r.status_code == 400 and "bucket must be one of" in r.json()["detail"]
    r2 = tc.get("/admin/usage/timeseries", params={"level": "24h", "dimension": "key"}, headers=ADMIN_H)
    assert r2.status_code == 400 and "dimension must be one of" in r2.json()["detail"]
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    r3 = tc.get("/admin/usage/timeseries", params={"level": "24h", "since": since}, headers=ADMIN_H)
    assert r3.status_code == 400 and "level cannot be combined with since/until" in r3.json()["detail"]
    r4 = tc.get("/admin/usage/timeseries", params={"level": "bogus"}, headers=ADMIN_H)
    assert r4.status_code == 400 and "level must be one of" in r4.json()["detail"]
    assert cache.reads == [] and cache.writes == [] and route_db.calls == []


def test_timeseries_non_level_window_stays_live(admin_api) -> None:
    tc, cache, route_db = admin_api
    since = "2026-11-01T00:00:00+00:00"
    until = "2026-11-04T00:00:00+00:00"
    r = tc.get("/admin/usage/timeseries", params={"since": since, "until": until}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "cache" not in body
    assert body["window"] == {"since": since, "until": until}
    assert cache.reads == [] and cache.writes == []
    assert len(route_db.calls) == 1


# ---------------------------------------------------------------------------
# admin integration: /admin/usage (ledger explorer)
# ---------------------------------------------------------------------------


def test_usage_ledger_level_cache_and_headers(admin_api) -> None:
    tc, cache, route_db = admin_api
    route_db.ledger_rows = [_ledger_row()]
    r1 = tc.get("/admin/usage", params={"level": "7d"}, headers=ADMIN_H)
    assert r1.status_code == 200, r1.text
    assert r1.headers["x-pcai-cache"] == "miss"
    assert r1.headers["x-pcai-cache-level"] == "7d"
    assert r1.headers["x-pcai-cache-ttl-s"] == "300"
    assert r1.headers["x-pcai-cache-age-s"] == "0.0"
    assert r1.headers["x-pcai-cache-at"]
    assert cache.reads == [
        console_cache.make_key("usage_ledger", "7d", limit=100, user_id="", key_id="", model="", status="")
    ]
    assert len(cache.writes) == 1 and len(route_db.calls) == 1
    b1 = r1.json()
    assert isinstance(b1, list) and len(b1) == 1 and b1[0]["request_id"] == "req-1"
    assert b1[0]["id"] == str(uuid.UUID(int=1))
    # live rows are serialized by FastAPI/pydantic (UTC -> `Z`) and the cached
    # copy is stored by the SAME serializer: identical bytes on hit and miss.
    assert b1[0]["ts"].endswith("Z")
    assert _parse_iso(b1[0]["ts"]) == datetime(2026, 12, 16, 9, 0, tzinfo=UTC)

    r2 = tc.get("/admin/usage", params={"level": "7d"}, headers=ADMIN_H)
    assert r2.status_code == 200, r2.text
    assert len(route_db.calls) == 1, "a hit must not re-run the ledger query"
    assert r2.headers["x-pcai-cache"] == "hit"
    assert r2.headers["x-pcai-cache-level"] == "7d"
    assert 0.0 <= float(r2.headers["x-pcai-cache-age-s"]) < 2.0
    assert r2.headers["x-pcai-cache-ttl-s"] == "300"
    assert r2.headers["x-pcai-cache-at"]
    assert _json_semantics(r2.json()) == _json_semantics(b1)

    r3 = tc.get("/admin/usage", params={"level": "7d", "refresh": "1"}, headers=ADMIN_H)
    assert r3.status_code == 200, r3.text
    assert r3.headers["x-pcai-cache"] == "refresh" and r3.headers["x-pcai-cache-age-s"] == "0.0"
    assert len(route_db.calls) == 2 and len(cache.writes) == 2
    assert _json_semantics(r3.json()) == _json_semantics(b1)


def test_usage_ledger_key_includes_filters_and_clamped_limit(admin_api) -> None:
    tc, cache, _route_db = admin_api
    uid, kid = uuid.UUID(int=5), uuid.UUID(int=6)
    r = tc.get(
        "/admin/usage",
        params={
            "level": "24h",
            "limit": 5000,
            "user_id": str(uid),
            "key_id": str(kid),
            "model": "m1",
            "status": "ok",
        },
        headers=ADMIN_H,
    )
    assert r.status_code == 200, r.text
    assert cache.reads == [
        console_cache.make_key(
            "usage_ledger", "24h", limit=1000, user_id=str(uid), key_id=str(kid), model="m1", status="ok"
        )
    ]


def test_usage_csv_with_level_stays_live_and_bypasses(admin_api) -> None:
    tc, cache, route_db = admin_api
    route_db.ledger_rows = [_ledger_row()]
    r = tc.get("/admin/usage", params={"level": "24h", "format": "csv"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert r.headers["x-pcai-cache"] == "bypass"
    assert "x-pcai-cache-level" not in r.headers
    assert cache.reads == [] and cache.writes == []
    assert len(route_db.calls) == 1
    sql, args = route_db.calls[0]
    assert "l.ts >= $1::timestamptz" in sql and "l.ts <= $2::timestamptz" in sql
    assert args[1] - args[0] == timedelta(hours=24), "CSV still uses the resolved level window"
    assert "request_id" in r.text and "req-1" in r.text


def test_usage_group_by_with_level_stays_live(admin_api) -> None:
    tc, cache, route_db = admin_api
    route_db.group_rows = [{"model": "m1", "requests": 3}]
    r = tc.get("/admin/usage", params={"level": "24h", "group_by": "model"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.headers["x-pcai-cache"] == "bypass"
    assert cache.reads == [] and cache.writes == []
    assert r.json() == [{"model": "m1", "requests": 3}]
    sql, args = route_db.calls[0]
    assert "GROUP BY l.model" in sql
    assert args[1] - args[0] == timedelta(hours=24)
    # invalid group_by is still a 400 before any cache access
    bad = tc.get("/admin/usage", params={"level": "24h", "group_by": "bogus"}, headers=ADMIN_H)
    assert bad.status_code == 400 and cache.reads == []


def test_usage_no_level_stays_live_and_bypasses(admin_api) -> None:
    tc, cache, route_db = admin_api
    route_db.ledger_rows = [_ledger_row()]
    r = tc.get("/admin/usage", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.headers["x-pcai-cache"] == "bypass"
    assert "x-pcai-cache-level" not in r.headers
    assert cache.reads == [] and cache.writes == [], "legacy no-level request must not read the cache"
    assert len(route_db.calls) == 1
    _sql, args = route_db.calls[0]
    assert abs((args[1] - args[0]) - timedelta(days=30)) < timedelta(seconds=5)
    assert r.json()[0]["request_id"] == "req-1"


def test_usage_level_validation_400s(admin_api) -> None:
    tc, cache, route_db = admin_api
    r = tc.get("/admin/usage", params={"level": "90d"}, headers=ADMIN_H)
    assert r.status_code == 400
    assert r.json()["detail"] == "level must be one of ['24h', '7d', 'max']"
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    r2 = tc.get("/admin/usage", params={"level": "24h", "since": since}, headers=ADMIN_H)
    assert r2.status_code == 400 and "level cannot be combined with since/until" in r2.json()["detail"]
    assert cache.reads == [] and cache.writes == [] and route_db.calls == []


def test_usage_cache_failure_falls_back_to_live(admin_api) -> None:
    tc, cache, route_db = admin_api
    route_db.ledger_rows = [_ledger_row()]
    cache.fail_read = True
    cache.fail_write = True
    r = tc.get("/admin/usage", params={"level": "24h"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.headers["x-pcai-cache"] == "miss"
    assert r.headers["x-pcai-cache-level"] == "24h"
    assert r.json()[0]["request_id"] == "req-1"
    assert len(route_db.calls) == 1


def test_usage_cache_disabled_headers(admin_api, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "console_cache_refresh_s", 0)
    tc, cache, route_db = admin_api
    route_db.ledger_rows = [_ledger_row()]
    r = tc.get("/admin/usage", params={"level": "24h"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.headers["x-pcai-cache"] == "disabled"
    assert r.headers["x-pcai-cache-ttl-s"] == "0"
    assert r.headers["x-pcai-cache-level"] == "24h"
    assert "x-pcai-cache-age-s" not in r.headers
    assert "x-pcai-cache-at" not in r.headers
    assert cache.reads == [] and cache.writes == []


# ---------------------------------------------------------------------------
# admin integration: /admin/traces
# ---------------------------------------------------------------------------


def test_traces_level_cache_headers_and_list_body(traces_api) -> None:
    tc, cache, fake = traces_api
    fake.rows = [{"request_id": "req-a", "ts": "2026-12-15T10:00:00+00:00", "totals": {"steps": 1}}]
    expected_key = console_cache.make_key("traces", "24h", limit=50, user_id="", key_id="")
    r1 = tc.get("/admin/traces", params={"level": "24h"}, headers=ADMIN_H)
    assert r1.status_code == 200, r1.text
    assert r1.headers["x-pcai-cache"] == "miss"
    assert r1.headers["x-pcai-cache-level"] == "24h"
    assert r1.headers["x-pcai-cache-ttl-s"] == "300"
    assert r1.headers["x-pcai-cache-age-s"] == "0.0"
    assert r1.headers["x-pcai-cache-at"]
    assert cache.reads == [expected_key] and len(cache.writes) == 1
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["user_id"] is None and call["key_id"] is None and call["limit"] == 50
    assert abs((datetime.now(UTC) - call["since"]) - timedelta(hours=24)) < timedelta(seconds=5)
    b1 = r1.json()
    assert isinstance(b1, list) and b1[0]["request_id"] == "req-a" and "cache" not in b1[0]

    r2 = tc.get("/admin/traces", params={"level": "24h"}, headers=ADMIN_H)
    assert r2.status_code == 200, r2.text
    assert len(fake.calls) == 1, "a cache hit must not re-run traces.recent"
    assert r2.headers["x-pcai-cache"] == "hit" and r2.headers["x-pcai-cache-level"] == "24h"
    assert 0.0 <= float(r2.headers["x-pcai-cache-age-s"]) < 2.0
    assert r2.json() == b1

    r3 = tc.get("/admin/traces", params={"level": "24h", "refresh": "1"}, headers=ADMIN_H)
    assert r3.status_code == 200, r3.text
    assert r3.headers["x-pcai-cache"] == "refresh" and r3.headers["x-pcai-cache-age-s"] == "0.0"
    assert len(fake.calls) == 2 and len(cache.writes) == 2
    assert r3.json() == b1


def test_traces_key_includes_filters_and_clamped_limit(traces_api) -> None:
    tc, cache, fake = traces_api
    uid = uuid.UUID(int=9)
    r = tc.get(
        "/admin/traces",
        params={"level": "7d", "user_id": str(uid), "limit": 5000},
        headers=ADMIN_H,
    )
    assert r.status_code == 200, r.text
    assert cache.reads == [console_cache.make_key("traces", "7d", limit=200, user_id=str(uid), key_id="")]
    call = fake.calls[0]
    assert call["user_id"] == uid and call["limit"] == 200
    assert cache.writes[0][1] == "[]"  # empty list is a valid cached list body


def test_traces_legacy_window_stays_live(traces_api) -> None:
    tc, cache, fake = traces_api
    r = tc.get("/admin/traces", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.headers["x-pcai-cache"] == "bypass"
    assert "x-pcai-cache-level" not in r.headers
    assert cache.reads == [] and cache.writes == []
    assert len(fake.calls) == 1
    assert abs((datetime.now(UTC) - fake.calls[0]["since"]) - timedelta(days=30)) < timedelta(seconds=5)
    # a custom since that is NOT a main level stays live (no cache access)
    since = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    r2 = tc.get("/admin/traces", params={"since": since}, headers=ADMIN_H)
    assert r2.status_code == 200 and r2.headers["x-pcai-cache"] == "bypass"
    assert cache.reads == [] and len(fake.calls) == 2


def test_traces_legacy_since_only_main_level_is_inferred_and_cached(traces_api) -> None:
    tc, cache, fake = traces_api
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    r = tc.get("/admin/traces", params={"since": since}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.headers["x-pcai-cache"] == "miss"
    assert r.headers["x-pcai-cache-level"] == "24h"
    assert cache.reads == [console_cache.make_key("traces", "24h", limit=50, user_id="", key_id="")]
    assert abs((datetime.now(UTC) - fake.calls[0]["since"]) - timedelta(hours=24)) < timedelta(seconds=5)


def test_traces_level_validation_400s(traces_api) -> None:
    tc, cache, fake = traces_api
    r = tc.get("/admin/traces", params={"level": "90d"}, headers=ADMIN_H)
    assert r.status_code == 400
    assert r.json()["detail"] == "level must be one of ['24h', '7d', 'max']"
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    r2 = tc.get("/admin/traces", params={"level": "24h", "since": since}, headers=ADMIN_H)
    assert r2.status_code == 400 and "level cannot be combined with since/until" in r2.json()["detail"]
    assert cache.reads == [] and fake.calls == []


def test_traces_cache_disabled_headers(traces_api, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "console_cache_refresh_s", 0)
    tc, cache, fake = traces_api
    r = tc.get("/admin/traces", params={"level": "max"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.headers["x-pcai-cache"] == "disabled"
    assert r.headers["x-pcai-cache-ttl-s"] == "0"
    assert r.headers["x-pcai-cache-level"] == "max"
    assert "x-pcai-cache-age-s" not in r.headers and "x-pcai-cache-at" not in r.headers
    assert cache.reads == [] and cache.writes == []
    assert len(fake.calls) == 1 and fake.calls[0]["limit"] == 50


def test_traces_cache_failure_falls_back_to_live(traces_api) -> None:
    tc, cache, fake = traces_api
    fake.rows = [{"request_id": "req-live"}]
    cache.fail_read = True
    cache.fail_write = True
    r = tc.get("/admin/traces", params={"level": "7d"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.headers["x-pcai-cache"] == "miss" and r.headers["x-pcai-cache-level"] == "7d"
    assert r.json() == [{"request_id": "req-live"}]
    assert len(fake.calls) == 1


# ---------------------------------------------------------------------------
# header helper + prefetch wiring
# ---------------------------------------------------------------------------


def test_set_cache_headers_reports_each_state() -> None:
    base = {
        "enabled": True,
        "level": "24h",
        "hit": False,
        "refreshed": False,
        "cached_at": None,
        "age_s": None,
        "ttl_s": 300,
    }

    resp = Response()
    ra._set_cache_headers(
        resp,
        {**base, "hit": True, "age_s": 12.5, "cached_at": "2026-12-16T10:00:00+00:00"},
        "24h",
    )
    assert resp.headers["X-PCAI-Cache"] == "hit"
    assert resp.headers["X-PCAI-Cache-Age-S"] == "12.5"
    assert resp.headers["X-PCAI-Cache-TTL-S"] == "300"
    assert resp.headers["X-PCAI-Cache-Level"] == "24h"
    assert resp.headers["X-PCAI-Cache-At"] == "2026-12-16T10:00:00+00:00"

    resp = Response()
    ra._set_cache_headers(resp, {**base, "refreshed": True, "age_s": 0.0, "cached_at": "t"}, "7d")
    assert resp.headers["X-PCAI-Cache"] == "refresh"
    assert resp.headers["X-PCAI-Cache-Age-S"] == "0.0"
    assert resp.headers["X-PCAI-Cache-Level"] == "7d"

    resp = Response()
    ra._set_cache_headers(resp, base, None)
    assert resp.headers["X-PCAI-Cache"] == "miss"
    assert "X-PCAI-Cache-Level" not in resp.headers
    assert "X-PCAI-Cache-Age-S" not in resp.headers
    assert "X-PCAI-Cache-At" not in resp.headers

    resp = Response()
    ra._set_cache_headers(
        resp,
        {**base, "enabled": False, "ttl_s": 0},
        "max",
    )
    assert resp.headers["X-PCAI-Cache"] == "disabled"
    assert resp.headers["X-PCAI-Cache-TTL-S"] == "0"
    assert resp.headers["X-PCAI-Cache-Level"] == "max"
    assert "X-PCAI-Cache-Age-S" not in resp.headers
    assert "X-PCAI-Cache-At" not in resp.headers


def test_prefetch_registration_keys_match_route_make_key_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(console_cache, "_prefetch_loaders", {})
    ra._register_console_prefetch()
    keys = set(console_cache._prefetch_loaders)
    for level in ("24h", "7d", "max"):
        assert console_cache.make_key("usage_summary", level) in keys
        assert console_cache.make_key("usage_timeseries", level, bucket="auto", dimension="user", limit=50) in keys
        assert (
            console_cache.make_key("usage_ledger", level, limit=100, user_id="", key_id="", model="", status="") in keys
        )
        assert console_cache.make_key("traces", level, limit=50, user_id="", key_id="") in keys
    assert len(keys) == 12
    # idempotent at import: re-running keeps one loader per key
    ra._register_console_prefetch()
    assert set(console_cache._prefetch_loaders) == keys and len(console_cache._prefetch_loaders) == 12


def test_prefetch_pass_warms_all_registered_main_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(console_cache, "_prefetch_loaders", {})
    cache = CacheFakeDB()
    route_db = AdminRouteFakeDB()
    route_db.ledger_rows = [_ledger_row()]
    monkeypatch.setattr(console_cache, "db", cache)
    monkeypatch.setattr(ra, "db", route_db)
    fake_traces = TracesFake()
    fake_traces.rows = [{"request_id": "req-warm"}]
    monkeypatch.setattr(traces, "recent", fake_traces.recent)

    ra._register_console_prefetch()
    refreshed = asyncio.run(console_cache._prefetch_pass())
    assert refreshed == 12
    assert set(cache.rows) == set(console_cache._prefetch_loaders)
    assert len(fake_traces.calls) == 3, "one traces prefetch per level, recomputing its window"
    for call in fake_traces.calls:
        assert call["limit"] == 50 and call["user_id"] is None and call["key_id"] is None
        assert call["since"] < datetime.now(UTC)
    # every row is now fresh -> a second pass reloads nothing
    refreshed2 = asyncio.run(console_cache._prefetch_pass())
    assert refreshed2 == 0 and len(fake_traces.calls) == 3


# ---------------------------------------------------------------------------
# housekeeping prune + DDL
# ---------------------------------------------------------------------------


def test_housekeeping_prunes_console_cache_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    class SweepFakeDB:
        def __init__(self) -> None:
            self.executed: list[str] = []
            self.args: list[tuple[Any, ...]] = []

        async def execute(self, sql: str, *args: Any) -> str:
            self.executed.append(sql)
            self.args.append(args)
            return "DELETE 0"

        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            return []

        async def fetchrow(self, sql: str, *args: Any) -> Any:
            return None

        async def fetchval(self, sql: str, *args: Any) -> Any:
            return None

    fake = SweepFakeDB()
    monkeypatch.setattr(housekeeping, "db", fake)
    asyncio.run(housekeeping._sweep_once())
    stmt = next(s for s in fake.executed if "DELETE FROM console_cache" in s)
    assert "computed_at < now() - interval '7 days'" in stmt
    idx = fake.executed.index(stmt)
    assert fake.args[idx] == (), "the 7-day cutoff is fixed, not an operator knob"


def test_housekeeping_console_cache_prune_failure_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenSweepDB:
        async def execute(self, sql: str, *args: Any) -> str:
            if "console_cache" in sql:
                raise RuntimeError("db hiccup")
            return "DELETE 0"

        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            return []

        async def fetchrow(self, sql: str, *args: Any) -> Any:
            return None

        async def fetchval(self, sql: str, *args: Any) -> Any:
            return None

    monkeypatch.setattr(housekeeping, "db", BrokenSweepDB())
    asyncio.run(housekeeping._sweep_once())  # must NOT raise


def test_usage_empty_filter_strings_do_not_collide_with_default_cache_key(admin_api) -> None:
    """?model= / ?status= are "no filter", never a literal l.model = ''.

    A raw empty string used to be passed to the SQL while the cache key
    normalized it to "" — so it shared the unfiltered default key: a hit
    returned unfiltered rows (filter ignored), and a miss stored [] under the
    default key, poisoning the console/prefetch entry for the whole TTL.
    """
    tc, cache, route_db = admin_api
    route_db.ledger_rows = [_ledger_row()]
    r = tc.get("/admin/usage", params={"level": "24h", "model": "", "status": ""}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert cache.reads == [
        console_cache.make_key("usage_ledger", "24h", limit=100, user_id="", key_id="", model="", status="")
    ]
    sql, args = route_db.calls[0]
    assert "l.model =" not in sql and "l.status =" not in sql, "empty strings must not become SQL filters"
    assert len(args) == 3, "only the two window bounds + LIMIT"
    assert len(r.json()) == 1
    # a REAL filter still gets its own key and predicate
    r2 = tc.get("/admin/usage", params={"level": "24h", "model": "m1", "status": "ok"}, headers=ADMIN_H)
    assert r2.status_code == 200
    assert "l.model =" in route_db.calls[1][0] and "l.status =" in route_db.calls[1][0]
    assert cache.reads[1] == console_cache.make_key(
        "usage_ledger", "24h", limit=100, user_id="", key_id="", model="m1", status="ok"
    )


def test_cache_hit_json_types_and_values_match_live_for_decimal_and_datetime(admin_api) -> None:
    """The cache must store what FastAPI emits, not what jsonable_encoder emits.

    DB NUMERIC columns arrive as Decimal and timestamps as datetime. An
    annotated FastAPI route serializes them through pydantic JSON mode:
    Decimal -> JSON STRING ("0.010000"), UTC datetime -> "...Z". The old cache
    stored jsonable_encoder's form (Decimal -> JSON number, datetime ->
    +00:00), so the SAME URL returned different JSON types on a hit than on the
    live compute. The pydantic serializer makes hit and miss agree on values
    and types (object key order may differ after a real JSONB round trip).
    """
    tc, _cache, route_db = admin_api
    row = _ledger_row()
    row["cost_usd"] = Decimal("0.010000")
    row["billable_units"] = Decimal("1.500000")
    row["ts"] = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
    route_db.ledger_rows = [row]
    r1 = tc.get("/admin/usage", params={"level": "24h"}, headers=ADMIN_H)
    assert r1.status_code == 200, r1.text
    assert r1.headers["x-pcai-cache"] == "miss"
    r2 = tc.get("/admin/usage", params={"level": "24h"}, headers=ADMIN_H)
    assert r2.status_code == 200, r2.text
    assert r2.headers["x-pcai-cache"] == "hit"
    assert len(route_db.calls) == 1, "the hit served the stored row"
    assert r2.json() == r1.json(), "a cached hit must carry the same JSON values/types as the live query"
    b = r1.json()
    assert b[0]["cost_usd"] == "0.010000" and b[0]["billable_units"] == "1.500000"
    assert b[0]["ts"] == "2026-12-16T09:00:00Z"
    assert r2.json() == b


def test_schema_defines_the_console_cache_table() -> None:
    from pcai_llm.db.schema import SCHEMA_SQL

    block = SCHEMA_SQL[SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS console_cache") :]
    head = block[: block.index(");")]
    assert "cache_key   TEXT PRIMARY KEY" in head
    assert "payload     JSONB NOT NULL" in head
    assert "computed_at TIMESTAMPTZ NOT NULL DEFAULT now()" in head
    assert "CREATE INDEX IF NOT EXISTS idx_console_cache_computed_at ON console_cache(computed_at)" in SCHEMA_SQL
