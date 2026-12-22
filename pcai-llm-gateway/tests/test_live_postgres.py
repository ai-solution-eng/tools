"""Live-PostgreSQL integration proof for the 2026-12-21/22 DB work (wave task 1).

WHAT THIS FILE PROVES (against a REAL PostgreSQL 18, ephemeral cluster from
tests/pg_harness.py — the fake-connection suite never touches a server):

(a) the P2-9 schema gate: first boot applies SCHEMA_SQL and writes
    schema_meta['schema_sql_sha256']; a matching fingerprint skips the replay;
    two concurrent boots replay exactly ONCE; with the advisory lock held
    elsewhere a current fingerprint skips lock-free while a stale one fails
    loud, and no call leaves the lock held;
(c) the P2-6 touch-throttle CTEs on real rows — a stale row bumps once,
    a fresh row issues no write (prefix_freezes + tool_promotions);
(d) the P2-4 responses_store reaper — expired-only deletes plus the
    bounded batch contract (batch_size / max_batches);
(e) the P2-8 canonical prune windows + the advisory-lock skip + orphan
    marker GC (housekeeping._prune_distilled_canonical /
    _prune_undistilled_canonical / _gc_orphan_canonical_markers).

(b) canonical_messages (z1 append-only store) tests target the AGREED
    CONTRACT and self-skip while the table is not in schema.py yet.

STYLE: sync test functions wrapping asyncio.run — the cluster fixture and
the pools are loop-local and pytest-asyncio never manages these loops.
Every test gets a FRESH database (created/dropped per test; SCHEMA_SQL
applies in ~0.1 s with fsync off), so no test can leak state into another.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta

import pg_harness as h
import pytest

from pcai_llm import db as db_module
from pcai_llm.config import settings
from pcai_llm.core import (
    canonical,
    distill_schedule,
    distiller_config,
    housekeeping,
    prefix_freeze_store,
    responses_store,
    tool_promote_store,
)
from pcai_llm.db import schema as db_schema

# The module-scoped cluster fixture lives in pg_harness; binding it here makes
# pytest collect it for THIS module (fixtures in a plain helper module are not
# auto-collected — the alias keeps ONE definition of the fixture).
pg_dsn = h.pg_dsn

# ---------------------------------------------------------------------------
# shared row helpers
# ---------------------------------------------------------------------------


def _msgs(*texts: str) -> list[dict]:
    """N distinct user messages (the canonical store round-trips them)."""
    return [{"role": "user", "content": t} for t in texts]


async def _thread_exists(database: h.Database, key_id: object, thread_id: str) -> bool:
    row = await database.fetchrow(
        "SELECT 1 AS x FROM canonical_conversations WHERE key_id = $1 AND thread_id = $2",
        key_id,
        thread_id,
    )
    return row is not None


async def _head_messages(database: h.Database, key_id: object, thread_id: str) -> object:
    """The head row messages column: None (new-style) or JSON text (legacy)."""
    row = await database.fetchrow(
        "SELECT messages FROM canonical_conversations WHERE key_id = $1 AND thread_id = $2",
        key_id,
        thread_id,
    )
    assert row is not None
    return row["messages"]


async def _seqs(database: h.Database, key_id: object, thread_id: str) -> set[int]:
    rows = await database.fetch(
        "SELECT seq FROM canonical_messages WHERE key_id = $1 AND thread_id = $2",
        key_id,
        thread_id,
    )
    return {int(r["seq"]) for r in rows}


async def _require_canonical_messages(database: h.Database) -> None:
    """Skip (not fail) while z1 append-only store is not on disk yet.

    The agreed contract (2026-12-22): table canonical_messages
    (key_id, thread_id, seq, message JSONB, PK (key_id, thread_id, seq),
    FK (key_id, thread_id) -> canonical_conversations ON DELETE CASCADE);
    canonical_conversations.messages becomes NULLABLE; new rows keep the head
    messages NULL; legacy rows keep the JSONB. Tests below target exactly
    that contract; a mismatch with the landed implementation must be REPORTED
    to the Lead, not edited around.
    """
    exists = await database.fetchval(
        "SELECT to_regclass('public.canonical_messages') IS NOT NULL"
    )
    if not exists:
        pytest.skip(
            "canonical_messages not in schema.py yet (z1 append-only store) "
            "- contract test deferred until it lands"
        )


# ---------------------------------------------------------------------------
# (a) schema gate — P2-9
# ---------------------------------------------------------------------------


def test_schema_gate_first_boot_replays_and_writes_fingerprint(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fresh DB -> _ensure_schema() applies SCHEMA_SQL exactly once and writes
    schema_meta[schema_sql_sha256] == SCHEMA_FINGERPRINT; a second boot on a
    NEW connection skips (zero SCHEMA_SQL executions). The ledger partitioning
    check also runs clean against the real (tiny) ledger."""

    async def main() -> None:
        name = "livepg_gate_boot"
        dsn = await h.new_database(pg_dsn, name)
        database = await h.open_database(dsn)
        try:
            counter: dict[str, int] = {}
            h.attach_schema_replay_counter(database, counter)
            await database._ensure_schema()
            assert counter.get("replays") == 1
            stored = await database.fetchval(
                "SELECT value FROM schema_meta WHERE key = 'schema_sql_sha256'"
            )
            assert stored == db_schema.SCHEMA_FINGERPRINT
            # the schema really applied (a representative table exists)
            assert await database.fetchval(
                "SELECT to_regclass('public.usage_ledger') IS NOT NULL"
            )
            # the boot never leaves the advisory lock held
            assert await h.advisory_lock_free(dsn, db_module._SCHEMA_LOCK_KEY) is True
            # SECOND boot on a NEW connection: fingerprint matches -> skip,
            # zero SCHEMA_SQL executions, quick return
            second = await h.open_database(dsn)
            try:
                c2: dict[str, int] = {}
                h.attach_schema_replay_counter(second, c2)
                started = time.monotonic()
                await second._ensure_schema()
                assert time.monotonic() - started < 2.0
                assert c2.get("replays", 0) == 0
                assert await second.fetchval(
                    "SELECT value FROM schema_meta WHERE key = 'schema_sql_sha256'"
                ) == db_schema.SCHEMA_FINGERPRINT
            finally:
                await second.close()
            # the ledger partitioning check runs on the real database
            # (static method reads the module singleton pool — point it here)
            monkeypatch.setattr(db_module.db, "pool", database.pool)
            await db_module.Database._check_ledger_partitioning()
        finally:
            await database.close()
            await h.drop_database(pg_dsn, name)

    asyncio.run(main())


def test_schema_gate_concurrent_boot_exactly_one_replay(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two Database instances booting an EMPTY schema concurrently: both
    succeed, the advisory lock serialises them, exactly one replays, no
    duplicate-object errors, no lock left held."""

    # a slow box must not flake: raise the acquisition bound, never lower it
    monkeypatch.setattr(db_module, "_SCHEMA_LOCK_WAIT_S", 60.0)

    async def main() -> None:
        name = "livepg_gate_conc"
        dsn = await h.new_database(pg_dsn, name)
        a = await h.open_database(dsn, min_size=1, max_size=2)
        b = await h.open_database(dsn, min_size=1, max_size=2)
        try:
            ca: dict[str, int] = {}
            cb: dict[str, int] = {}
            h.attach_schema_replay_counter(a, ca)
            h.attach_schema_replay_counter(b, cb)
            await asyncio.gather(a._ensure_schema(), b._ensure_schema())
            total = ca.get("replays", 0) + cb.get("replays", 0)
            assert total == 1, f"expected exactly one replay, got {total}"
            stored = await a.fetchval(
                "SELECT value FROM schema_meta WHERE key = 'schema_sql_sha256'"
            )
            assert stored == db_schema.SCHEMA_FINGERPRINT
            assert await h.advisory_lock_free(dsn, db_module._SCHEMA_LOCK_KEY) is True
            # both boot survivors are usable against the finished schema
            assert await a.fetchval("SELECT 1") == 1
            assert await b.fetchval("SELECT 1") == 1
        finally:
            await a.close()
            await b.close()
            await h.drop_database(pg_dsn, name)

    asyncio.run(main())


def test_schema_gate_lock_busy_paths(pg_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """P2-9 lock-busy contract on a real server: with the advisory lock held
    elsewhere, a CURRENT fingerprint skips lock-free (no error, bounded wait)
    while a STALE fingerprint fails loud with RuntimeError and replays
    nothing; releasing the lock lets the replay run; no call leaves the lock
    held."""

    # keep the bounded acquisition fast — the CV3 F2 constants exist for this
    monkeypatch.setattr(db_module, "_SCHEMA_LOCK_WAIT_S", 0.2)
    monkeypatch.setattr(db_module, "_SCHEMA_LOCK_POLL_S", 0.05)

    async def main() -> None:
        name = "livepg_gate_lock"
        dsn = await h.new_database(pg_dsn, name)
        database = await h.open_database(dsn)
        try:
            await database._ensure_schema()  # boot: fingerprint current
            lock_key = db_module._SCHEMA_LOCK_KEY
            async with h.hold_advisory_lock(dsn, lock_key):
                # current fingerprint + lock held -> lock-free skip, fast
                started = time.monotonic()
                await database._ensure_schema()
                assert time.monotonic() - started < 5.0
                # the skip path never steals or releases the holder lock
                assert await h.advisory_lock_free(dsn, lock_key) is False
                # stale fingerprint + lock held -> loud refusal, no replay
                await database.execute(
                    "UPDATE schema_meta SET value = $2 WHERE key = $1",
                    "schema_sql_sha256",
                    "0" * 64,
                )
                with pytest.raises(RuntimeError, match="schema replay needed"):
                    await database._ensure_schema()
                stale = await database.fetchval(
                    "SELECT value FROM schema_meta WHERE key = 'schema_sql_sha256'"
                )
                assert stale == "0" * 64
                assert await h.advisory_lock_free(dsn, lock_key) is False
            # lock released -> the replay runs and refreshes the fingerprint
            counter: dict[str, int] = {}
            h.attach_schema_replay_counter(database, counter)
            await database._ensure_schema()
            assert counter.get("replays") == 1
            assert await database.fetchval(
                "SELECT value FROM schema_meta WHERE key = 'schema_sql_sha256'"
            ) == db_schema.SCHEMA_FINGERPRINT
            # ... and the lock is NOT left held after the call
            assert await h.advisory_lock_free(dsn, lock_key) is True
        finally:
            await database.close()
            await h.drop_database(pg_dsn, name)

    asyncio.run(main())

# ---------------------------------------------------------------------------
# (c) touch-throttle CTEs — P2-6
# ---------------------------------------------------------------------------


def test_prefix_freeze_load_touches_only_stale_rows(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row aged past TOUCH_INTERVAL_S is returned AND bumped by load(); an
    immediate second load returns it and issues NO write (the CTE UPDATE
    matches 0 rows on a fresh row)."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_pf") as (database, _dsn):
            monkeypatch.setattr(prefix_freeze_store, "db", database)
            key = await h.make_api_key(database)
            # age the row past the 300 s touch window (the row TTL is days)
            await database.execute(
                "INSERT INTO prefix_freezes (key_id, thread, prefix_text, "
                "prefix_sha256, promoted, playbook_ids, meta, updated_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, "
                "now() - make_interval(secs => $8))",
                key,
                "thd-a",
                "FROZEN",
                "sha-1",
                [],
                [],
                "{}",
                3600.0,
            )

            async def updated_at() -> object:
                return await database.fetchval(
                    "SELECT updated_at FROM prefix_freezes "
                    "WHERE key_id = $1 AND thread = $2",
                    key,
                    "thd-a",
                )

            before = await updated_at()
            loaded = await prefix_freeze_store.load(key, "thd-a")
            assert loaded is not None, "stale row must load (fail-open only on faults)"
            assert loaded["prefix_text"] == "FROZEN"
            assert loaded["prefix_sha256"] == "sha-1"
            after_first = await updated_at()
            assert after_first > before, "the 1h-old row must be touched on load"
            second = await prefix_freeze_store.load(key, "thd-a")
            assert second is not None and second["prefix_text"] == "FROZEN"
            after_second = await updated_at()
            assert after_second == after_first, "a fresh row must NOT be re-touched"
            # unknown scope -> None, and no row is created
            assert await prefix_freeze_store.load(key, "thd-none") is None
            count = await database.fetchval(
                "SELECT count(*) FROM prefix_freezes WHERE key_id = $1",
                key,
            )
            assert count == 1

    asyncio.run(main())


def test_tool_promotion_load_touch_and_expiry_windows(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tool_promotions.load: an ACTIVE row (inside the TTL, older than the
    touch window) is returned and bumped; a second load does not write; a row
    older than the TTL reads as expired (empty set) and is never touched; a
    non-positive TTL short-circuits before any query."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_tp") as (database, _dsn):
            monkeypatch.setattr(tool_promote_store, "db", database)
            key = await h.make_api_key(database)
            # active scope aged 1 h; ttl 2 h -> touch window min(300, ttl/2) = 300 s
            await database.execute(
                "INSERT INTO tool_promotions (key_id, thread, servers, updated_at) "
                "VALUES ($1, $2, $3, now() - make_interval(secs => $4))",
                key,
                "thd-live",
                ["k8s-ops", "prometheus"],
                3600.0,
            )
            # expired scope aged 3 h; ttl 1 h -> outside the TTL entirely
            await database.execute(
                "INSERT INTO tool_promotions (key_id, thread, servers, updated_at) "
                "VALUES ($1, $2, $3, now() - make_interval(secs => $4))",
                key,
                "thd-dead",
                ["gone"],
                3 * 3600.0,
            )

            async def ts(thread: str) -> object:
                return await database.fetchval(
                    "SELECT updated_at FROM tool_promotions "
                    "WHERE key_id = $1 AND thread = $2",
                    key,
                    thread,
                )

            live_before = await ts("thd-live")
            servers = await tool_promote_store.load(key, "thd-live", 7200.0)
            assert servers == {"k8s-ops", "prometheus"}
            after_first = await ts("thd-live")
            assert after_first > live_before, "the stale active row must be touched"
            servers2 = await tool_promote_store.load(key, "thd-live", 7200.0)
            assert servers2 == servers
            assert await ts("thd-live") == after_first, "fresh row: no second write"
            # expired row: empty set, and its timestamp is untouched
            dead_before = await ts("thd-dead")
            assert await tool_promote_store.load(key, "thd-dead", 3600.0) == set()
            assert await ts("thd-dead") == dead_before, "an expired row is not touched"
            # ttl <= 0: feature off — no query, no touch
            assert await tool_promote_store.load(key, "thd-live", 0.0) == set()
            assert await ts("thd-live") == after_first

    asyncio.run(main())


# ---------------------------------------------------------------------------
# (d) responses_store reaper — P2-4
# ---------------------------------------------------------------------------


def test_responses_store_purge_expired_bounded_batches(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """purge_expired deletes ONLY expired rows, in bounded batches: with
    batch_size=2 / max_batches=2 it removes 4 of 5 expired rows and stops;
    the default knobs drain the rest. Live rows survive; key-scoped load()
    still resolves (and a foreign key cannot read)."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_rs") as (database, _dsn):
            monkeypatch.setattr(responses_store, "db", database)
            key = await h.make_api_key(database)
            other = await h.make_api_key(database)
            payload = json.dumps([{"type": "x"}])
            for i in range(5):
                await database.execute(
                    "INSERT INTO responses_store (response_id, key_id, model, "
                    "output, expires_at) "
                    "VALUES ($1, $2, $3, $4::jsonb, now() - make_interval(secs => $5))",
                    f"resp-exp-{i}",
                    key,
                    "m",
                    payload,
                    3600.0,
                )
            # one live row through the REAL save path (TTL 1 h)
            await responses_store.save(key, "resp-live-1", "m", [{"type": "x"}], ttl_s=3600)
            await database.execute(
                "INSERT INTO responses_store (response_id, key_id, model, "
                "output, expires_at) "
                "VALUES ($1, $2, $3, $4::jsonb, now() + make_interval(secs => $5))",
                "resp-live-2",
                key,
                "m",
                payload,
                3600.0,
            )

            # bounded batches: 5 expired, 2 per statement, 2 statements max
            removed = await responses_store.purge_expired(batch_size=2, max_batches=2)
            assert removed == 4, "the loop must stop at max_batches, not drain the backlog"
            assert await database.fetchval(
                "SELECT count(*) FROM responses_store WHERE expires_at < now()"
            ) == 1
            assert await database.fetchval(
                "SELECT count(*) FROM responses_store WHERE expires_at >= now()"
            ) == 2
            # default knobs drain the last expired row; live rows untouched
            removed = await responses_store.purge_expired()
            assert removed == 1
            assert await database.fetchval("SELECT count(*) FROM responses_store") == 2
            # key-scoped load still resolves; a foreign key cannot read
            assert await responses_store.load(key, "resp-live-1") == [{"type": "x"}]
            assert await responses_store.load(other, "resp-live-1") is None

    asyncio.run(main())


# ---------------------------------------------------------------------------
# (e) canonical prune windows + advisory lock + orphan GC — P2-8
# ---------------------------------------------------------------------------


def test_canonical_prune_distilled_window_and_cascade(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distilled-only prune: a >window row with a CURRENT-state marker is
    deleted (and its canonical_messages rows cascade, once z1 lands); a
    freshly distilled row survives."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_prune_dist") as (database, _dsn):
            monkeypatch.setattr(housekeeping, "db", database)
            key = await h.make_api_key(database)
            has_cm = await database.fetchval(
                "SELECT to_regclass($1) IS NOT NULL",
                "public.canonical_messages",
            )
            old_payload = json.dumps([{"role": "user", "content": "old"}])
            # old row + CURRENT-state marker: the only deletable shape
            await database.execute(
                "INSERT INTO canonical_conversations (key_id, thread_id, messages, "
                "updated_at) "
                "VALUES ($1, $2, $3::jsonb, now() - make_interval(secs => $4))",
                key,
                "thd-old",
                old_payload,
                40 * 86400.0,
            )
            if has_cm:
                await database.execute(
                    "INSERT INTO canonical_messages (key_id, thread_id, seq, message) "
                    "VALUES ($1, $2, $3, $4::jsonb)",
                    key,
                    "thd-old",
                    1,
                    old_payload,
                )
            await database.execute(
                "INSERT INTO canonical_distills (key_id, thread_id, distilled_at, "
                "distilled_row_state) "
                "SELECT $1, $2, now() - make_interval(secs => $3), updated_at "
                "FROM canonical_conversations WHERE key_id = $1 AND thread_id = $2",
                key,
                "thd-old",
                40 * 86400.0,
            )
            # freshly distilled row (marker stamped now): must survive
            await database.execute(
                "INSERT INTO canonical_conversations (key_id, thread_id, messages, updated_at) "
                "VALUES ($1, $2, $3::jsonb, now())",
                key,
                "thd-fresh",
                "[]",
            )
            await database.execute(
                "INSERT INTO canonical_distills (key_id, thread_id, distilled_at, "
                "distilled_row_state) "
                "SELECT $1, $2, now(), updated_at "
                "FROM canonical_conversations WHERE key_id = $1 AND thread_id = $2",
                key,
                "thd-fresh",
            )

            reclaimed = await housekeeping._prune_distilled_canonical(30)
            assert reclaimed == 1
            assert await _thread_exists(database, key, "thd-old") is False
            assert await _thread_exists(database, key, "thd-fresh") is True
            if has_cm:
                # z1 contract: canonical_messages FK ON DELETE CASCADE
                assert await _seqs(database, key, "thd-old") == set()

    asyncio.run(main())


def test_canonical_prune_undistilled_window(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Undistilled prune: deletes ONLY rows past the window with NO current-
    state marker. Keeps fresh unmarked rows and old rows a current marker
    proves distilled. A stale (state-mismatched) marker counts UNDISTILLED.
    canonical_distills has no FK — deleted rows leave their markers for the
    orphan GC."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_prune_und") as (database, _dsn):
            monkeypatch.setattr(housekeeping, "db", database)
            key = await h.make_api_key(database)
            day = 40 * 86400.0
            for thread, age_secs in (
                ("thd-u-old", day),
                ("thd-u-fresh", 0.0),
                ("thd-u-marked", day),
                ("thd-u-stale", day),
            ):
                await database.execute(
                    "INSERT INTO canonical_conversations (key_id, thread_id, "
                    "messages, updated_at) "
                    "VALUES ($1, $2, $3::jsonb, now() - make_interval(secs => $4))",
                    key,
                    thread,
                    "[]",
                    age_secs,
                )
            # current-state marker on thd-u-marked -> NOT undistilled
            await database.execute(
                "INSERT INTO canonical_distills (key_id, thread_id, distilled_at, "
                "distilled_row_state) "
                "SELECT $1, $2, now() - make_interval(secs => $3), updated_at "
                "FROM canonical_conversations WHERE key_id = $1 AND thread_id = $2",
                key,
                "thd-u-marked",
                day,
            )
            # STALE marker on thd-u-stale (state snapshot != current updated_at)
            await database.execute(
                "INSERT INTO canonical_distills (key_id, thread_id, distilled_at, "
                "distilled_row_state) "
                "SELECT $1, $2, now() - make_interval(secs => $3), "
                "updated_at - make_interval(secs => $4) "
                "FROM canonical_conversations WHERE key_id = $1 AND thread_id = $2",
                key,
                "thd-u-stale",
                day,
                86400.0,
            )

            reclaimed = await housekeeping._prune_undistilled_canonical(30)
            assert reclaimed == 2, "old-unmarked + stale-marker rows only"
            assert await _thread_exists(database, key, "thd-u-old") is False
            assert await _thread_exists(database, key, "thd-u-stale") is False
            assert await _thread_exists(database, key, "thd-u-fresh") is True
            assert await _thread_exists(database, key, "thd-u-marked") is True
            # no FK from canonical_distills: the stale marker outlives its row
            markers = await database.fetchval(
                "SELECT count(*) FROM canonical_distills "
                "WHERE key_id = $1 AND thread_id = $2",
                key,
                "thd-u-stale",
            )
            assert markers == 1

    asyncio.run(main())


def test_canonical_prune_skips_under_advisory_lock(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transaction-scoped advisory lock held elsewhere (the exact key the
    code uses, housekeeping._CANONICAL_PRUNE_LOCK_KEY) makes all three
    statements skip without deleting; releasing it lets them drain."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_prune_lock") as (database, dsn):
            monkeypatch.setattr(housekeeping, "db", database)
            key = await h.make_api_key(database)
            day = 40 * 86400.0
            # old unmarked row (undistilled prune target)
            await database.execute(
                "INSERT INTO canonical_conversations (key_id, thread_id, "
                "messages, updated_at) "
                "VALUES ($1, $2, $3::jsonb, now() - make_interval(secs => $4))",
                key,
                "thd-l-old",
                "[]",
                day,
            )
            # old row + current marker (distilled prune target)
            await database.execute(
                "INSERT INTO canonical_conversations (key_id, thread_id, "
                "messages, updated_at) "
                "VALUES ($1, $2, $3::jsonb, now() - make_interval(secs => $4))",
                key,
                "thd-l-marked",
                "[]",
                day,
            )
            await database.execute(
                "INSERT INTO canonical_distills (key_id, thread_id, distilled_at, "
                "distilled_row_state) "
                "SELECT $1, $2, now() - make_interval(secs => $3), updated_at "
                "FROM canonical_conversations WHERE key_id = $1 AND thread_id = $2",
                key,
                "thd-l-marked",
                day,
            )
            # orphan marker (GC target; no conversation row exists)
            await database.execute(
                "INSERT INTO canonical_distills (key_id, thread_id, distilled_at, "
                "distilled_row_state) "
                "VALUES ($1, $2, now() - make_interval(secs => $3), "
                "now() - make_interval(secs => $3))",
                key,
                "thd-l-orphan",
                day,
            )

            lock_key = housekeeping._CANONICAL_PRUNE_LOCK_KEY
            async with h.hold_advisory_xact_lock(dsn, lock_key):
                assert await housekeeping._prune_undistilled_canonical(30) == 0
                assert await housekeeping._prune_distilled_canonical(30) == 0
                assert await housekeeping._gc_orphan_canonical_markers() == 0
                # nothing deleted while the lock is held
                assert await _thread_exists(database, key, "thd-l-old") is True
                assert await _thread_exists(database, key, "thd-l-marked") is True
                orphan = await database.fetchval(
                    "SELECT count(*) FROM canonical_distills "
                    "WHERE key_id = $1 AND thread_id = $2",
                    key,
                    "thd-l-orphan",
                )
                assert orphan == 1

            # lock released -> all three drain
            assert await housekeeping._prune_undistilled_canonical(30) == 1
            assert await _thread_exists(database, key, "thd-l-old") is False
            assert await housekeeping._prune_distilled_canonical(30) == 1
            assert await _thread_exists(database, key, "thd-l-marked") is False
            # GC now sees TWO orphans: thd-l-orphan + the marker of the
            # row the distilled prune just deleted (no FK to cascade it)
            assert await housekeeping._gc_orphan_canonical_markers() == 2
            markers = await database.fetchval(
                "SELECT count(*) FROM canonical_distills WHERE key_id = $1",
                key,
            )
            assert markers == 0

    asyncio.run(main())


def test_orphan_canonical_marker_gc(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GC removes a marker whose conversation is gone and keeps a marker
    whose conversation row still exists; a second GC is a quiet 0."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_gc") as (database, _dsn):
            monkeypatch.setattr(housekeeping, "db", database)
            key = await h.make_api_key(database)
            day = 40 * 86400.0
            await database.execute(
                "INSERT INTO canonical_distills (key_id, thread_id, distilled_at, "
                "distilled_row_state) "
                "VALUES ($1, $2, now() - make_interval(secs => $3), "
                "now() - make_interval(secs => $3))",
                key,
                "thd-orphan",
                day,
            )
            await database.execute(
                "INSERT INTO canonical_conversations (key_id, thread_id, "
                "messages, updated_at) "
                "VALUES ($1, $2, $3::jsonb, now() - make_interval(secs => $4))",
                key,
                "thd-live",
                "[]",
                day,
            )
            await database.execute(
                "INSERT INTO canonical_distills (key_id, thread_id, distilled_at, "
                "distilled_row_state) "
                "SELECT $1, $2, now() - make_interval(secs => $3), updated_at "
                "FROM canonical_conversations WHERE key_id = $1 AND thread_id = $2",
                key,
                "thd-live",
                day,
            )

            assert await housekeeping._gc_orphan_canonical_markers() == 1
            assert await database.fetchval(
                "SELECT count(*) FROM canonical_distills "
                "WHERE key_id = $1 AND thread_id = $2",
                key,
                "thd-orphan",
            ) == 0
            assert await database.fetchval(
                "SELECT count(*) FROM canonical_distills "
                "WHERE key_id = $1 AND thread_id = $2",
                key,
                "thd-live",
            ) == 1
            assert await _thread_exists(database, key, "thd-live") is True
            assert await housekeeping._gc_orphan_canonical_markers() == 0

    asyncio.run(main())


# ---------------------------------------------------------------------------
# (b) canonical_messages — z1 append-only store (AGREED CONTRACT)
# ---------------------------------------------------------------------------


def test_canonical_messages_append_only_contract(pg_dsn: str) -> None:
    """Full save writes N message rows and keeps the head messages NULL;
    append_from=N appends ONLY the new tail; a reset (append_from=None)
    REPLACES the rows. Contract per the 2026-12-22 agreement — see
    _require_canonical_messages for the exact DDL shape."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_cm_append") as (database, _dsn):
            await _require_canonical_messages(database)
            key = await h.make_api_key(database)
            thread = "thd-append"
            m = _msgs("m1", "m2", "m3")
            # full save: 3 message rows; head stays NULL
            await canonical.save(database, key, thread, m)
            assert await _head_messages(database, key, thread) is None
            # seq is 0-BASED (z1 DDL comment: "0-based position in the list")
            assert await _seqs(database, key, thread) == {0, 1, 2}
            loaded, _iters = await canonical.load_row(database, key, thread)
            assert loaded == m
            # append_from=3: only the new tail (m4, m5) is appended
            m5 = _msgs("m1", "m2", "m3", "m4", "m5")
            await canonical.save(database, key, thread, m5, append_from=3)
            assert await _head_messages(database, key, thread) is None
            rows = await database.fetch(
                "SELECT seq, message FROM canonical_messages "
                "WHERE key_id = $1 AND thread_id = $2 ORDER BY seq",
                key,
                thread,
            )
            assert len(rows) == 5
            assert {int(r["seq"]) for r in rows} == {0, 1, 2, 3, 4}
            # prefix rows are untouched by the append
            for r in rows[:3]:
                msg = r["message"]
                if isinstance(msg, str):
                    msg = json.loads(msg)
                assert msg == m[int(r["seq"])]
            loaded2, _ = await canonical.load_row(database, key, thread)
            assert loaded2 == m5
            # reset (append_from=None): rows REPLACED — the old seqs are gone
            short = _msgs("r1", "r2")
            await canonical.save(database, key, thread, short)
            assert await _seqs(database, key, thread) == {0, 1}
            assert await _head_messages(database, key, thread) is None
            loaded3, _ = await canonical.load_row(database, key, thread)
            assert loaded3 == short

    asyncio.run(main())


def test_canonical_append_last_writer_wins_over_tail(pg_dsn: str) -> None:
    """CV wave-1 P2: a slower concurrent append must not leave its tail rows
    past the winner's list. Writer A appends a 3-message tail from snapshot N;
    writer B appends a 2-message tail from the SAME snapshot N and lands last;
    the stored list must be exactly base+B (no A2 surviving at seq N+2). The
    append path clears rows at seq >= append_from before writing its tail, so
    last-writer-wins holds over the tail exactly as the old full-list upsert."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_cm_race") as (database, _dsn):
            await _require_canonical_messages(database)
            key = await h.make_api_key(database)
            thread = "thd-race"
            base = _msgs("b0", "b1", "b2", "b3", "b4")
            await canonical.save(database, key, thread, base)
            tail_a = _msgs("a0", "a1", "a2")
            tail_b = _msgs("b5", "b6")
            # same snapshot boundary (len(base)) — A lands first, B lands last
            await canonical.save(database, key, thread, [*base, *tail_a], 1, append_from=len(base))
            await canonical.save(database, key, thread, [*base, *tail_b], 1, append_from=len(base))
            loaded, _ = await canonical.load_row(database, key, thread)
            assert loaded == [*base, *tail_b], f"mixed-branch tail survived: {len(loaded or [])} messages"
            assert await _seqs(database, key, thread) == {0, 1, 2, 3, 4, 5, 6}

    asyncio.run(main())


def test_canonical_messages_legacy_head_migration(pg_dsn: str) -> None:
    """LEGACY head row (messages JSONB, no message rows) decodes through
    load_row; save(extended, append_from=legacy_len) migrates the prefix
    rows, appends the tail and CLEARS the head column."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_cm_legacy") as (database, _dsn):
            await _require_canonical_messages(database)
            key = await h.make_api_key(database)
            thread = "thd-legacy"
            legacy = _msgs("l1", "l2", "l3")
            # insert the LEGACY head row directly (a pre-migration row shape)
            await database.execute(
                "INSERT INTO canonical_conversations (key_id, thread_id, "
                "messages, iterations) "
                "VALUES ($1, $2, $3::jsonb, $4)",
                key,
                thread,
                json.dumps(legacy),
                0,
            )
            assert await _head_messages(database, key, thread) is not None
            assert await _seqs(database, key, thread) == set()
            loaded, _ = await canonical.load_row(database, key, thread)
            assert loaded == legacy  # the legacy head decodes
            # extend from the legacy length: prefix migrates + tail appends +
            # head column cleared
            extended = _msgs("l1", "l2", "l3", "x1", "x2")
            await canonical.save(database, key, thread, extended, append_from=3)
            assert await _head_messages(database, key, thread) is None
            assert await _seqs(database, key, thread) == {0, 1, 2, 3, 4}
            loaded2, _ = await canonical.load_row(database, key, thread)
            assert loaded2 == extended

    asyncio.run(main())


def test_canonical_messages_rows_cascade_with_head(pg_dsn: str) -> None:
    """FK (key_id, thread_id) -> canonical_conversations ON DELETE CASCADE:
    deleting the head row removes its message rows (z1 contract)."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_cm_cascade") as (database, _dsn):
            await _require_canonical_messages(database)
            key = await h.make_api_key(database)
            thread = "thd-cascade"
            await canonical.save(database, key, thread, _msgs("c1", "c2", "c3"))
            assert await _seqs(database, key, thread) == {0, 1, 2}
            await database.execute(
                "DELETE FROM canonical_conversations "
                "WHERE key_id = $1 AND thread_id = $2",
                key,
                thread,
            )
            assert await _seqs(database, key, thread) == set()

    asyncio.run(main())


def test_canonical_messages_replace_new_conversation(pg_dsn: str) -> None:
    """REPLACE (append_from=None) is ALSO the new-conversation path — the
    routes layer passes it for MODE_NEW / reset / trimmed verdicts
    (routes_proxy._append_from). A brand-new (key, thread) must persist: the
    head row and the message rows land together. BUG PIN (2026-12-22 live
    PG): z1's REPLACE wrote the canonical_messages rows BEFORE the head row
    existed, so the FK (key_id, thread_id) rejected every first save — the
    APPEND path already ensures the head first (its step (a)); REPLACE must
    too. Red until canonical.py fixes the order (z1's file — reported, not
    edited here)."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_cm_new") as (database, _dsn):
            await _require_canonical_messages(database)
            key = await h.make_api_key(database)
            m = _msgs("n1", "n2")
            await canonical.save(database, key, "thd-brand-new", m)
            assert await _head_messages(database, key, "thd-brand-new") is None
            assert await _seqs(database, key, "thd-brand-new") == {0, 1}
            loaded, _ = await canonical.load_row(database, key, "thd-brand-new")
            assert loaded == m

    asyncio.run(main())


def test_due_canonical_conversations_hydrates_messages(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The distill sweep due query hands the engine a message LIST for both
    row flavors, against real rows: the legacy head JSONB (always) and, once
    z1 lands, the append-only rows. The join needs a live api_key + the
    memory-server creds row; the row is aged past the debounce window."""

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_due") as (database, _dsn):
            monkeypatch.setattr(distill_schedule, "db", database)
            monkeypatch.setattr(distiller_config, "db", database)
            # force a fresh distiller-config read (the module caches policy
            # across tests in one process)
            monkeypatch.setattr(distiller_config, "_cache", None)
            key = await h.make_api_key(database)
            await database.execute(
                "INSERT INTO mcp_server_creds (key_id, server_name, headers_enc) "
                "VALUES ($1, $2, $3)",
                key,
                settings.enroll_memory_server,
                "{}",
            )
            legacy = _msgs("d1", "d2")
            await database.execute(
                "INSERT INTO canonical_conversations (key_id, thread_id, "
                "messages, updated_at) "
                "VALUES ($1, $2, $3::jsonb, now() - make_interval(secs => $4))",
                key,
                "thd-due-legacy",
                json.dumps(legacy),
                600.0,
            )
            rows = await distill_schedule.due_canonical_conversations(limit=20)
            by_thread = {r["thread_id"]: r for r in rows}
            assert "thd-due-legacy" in by_thread
            assert by_thread["thd-due-legacy"]["messages"] == legacy
            # the append-only flavor only exists once z1 lands
            exists = await database.fetchval(
                "SELECT to_regclass($1) IS NOT NULL",
                "public.canonical_messages",
            )
            if not exists:
                return  # legacy hydration proven; the new flavor activates with z1
            await canonical.save(database, key, "thd-due-new", _msgs("n1", "n2", "n3"))
            await database.execute(
                "UPDATE canonical_conversations "
                "SET updated_at = now() - make_interval(secs => $3) "
                "WHERE key_id = $1 AND thread_id = $2",
                key,
                "thd-due-new",
                600.0,
            )
            rows2 = await distill_schedule.due_canonical_conversations(limit=20)
            by_thread2 = {r["thread_id"]: r for r in rows2}
            assert "thd-due-new" in by_thread2
            assert by_thread2["thd-due-new"]["messages"] == _msgs("n1", "n2", "n3")

    asyncio.run(main())


# ---------------------------------------------------------------------------
# (f) CV wave-2 P3 — the F2 predicted-charge fallback on REAL PostgreSQL
# ---------------------------------------------------------------------------


def test_predicted_charge_fallback_upserts_the_current_window_on_real_pg(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The F2 fallback is an UPSERT: a unit fake cannot catch SQL/schema or
    ON CONFLICT errors there, so prove it on the real server.

    Housekeeping prunes rate_windows older than 2 minutes, so a >2-min
    stream's recorded admission window is gone at settle time (UPDATE 0 rows).
    The delta must land in the CURRENT window: the UPSERT CREATES that row
    (requests=0, tokens=delta) when this minute saw no admission, and ADDS to
    it when one exists. A NEGATIVE delta (refund) never credits the current
    window."""
    from pcai_llm.core import budgets as budgets_mod

    async def main() -> None:
        async with h.fresh_schema_db(pg_dsn, "livepg_f2") as (database, _dsn):
            key = await h.make_api_key(database)
            old = budgets_mod._minute_window_start() - timedelta(minutes=10)
            current = budgets_mod._minute_window_start()
            monkeypatch.setattr(budgets_mod, "db", database)
            monkeypatch.setattr(budgets_mod.settings, "rate_limit_predict_cached", True)
            budgets_mod._predict_charges.clear()
            try:
                # (1) pruned admission window AND no current-minute row: the
                # fallback UPSERT creates the row (requests=0, tokens=delta).
                budgets_mod._remember_charge("rq-create", 20_204, window_start=old)
                await budgets_mod._reconcile_predicted_charge(key, "rq-create", 800_000, 0)
                delta = 800_000 - 20_204
                row = await database.fetchrow(
                    "SELECT requests, tokens FROM rate_windows "
                    "WHERE key_id = $1 AND window_start = $2",
                    key,
                    current,
                )
                assert row is not None, "the fallback UPSERT must create the current-window row"
                assert int(row["tokens"]) == delta, "the full true billable landed in the current window"
                assert int(row["requests"]) == 0, "the fallback is not an admission: requests stays 0"
                old_row = await database.fetchrow(
                    "SELECT 1 AS x FROM rate_windows WHERE key_id = $1 AND window_start = $2",
                    key,
                    old,
                )
                assert old_row is None, "the pruned admission window is not resurrected"

                # (2) an existing current-minute row (another admission) gains
                # the delta on conflict; its requests counter is untouched.
                await database.execute(
                    "UPDATE rate_windows SET requests = 3, tokens = tokens + 1000 "
                    "WHERE key_id = $1 AND window_start = $2",
                    key,
                    current,
                )
                budgets_mod._remember_charge("rq-add", 20_204, window_start=old)
                await budgets_mod._reconcile_predicted_charge(key, "rq-add", 800_000, 0)
                row = await database.fetchrow(
                    "SELECT requests, tokens FROM rate_windows "
                    "WHERE key_id = $1 AND window_start = $2",
                    key,
                    current,
                )
                assert row is not None
                assert int(row["tokens"]) == delta + 1000 + delta
                assert int(row["requests"]) == 3, "the fallback must not bump the requests counter"

                # (3) a negative delta (refund) on a pruned window is DROPPED:
                # the current window is neither credited nor newly created.
                await database.execute(
                    "DELETE FROM rate_windows WHERE key_id = $1 AND window_start = $2",
                    key,
                    current,
                )
                budgets_mod._remember_charge("rq-refund", 900_000, window_start=old)
                await budgets_mod._reconcile_predicted_charge(key, "rq-refund", 100_000, 0)
                rows = await database.fetch(
                    "SELECT window_start, tokens FROM rate_windows WHERE key_id = $1",
                    key,
                )
                assert rows == [], "a refund on a pruned window must not credit or create a row"
            finally:
                budgets_mod._predict_charges.clear()

    asyncio.run(main())
