"""Audit 2026-12-21 zone z2 — DB / retention / stores regressions.

Covers: P1-4 (embedding_cache created_at index), P2-4 (responses_store reaper +
expires_at index), P2-5 (agent_eval_verdicts ts index), P2-6 (touch-throttled
read-with-touch stores), P2-7 (effective_prompts prune moved to housekeeping),
P2-8 (batched + advisory-locked canonical prunes), P2-9 (schema fingerprint +
advisory lock gate), P2-14 (tracing _PENDING cap + drop counter), and the P3s
(toolcompress quota index, console_cache bounded prefetch + single-flight,
tool_jobs reaper wiring, drifted housekeeping comments).

No live Postgres: fakes record/evaluate the SQL. Real-PG coverage for the schema
gate, the touch CTE and the batched canonical prune lives in
tests/test_postgres_schema.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from typing import Any

import asyncpg
import pytest

from pcai_llm import db as db_module
from pcai_llm.config import settings
from pcai_llm.core import console_cache, housekeeping, responses_store, tracing
from pcai_llm.db import Database
from pcai_llm.db import schema as schema_mod
from pcai_llm.db.schema import SCHEMA_FINGERPRINT, SCHEMA_SQL

# ---------------------------------------------------------------------------
# schema: the retention predicates now have leading indexes
# ---------------------------------------------------------------------------


def _compact() -> str:
    return " ".join(SCHEMA_SQL.split())


def test_p1_4_embedding_cache_created_at_index_replaces_the_unused_model_index() -> None:
    compact = _compact()
    assert "CREATE INDEX IF NOT EXISTS idx_embcache_created_at ON embedding_cache(created_at);" in compact
    assert "DROP INDEX IF EXISTS idx_embcache_model;" in compact
    assert "CREATE INDEX IF NOT EXISTS idx_embcache_model" not in compact


def test_p2_5_agent_eval_verdicts_ts_index_exists() -> None:
    assert "CREATE INDEX IF NOT EXISTS idx_eval_verdicts_ts ON agent_eval_verdicts(ts);" in _compact()


def test_p2_4_responses_store_expiry_index_exists() -> None:
    assert "CREATE INDEX IF NOT EXISTS idx_responses_store_expiry ON responses_store (expires_at);" in _compact()


def test_p3_toolcompress_quota_covering_index_exists() -> None:
    compact = _compact()
    assert "CREATE INDEX IF NOT EXISTS idx_tool_compress_quota ON tool_compress_store (key_id) INCLUDE (chars);" in compact


def test_p3_playbook_evidence_pending_partial_index_replaces_scope_index() -> None:
    compact = _compact()
    assert (
        "CREATE INDEX IF NOT EXISTS playbook_evidence_updates_pending "
        "ON playbook_evidence_updates (key_id, thread) WHERE delivered_at IS NULL;" in compact
    )
    assert "DROP INDEX IF EXISTS playbook_evidence_updates_scope;" in compact


def test_retention_predicates_each_have_a_leading_index() -> None:
    """Test gap #1 from the audit: every (table, cutoff column) the sweep
    deletes by must have an index leading with that column."""
    compact = _compact()
    predicates = {
        "embedding_cache": "created_at",
        "responses_store": "expires_at",
        "agent_eval_verdicts": "ts",
        "judge_verdicts": "judged_at",
        "agent_traces": "ts",
        "conversations": "updated_at",
        "model_stickiness": "updated_at",
        "canonical_conversations": "updated_at",
        "effective_prompts": "created_at",
        "console_cache": "computed_at",
        "tool_jobs": "expires_at",
        "tool_compress_store": "created_at",
        "prefix_freezes": "updated_at",
        "tool_promotions": "updated_at",
        "response_cache": "expires_at",
        "playbook_evidence_updates": "created_at",
    }
    for table, column in predicates.items():
        pattern = (r"CREATE INDEX IF NOT EXISTS \w+ ON " + table + r" ?\(\s*" + column + r"\b")
        assert re.search(pattern, compact), f"{table} retention DELETE ({column}) has no leading index"


# ---------------------------------------------------------------------------
# P2-9: schema fingerprint gate + advisory lock
# ---------------------------------------------------------------------------


class _FakeTx:
    async def __aenter__(self) -> _FakeTx:  # noqa: PYI034 - fake async context manager, returns self
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _SchemaFakeConn:
    def __init__(self, stored: str | None, *, fail_on_schema: bool = False, lock_granted: bool = True) -> None:
        self.stored = stored
        self.fail_on_schema = fail_on_schema
        self.lock_granted = lock_granted
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.fetched: list[tuple[str, tuple[Any, ...]]] = []
        self.lock_held = False

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        if "pg_advisory_lock(" in sql:
            self.lock_held = True
        elif "pg_advisory_unlock(" in sql:
            self.lock_held = False
        if "INSERT INTO schema_meta" in sql:
            self.stored = args[1]
        if self.fail_on_schema and sql is schema_mod.SCHEMA_SQL:
            raise RuntimeError("schema replay boom")
        return "OK"

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.fetched.append((sql, args))
        if "pg_try_advisory_lock" in sql:
            if self.lock_granted:
                self.lock_held = True
            return self.lock_granted
        if "FROM schema_meta" in sql:
            if self.stored is None:
                raise asyncpg.UndefinedTableError("relation schema_meta does not exist")
            return self.stored
        return None

    def transaction(self) -> _FakeTx:
        return _FakeTx()


class _SchemaFakePool:
    def __init__(self, conn: _SchemaFakeConn) -> None:
        self.conn = conn

    def acquire(self) -> Any:
        conn = self.conn

        class _Ctx:
            async def __aenter__(self) -> _SchemaFakeConn:
                return conn

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Ctx()


def _database_with(conn: _SchemaFakeConn, monkeypatch: pytest.MonkeyPatch) -> Database:
    db = Database()

    async def fake_make_pool() -> _SchemaFakePool:
        db.pool = _SchemaFakePool(conn)  # type: ignore[assignment]
        return db.pool

    async def no_check() -> None:
        return None

    monkeypatch.setattr(db, "_make_pool", fake_make_pool)
    monkeypatch.setattr(db, "_check_ledger_partitioning", no_check)
    return db


def test_p2_9_matching_fingerprint_skips_the_schema_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _SchemaFakeConn(stored=SCHEMA_FINGERPRINT)
    db = _database_with(conn, monkeypatch)
    asyncio.run(db.connect())
    assert conn.lock_held is False, "the advisory lock must always be released"
    assert not any(sql is schema_mod.SCHEMA_SQL for sql, _ in conn.executed), "matching fingerprint must SKIP replay"
    assert any("INSERT INTO schema_meta" in sql for sql, _ in conn.executed) is False
    assert any("pg_try_advisory_lock(hashtext($1))" in sql for sql, _ in conn.fetched)
    assert any("pg_advisory_unlock(hashtext($1))" in sql for sql, _ in conn.executed)


def test_p2_9_changed_fingerprint_replays_schema_and_upserts(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _SchemaFakeConn(stored="0" * 64)
    db = _database_with(conn, monkeypatch)
    asyncio.run(db.connect())
    assert conn.lock_held is False
    assert any(sql is schema_mod.SCHEMA_SQL for sql, _ in conn.executed)
    assert any("SET LOCAL lock_timeout" in sql for sql, _ in conn.executed)
    upserts = [(sql, args) for sql, args in conn.executed if "INSERT INTO schema_meta" in sql]
    assert len(upserts) == 1 and upserts[0][1] == ("schema_sql_sha256", SCHEMA_FINGERPRINT)


def test_p2_9_first_boot_missing_schema_meta_runs_the_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _SchemaFakeConn(stored=None)  # fetchval raises UndefinedTableError
    db = _database_with(conn, monkeypatch)
    asyncio.run(db.connect())
    assert conn.lock_held is False
    assert any(sql is schema_mod.SCHEMA_SQL for sql, _ in conn.executed)
    assert conn.stored == SCHEMA_FINGERPRINT


def test_p2_9_lock_is_released_when_the_replay_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _SchemaFakeConn(stored=None, fail_on_schema=True)
    db = _database_with(conn, monkeypatch)
    with pytest.raises(RuntimeError, match="schema replay boom"):
        asyncio.run(db.connect())
    assert conn.lock_held is False, "the finally block must release the advisory lock on failure"
    assert any("pg_advisory_unlock" in sql for sql, _ in conn.executed)


def test_p2_9_fingerprint_is_the_sha256_of_the_schema_text() -> None:
    assert SCHEMA_FINGERPRINT == hashlib.sha256(SCHEMA_SQL.encode("utf-8")).hexdigest()
    assert "CREATE TABLE IF NOT EXISTS schema_meta" in SCHEMA_SQL
    assert "key   TEXT PRIMARY KEY" in SCHEMA_SQL
    assert "value TEXT NOT NULL" in SCHEMA_SQL


# ---------------------------------------------------------------------------
# Cross-validation F2 (2026-12-21): schema-lock acquisition is bounded
# ---------------------------------------------------------------------------


def _fast_lock_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db_module, "_SCHEMA_LOCK_WAIT_S", 0.05)
    monkeypatch.setattr(db_module, "_SCHEMA_LOCK_POLL_S", 0.01)


def test_f2_lock_busy_with_current_fingerprint_skips_lock_free(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lock holder must not block this pod's boot when nothing needs replaying."""
    _fast_lock_poll(monkeypatch)
    conn = _SchemaFakeConn(stored=SCHEMA_FINGERPRINT, lock_granted=False)
    db = _database_with(conn, monkeypatch)
    asyncio.run(db.connect())
    assert conn.lock_held is False
    assert not any(sql is schema_mod.SCHEMA_SQL for sql, _ in conn.executed), "no replay when the digest matches"
    assert not any("pg_advisory_unlock" in sql for sql, _ in conn.executed), "never unlock a lock this session does not hold"
    assert any("pg_try_advisory_lock" in sql for sql, _ in conn.fetched)


def test_f2_lock_busy_with_stale_fingerprint_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    """Needing a replay while another replica holds the lock must NOT replay unserialized."""
    _fast_lock_poll(monkeypatch)
    conn = _SchemaFakeConn(stored="0" * 64, lock_granted=False)
    db = _database_with(conn, monkeypatch)
    with pytest.raises(RuntimeError, match="schema replay needed while another replica holds"):
        asyncio.run(db.connect())
    assert not any(sql is schema_mod.SCHEMA_SQL for sql, _ in conn.executed)
    assert not any("pg_advisory_unlock" in sql for sql, _ in conn.executed)


# ---------------------------------------------------------------------------
# P2-4: responses_store.purge_expired batching + key-scoped conflict guard
# ---------------------------------------------------------------------------


class _BatchingDB:
    def __init__(self, tags: list[str]) -> None:
        self.tags = list(tags)
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        return self.tags.pop(0) if self.tags else "DELETE 0"


def test_p2_4_purge_expired_is_batched_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _BatchingDB(["DELETE 2000", "DELETE 2000", "DELETE 7"])
    monkeypatch.setattr(responses_store, "db", fake)
    assert asyncio.run(responses_store.purge_expired()) == 4007
    assert len(fake.executed) == 3, "a short batch ends the loop"
    sql, args = fake.executed[0]
    assert "DELETE FROM responses_store" in sql
    assert "expires_at < now()" in sql and "LIMIT $1" in sql and "ctid IN" in sql
    assert args == (responses_store.PURGE_BATCH_SIZE,)

    # A permanently-full table stops at max_batches (never unbounded).
    fake2 = _BatchingDB([])
    monkeypatch.setattr(responses_store, "db", fake2)
    assert asyncio.run(responses_store.purge_expired(batch_size=10, max_batches=4)) == 0
    assert len(fake2.executed) == 1, "unreadable/default tag 'DELETE 0' is a short batch"


def test_p2_4_purge_expired_swallows_a_db_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Boom:
        async def execute(self, sql: str, *args: Any) -> str:
            raise RuntimeError("db down")

    monkeypatch.setattr(responses_store, "db", _Boom())
    assert asyncio.run(responses_store.purge_expired()) == 0


def test_p3_responses_store_conflict_guard_is_key_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A colliding response_id from a DIFFERENT key must not overwrite the
    first key's row (the old conflict UPDATE left key_id = first key while
    replacing output -> the first key read the second key's output)."""
    fake = _BatchingDB(["INSERT 0 1"])

    async def exec_capture(sql: str, *args: Any) -> str:
        fake.executed.append((sql, args))
        return "INSERT 0 1"

    fake.execute = exec_capture  # type: ignore[method-assign]
    monkeypatch.setattr(responses_store, "db", fake)
    asyncio.run(responses_store.save(uuid.uuid4(), "resp_x", "m", [{"type": "message"}]))
    sql = " ".join(fake.executed[0][0].split())
    assert "ON CONFLICT (response_id) DO UPDATE" in sql
    assert "WHERE responses_store.key_id = EXCLUDED.key_id" in sql


# ---------------------------------------------------------------------------
# P2-8: batched + advisory-locked canonical prunes
# ---------------------------------------------------------------------------


class _BatchFakeDB:
    def __init__(self, tags: list[str], fail_on: str | None = None) -> None:
        self.tags = list(tags)
        self.fail_on = fail_on
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("db hiccup")
        return self.tags.pop(0) if self.tags else "DELETE 0"


def _canonical_settings(**overrides: Any) -> Any:
    from types import SimpleNamespace

    base: dict[str, Any] = {
        "retention_canonical_days": 30,
        "retention_canonical_undistilled_days": 14,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_p2_8_prunes_carry_ctid_limit_and_advisory_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _BatchFakeDB(["DELETE 3", "DELETE 5"])
    monkeypatch.setattr(housekeeping, "db", fake)
    monkeypatch.setattr(housekeeping, "settings", _canonical_settings())
    monkeypatch.setattr(housekeeping, "_last_canonical_prune", None)
    asyncio.run(housekeeping._prune_canonical_store())

    conv = [(sql, args) for sql, args in fake.executed if "DELETE FROM canonical_conversations" in sql]
    assert len(conv) == 2, "one statement per prune (both returned a short batch)"
    for sql, args in conv:
        compact = " ".join(sql.split())
        assert "pg_try_advisory_xact_lock(hashtext($3))" in compact
        assert "c.ctid IN (" in compact and "LIMIT $2" in compact
        assert args[1:] == (housekeeping._CANONICAL_PRUNE_BATCH_SIZE, housekeeping._CANONICAL_PRUNE_LOCK_KEY)


def test_p2_8_batch_loop_is_bounded_and_stops_on_short_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    # Full batches forever: loop must stop at _CANONICAL_PRUNE_MAX_BATCHES.
    fake = _BatchFakeDB([f"DELETE {housekeeping._CANONICAL_PRUNE_BATCH_SIZE}"] * 100)
    monkeypatch.setattr(housekeeping, "db", fake)
    monkeypatch.setattr(housekeeping, "settings", _canonical_settings(retention_canonical_undistilled_days=0))
    monkeypatch.setattr(housekeeping, "_last_canonical_prune", None)
    asyncio.run(housekeeping._prune_canonical_store())
    conv_stmts = [s for s, _ in fake.executed if "DELETE FROM canonical_conversations" in s]
    assert len(conv_stmts) == housekeeping._CANONICAL_PRUNE_MAX_BATCHES, (
        f"a permanently-full backlog must stop at {housekeeping._CANONICAL_PRUNE_MAX_BATCHES} batches, got {len(conv_stmts)}"
    )

    # First batch short -> exactly one statement (a pod that lost the advisory
    # lock sees DELETE 0 and stops quietly without logging a prune).
    fake2 = _BatchFakeDB(["DELETE 0"])
    monkeypatch.setattr(housekeeping, "db", fake2)
    monkeypatch.setattr(housekeeping, "_last_canonical_prune", None)
    asyncio.run(housekeeping._prune_canonical_store())
    assert len(fake2.executed) == 1


def test_p2_8_orphan_gc_is_batched_and_locked(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _BatchFakeDB(["DELETE 2"])
    monkeypatch.setattr(housekeeping, "db", fake)
    assert asyncio.run(housekeeping._gc_orphan_canonical_markers()) == 2
    sql, args = fake.executed[0]
    compact = " ".join(sql.split())
    assert "DELETE FROM canonical_distills" in compact
    assert "pg_try_advisory_xact_lock(hashtext($1))" in compact
    assert "LIMIT $2" in compact
    assert args == (housekeeping._CANONICAL_PRUNE_LOCK_KEY, housekeeping._CANONICAL_PRUNE_BATCH_SIZE)


def test_p3_tool_jobs_reaper_is_batched_and_matches_reap_expired() -> None:
    fake = _BatchFakeDB(["DELETE 3"])
    orig = housekeeping.db
    housekeeping.db = fake  # type: ignore[assignment]
    try:
        assert asyncio.run(housekeeping.prune_tool_jobs()) == 3
    finally:
        housekeeping.db = orig  # type: ignore[assignment]
    sql, args = fake.executed[0]
    compact = " ".join(sql.split())
    assert "DELETE FROM tool_jobs" in compact
    assert "expires_at < now()" in compact and "ORDER BY expires_at LIMIT $1" in compact
    assert args == (100,)


# ---------------------------------------------------------------------------
# P2-14: tracing _PENDING cap + drop counter
# ---------------------------------------------------------------------------


def test_p2_14_pending_export_cap_drops_span_and_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    from prometheus_client import REGISTRY

    monkeypatch.setattr(settings, "otel_enabled", True)
    monkeypatch.setattr(settings, "otel_sample_ratio", 1.0)
    monkeypatch.setattr(tracing, "_PENDING_MAX", 2)
    # Two "in-flight" sentinels: _submit only inspects len() before the cap.
    monkeypatch.setattr(tracing, "_PENDING", {object(), object()})  # type: ignore[arg-type]
    posted: list[Any] = []

    async def fake_export(payload: dict[str, Any]) -> None:
        posted.append(payload)

    monkeypatch.setattr(tracing, "_export", fake_export)
    before = REGISTRY.get_sample_value("gateway_trace_spans_dropped_total", {"reason": "pending_full"}) or 0.0
    span = tracing.start_span("GET /x")
    span.end({"http.status_code": 200})
    after = REGISTRY.get_sample_value("gateway_trace_spans_dropped_total", {"reason": "pending_full"}) or 0.0
    assert after == before + 1.0, "a span dropped at the cap must increment the drop counter"
    assert posted == [], "a dropped span must not schedule an export"
    assert len(tracing._PENDING) == 2


def test_p2_14_cap_constant_and_metric_name() -> None:
    from pcai_llm.core import metrics

    assert tracing._PENDING_MAX == 2048
    assert metrics.TRACE_SPANS_DROPPED._labelnames == ("reason",)  # type: ignore[attr-defined]
    assert "observe_trace_span_dropped" in dir(metrics)


# ---------------------------------------------------------------------------
# P3: console_cache single-flight + bounded prefetch
# ---------------------------------------------------------------------------


class _ConsoleFakeDB:
    def __init__(self) -> None:
        self.writes: list[str] = []
        self.reads = 0

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.reads += 1
        return None  # every key is a miss

    async def execute(self, sql: str, *args: Any) -> str:
        self.writes.append(args[0])
        return "INSERT 0 1"


def _clear_singleflight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(console_cache, "_inflight", {})
    monkeypatch.setattr(console_cache, "_prefetch_loaders", {})
    monkeypatch.setattr(console_cache, "_task", None)


def test_p3_get_or_compute_coalesces_concurrent_viewers(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_singleflight(monkeypatch)
    monkeypatch.setattr(settings, "console_cache_refresh_s", 300)
    fake = _ConsoleFakeDB()
    monkeypatch.setattr(console_cache, "db", fake)
    calls: list[int] = []
    gate = asyncio.Event()

    async def loader() -> dict[str, Any]:
        calls.append(1)
        await gate.wait()
        return {"value": 42}

    async def run() -> list[tuple[Any, dict[str, Any]]]:
        t1 = asyncio.create_task(console_cache.get_or_compute("k", loader, level="24h"))
        t2 = asyncio.create_task(console_cache.get_or_compute("k", loader, level="24h"))
        await asyncio.sleep(0.01)  # let t1 become the leader and t2 join
        gate.set()
        return await asyncio.gather(t1, t2)

    results = asyncio.run(run())
    assert len(calls) == 1, f"concurrent viewers must share ONE computation, got {calls}"
    assert [r[0] for r in results] == [{"value": 42}, {"value": 42}]
    assert results[0][1]["refreshed"] is True and results[1][1]["refreshed"] is True
    assert fake.writes == ["k"], "one upsert for the shared computation"
    assert console_cache._inflight == {}, "single-flight entry must be cleaned up"


def test_p3_prefetch_runs_bounded_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_singleflight(monkeypatch)
    monkeypatch.setattr(settings, "console_cache_refresh_s", 300)
    fake = _ConsoleFakeDB()
    monkeypatch.setattr(console_cache, "db", fake)
    active = 0
    peak = 0
    done = 0

    for i in range(6):

        def _make(k: int):
            async def loader() -> dict[str, Any]:
                nonlocal active, peak, done
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.02)
                active -= 1
                done += 1
                return {"k": k}

            return loader

        console_cache.register_prefetch(f"k{i}", _make(i))

    refreshed = asyncio.run(console_cache._prefetch_pass())
    assert refreshed == 6 and done == 6
    assert peak <= console_cache._PREFETCH_CONCURRENCY == 3, f"peak concurrency {peak} exceeded bound"
    assert peak >= 2, "the pass must actually run keys concurrently, not sequentially"
    assert sorted(fake.writes) == [f"k{i}" for i in range(6)]


# ---------------------------------------------------------------------------
# P3 comments: housekeeping no longer claims the knobs/index are missing
# ---------------------------------------------------------------------------


def test_p3_housekeeping_comments_match_reality() -> None:
    src = open(housekeeping.__file__, encoding="utf-8").read()
    assert "knob not in config.py YET" not in src
    assert "Neither knob exists in config.py YET" not in src
    assert "neither shipped index leads with judged_at alone" not in src
    assert "idx_judge_verdicts_judged_at" in src
    # comments must not claim the old defaults
    assert "default 7;" not in src and "DEFAULT_CANONICAL_UNDISTILLED_RETENTION_DAYS = 7" not in src
