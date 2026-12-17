"""Team-leader console cache: cached Usage summary + Traces main levels.

The team console's Usage summary and Traces tab share the admin console's
slow-load problem, scoped to ONE enrollment. This pins the contract:

  * the three MAIN levels (24h / 7d / max) — and a legacy since that lands on
    one of those presets — run through core.console_cache keyed by enrollment
    id, so a second load inside the TTL is served from the cache table without
    re-running the heavy ledger/trace queries;
  * refresh=1 (the console's Reload button) bypasses the cache, reads live and
    updates the shared entry;
  * a custom since/until range or a non-preset span stays LIVE and never
    touches the cache table (and the payload carries no `cache` block);
  * level validation is a clean 400 (unknown level, or level combined with
    since/until);
  * a disabled cache (console_cache_refresh_s = 0) falls back to the live
    pre-cache behaviour, and a cache-table fault degrades to live rather than
    failing the request;
  * the UI maps the usage window + traces window main options to level=,
    keeps the literal '/usage/summary?since=' branch for other windows, wires
    the reload buttons to refresh=1, and renders the cache provenance with
    textContent (never innerHTML).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_team_leader
from pcai_llm.config import settings

EID_A = uuid.uuid4()
EID_B = uuid.uuid4()
TENANT = uuid.uuid4()
KEY_A = "hllm-team-leader-a"
KEY_B = "hllm-team-leader-b"

TEAM = "src/pcai_llm/ui/team_leader.html"


def _enrollment(eid: uuid.UUID, label: str) -> Any:
    """A contract-shaped TeamEnrollment (the REAL core.teams dataclass)."""
    from pcai_llm.core.teams import TeamEnrollment

    return TeamEnrollment(
        id=eid,
        label=label,
        tenant_id=TENANT,
        profile_id=None,
        budget_tokens=1_000_000,
        budget_usd=50.0,
        budget_period="month",
        overflow_enabled=True,
    )


class RouteFakeDB:
    """Team-route DB fake: counts the heavy usage_ledger queries and answers
    them with fixed rows. The console_cache table is NOT handled here — it
    lives on CacheFakeDB (console_cache.db), so a cache read can never be
    mistaken for a ledger query."""

    def __init__(self) -> None:
        self.usage_sqls: list[tuple[str, tuple[Any, ...]]] = []
        self.oldest = datetime(2026, 12, 1, tzinfo=UTC)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "team_leader_key_prefix" in sql and "FROM enrollments" in sql:
            return {"team_leader_key_prefix": "hllm-LD00"}
        if "FROM usage_ledger" in sql:
            self.usage_sqls.append((sql, args))
            return {
                "requests": 7,
                "total_tokens": 100,
                "input_tokens": 60,
                "output_tokens": 40,
                "cached_tokens": 0,
                "cache_hit_requests": 0,
                "cache_hit_rate_pct": None,
                "cost_usd": 1.5,
                "billed_tokens": 100,
                "billed_cost_usd": 1.0,
            }
        return None

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        if "FROM usage_ledger" in sql:
            self.usage_sqls.append((sql, args))
            if "GROUP BY l.model" in sql:
                return [{"model": "m1", "requests": 2, "cost_usd": 0.5, "billed_cost_usd": 0.5}]
            if "GROUP BY k.name, u.name" in sql:
                return [{"key_name": "k", "user_name": "u", "requests": 2, "cost_usd": 0.5, "billed_cost_usd": 0.5}]
        return []

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "SELECT MIN(ts) FROM usage_ledger" in sql:
            self.usage_sqls.append((sql, args))
            return self.oldest
        if "SELECT 1 FROM api_keys WHERE id = $1 AND enrollment_id = $2" in sql:
            return 1
        return 1

    async def execute(self, sql: str, *args: Any) -> str:
        return "UPDATE 1"


class CacheFakeDB:
    """In-memory stand-in for the console_cache table (the console_cache.db
    seam): the exact SELECT/INSERT shapes from core.console_cache, payload
    stored as the JSON string asyncpg's jsonb would hand back."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.reads: list[str] = []
        self.writes: list[tuple[str, str]] = []
        self.fail_reads = False
        self.fail_writes = False

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        assert "FROM console_cache" in sql, sql
        assert "WHERE cache_key = $1" in sql, sql
        key = args[0]
        self.reads.append(key)
        if self.fail_reads:
            raise RuntimeError("console_cache read failed")
        row = self.rows.get(key)
        if row is None:
            return None
        return {
            "payload": row["payload"],
            "computed_at": row["computed_at"],
            "age_s": (datetime.now(UTC) - row["computed_at"]).total_seconds(),
        }

    async def execute(self, sql: str, *args: Any) -> str:
        assert "INSERT INTO console_cache" in sql, sql
        assert "ON CONFLICT (cache_key) DO UPDATE" in sql, sql
        key, payload = args
        self.writes.append((key, payload))
        if self.fail_writes:
            raise RuntimeError("console_cache write failed")
        self.rows[key] = {"payload": payload, "computed_at": datetime.now(UTC)}
        return "INSERT 0 1"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Any:
    import pcai_llm.core.console_cache as cache_mod
    import pcai_llm.core.teams as teams_mod
    import pcai_llm.core.traces as traces_mod

    route_db = RouteFakeDB()
    cache_db = CacheFakeDB()
    recent_calls: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = [{"request_id": "req-1", "thread_id": None, "steps": []}]
    enrollments = {KEY_A: _enrollment(EID_A, "team-a"), KEY_B: _enrollment(EID_B, "team-b")}

    async def fake_auth(plaintext: str):
        return enrollments.get(plaintext)

    async def fake_stamp(eid: uuid.UUID, *, min_interval_s: float = 3600.0) -> None:
        return None

    async def fake_recent(**kw: Any) -> list[dict[str, Any]]:
        recent_calls.append(kw)
        return [dict(r) for r in rows]

    monkeypatch.setattr(teams_mod, "authenticate_leader", fake_auth)
    monkeypatch.setattr(teams_mod, "stamp_leader_used", fake_stamp, raising=False)
    monkeypatch.setattr(routes_team_leader, "db", route_db)
    # core.console_cache imports `db` by value -> patch the cache module's own handle
    monkeypatch.setattr(cache_mod, "db", cache_db)
    monkeypatch.setattr(traces_mod, "recent", fake_recent)
    monkeypatch.setattr(settings, "console_cache_refresh_s", 300)

    app = FastAPI()
    app.include_router(routes_team_leader.router)
    tc = TestClient(app, raise_server_exceptions=False)
    tc.route_db = route_db
    tc.cache_db = cache_db
    tc.recent_calls = recent_calls
    tc.recent_rows = rows
    return tc


def _h(key: str = KEY_A) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _key_params(key: str) -> dict[str, Any]:
    """Decode the canonical-JSON params tail of a console_cache key."""
    return json.loads(key.split(":", 2)[2])


# ---------------------------------------------------------------------------
# backend: /team_leader/usage/summary
# ---------------------------------------------------------------------------


def test_usage_summary_main_level_is_cached_and_live_refresh_updates_it(env) -> None:
    r1 = env.get("/team_leader/usage/summary?level=24h", headers=_h())
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert len(env.route_db.usage_sqls) == 4, "live path runs totals + by_model + by_key + oldest"
    assert d1["totals"]["requests"] == 7
    assert d1["by_model"] == [{"model": "m1", "requests": 2, "cost_usd": 0.5, "billed_cost_usd": 0.5}]
    assert d1["by_key"] == [{"key_name": "k", "user_name": "u", "requests": 2, "cost_usd": 0.5, "billed_cost_usd": 0.5}]
    # the window dict shape is untouched, and the level's bounds reach the queries
    w = d1["window"]
    assert w["default_days"] == 30 and w["max_days"] == 366 and "oldest_ts" in w
    since = datetime.fromisoformat(w["since"])
    until = datetime.fromisoformat(w["until"])
    assert abs((until - since) - timedelta(hours=24)) < timedelta(seconds=5)
    # cache provenance: first read is live and stored under this team's key
    cache = d1["cache"]
    assert set(cache) == {"enabled", "level", "hit", "refreshed", "cached_at", "age_s", "ttl_s"}
    assert cache["enabled"] is True and cache["level"] == "24h"
    assert cache["hit"] is False and cache["refreshed"] is True
    assert cache["cached_at"] is not None and cache["age_s"] == 0.0 and cache["ttl_s"] == 300
    assert len(env.cache_db.writes) == 1
    key_a = env.cache_db.writes[0][0]
    assert key_a.startswith("team_usage_summary:24h:")
    assert _key_params(key_a) == {"enrollment_id": str(EID_A)}

    # second load inside the TTL: heavy queries NOT run again, body says hit
    r2 = env.get("/team_leader/usage/summary?level=24h", headers=_h())
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert len(env.route_db.usage_sqls) == 4, "a cache hit must not rerun the ledger rollups"
    assert d2["cache"]["hit"] is True and d2["cache"]["refreshed"] is False
    assert d2["cache"]["level"] == "24h" and d2["cache"]["enabled"] is True
    assert d2["cache"]["cached_at"] is not None
    assert {k: v for k, v in d2.items() if k != "cache"} == {k: v for k, v in d1.items() if k != "cache"}

    # refresh=1: LIVE read again (skips the cache read) and updates the shared entry
    r3 = env.get("/team_leader/usage/summary?level=24h&refresh=1", headers=_h())
    assert r3.status_code == 200, r3.text
    d3 = r3.json()
    assert len(env.route_db.usage_sqls) == 8, "refresh bypasses the cached payload and reads live"
    assert d3["cache"]["hit"] is False and d3["cache"]["refreshed"] is True
    assert len(env.cache_db.writes) == 2
    assert env.cache_db.writes[-1][0] == key_a, "refresh updates the SAME shared entry"
    assert env.cache_db.reads == [key_a, key_a], "ordinary loads read the cache; refresh skips that read"

    # a different enrollment never shares the entry
    r4 = env.get("/team_leader/usage/summary?level=24h", headers=_h(KEY_B))
    assert r4.status_code == 200, r4.text
    d4 = r4.json()
    assert len(env.route_db.usage_sqls) == 12, "another team is a cache miss, not a cross-team hit"
    assert d4["cache"]["hit"] is False
    key_b = env.cache_db.writes[-1][0]
    assert key_b != key_a
    assert _key_params(key_b) == {"enrollment_id": str(EID_B)}
    assert env.cache_db.reads == [key_a, key_a, key_b]


def test_usage_summary_level_validation_is_a_400_before_any_query(env) -> None:
    since = "2026-12-01T00:00:00+00:00"
    # level + since is a contradiction
    r = env.get("/team_leader/usage/summary", params={"level": "24h", "since": since}, headers=_h())
    assert r.status_code == 400, r.text
    assert "level cannot be combined with since/until" in r.json()["detail"]
    # level + until is the same contradiction
    r = env.get("/team_leader/usage/summary", params={"level": "24h", "until": since}, headers=_h())
    assert r.status_code == 400, r.text
    assert "level cannot be combined with since/until" in r.json()["detail"]
    # an unknown level names the allowed set
    r = env.get("/team_leader/usage/summary?level=90d", headers=_h())
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "level must be one of" in detail and "24h" in detail and "7d" in detail and "max" in detail
    # none of the refusals touched the ledger or the cache table
    assert env.route_db.usage_sqls == []
    assert env.cache_db.reads == [] and env.cache_db.writes == []


def test_usage_summary_legacy_since_that_matches_a_main_level_is_cached(env) -> None:
    now = datetime.now(UTC)
    since_24h = (now - timedelta(hours=24)).isoformat()
    r1 = env.get("/team_leader/usage/summary", params={"since": since_24h}, headers=_h())
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert len(env.route_db.usage_sqls) == 4
    assert d1["cache"]["level"] == "24h" and d1["cache"]["hit"] is False
    assert env.cache_db.writes[0][0].startswith("team_usage_summary:24h:")
    # second identical legacy call is a hit (no further ledger queries)
    r2 = env.get("/team_leader/usage/summary", params={"since": since_24h}, headers=_h())
    assert r2.status_code == 200, r2.text
    assert len(env.route_db.usage_sqls) == 4
    assert r2.json()["cache"]["hit"] is True
    # 7 days
    r3 = env.get(
        "/team_leader/usage/summary",
        params={"since": (now - timedelta(days=7)).isoformat()},
        headers=_h(),
    )
    assert r3.status_code == 200, r3.text
    assert r3.json()["cache"]["level"] == "7d"
    assert len(env.route_db.usage_sqls) == 8
    assert env.cache_db.writes[-1][0].startswith("team_usage_summary:7d:")
    # max (366d) — a legacy since at the cap still lands on the cached max level
    r4 = env.get(
        "/team_leader/usage/summary",
        params={"since": (now - timedelta(days=366)).isoformat()},
        headers=_h(),
    )
    assert r4.status_code == 200, r4.text
    assert r4.json()["cache"]["level"] == "max"
    assert len(env.route_db.usage_sqls) == 12
    assert env.cache_db.writes[-1][0].startswith("team_usage_summary:max:")


def test_usage_summary_custom_or_non_preset_windows_stay_live(env) -> None:
    now = datetime.now(UTC)
    # 90-day window: not a main level -> live, no cache block, no cache access
    since_90 = (now - timedelta(days=90)).isoformat()
    r1 = env.get("/team_leader/usage/summary", params={"since": since_90}, headers=_h())
    r2 = env.get("/team_leader/usage/summary", params={"since": since_90}, headers=_h())
    assert r1.status_code == 200 and r2.status_code == 200, r1.text
    assert "cache" not in r1.json() and "cache" not in r2.json()
    assert len(env.route_db.usage_sqls) == 8, "a non-preset window is never cached"
    assert env.cache_db.reads == [] and env.cache_db.writes == []
    # custom since+until: both bounds reach the queries, and a span that HAPPENS
    # to be ~24h is NOT inferred as a main level (a pinned end is custom)
    custom = {
        "since": (now - timedelta(hours=24)).isoformat(),
        "until": (now - timedelta(minutes=1)).isoformat(),
    }
    rc1 = env.get("/team_leader/usage/summary", params=custom, headers=_h())
    rc2 = env.get("/team_leader/usage/summary", params=custom, headers=_h())
    assert rc1.status_code == 200 and rc2.status_code == 200, rc1.text
    assert "cache" not in rc1.json() and "cache" not in rc2.json()
    assert len(env.route_db.usage_sqls) == 16, "a pinned custom range stays live every load"
    assert env.cache_db.reads == [] and env.cache_db.writes == []
    # both bounds were passed into the three rollup queries (the oldest probe
    # takes only the enrollment id)
    rollups = [args for sql, args in env.route_db.usage_sqls[-4:] if "MIN(ts)" not in sql]
    assert len(rollups) == 3
    for args in rollups:
        assert args[0] == EID_A
        assert args[1] == datetime.fromisoformat(custom["since"])
        assert args[2] == datetime.fromisoformat(custom["until"])


# ---------------------------------------------------------------------------
# backend: /team_leader/traces
# ---------------------------------------------------------------------------


def test_traces_main_level_is_cached_per_enrollment_and_refresh_requeries(env) -> None:
    r1 = env.get("/team_leader/traces", params={"level": "7d", "limit": 5}, headers=_h())
    assert r1.status_code == 200, r1.text
    assert r1.headers["x-pcai-cache"] == "miss" and r1.headers["x-pcai-cache-level"] == "7d"
    assert r1.headers["x-pcai-cache-ttl-s"] == "300"
    assert r1.json() == [{"request_id": "req-1", "thread_id": None, "steps": []}]
    assert len(env.recent_calls) == 1
    call = env.recent_calls[0]
    assert call["enrollment_id"] == EID_A
    assert call["key_id"] is None
    assert call["limit"] == 5
    assert abs((datetime.now(UTC) - call["since"]) - timedelta(days=7)) < timedelta(seconds=10)
    # the rows list is returned unchanged (no cache wrapper on the trace list)
    assert "cache" not in r1.json()[0]
    assert len(env.cache_db.writes) == 1
    key_a = env.cache_db.writes[0][0]
    assert key_a.startswith("team_traces:7d:")
    assert _key_params(key_a) == {"enrollment_id": str(EID_A), "key_id": "", "limit": 5}

    # second load of the same team+level: cache hit, traces.recent NOT called
    r2 = env.get("/team_leader/traces", params={"level": "7d", "limit": 5}, headers=_h())
    assert r2.status_code == 200, r2.text
    assert r2.headers["x-pcai-cache"] == "hit" and r2.headers["x-pcai-cache-level"] == "7d"
    assert r2.json() == r1.json()
    assert len(env.recent_calls) == 1
    assert env.cache_db.reads == [key_a, key_a]

    # a second enrollment gets its OWN key (and a live read)
    r3 = env.get("/team_leader/traces", params={"level": "7d", "limit": 5}, headers=_h(KEY_B))
    assert r3.status_code == 200, r3.text
    assert len(env.recent_calls) == 2
    assert env.recent_calls[1]["enrollment_id"] == EID_B
    key_b = env.cache_db.writes[-1][0]
    assert key_b != key_a
    assert _key_params(key_b) == {"enrollment_id": str(EID_B), "key_id": "", "limit": 5}

    # refresh=1: live again for THIS team and updates its own entry
    r4 = env.get("/team_leader/traces", params={"level": "7d", "limit": 5, "refresh": 1}, headers=_h())
    assert r4.status_code == 200, r4.text
    assert r4.headers["x-pcai-cache"] == "refresh" and r4.headers["x-pcai-cache-level"] == "7d"
    assert len(env.recent_calls) == 3
    assert env.recent_calls[2]["enrollment_id"] == EID_A
    assert len(env.cache_db.writes) == 3
    assert env.cache_db.writes[-1][0] == key_a


def test_traces_cache_key_includes_limit_and_key_filter_and_custom_is_live(env) -> None:
    kid = uuid.uuid4()
    # same level, different key_id / limit: each is its own entry -> live read
    env.get("/team_leader/traces", params={"level": "24h", "limit": 5, "key_id": str(kid)}, headers=_h())
    env.get("/team_leader/traces", params={"level": "24h", "limit": 5, "key_id": str(kid)}, headers=_h())
    env.get("/team_leader/traces", params={"level": "24h", "limit": 10, "key_id": str(kid)}, headers=_h())
    env.get("/team_leader/traces", params={"level": "24h", "limit": 5}, headers=_h())
    # 1 for the first key's miss (+0 for its hit), 1 for the new limit, 1 for the unfiltered key
    assert len(env.recent_calls) == 3
    assert env.recent_calls[0]["key_id"] == kid and env.recent_calls[0]["limit"] == 5
    assert env.recent_calls[1]["key_id"] == kid and env.recent_calls[1]["limit"] == 10
    assert env.recent_calls[2]["key_id"] is None and env.recent_calls[2]["limit"] == 5
    keys = [k for k, _ in env.cache_db.writes]
    assert len(keys) == 3 and len(set(keys)) == 3
    assert _key_params(keys[0]) == {"enrollment_id": str(EID_A), "key_id": str(kid), "limit": 5}
    assert _key_params(keys[1]) == {"enrollment_id": str(EID_A), "key_id": str(kid), "limit": 10}
    assert _key_params(keys[2]) == {"enrollment_id": str(EID_A), "key_id": "", "limit": 5}

    # custom since stays LIVE: no cache access, no extra entry
    since = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    env.recent_calls.clear()
    for _ in range(2):
        r = env.get("/team_leader/traces", params={"since": since, "limit": 5}, headers=_h())
        assert r.status_code == 200, r.text
        assert r.headers["x-pcai-cache"] == "bypass"
    assert len(env.recent_calls) == 2, "a custom trace window is never cached"
    assert len(env.cache_db.writes) == 3
    # the default (no params) is the pre-cache live 30-day window
    env.recent_calls.clear()
    r = env.get("/team_leader/traces", params={"limit": 5}, headers=_h())
    assert r.status_code == 200, r.text
    assert len(env.recent_calls) == 1
    assert abs((datetime.now(UTC) - env.recent_calls[0]["since"]) - timedelta(days=30)) < timedelta(seconds=10)
    assert len(env.cache_db.writes) == 3


def test_traces_level_validation_is_a_400_before_any_query(env) -> None:
    r = env.get(
        "/team_leader/traces",
        params={"level": "7d", "since": "2026-12-01T00:00:00+00:00"},
        headers=_h(),
    )
    assert r.status_code == 400, r.text
    assert "level cannot be combined with since/until" in r.json()["detail"]
    r = env.get("/team_leader/traces", params={"level": "nope"}, headers=_h())
    assert r.status_code == 400, r.text
    assert "level must be one of" in r.json()["detail"]
    assert env.recent_calls == []
    assert env.cache_db.reads == [] and env.cache_db.writes == []


# ---------------------------------------------------------------------------
# backend: fallbacks (disabled cache, cache-table fault)
# ---------------------------------------------------------------------------


def test_disabled_cache_falls_back_to_live_for_summary_and_traces(env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "console_cache_refresh_s", 0)
    # summary: live every load, meta says the cache is off, table untouched
    r1 = env.get("/team_leader/usage/summary?level=24h", headers=_h())
    r2 = env.get("/team_leader/usage/summary?level=24h", headers=_h())
    assert r1.status_code == 200 and r2.status_code == 200, r1.text
    for r in (r1, r2):
        cache = r.json()["cache"]
        assert cache["enabled"] is False
        assert cache["ttl_s"] == 0
        assert cache["hit"] is False and cache["refreshed"] is False
        assert cache["cached_at"] is None
    assert len(env.route_db.usage_sqls) == 8, "with caching off every load runs the heavy queries"
    # traces: live every load too
    t1 = env.get("/team_leader/traces", params={"level": "24h", "limit": 5}, headers=_h())
    t2 = env.get("/team_leader/traces", params={"level": "24h", "limit": 5}, headers=_h())
    assert t1.status_code == 200 and t2.status_code == 200, t1.text
    assert len(env.recent_calls) == 2
    # the kill switch means the console_cache table is never read or written
    assert env.cache_db.reads == [] and env.cache_db.writes == []


def test_cache_table_fault_falls_back_to_live(env) -> None:
    env.cache_db.fail_reads = True
    env.cache_db.fail_writes = True
    r1 = env.get("/team_leader/usage/summary?level=24h", headers=_h())
    assert r1.status_code == 200, r1.text
    d = r1.json()
    assert d["totals"]["requests"] == 7
    assert d["cache"]["enabled"] is True and d["cache"]["hit"] is False
    assert len(env.route_db.usage_sqls) == 4
    # a cache fault never turns a console load into a 500: a second load is
    # live again (the read fault means no row is found)
    r2 = env.get("/team_leader/usage/summary?level=24h", headers=_h())
    assert r2.status_code == 200, r2.text
    assert len(env.route_db.usage_sqls) == 8
    assert env.cache_db.reads and env.cache_db.writes, "both cache ops were attempted and swallowed"
    # traces degrades the same way
    t = env.get("/team_leader/traces", params={"level": "24h", "limit": 5}, headers=_h())
    assert t.status_code == 200, t.text
    assert t.json() == [{"request_id": "req-1", "thread_id": None, "steps": []}]
    assert len(env.recent_calls) == 1


# ---------------------------------------------------------------------------
# UI static wiring (no browser)
# ---------------------------------------------------------------------------


def _team_html() -> str:
    with open(TEAM, encoding="utf-8") as fh:
        return fh.read()


def test_ui_usage_summary_maps_main_levels_and_keeps_the_since_literal() -> None:
    s = _team_html()
    # the legacy literal tests/test_team_leader_ui.py pins is PRESERVED
    assert "'/usage/summary?since='" in s
    # 1 -> 24h, 7 -> 7d, the max option's current value -> max; others stay since
    assert "winDays === '1' ? '24h'" in s
    assert "winDays === '7' ? '7d'" in s
    assert "winDays === maxVal ? 'max'" in s
    assert "const maxVal = maxOpt ? maxOpt.value : '366';" in s
    assert "let sumUrl = '/usage/summary?since=' + encodeURIComponent(winSince);" in s
    assert "if (level) sumUrl = '/usage/summary?level=' + encodeURIComponent(level);" in s
    # the ledger/CSV path is unchanged (still since-based)
    assert "api('/usage?' + qs)" in s
    assert "format=csv" in s


def test_ui_usage_reload_forces_refresh_and_cache_note_is_textcontent() -> None:
    s = _team_html()
    # module-level one-shot force flag; loadUsage turns it into refresh=1 and clears it
    assert "let usageForceLive = false;" in s
    assert "const force = usageForceLive;" in s
    assert "usageForceLive = false;" in s
    assert "if (force) sumUrl += '&refresh=1';" in s
    # the refresh button is the place that arms the live flag (and resets it on failure)
    reload_blk = s[s.index("$('u-reload').addEventListener('click'") : s.index("$('u-key').addEventListener('change'")]
    assert "usageForceLive = true;" in reload_blk
    assert "loadUsage()" in reload_blk
    assert "usageForceLive = false;" in reload_blk
    # cache provenance is appended with textContent (server data never via innerHTML)
    note_blk = s[s.index("const cache = sum && sum.cache;") : s.index("// Ledger: last 100 rows")]
    assert "const cacheNote = cache && cache.enabled" in note_blk
    assert "cache.hit && cache.cached_at" in note_blk
    assert "' · cached ' + new Date(cache.cached_at).toLocaleTimeString()" in note_blk
    assert "' · live'" in note_blk
    assert "note.textContent = 'showing '" in note_blk
    assert "+ cacheNote;" in note_blk
    assert "note.textContent = cacheNote;" in note_blk
    assert "innerHTML" not in note_blk, "server cache data must only reach the DOM via textContent"
    # the existing window wording survives (the cache note is appended, not replaced)
    assert "' — totals RESET at the window edge, they are not lifetime figures'" in note_blk


def test_ui_traces_window_select_levels_and_live_reload() -> None:
    s = _team_html()
    block = s[s.index('id="t-window"') : s.index("</select>", s.index('id="t-window"'))]
    assert 'value="24h" selected' in block and "Last 24 hours" in block
    assert 'value="7d"' in block and "Last 7 days" in block
    assert 'value="max"' in block and "Max (366d)" in block
    assert 'value="custom"' in block and "Custom…" in block
    # existing ids survive; t-since is datetime-local and only shown for custom
    assert 'id="t-since" type="datetime-local"' in s
    assert 'id="t-since-label" class="hidden"' in s
    assert 'id="t-key"' in s and 'id="t-limit"' in s and 'id="t-reload"' in s and 'id="t-meta"' in s
    # the literal '/traces' is preserved; loadTraces takes the force flag
    assert "'/traces'" in s
    assert "async function loadTraces(force = false) {" in s
    assert "if (win === 'custom') {" in s
    assert "params.set('since', d.toISOString());" in s
    assert "params.set('level', win);" in s
    assert "if (force) params.set('refresh', '1');" in s
    # Reload is the live path; ordinary loads stay cached
    assert "$('t-reload').addEventListener('click', () => loadTraces(true)" in s
    assert "$('t-key').addEventListener('change', () => loadTraces()" in s
    assert "$('t-window').addEventListener('change'" in s
    assert "$('t-since').addEventListener('change'" in s
    # the custom datetime field is toggled only for the custom option
    assert "sinceLabel.classList.toggle('hidden', win !== 'custom')" in s
