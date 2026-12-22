"""Durable frozen-prefix store: SQL shape, first-writer-wins, refresh, fail-open.

The relay-level wiring lives in test_toolrelay.py; THIS file pins the store
itself, because its load-bearing properties are invisible from a canned row:

  * ON CONFLICT DO NOTHING means FIRST WRITER WINS — a second save (a retry, a
    concurrent first turn on another replica) returns False and must never
    rewrite the frozen prefix the conversation already started with;
  * load() is UPDATE ... RETURNING: an active conversation keeps its row fresh,
    so housekeeping's TTL means "idle for the whole window", not "rendered a
    while ago";
  * a database fault degrades to "nothing frozen" (per-turn rendering) instead
    of failing the turn;
  * meta is JSONB (asyncpg hands it back as text), so load() tolerates str,
    dict, and corrupt payloads.

No live Postgres: the repo's monkeypatch-the-module-db pattern (the real-PG
round trip lives in tests/test_postgres_schema.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from pcai_llm.core import housekeeping
from pcai_llm.core import prefix_freeze_store as store
from pcai_llm.db.schema import SCHEMA_SQL

KEY = uuid.UUID("11111111-1111-4111-8111-111111111111")
OTHER_KEY = uuid.UUID("22222222-2222-4222-8222-222222222222")
THREAD = "thread-1"
PREFIX = "You are a gateway agent.\n\n## Recalled playbooks\nkeep me frozen\n"
SHA = "a" * 64


class FakeDB:
    """Records every statement; answers with the one row/tag it is given."""

    def __init__(self, *, row: Any = None, tag: str = "INSERT 0 1", fail: bool = False) -> None:
        self.row = row
        self.tag = tag
        self.fail = fail
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if self.fail:
            raise RuntimeError("db down")
        return self.row

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        if self.fail:
            raise RuntimeError("db down")
        return self.tag


class TableDB:
    """In-memory prefix_freezes that EVALUATES the SQL's real semantics.

    The two properties the store exists for — ON CONFLICT DO NOTHING (first
    writer wins) and the read refreshing updated_at — are not visible in a
    canned-row fake, so this fake implements them: rows live in a dict keyed by
    (key_id, thread), timestamps come from a synthetic clock, and prune
    evaluates the cutoff exactly as "updated_at < now() - ttl" would.
    """

    def __init__(self, *, fail: bool = False, delete_tag: str | None = None) -> None:
        self.fail = fail
        self.delete_tag = delete_tag
        self.rows: dict[tuple[Any, str], dict[str, Any]] = {}
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self._clock = 1_000.0

    def age(self, key: Any, thread: str, seconds: float) -> None:
        """Backdate one row's updated_at (a conversation gone quiet)."""
        self.rows[(key, thread)]["updated_at"] -= seconds

    def updated_at(self, key: Any, thread: str) -> float:
        return float(self.rows[(key, thread)]["updated_at"])

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        if self.fail:
            raise RuntimeError("db down")
        compact = " ".join(sql.split())
        if compact.startswith("INSERT INTO prefix_freezes"):
            key, thread, prefix_text, prefix_sha256, promoted, playbook_ids, meta = args
            if (key, thread) in self.rows:
                return "INSERT 0 0"  # ON CONFLICT (key_id, thread) DO NOTHING
            self._clock += 1.0
            self.rows[(key, thread)] = {
                "prefix_text": prefix_text,
                "prefix_sha256": prefix_sha256,
                "promoted": list(promoted),
                "playbook_ids": list(playbook_ids),
                "meta": meta,
                "updated_at": self._clock,
            }
            return "INSERT 0 1"
        if compact.startswith("DELETE FROM prefix_freezes WHERE key_id = $1 AND thread = $2"):
            key, thread = args
            removed = self.rows.pop((key, thread), None)
            return "DELETE 1" if removed else "DELETE 0"
        if compact.startswith("DELETE FROM prefix_freezes WHERE updated_at <"):
            if self.delete_tag is not None:
                return self.delete_tag
            ttl = float(args[0])
            cutoff = self._clock - ttl
            stale = [scope for scope, row in self.rows.items() if row["updated_at"] < cutoff]
            for scope in stale:
                del self.rows[scope]
            return f"DELETE {len(stale)}"
        raise AssertionError(f"unexpected execute SQL: {sql}")

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if self.fail:
            raise RuntimeError("db down")
        compact = " ".join(sql.split())
        # Audit P2-6: load() is one read-with-touch CTE — the UPDATE inside
        # `touched` runs only when updated_at is older than the touch throttle,
        # otherwise the plain SELECT branch returns the row (no write).
        if compact.startswith(
            "WITH touched AS ( UPDATE prefix_freezes SET updated_at = now() "
            "WHERE key_id = $1 AND thread = $2 AND updated_at < now() - make_interval(secs => $3) RETURNING"
        ):
            key, thread, touch_interval = args
            row = self.rows.get((key, thread))
            if row is None:
                return None
            if row["updated_at"] < self._clock - float(touch_interval):
                self._clock += 1.0
                row["updated_at"] = self._clock
            return dict(row)
        raise AssertionError(f"unexpected fetchrow SQL: {sql}")


@pytest.fixture()
def fake(monkeypatch: pytest.MonkeyPatch):
    """Install a fake db as the store's module-level handle."""

    def install(db: Any) -> Any:
        monkeypatch.setattr(store, "db", db)
        return db

    return install


# ---------------------------------------------------------------------------
# 1. save creates, load returns the exact frozen fields
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_creates_then_load_returns_exact_fields(fake) -> None:
    db = fake(TableDB())
    meta = {"hint": "relay-surface-v1", "offered_tools": ["k8s-ops__list_pods"], "evidence": {"n": 2}}
    created = await store.save(
        KEY,
        THREAD,
        prefix_text=PREFIX,
        prefix_sha256=SHA,
        promoted=["logsearch", "k8s-ops"],
        playbook_ids=["pb-1", "pb-2"],
        meta=meta,
    )
    assert created is True

    assert await store.load(KEY, THREAD) == {
        "prefix_text": PREFIX,
        "prefix_sha256": SHA,
        "promoted": ["logsearch", "k8s-ops"],
        "playbook_ids": ["pb-1", "pb-2"],
        "meta": meta,
    }

    insert_sql, insert_args = db.calls[0]
    compact = " ".join(insert_sql.split())
    assert compact.startswith(
        "INSERT INTO prefix_freezes (key_id, thread, prefix_text, prefix_sha256, promoted, playbook_ids, meta) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)"
    ), compact
    # FIRST WRITER WINS: a conflict must do nothing, never DO UPDATE
    assert compact.endswith("ON CONFLICT (key_id, thread) DO NOTHING"), compact
    assert "DO UPDATE" not in insert_sql
    assert insert_args == (
        KEY,
        THREAD,
        PREFIX,
        SHA,
        ["logsearch", "k8s-ops"],
        ["pb-1", "pb-2"],
        json.dumps(meta, sort_keys=True, separators=(",", ":")),
    )


# ---------------------------------------------------------------------------
# 2. first writer wins: a second save never overwrites
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_second_save_returns_false_and_does_not_overwrite(fake) -> None:
    db = fake(TableDB())
    assert (
        await store.save(
            KEY, THREAD, prefix_text=PREFIX, prefix_sha256=SHA, promoted=["a"], playbook_ids=["p"], meta={"v": 1}
        )
        is True
    )
    overwritten = await store.save(
        KEY,
        THREAD,
        prefix_text="DIFFERENT PREFIX",
        prefix_sha256="b" * 64,
        promoted=["b"],
        playbook_ids=["q"],
        meta={"v": 2},
    )
    assert overwritten is False
    assert len(db.rows) == 1
    assert await store.load(KEY, THREAD) == {
        "prefix_text": PREFIX,
        "prefix_sha256": SHA,
        "promoted": ["a"],
        "playbook_ids": ["p"],
        "meta": {"v": 1},
    }


@pytest.mark.asyncio
async def test_save_scopes_rows_to_key_and_thread(fake) -> None:
    db = fake(TableDB())
    await store.save(KEY, "t1", prefix_text="p1", prefix_sha256="1" * 64, promoted=["s1"], playbook_ids=[], meta={})
    await store.save(KEY, "t2", prefix_text="p2", prefix_sha256="2" * 64, promoted=["s2"], playbook_ids=[], meta={})
    await store.save(
        OTHER_KEY, "t1", prefix_text="p3", prefix_sha256="3" * 64, promoted=["s3"], playbook_ids=[], meta={}
    )
    assert len(db.rows) == 3
    # each scope keeps its own frozen prefix — no cross-thread or cross-key bleed
    got_t1 = await store.load(KEY, "t1")
    got_t2 = await store.load(KEY, "t2")
    got_other = await store.load(OTHER_KEY, "t1")
    assert got_t1 is not None and got_t1["prefix_text"] == "p1"
    assert got_t2 is not None and got_t2["prefix_text"] == "p2"
    assert got_other is not None and got_other["prefix_text"] == "p3"


@pytest.mark.asyncio
async def test_concurrent_first_turns_converge_on_one_frozen_prefix(fake) -> None:
    """Two first turns racing must produce ONE row and both return through it."""
    db = fake(TableDB())
    results = await asyncio.gather(
        store.save(KEY, THREAD, prefix_text="A", prefix_sha256="a" * 64, promoted=[], playbook_ids=[], meta={}),
        store.save(KEY, THREAD, prefix_text="B", prefix_sha256="b" * 64, promoted=[], playbook_ids=[], meta={}),
    )
    assert sorted(results) == [False, True], "exactly one first writer must win the row"
    assert len(db.rows) == 1
    got = await store.load(KEY, THREAD)
    assert got is not None
    assert got["prefix_text"] in {"A", "B"}
    assert got["prefix_sha256"] == (("a" if got["prefix_text"] == "A" else "b") * 64)


# ---------------------------------------------------------------------------
# 3. load refreshes updated_at so an active conversation keeps its row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_refreshes_updated_at_only_when_stale(fake) -> None:
    """Audit P2-6: the read is ONE CTE that UPDATEs only when the row is older
    than the touch throttle (300 s) and otherwise plain-SELECTs it."""
    db = fake(TableDB())
    await store.save(KEY, THREAD, prefix_text=PREFIX, prefix_sha256=SHA, promoted=[], playbook_ids=[], meta={})
    fresh = db.updated_at(KEY, THREAD)
    # Fresh hit: the CTE's UPDATE predicate is false -> no write, updated_at unchanged.
    assert await store.load(KEY, THREAD) is not None
    assert db.updated_at(KEY, THREAD) == fresh, "a fresh hit must NOT write updated_at"
    sql, args = db.calls[-1]
    compact = " ".join(sql.split())
    assert compact.startswith("WITH touched AS ( UPDATE prefix_freezes SET updated_at = now()"), compact
    assert "updated_at < now() - make_interval(secs => $3)" in compact
    assert "NOT EXISTS (SELECT 1 FROM touched)" in compact
    assert "prefix_text, prefix_sha256, promoted, playbook_ids, meta" in compact
    assert args == (KEY, THREAD, store.TOUCH_INTERVAL_S)
    # Stale hit (older than the 300 s touch throttle): refreshed.
    db.age(KEY, THREAD, store.TOUCH_INTERVAL_S + 100.0)
    before = db.updated_at(KEY, THREAD)
    assert await store.load(KEY, THREAD) is not None
    assert db.updated_at(KEY, THREAD) > before, "a stale hit must refresh updated_at"


@pytest.mark.asyncio
async def test_load_keeps_an_active_row_alive_for_housekeeping(fake) -> None:
    """The TTL means "idle for the whole window", not "rendered a while ago"."""
    db = fake(TableDB())
    await store.save(KEY, THREAD, prefix_text=PREFIX, prefix_sha256=SHA, promoted=[], playbook_ids=[], meta={})
    await store.save(KEY, "idle", prefix_text="old", prefix_sha256="c" * 64, promoted=[], playbook_ids=[], meta={})
    db.age(KEY, THREAD, 1_000.0)
    db.age(KEY, "idle", 1_000.0)
    # the active conversation is read again: that touch keeps it out of the prune
    assert await store.load(KEY, THREAD) is not None
    assert await store.prune(60.0) == 1
    assert await store.load(KEY, THREAD) is not None
    assert await store.load(KEY, "idle") is None


# ---------------------------------------------------------------------------
# 4. keyless + empty-thread scope rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_returns_none_for_keyless_without_touching_db(fake) -> None:
    db = fake(TableDB())
    assert await store.load(None, THREAD) is None
    assert db.calls == []


@pytest.mark.asyncio
async def test_load_returns_none_when_absent(fake) -> None:
    db = fake(TableDB())
    assert await store.load(KEY, THREAD) is None
    assert len(db.calls) == 1


@pytest.mark.asyncio
async def test_save_keyless_returns_false_without_touching_db(fake) -> None:
    db = fake(TableDB())
    assert (
        await store.save(
            None, THREAD, prefix_text=PREFIX, prefix_sha256=SHA, promoted=["a"], playbook_ids=["p"], meta={}
        )
        is False
    )
    assert db.calls == []


@pytest.mark.asyncio
async def test_empty_thread_is_a_legal_scope(fake) -> None:
    db = fake(TableDB())
    assert (
        await store.save(KEY, "", prefix_text=PREFIX, prefix_sha256=SHA, promoted=["a"], playbook_ids=[], meta={})
        is True
    )
    assert db.calls[0][1][1] == "", "the thread column stores the empty scope, not NULL"
    # None and "" are the same "no conversation fingerprint" scope
    assert await store.load(KEY, None) == {
        "prefix_text": PREFIX,
        "prefix_sha256": SHA,
        "promoted": ["a"],
        "playbook_ids": [],
        "meta": {},
    }
    assert await store.load(OTHER_KEY, "") is None


# ---------------------------------------------------------------------------
# 5. encoding: JSONB meta, TEXT[] arrays, command tags
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_serializes_meta_as_jsonb_and_preserves_list_order(fake) -> None:
    db = fake(FakeDB(tag="INSERT 0 1"))
    meta = {"z": 1, "a": {"nested": True}}
    assert (
        await store.save(
            KEY,
            THREAD,
            prefix_text=PREFIX,
            prefix_sha256=SHA,
            promoted=("logsearch", "k8s-ops"),
            playbook_ids=["pb-2", "pb-1"],
            meta=meta,
        )
        is True
    )
    sql, args = db.calls[0]
    assert "$7::jsonb" in sql
    assert args == (
        KEY,
        THREAD,
        PREFIX,
        SHA,
        ["logsearch", "k8s-ops"],
        ["pb-2", "pb-1"],
        json.dumps(meta, sort_keys=True, separators=(",", ":")),
    )


@pytest.mark.asyncio
async def test_save_reads_the_insert_command_tag(fake) -> None:
    """True only for a NEW row; a conflict (INSERT 0 0) or a bad tag is False."""
    for tag, expected in (("INSERT 0 1", True), ("INSERT 0 0", False), ("nonsense", False)):
        fake(FakeDB(tag=tag))
        got = await store.save(
            KEY, THREAD, prefix_text=PREFIX, prefix_sha256=SHA, promoted=[], playbook_ids=[], meta={}
        )
        assert got is expected, f"tag {tag!r} must map to {expected}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_meta", "expected"),
    [
        ('{"hint": "v1", "n": 2}', {"hint": "v1", "n": 2}),  # asyncpg JSONB arrives as text
        ({"hint": "v1", "n": 2}, {"hint": "v1", "n": 2}),  # already-decoded dict (fake / future codec)
        ("not-json", {}),
        ("[1, 2, 3]", {}),
        ("null", {}),
        (None, {}),
    ],
)
async def test_load_tolerates_meta_encodings(fake, raw_meta: Any, expected: dict[str, Any]) -> None:
    row = {
        "prefix_text": PREFIX,
        "prefix_sha256": SHA,
        "promoted": ["a"],
        "playbook_ids": ["p"],
        "meta": raw_meta,
    }
    fake(FakeDB(row=row))
    got = await store.load(KEY, THREAD)
    assert got is not None
    assert got["meta"] == expected


@pytest.mark.asyncio
async def test_load_tolerates_text_array_shapes(fake) -> None:
    row = {
        "prefix_text": PREFIX,
        "prefix_sha256": SHA,
        "promoted": None,
        "playbook_ids": '["pb-1", "pb-2"]',
        "meta": "{}",
    }
    fake(FakeDB(row=row))
    got = await store.load(KEY, THREAD)
    assert got is not None
    assert got["promoted"] == []
    assert got["playbook_ids"] == ["pb-1", "pb-2"]
    assert got["meta"] == {}


@pytest.mark.asyncio
async def test_corrupt_meta_logs_a_warning_and_degrades_to_empty(fake, caplog) -> None:
    row = {"prefix_text": PREFIX, "prefix_sha256": SHA, "promoted": [], "playbook_ids": [], "meta": "{oops"}
    fake(FakeDB(row=row))
    with caplog.at_level(logging.WARNING, logger="pcai_llm.core.prefix_freeze_store"):
        got = await store.load(KEY, THREAD)
    assert got is not None
    assert got["prefix_text"] == PREFIX
    assert got["meta"] == {}
    assert any("corrupt meta" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_load_returns_none_for_an_unreadable_row(fake) -> None:
    """A row missing its columns is treated as absent, never raised."""
    fake(FakeDB(row={"prefix_text": PREFIX}))
    assert await store.load(KEY, THREAD) is None


# ---------------------------------------------------------------------------
# 6. fail-open: a store fault degrades to per-turn rendering, never raises
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_fails_open_on_db_fault(fake, caplog) -> None:
    fake(FakeDB(fail=True))
    with caplog.at_level(logging.WARNING, logger="pcai_llm.core.prefix_freeze_store"):
        assert await store.load(KEY, THREAD) is None
    assert any("load failed" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_save_fails_open_on_db_fault(fake, caplog) -> None:
    fake(FakeDB(fail=True))
    with caplog.at_level(logging.WARNING, logger="pcai_llm.core.prefix_freeze_store"):
        assert (
            await store.save(KEY, THREAD, prefix_text=PREFIX, prefix_sha256=SHA, promoted=[], playbook_ids=[], meta={})
            is False
        )
    assert any("save failed" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# 7. forget + prune
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_forget_deletes_one_conversation(fake) -> None:
    db = fake(TableDB())
    await store.save(KEY, "t1", prefix_text="p1", prefix_sha256="1" * 64, promoted=[], playbook_ids=[], meta={})
    await store.save(KEY, "t2", prefix_text="p2", prefix_sha256="2" * 64, promoted=[], playbook_ids=[], meta={})
    await store.forget(KEY, "t1")
    assert await store.load(KEY, "t1") is None
    assert await store.load(KEY, "t2") is not None
    delete_sql, delete_args = next(
        (sql, args) for sql, args in db.calls if sql.lstrip().startswith("DELETE FROM prefix_freezes")
    )
    assert " ".join(delete_sql.split()) == "DELETE FROM prefix_freezes WHERE key_id = $1 AND thread = $2"
    assert delete_args == (KEY, "t1")


@pytest.mark.asyncio
async def test_forget_is_keyless_safe_and_fails_open(fake) -> None:
    db = fake(FakeDB(fail=True))
    await store.forget(KEY, THREAD)  # must not raise
    assert len(db.calls) == 1
    await store.forget(None, THREAD)  # keyless: no statement at all
    assert len(db.calls) == 1


@pytest.mark.asyncio
async def test_prune_reclaims_rows_idle_past_the_ttl(fake) -> None:
    db = fake(TableDB())
    await store.save(KEY, "old-1", prefix_text="p", prefix_sha256="1" * 64, promoted=[], playbook_ids=[], meta={})
    await store.save(KEY, "old-2", prefix_text="p", prefix_sha256="2" * 64, promoted=[], playbook_ids=[], meta={})
    await store.save(KEY, "fresh", prefix_text="p", prefix_sha256="3" * 64, promoted=[], playbook_ids=[], meta={})
    db.age(KEY, "old-1", 1_000.0)
    db.age(KEY, "old-2", 1_000.0)
    assert await store.prune(60.0) == 2
    assert sorted(thread for _key, thread in db.rows) == ["fresh"]
    prune_sql, prune_args = next((sql, args) for sql, args in db.calls if "make_interval" in sql)
    assert (
        " ".join(prune_sql.split()) == "DELETE FROM prefix_freezes WHERE updated_at < now() - make_interval(secs => $1)"
    )
    assert prune_args == (60.0,)


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0.0, 0, -1.0, -5])
async def test_prune_ttl_zero_or_negative_is_a_noop(fake, ttl: float) -> None:
    db = fake(FakeDB(tag="DELETE 9"))
    assert await store.prune(ttl) == 0
    assert db.calls == []


@pytest.mark.asyncio
async def test_prune_reads_the_delete_command_tag(fake) -> None:
    for tag, expected in (("DELETE 4", 4), ("DELETE 0", 0), ("nonsense", 0)):
        fake(FakeDB(tag=tag))
        assert await store.prune(10.0) == expected, f"tag {tag!r} must map to {expected}"


@pytest.mark.asyncio
async def test_prune_fails_open_on_db_fault(fake, caplog) -> None:
    fake(FakeDB(fail=True))
    with caplog.at_level(logging.WARNING, logger="pcai_llm.core.prefix_freeze_store"):
        assert await store.prune(60.0) == 0
    assert any("prune failed" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# 8. housekeeping wiring: prune runs with settings.tool_prefix_freeze_ttl_s
# ---------------------------------------------------------------------------


class RecordingDB:
    """Answers the sweep's other statements quietly; records them all."""

    def __init__(self, *, prefix_tag: str = "DELETE 0") -> None:
        self.prefix_tag = prefix_tag
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        return None

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        if "prefix_freezes" in sql:
            return self.prefix_tag
        return "DELETE 0"


def _fake_settings(**overrides: Any) -> SimpleNamespace:
    """Stand-in for Settings: every OTHER retention knob is 0 (no other I/O)."""
    base: dict[str, Any] = {
        "embedding_cache_ttl_s": 0,
        "tool_compress_store_ttl_s": 0,
        "tool_promote_ttl_s": 0,
        "tool_approval_retention_days": 0,
        "judge_verdict_retention_days": 0,
        "trace_payload_retention_days": 0,
        "retention_trace_days": 0,
        "retention_conversation_days": 0,
        "retention_stickiness_days": 0,
        "retention_canonical_days": 0,
        "retention_canonical_undistilled_days": 0,
        "retention_agent_eval_days": 0,
        "effective_prompt_retain_s": 0,
        "tool_prefix_freeze_ttl_s": 604_800.0,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


async def _sweep(monkeypatch: pytest.MonkeyPatch, db: Any, **overrides: Any) -> None:
    """Run ONE housekeeping sweep; the response cache is the only other I/O."""

    async def _noop() -> None:
        return None

    monkeypatch.setattr(housekeeping, "settings", _fake_settings(**overrides))
    monkeypatch.setattr(housekeeping, "db", db)
    # the store module holds its own db handle; point it at the same fake so
    # the real prefix_freeze_store.prune path runs against the recording db
    monkeypatch.setattr(housekeeping.prefix_freeze_store, "db", db)
    monkeypatch.setattr(housekeeping.response_cache, "purge_expired", _noop)
    await housekeeping._sweep_once()


@pytest.mark.asyncio
async def test_housekeeping_prunes_frozen_prefixes_with_the_configured_ttl(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    db = RecordingDB()
    seen: list[float] = []

    async def spy(ttl: float) -> int:
        seen.append(ttl)
        return 2

    monkeypatch.setattr(housekeeping.prefix_freeze_store, "prune", spy)
    with caplog.at_level(logging.INFO, logger="pcai_llm.core.housekeeping"):
        await _sweep(monkeypatch, db, tool_prefix_freeze_ttl_s=1_234.5)
    assert seen == [1_234.5]
    assert any("pruned 2 frozen relay prefix rows" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_housekeeping_zero_ttl_keeps_every_frozen_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    db = RecordingDB(prefix_tag="DELETE 9")
    calls: list[float] = []

    async def spy(ttl: float) -> int:
        calls.append(ttl)
        return 1

    monkeypatch.setattr(housekeeping.prefix_freeze_store, "prune", spy)
    await _sweep(monkeypatch, db, tool_prefix_freeze_ttl_s=0.0)
    assert calls == [], "0 = keep forever: the prune must not even be called"
    assert not any("prefix_freezes" in sql for sql, _args in db.calls)


@pytest.mark.asyncio
async def test_housekeeping_issues_the_prefix_freeze_delete(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    """End to end through the real store prune: right table, right ttl arg."""
    db = RecordingDB(prefix_tag="DELETE 3")
    with caplog.at_level(logging.INFO, logger="pcai_llm.core.housekeeping"):
        await _sweep(monkeypatch, db, tool_prefix_freeze_ttl_s=600.0)
    prefix = [(sql, args) for sql, args in db.calls if "prefix_freezes" in sql]
    assert len(prefix) == 1, f"exactly one prefix_freezes statement expected, got {prefix}"
    sql, args = prefix[0]
    assert " ".join(sql.split()) == "DELETE FROM prefix_freezes WHERE updated_at < now() - make_interval(secs => $1)"
    assert args == (600.0,)
    assert any("pruned 3 frozen relay prefix rows" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_housekeeping_swallows_a_prefix_freeze_prune_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    class BoomDB:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def execute(self, sql: str, *args: Any) -> str:
            self.calls.append(sql)
            if "prefix_freezes" in sql:
                raise RuntimeError("db hiccup")
            return "DELETE 0"

    db = BoomDB()
    await _sweep(monkeypatch, db, tool_prefix_freeze_ttl_s=600.0)  # must NOT raise
    # the sweep kept going after the failed prune: the console_cache step ran
    assert any("console_cache" in sql for sql in db.calls)


# ---------------------------------------------------------------------------
# 9. schema: the DDL the store's SQL depends on
# ---------------------------------------------------------------------------


def _prefix_freezes_block() -> str:
    assert "CREATE TABLE IF NOT EXISTS prefix_freezes" in SCHEMA_SQL
    start = SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS prefix_freezes")
    return SCHEMA_SQL[start : SCHEMA_SQL.index(");", start) + 2]


def test_schema_defines_prefix_freezes_table_and_index() -> None:
    block = _prefix_freezes_block()
    for column in (
        "key_id",
        "thread",
        "prefix_text",
        "prefix_sha256",
        "promoted",
        "playbook_ids",
        "meta",
        "created_at",
        "updated_at",
    ):
        assert re.search(rf"^\s+{column}\s+", block, re.MULTILINE), f"prefix_freezes.{column} missing"
    assert "key_id        UUID NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE" in block
    assert "PRIMARY KEY (key_id, thread)" in block
    # both lists are TEXT[] with an empty-array default; meta is JSONB
    assert block.count("TEXT[] NOT NULL DEFAULT '{}'") == 2
    assert "meta          JSONB NOT NULL DEFAULT '{}'::jsonb" in block
    assert "CREATE INDEX IF NOT EXISTS prefix_freezes_updated_at" in SCHEMA_SQL
    assert "ON prefix_freezes (updated_at)" in SCHEMA_SQL
    # the table is shipped next to the sibling relay-memory table
    assert SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS tool_promotions") < SCHEMA_SQL.index(
        "CREATE TABLE IF NOT EXISTS prefix_freezes"
    )
