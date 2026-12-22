"""Canonical undistilled age-out + agent-eval retention + distiller skip
visibility (2026-12-20 DB/perf round 2, task A).

WHAT IS PINNED HERE
  1. `canonical_conversations` has a SECOND, INDEPENDENT prune:
     `retention_canonical_undistilled_days` (default 7; 0 = off) deletes rows
     older than the window that have NO current-state marker
     (`canonical_distills.distilled_row_state = canonical.updated_at`). The
     original distilled-only prune (`retention_canonical_days`) is untouched
     and independent.
  2. Rows whose current state IS marked distilled are NEVER deleted by the
     undistilled prune; stale markers, sentinel markers (gate-skip / lease) and
     no-marker rows count as undistilled.
  3. A LIVE sweep lease protects a row being distilled right now.
  4. `canonical_distills` has NO FK/cascade to `canonical_conversations`
     (schema.py: PRIMARY KEY only), so when the undistilled prune reclaims
     rows it explicitly GCs the orphaned marker rows.
  5. `agent_eval_verdicts` is pruned by `retention_agent_eval_days` on ts
     (0 = keep forever); neither hash-chained audit table (admin_audit,
     mcp_call_audit) is ever pruned.
  6. `gateway_distill_skips_total{path,reason}` exists + counts the skip
     paths; `distill_due_canonical` backs a FLOORED verdict off via the
     gate-skip marker (mirroring the conversations path; no distilled mark).

No live Postgres: the monkeypatch-the-module-db pattern the sibling
housekeeping tests use. The fake DB EVALUATES the predicates (row age,
state-snapshot match, lease, marker age, orphan GC, verdict ts) so removing a
predicate changes RESULTS rather than only a SQL string.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from pcai_llm.config import Settings
from pcai_llm.core import housekeeping, metrics

LOG = "pcai_llm.core.housekeeping"


def _ago(days: float) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


def _row(key_id: str, thread: str, age_days: float) -> dict[str, Any]:
    return {"key_id": key_id, "thread_id": thread, "updated_at": _ago(age_days)}


def _marker(
    key_id: str,
    thread: str,
    *,
    state: datetime | str,
    distilled_age_days: float = 1.0,
    gate_failed_at: datetime | None = None,
    lease_until: datetime | None = None,
) -> dict[str, Any]:
    return {
        "key_id": key_id,
        "thread_id": thread,
        "distilled_at": _ago(distilled_age_days),
        "distilled_row_state": state,
        "gate_failed_at": gate_failed_at,
        "lease_until": lease_until,
    }


class CanonicalFakeDB:
    """In-memory canonical_conversations + canonical_distills + verdicts.

    Each DELETE is EVALUATED against the predicates the real statement spells
    out, so dropping a predicate changes which rows survive.
    """

    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        markers: list[dict[str, Any]] | None = None,
        verdicts: list[dict[str, Any]] | None = None,
        fail_on: tuple[str, ...] = (),
    ) -> None:
        self.rows = list(rows or [])
        self.markers = list(markers or [])
        self.verdicts = list(verdicts or [])
        self.fail_on = fail_on
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    @property
    def sqls(self) -> list[str]:
        return [sql for sql, _args in self.executed]

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        if any(needle in sql for needle in self.fail_on):
            raise RuntimeError("db hiccup")
        if "DELETE FROM canonical_conversations" in sql:
            cutoff = datetime.now(UTC) - timedelta(days=int(args[0]))
            if "AND NOT EXISTS (" in sql:
                return self._undistilled(cutoff)
            return self._distilled(cutoff)
        if "DELETE FROM canonical_distills" in sql:
            # The orphan GC: remove markers whose canonical row is gone.
            pairs = {(r["key_id"], r["thread_id"]) for r in self.rows}
            before = len(self.markers)
            self.markers = [m for m in self.markers if (m["key_id"], m["thread_id"]) in pairs]
            return f"DELETE {before - len(self.markers)}"
        if "DELETE FROM agent_eval_verdicts" in sql:
            cutoff = datetime.now(UTC) - timedelta(days=int(args[0]))
            before = len(self.verdicts)
            self.verdicts = [v for v in self.verdicts if v["ts"] >= cutoff]
            return f"DELETE {before - len(self.verdicts)}"
        return "DELETE 0"

    def _distilled(self, cutoff: datetime) -> str:
        keep: list[dict[str, Any]] = []
        deleted = 0
        for row in self.rows:
            proof = any(
                m["key_id"] == row["key_id"]
                and m["thread_id"] == row["thread_id"]
                and m["distilled_row_state"] == row["updated_at"]
                and m["distilled_at"] < cutoff
                and m["gate_failed_at"] is None
                for m in self.markers
            )
            if row["updated_at"] < cutoff and proof:
                deleted += 1
            else:
                keep.append(row)
        self.rows = keep
        return f"DELETE {deleted}"

    def _undistilled(self, cutoff: datetime) -> str:
        now = datetime.now(UTC)
        keep: list[dict[str, Any]] = []
        deleted = 0
        for row in self.rows:
            current = any(
                m["key_id"] == row["key_id"]
                and m["thread_id"] == row["thread_id"]
                and m["distilled_row_state"] == row["updated_at"]
                for m in self.markers
            )
            leased = any(
                m["key_id"] == row["key_id"]
                and m["thread_id"] == row["thread_id"]
                and m["lease_until"] is not None
                and m["lease_until"] > now
                for m in self.markers
            )
            if row["updated_at"] < cutoff and not current and not leased:
                deleted += 1
            else:
                keep.append(row)
        self.rows = keep
        return f"DELETE {deleted}"


def _fake_settings(**overrides: Any) -> SimpleNamespace:
    """Stand-in Settings: only the knobs this test drives are non-zero."""
    base: dict[str, Any] = {
        "embedding_cache_ttl_s": 0,
        "tool_compress_store_ttl_s": 0,
        "tool_promote_ttl_s": 0,
        "tool_prefix_freeze_ttl_s": 0,
        "tool_approval_retention_days": 0,
        "judge_verdict_retention_days": 0,
        "trace_payload_retention_days": 0,
        "retention_trace_days": 0,
        "retention_conversation_days": 0,
        "retention_stickiness_days": 0,
        "retention_canonical_days": 0,
        "retention_canonical_undistilled_days": 7,
        "retention_agent_eval_days": 0,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


async def _sweep(monkeypatch: pytest.MonkeyPatch, db: CanonicalFakeDB, **overrides: Any) -> None:
    async def _noop() -> None:
        return None

    monkeypatch.setattr(housekeeping, "settings", _fake_settings(**overrides))
    monkeypatch.setattr(housekeeping, "db", db)
    monkeypatch.setattr(housekeeping.response_cache, "purge_expired", _noop)
    monkeypatch.setattr(housekeeping, "_last_canonical_prune", None)
    await housekeeping._sweep_once()


def _info(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]


# ---------------------------------------------------------------------------
# 1. undistilled age-out: the core contract
# ---------------------------------------------------------------------------


def test_old_undistilled_row_is_aged_out(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    db = CanonicalFakeDB(rows=[_row("k1", "old-undistilled", 8), _row("k1", "fresh-undistilled", 1)])
    with caplog.at_level(logging.INFO, logger=LOG):
        asyncio.run(_sweep(monkeypatch, db, retention_canonical_undistilled_days=7))

    assert [r["thread_id"] for r in db.rows] == ["fresh-undistilled"]
    assert any("pruned 1 undistilled canonical row(s) (>7d)" in m for m in _info(caplog))
    assert db.markers == [], "no markers existed; the orphan GC is a no-op"


def test_old_distilled_row_survives_undistilled_prune_and_dies_at_distilled_prune(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two prunes are independent: current-state marked rows belong to
    retention_canonical_days (distilled-only), never to the 7d age-out."""
    old = _ago(40)
    row = {**_row("k1", "old-distilled", 40), "updated_at": old}
    marker = _marker("k1", "old-distilled", state=old, distilled_age_days=40)

    db = CanonicalFakeDB(rows=[dict(row)], markers=[marker])
    asyncio.run(_sweep(monkeypatch, db, retention_canonical_days=0, retention_canonical_undistilled_days=7))
    assert [r["thread_id"] for r in db.rows] == ["old-distilled"], (
        "a current-state marked row must NEVER be deleted by the undistilled age-out"
    )

    db2 = CanonicalFakeDB(rows=[dict(row)], markers=[marker])
    asyncio.run(_sweep(monkeypatch, db2, retention_canonical_days=30, retention_canonical_undistilled_days=7))
    assert db2.rows == [], "the untouched distilled-only prune still reclaims it after 30d"


def test_stale_marker_counts_as_undistilled_and_is_garbage_collected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A marker whose state snapshot != the row's current updated_at proves
    nothing about the current transcript: undistilled, aged out, marker GC'd."""
    row = _row("k1", "stale", 10)
    stale = _marker("k1", "stale", state=_ago(20), distilled_age_days=20)
    db = CanonicalFakeDB(rows=[row], markers=[stale])
    asyncio.run(_sweep(monkeypatch, db, retention_canonical_undistilled_days=7))

    assert db.rows == []
    assert db.markers == [], "orphan marker must be GC'd (no FK cascade exists)"


def test_gate_skipped_and_short_marked_rows_age_out_after_7d(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate-skip sentinel ('epoch') and the <4-marked state=now() marker are
    NOT current-state proofs: old rows are bounded by the undistilled age-out.
    (The short-row marker is an intentional mismatch per the backlog-recovery
    contract in tests/test_distiller.py::test_empty_transcript_guard_*.)"""
    db = CanonicalFakeDB(
        rows=[_row("k1", "gate-skipped", 9), _row("k1", "short-marked", 9)],
        markers=[
            _marker("k1", "gate-skipped", state="epoch", gate_failed_at=_ago(0.01)),
            _marker("k1", "short-marked", state=_ago(0.5), distilled_age_days=0.5),
        ],
    )
    asyncio.run(_sweep(monkeypatch, db, retention_canonical_undistilled_days=7))

    assert db.rows == []
    assert db.markers == []


def test_fresh_stale_marker_row_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    db = CanonicalFakeDB(
        rows=[_row("k1", "fresh", 1)],
        markers=[_marker("k1", "fresh", state=_ago(5), distilled_age_days=5)],
    )
    asyncio.run(_sweep(monkeypatch, db, retention_canonical_undistilled_days=7))
    assert [r["thread_id"] for r in db.rows] == ["fresh"]
    assert not any("DELETE FROM canonical_distills" in s for s in db.sqls), "no GC without a reclaim"


def test_live_lease_protects_a_row_being_distilled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A claimed row carries distilled_row_state='-infinity' + lease_until:
    the age-out must not delete it while a pod is distilling it right now."""
    row = _row("k1", "leased", 10)
    leased = _marker(
        "k1",
        "leased",
        state="-infinity",
        lease_until=datetime.now(UTC) + timedelta(minutes=10),
    )
    db = CanonicalFakeDB(rows=[row], markers=[leased])
    asyncio.run(_sweep(monkeypatch, db, retention_canonical_undistilled_days=7))
    assert [r["thread_id"] for r in db.rows] == ["leased"]

    # Lease lapsed (crashed holder): the next tick collects the row.
    db2 = CanonicalFakeDB(rows=[row], markers=[{**leased, "lease_until": _ago(0.01)}])
    asyncio.run(_sweep(monkeypatch, db2, retention_canonical_undistilled_days=7))
    assert db2.rows == []


def test_zero_undistilled_days_disables_the_age_out(monkeypatch: pytest.MonkeyPatch) -> None:
    db = CanonicalFakeDB(
        rows=[_row("k1", "old-undistilled", 100)],
        markers=[_marker("k1", "old-stale", state=_ago(1), distilled_age_days=1)],
    )
    asyncio.run(_sweep(monkeypatch, db, retention_canonical_days=0, retention_canonical_undistilled_days=0))
    assert not any("DELETE FROM canonical_conversations" in s for s in db.sqls)
    assert [r["thread_id"] for r in db.rows] == ["old-undistilled"]


def test_prunes_are_independent_in_both_directions(monkeypatch: pytest.MonkeyPatch) -> None:
    old = _ago(40)
    rows = [{**_row("k1", "old-distilled", 40), "updated_at": old}, _row("k1", "old-undistilled", 100)]
    markers = [_marker("k1", "old-distilled", state=old, distilled_age_days=40)]

    # undistilled OFF, distilled ON: only the distilled row is deleted.
    db = CanonicalFakeDB(rows=rows, markers=markers)
    asyncio.run(_sweep(monkeypatch, db, retention_canonical_days=30, retention_canonical_undistilled_days=0))
    assert [r["thread_id"] for r in db.rows] == ["old-undistilled"]
    # No undistilled canonical-row DELETE: the only NOT EXISTS statement is the
    # orphan-marker GC, which the distilled-only reclaim triggers (review 2 P2-1).
    assert not any("DELETE FROM canonical_conversations" in s and "NOT EXISTS (" in s for s in db.sqls), (
        "undistilled canonical-row prune must be entirely off"
    )
    assert db.markers == [], "the marker orphaned by the distilled-only prune is GC'd"

    # undistilled ON, distilled OFF: only the undistilled row is deleted.
    db2 = CanonicalFakeDB(rows=rows, markers=markers)
    asyncio.run(_sweep(monkeypatch, db2, retention_canonical_days=0, retention_canonical_undistilled_days=7))
    assert [r["thread_id"] for r in db2.rows] == ["old-distilled"]


def test_orphan_gc_collects_markers_from_any_deleted_row(monkeypatch: pytest.MonkeyPatch) -> None:
    db = CanonicalFakeDB(
        rows=[_row("k1", "old-undistilled", 10)],
        markers=[
            _marker("k1", "old-undistilled", state=_ago(20), distilled_age_days=20),
            _marker("k1", "orphan", state=_ago(50), distilled_age_days=50),
        ],
    )
    asyncio.run(_sweep(monkeypatch, db, retention_canonical_undistilled_days=7))
    assert db.rows == []
    assert db.markers == [], "both the deleted row's marker and the pre-existing orphan are GC'd"


def test_undistilled_prune_is_throttled_once_per_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both canonical prunes share the hourly throttle: two immediate ticks
    issue ONE undistilled DELETE."""
    fake = CanonicalFakeDB(rows=[_row("k1", "old", 10)])
    monkeypatch.setattr(housekeeping, "settings", _fake_settings(retention_canonical_undistilled_days=7))
    monkeypatch.setattr(housekeeping, "db", fake)
    monkeypatch.setattr(housekeeping, "_last_canonical_prune", None)

    asyncio.run(housekeeping._prune_canonical_store())
    asyncio.run(housekeeping._prune_canonical_store())
    assert len([s for s in fake.sqls if "DELETE FROM canonical_conversations" in s]) == 1


def test_undistilled_prune_fault_is_swallowed_and_distilled_still_runs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    old = _ago(40)
    db = CanonicalFakeDB(
        rows=[{**_row("k1", "old-distilled", 40), "updated_at": old}, _row("k1", "old-undistilled", 10)],
        markers=[_marker("k1", "old-distilled", state=old, distilled_age_days=40)],
        fail_on=("AND NOT EXISTS (",),
    )
    with caplog.at_level(logging.WARNING, logger=LOG):
        asyncio.run(_sweep(monkeypatch, db, retention_canonical_days=30, retention_canonical_undistilled_days=7))

    assert [r["thread_id"] for r in db.rows] == ["old-undistilled"], (
        "the distilled prune must still run when the undistilled one faults"
    )
    assert any("undistilled prune skipped" in r.getMessage() for r in caplog.records)


def test_undistilled_prune_defaults_fourteen_days() -> None:
    # Raised 7 -> 14 on 2026-12-21 (audit P1-5/Z6): never-distilled rows get
    # two weeks by default; 0 is the explicit keep-forever opt-out.
    assert housekeeping.DEFAULT_CANONICAL_UNDISTILLED_RETENTION_DAYS == 14
    assert Settings().retention_canonical_undistilled_days == 14


# ---------------------------------------------------------------------------
# 2. agent_eval_verdicts prune (+ no hash-chained audit table is pruned)
# ---------------------------------------------------------------------------


def test_agent_eval_verdicts_are_pruned_by_ts(monkeypatch: pytest.MonkeyPatch) -> None:
    db = CanonicalFakeDB(verdicts=[{"id": "stale", "ts": _ago(40)}, {"id": "fresh", "ts": _ago(5)}])
    asyncio.run(_sweep(monkeypatch, db, retention_agent_eval_days=30, retention_canonical_undistilled_days=0))
    assert [v["id"] for v in db.verdicts] == ["fresh"]
    stmt = next((sql, args) for sql, args in db.executed if "agent_eval_verdicts" in sql)
    assert "ts < now() - make_interval(days => $1)" in stmt[0]
    assert stmt[1] == (30,)


def test_agent_eval_zero_days_keeps_forever(monkeypatch: pytest.MonkeyPatch) -> None:
    # Bounded by default since 2026-12-21 (30 days); explicit 0 is the opt-out.
    assert Settings().retention_agent_eval_days == 30
    db = CanonicalFakeDB(verdicts=[{"id": "old", "ts": _ago(999)}])
    asyncio.run(_sweep(monkeypatch, db, retention_agent_eval_days=0, retention_canonical_undistilled_days=0))
    assert not any("agent_eval_verdicts" in s for s in db.sqls)
    assert [v["id"] for v in db.verdicts] == ["old"]


def test_hash_chained_audit_tables_are_never_pruned(monkeypatch: pytest.MonkeyPatch) -> None:
    """admin_audit AND mcp_call_audit are both hash-chained + anchor-verified
    (core/chain_audit.py); an age delete would make the chain walk fail from
    the first surviving row. Neither may appear in any sweep statement."""
    db = CanonicalFakeDB(rows=[_row("k1", "old", 10)])
    asyncio.run(_sweep(monkeypatch, db, retention_agent_eval_days=30, retention_canonical_undistilled_days=7))
    joined = "\n".join(db.sqls)
    assert "admin_audit" not in joined
    assert "mcp_call_audit" not in joined


# ---------------------------------------------------------------------------
# 3. skip visibility: metric + the canonical FLOORED backoff (audit A-1 mirror)
# ---------------------------------------------------------------------------


def test_distill_skips_counter_is_exported_with_path_and_reason() -> None:
    import inspect

    from prometheus_client import REGISTRY

    src = inspect.getsource(metrics.observe_distill_skip)
    assert "DISTILL_SKIPS.labels(path=path, reason=reason).inc()" in src
    # prometheus_client strips the _total suffix on the Counter object and
    # re-adds it on exposition: the SAMPLE name is the contract dashboards see.
    assert metrics.DISTILL_SKIPS._labelnames == ("path", "reason")  # type: ignore[attr-defined]
    before = REGISTRY.get_sample_value("gateway_distill_skips_total", {"path": "canonical", "reason": "probe"}) or 0.0
    metrics.observe_distill_skip("canonical", "probe")
    after = REGISTRY.get_sample_value("gateway_distill_skips_total", {"path": "canonical", "reason": "probe"})
    assert after == before + 1.0
    # WRITES semantics/labels are unchanged (dashboards/alerts depend on them).
    assert metrics.DISTILL_WRITES._labelnames == ("path", "outcome")  # type: ignore[attr-defined]


class _FakeKey:
    id = uuid.uuid4()
    user_id = uuid.uuid4()


def _row4(thread_id: str = "tid-floored") -> dict[str, Any]:
    body = "explain the ledger please " * 8
    return {
        "key_id": _FakeKey.id,
        "thread_id": thread_id,
        "messages": [
            {"role": "user", "content": body},
            {"role": "assistant", "content": body},
            {"role": "user", "content": body},
            {"role": "assistant", "content": body},
        ],
        "updated_at": "2026-12-01T00:00:00Z",
        "gate_failed_at": None,
        "distilled_content_hash": None,
    }


def _install_canonical(
    monkeypatch: pytest.MonkeyPatch,
    *,
    verdict: str | None = None,
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[str, str]]]:
    """Bind the canonical engine collaborators; return (marked, skipped, observed)."""
    import pcai_llm.api.routes_distill as rd
    from pcai_llm.core import distill_schedule as ds
    from pcai_llm.core import keys as keys_mod
    from pcai_llm.core import memory_write as mw

    marked: list[tuple[Any, ...]] = []
    skipped: list[tuple[Any, ...]] = []
    observed: list[tuple[str, str]] = []

    async def fake_mark(kid: Any, tid: str, row_state: Any = None, content_hash: str = "") -> None:
        marked.append((kid, tid, row_state))

    async def fake_gate_skip(kid: Any, tid: str) -> None:
        skipped.append((kid, tid))

    async def fake_attached(key: Any, request_id: str) -> bool:
        return True

    async def fake_load(kid: Any) -> Any:
        return _FakeKey()

    async def fake_map_reduce(transcript: str, llm_once: Any, **kw: Any) -> str:
        return "## What we did\nshort"

    def fake_llm(key: Any, request_id: str) -> Any:
        async def llm_once(system: str, user: str, max_tokens: int) -> str:
            return "x"

        return llm_once

    async def fake_mcp(key: Any) -> Any:
        async def mcp_call(args: dict[str, Any]) -> tuple[bool, str]:
            return True, "stored"

        return mcp_call

    async def fake_search(key: Any) -> Any:
        return None

    async def fake_write(*a: Any, **kw: Any) -> tuple[bool, str]:
        out = kw.get("verdict_out")
        if out is not None:
            out.append(verdict or mw.VERDICT_FLOORED)
        return False, "fake verdict"

    async def fake_max_tokens() -> int:
        return 1024

    monkeypatch.setattr(ds, "mark_canonical_distilled", fake_mark)
    monkeypatch.setattr(ds, "mark_canonical_gate_skip", fake_gate_skip)
    monkeypatch.setattr(keys_mod, "load_key_record", fake_load)
    monkeypatch.setattr(rd, "memory_attached", fake_attached)
    monkeypatch.setattr(rd, "run_map_reduce", fake_map_reduce)
    monkeypatch.setattr(rd, "_llm_once_for", fake_llm)
    monkeypatch.setattr(rd, "_mcp_call_for", fake_mcp)
    monkeypatch.setattr(rd, "_mcp_search_for", fake_search)
    monkeypatch.setattr(rd.distiller_config, "max_tokens", fake_max_tokens)
    monkeypatch.setattr(mw, "write_memory", fake_write)
    monkeypatch.setattr(metrics, "observe_distill_skip", lambda path, reason: observed.append((path, reason)))
    return marked, skipped, observed


def test_canonical_floored_verdict_backs_off_and_never_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Audit A-1 mirror: the canonical path had NO floored branch, so a stub
    summary was left due with no backoff and re-spent the whole map-reduce
    every 60s sweep. It must mark_canonical_gate_skip (stay due, not marked
    distilled) and count reason=floored."""
    import pcai_llm.api.routes_distill as rd

    marked, skipped, observed = _install_canonical(monkeypatch)
    wrote = asyncio.run(rd.distill_due_canonical(_row4()))

    assert wrote is False, "nothing was written, so the sweep's write counter stays honest"
    assert marked == [], "a floored body must NEVER be marked distilled"
    assert skipped == [(_FakeKey.id, "tid-floored")], "the row backs off via the gate-skip marker"
    assert observed == [("canonical", "floored")]


def test_canonical_suppressed_verdict_marks_and_counts_suppressed(monkeypatch: pytest.MonkeyPatch) -> None:
    import pcai_llm.api.routes_distill as rd
    from pcai_llm.core import memory_write as mw

    marked, skipped, observed = _install_canonical(monkeypatch, verdict=mw.VERDICT_SUPPRESSED)
    row = _row4("tid-dup")
    wrote = asyncio.run(rd.distill_due_canonical(row))

    assert wrote is False
    assert marked == [(_FakeKey.id, "tid-dup", "2026-12-01T00:00:00Z")]
    assert skipped == []
    assert observed == [("canonical", "suppressed")]


def test_canonical_short_row_marks_and_counts_short(monkeypatch: pytest.MonkeyPatch) -> None:
    import pcai_llm.api.routes_distill as rd
    from pcai_llm.core import distill_schedule as ds

    marked: list[str] = []
    observed: list[tuple[str, str]] = []

    async def fake_mark(kid: Any, tid: str, row_state: Any = None, content_hash: str = "") -> None:
        marked.append(tid)

    monkeypatch.setattr(ds, "mark_canonical_distilled", fake_mark)
    monkeypatch.setattr(metrics, "observe_distill_skip", lambda path, reason: observed.append((path, reason)))
    row = {
        "key_id": _FakeKey.id,
        "thread_id": "tid-short",
        "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
    }
    wrote = asyncio.run(rd.distill_due_canonical(row))
    assert wrote is False
    assert marked == ["tid-short"]
    assert observed == [("canonical", "short")]


def test_canonical_gate_skip_counts_gate_not_attached(monkeypatch: pytest.MonkeyPatch) -> None:
    import pcai_llm.api.routes_distill as rd
    from pcai_llm.core import distill_schedule as ds
    from pcai_llm.core import keys as keys_mod

    skipped: list[str] = []
    observed: list[tuple[str, str]] = []

    async def fake_gate_skip(kid: Any, tid: str) -> None:
        skipped.append(tid)

    async def fake_attached(key: Any, request_id: str) -> bool:
        return False

    async def fake_load(kid: Any) -> Any:
        return _FakeKey()

    monkeypatch.setattr(ds, "mark_canonical_gate_skip", fake_gate_skip)
    monkeypatch.setattr(keys_mod, "load_key_record", fake_load)
    monkeypatch.setattr(rd, "memory_attached", fake_attached)
    monkeypatch.setattr(metrics, "observe_distill_skip", lambda path, reason: observed.append((path, reason)))
    wrote = asyncio.run(rd.distill_due_canonical(_row4("tid-unattached")))
    assert wrote is False
    assert skipped == ["tid-unattached"]
    assert observed == [("canonical", "gate_not_attached")]
