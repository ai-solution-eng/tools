"""Audit 2026-12-21 zone z9 (money + pin) — BUD-10 window-straddle release,
the two cache soft caps, and the thread-safe tool_pin write bridge.

WHAT THIS PINS
  1. BUD-10 (budgets.release_admission_charge, P3): the refund goes to the
     minute window the charge ACTUALLY landed in (recorded on the admission-
     charge record at check_rate_limit admission), NOT the window current at
     release time — an admission at :59.9 whose concurrency refusal lands at
     :00.1 used to refund (and under-count) the NEW minute's row and leave
     the old charge behind. Records without a window (no request_id, a
     displaced tombstone, the legacy record shape) keep the legacy
     release-against-current-window path; the zero-charge tombstone clamp in
     _claim_refund is untouched.
  2. Soft caps (P3 perf): keys.authenticate's auth cache and
     cascade.profile_order_for_key's profile-order cache pruned only EXPIRED
     entries before inserting, so a burst of fresh distinct keys could grow
     past _AUTH_CACHE_MAX / _ORDER_CACHE_MAX. The cap is now enforced by
     evicting the oldest-inserted survivor (insertion-ordered dicts, shared
     TTL). TTL, generation counters and failures-never-cached are untouched.
  3. P2-3 enabler (tool_pin._DbPinBackend._write): Z1/Z4/Z5 move the pin
     gates to asyncio.to_thread; observe() then runs in a WORKER thread, where
     get_running_loop() fails and the pre-fix code DROPPED every write. Writes
     now schedule on the captured gateway main loop via call_soon_threadsafe
     and bridge a concurrent.futures.Future, so _persist_save's confirmation
     still reaches _confirm_save; the loop-bound path is byte-identical; no
     loop at all (or a closed main loop) drops safely.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from pcai_llm.config import settings
from pcai_llm.core import budgets as budgets_mod
from pcai_llm.core import cascade as cascade_mod
from pcai_llm.core import keys, tool_pin

# 16 lowercase hex chars: what fingerprint() always produces.
FP = "abcdef0123456789"


@pytest.fixture(autouse=True)
def _clean_module_state():
    """Every module touched here keeps process-global state; isolate both ways."""
    budgets_mod._admission_charges.clear()
    budgets_mod._displaced_charges.clear()
    budgets_mod._predict_charges.clear()
    budgets_mod._predict_cache.clear()
    keys.invalidate_auth_cache()
    cascade_mod.invalidate_profile_order_cache()
    tool_pin._MAIN_LOOP = None
    tool_pin._WRITE_TASKS.clear()
    yield
    budgets_mod._admission_charges.clear()
    budgets_mod._displaced_charges.clear()
    budgets_mod._predict_charges.clear()
    budgets_mod._predict_cache.clear()
    keys.invalidate_auth_cache()
    cascade_mod.invalidate_profile_order_cache()
    tool_pin._MAIN_LOOP = None
    tool_pin._WRITE_TASKS.clear()


# ---------------------------------------------------------------------------
# 1. BUD-10 — the release refunds the ADMISSION window, not the release window
# ---------------------------------------------------------------------------


class _FrozenClock:
    """datetime stand-in for the admission/release path.

    Only datetime.now() is exercised on the check_rate_limit ->
    release_admission_charge path (everything downstream works on the returned
    real datetime instances), so the shim replaces the clock and nothing else.
    """

    def __init__(self, clock: dict[str, datetime]) -> None:
        self._clock = clock

    def now(self, tz: Any = None) -> datetime:
        return self._clock["moment"]


class _WindowDB:
    """rate_windows seam: records the admission upsert AND the release UPDATE.

    Classification matches the real statements (test_audit_20261110_budgets.py
    uses the same substrings): the INSERT carries (key_id, window_start,
    charge) and the release UPDATE carries (key_id, window_start, tokens).
    """

    def __init__(self) -> None:
        self.inserts: list[tuple[datetime, int]] = []
        self.releases: list[tuple[datetime, int]] = []
        self._requests = 0
        self._tokens = 0

    async def fetchval(self, sql: str, *a: Any) -> Any:
        return None

    async def fetchrow(self, sql: str, *a: Any) -> Any:
        if "INSERT INTO rate_windows" in sql:
            self._requests += 1
            self._tokens += int(a[2])
            self.inserts.append((a[1], int(a[2])))
            return {"requests": self._requests, "tokens": self._tokens}
        return None

    async def fetch(self, sql: str, *a: Any) -> list[Any]:
        return []

    async def execute(self, sql: str, *a: Any) -> str:
        if "GREATEST(tokens - $3, 0)" in sql:
            self.releases.append((a[1], int(a[2])))
        return "OK"


MINUTE_12_00 = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
MINUTE_12_01 = datetime(2026, 12, 21, 12, 1, 0, tzinfo=UTC)


async def test_bud10_admission_records_the_minute_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admission charge lands on a record carrying the window it hit."""
    clock = {"moment": datetime(2026, 12, 21, 12, 0, 59, 900_000, tzinfo=UTC)}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _WindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_predict_cached", False)

    gate = await budgets_mod.check_rate_limit(
        uuid.uuid4(), rpm=0, tpm=100_000, est_tokens=1_000, request_id="r-bud10", model="m"
    )
    assert gate.ok
    assert fake.inserts == [(MINUTE_12_00, 1_000)]
    record = budgets_mod._admission_charges["r-bud10"]
    assert record.window_start == MINUTE_12_00, "the window must be recorded at admission"


async def test_bud10_release_refunds_the_admission_window_not_the_next_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """THE BUG: admission at :59.9, concurrency refusal released at :00.1.

    PRE-FIX (budgets.release_admission_charge recomputed _minute_window_start()
    at RELEASE time): the release decremented the NEW minute's row (12:01) —
    under-counting it — and left the 12:00 charge in place. The fix releases
    against the window RECORDED on the admission-charge record.
    """
    clock = {"moment": datetime(2026, 12, 21, 12, 0, 59, 900_000, tzinfo=UTC)}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _WindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_predict_cached", False)

    kid = uuid.uuid4()
    gate = await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=1_000, request_id="r-straddle", model="m"
    )
    assert gate.ok

    # The minute rolls over BEFORE the post-gate concurrency refusal releases.
    clock["moment"] = datetime(2026, 12, 21, 12, 1, 0, 100_000, tzinfo=UTC)
    await budgets_mod.release_admission_charge(kid, "m", 1_000, "r-straddle")

    assert fake.releases == [(MINUTE_12_00, 1_000)], (
        "the refund must hit the ADMISSION window (12:00), not the release-time ",
        "window (12:01) — pre-fix behaviour refunds 12:01 and under-counts it",
    )


async def test_bud10_release_without_record_keeps_legacy_current_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No admission record (never admitted / no request_id): current window.

    The legacy no-record path is UNCHANGED by BUD-10: the window is recomputed
    at release time and the charge falls back to predicted_charge (== est here
    with prediction off).
    """
    clock = {"moment": datetime(2026, 12, 21, 12, 1, 0, 100_000, tzinfo=UTC)}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _WindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_predict_cached", False)

    kid = uuid.uuid4()
    # A request_id that NEVER ran check_rate_limit.
    await budgets_mod.release_admission_charge(kid, "m", 1_000, "r-never-admitted")
    # And the empty-request_id legacy call shape.
    await budgets_mod.release_admission_charge(kid, "m", 500, "")

    assert fake.releases == [(MINUTE_12_01, 1_000), (MINUTE_12_01, 500)]


async def test_bud10_displaced_tombstone_keeps_legacy_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A displaced (hard-capped-out) record is NOT consulted by the release.

    release_admission_charge reads _admission_charges only; a tombstoned
    request falls into the no-record path — current window, recomputed charge.
    (The ZERO-charge clamp lives in _claim_refund, pinned below, untouched.)
    """
    clock = {"moment": datetime(2026, 12, 21, 12, 1, 0, 100_000, tzinfo=UTC)}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _WindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_predict_cached", False)

    budgets_mod._displaced_charges["r-gone"] = budgets_mod._AdmissionCharge(
        charge=0, refunded=0, expires_at=time.monotonic() + 1800.0
    )
    kid = uuid.uuid4()
    await budgets_mod.release_admission_charge(kid, "m", 800, "r-gone")

    assert fake.releases == [(MINUTE_12_01, 800)]


async def test_bud10_legacy_record_without_window_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Records built WITHOUT a window_start keep the legacy release path.

    _remember_admission_charge is called positionally by older call sites and
    tests (window_start defaults to None): the release must fall back to the
    current window while still using the RECORDED charge.
    """
    clock = {"moment": datetime(2026, 12, 21, 12, 1, 0, 100_000, tzinfo=UTC)}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _WindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_predict_cached", False)

    budgets_mod._remember_admission_charge("r-nowin", 700)  # legacy call shape
    assert budgets_mod._admission_charges["r-nowin"].window_start is None

    kid = uuid.uuid4()
    await budgets_mod.release_admission_charge(kid, "m", 999, "r-nowin")

    # Charge from the RECORD (700, not the est 999); window from release time.
    assert fake.releases == [(MINUTE_12_01, 700)]


def test_bud10_tombstone_claim_refund_still_clamped_to_zero() -> None:
    """The zero-charge/tombstone semantics of _claim_refund are untouched.

    A displaced LIVE record refunds 0 (conservative clamp); a legacy record
    without a window still bounds refunds by its charge.
    """
    budgets_mod._displaced_charges["r-gone"] = budgets_mod._AdmissionCharge(
        charge=0, refunded=0, expires_at=time.monotonic() + 1800.0
    )
    assert budgets_mod._claim_refund("r-gone", 5_000) == 0

    budgets_mod._remember_admission_charge("r-legacy", 700)
    assert budgets_mod._claim_refund("r-legacy", 5_000) == 700
    assert budgets_mod._admission_charges["r-legacy"].window_start is None


# ---------------------------------------------------------------------------
# 2. Soft caps — a burst of fresh distinct keys never exceeds the cache max
# ---------------------------------------------------------------------------


def _key_row(**over: Any) -> dict[str, Any]:
    """The authenticate() SELECT shape (same columns as tests/test_auth_cache.py)."""
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "name": "test-key",
        "key_prefix": "hllm-ABCD",
        "scopes": ["proxy", "mcp"],
        "allowed_models": [],
        "rate_limit_rpm": 60,
        "rate_limit_tpm": 100_000,
        "max_concurrent": 0,
        "expires_at": None,
        "revoked_at": None,
        "relay_default": False,
        "stream_pcai_events": True,
        "offpeak_fraction": None,
    }
    base.update(over)
    return base


class _AuthFakeDB:
    """authenticate() seam: a successful row for EVERY lookup (fresh keys)."""

    def __init__(self) -> None:
        self.fetches = 0

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.fetches += 1
        return _key_row()

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        return []

    async def execute(self, sql: str, *args: Any) -> str:
        return "OK"


async def test_auth_cache_burst_never_exceeds_max(monkeypatch: pytest.MonkeyPatch) -> None:
    """A burst of fresh DISTINCT keys must not grow the auth cache past the cap.

    PRE-FIX: prune dropped only EXPIRED entries, then inserted — a burst of
    fresh keys walked straight past _AUTH_CACHE_MAX. The cap is now enforced by
    evicting the oldest-inserted survivor (insertion order == expiry order at a
    shared TTL).
    """
    monkeypatch.setattr(settings, "auth_cache_ttl_s", 2.0)
    monkeypatch.setattr(keys, "_AUTH_CACHE_MAX", 4)
    fake = _AuthFakeDB()
    monkeypatch.setattr(keys, "db", fake)
    keys.invalidate_auth_cache()

    for i in range(12):
        rec = await keys.authenticate(f"fresh-key-{i}")
        assert rec is not None
        assert len(keys._auth_cache) <= 4, f"cap exceeded after inserting key {i}"
        assert len(keys._auth_cache_db) == len(keys._auth_cache), "the db-handle map must stay in sync"

    assert len(keys._auth_cache) == 4
    # Oldest-inserted evicted, newest kept (FIFO at a shared TTL).
    assert keys.hash_key("fresh-key-11") in keys._auth_cache
    assert keys.hash_key("fresh-key-0") not in keys._auth_cache


async def test_auth_cache_expired_pruning_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    """Expired entries are STILL pruned on the insert path (the cap fix keeps it)."""
    monkeypatch.setattr(settings, "auth_cache_ttl_s", 2.0)
    monkeypatch.setattr(keys, "_AUTH_CACHE_MAX", 3)
    fake = _AuthFakeDB()
    monkeypatch.setattr(keys, "db", fake)
    keys.invalidate_auth_cache()

    for i in range(3):
        await keys.authenticate(f"k{i}")
    assert len(keys._auth_cache) == 3

    # Age two entries past their stored expiry (the prune's own criterion).
    for h in list(keys._auth_cache)[:2]:
        _expiry, rec = keys._auth_cache[h]
        keys._auth_cache[h] = (time.monotonic() - 1.0, rec)

    await keys.authenticate("k-new")

    # Prune removed the 2 expired; the fresh survivor + the new entry remain.
    assert len(keys._auth_cache) == 2
    assert keys.hash_key("k0") not in keys._auth_cache
    assert keys.hash_key("k1") not in keys._auth_cache
    assert keys.hash_key("k2") in keys._auth_cache
    assert keys.hash_key("k-new") in keys._auth_cache


class _OrderFakeDB:
    """profile_order_for_key() seam: one canned ordering per lookup."""

    def __init__(self, order: list[str] | None = None) -> None:
        self.order = order if order is not None else ["chat-a", "chat-b"]
        self.fetches = 0

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.fetches += 1
        return {"model_order": list(self.order)}

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        return []

    async def execute(self, sql: str, *args: Any) -> str:
        return "OK"


async def test_order_cache_burst_never_exceeds_max(monkeypatch: pytest.MonkeyPatch) -> None:
    """The profile-order cache holds the cap under a fresh-distinct-key burst.

    Same P3 shape as the auth cache: prune-then-insert used to overshoot; the
    oldest-inserted survivor is now evicted until the cap holds.
    """
    monkeypatch.setattr(settings, "profile_order_cache_ttl_s", 30.0)
    monkeypatch.setattr(cascade_mod, "_ORDER_CACHE_MAX", 4)
    fake = _OrderFakeDB()
    monkeypatch.setattr(cascade_mod, "db", fake)
    cascade_mod.invalidate_profile_order_cache()

    for i in range(12):
        order = await cascade_mod.profile_order_for_key(uuid.uuid4())
        assert order == ["chat-a", "chat-b"]
        assert len(cascade_mod._order_cache) <= 4, f"cap exceeded after inserting key {i}"
        assert len(cascade_mod._order_cache_db) == len(cascade_mod._order_cache)

    assert len(cascade_mod._order_cache) == 4


async def test_order_cache_expired_pruning_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    """Expired orderings are STILL pruned on the insert path."""
    monkeypatch.setattr(settings, "profile_order_cache_ttl_s", 30.0)
    monkeypatch.setattr(cascade_mod, "_ORDER_CACHE_MAX", 3)
    fake = _OrderFakeDB()
    monkeypatch.setattr(cascade_mod, "db", fake)
    cascade_mod.invalidate_profile_order_cache()

    ids = [uuid.uuid4() for _ in range(3)]
    for kid in ids:
        await cascade_mod.profile_order_for_key(kid)
    assert len(cascade_mod._order_cache) == 3

    for k in ids[:2]:
        _expiry, order = cascade_mod._order_cache[k]
        cascade_mod._order_cache[k] = (time.monotonic() - 1.0, order)

    await cascade_mod.profile_order_for_key(uuid.uuid4())

    assert len(cascade_mod._order_cache) == 2
    assert ids[0] not in cascade_mod._order_cache
    assert ids[1] not in cascade_mod._order_cache
    assert ids[2] in cascade_mod._order_cache


# ---------------------------------------------------------------------------
# 3. P2-3 enabler — tool_pin writes from a WORKER thread reach the main loop
# ---------------------------------------------------------------------------


class _FakeExecDB:
    """tool_pin.db seam: records executed statements; resolves instantly."""

    def __init__(self, result: str = "UPDATE 1") -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.result = result

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, tuple(args)))
        return self.result


class _SlowBackend:
    """A PinBackend whose load() sleeps: the store's FIRST verdict pays it.

    save() hands back a concurrent.futures.Future the test resolves when it
    wants the FIRST_SEEN confirmed — exactly the handle shape the real DB
    backend bridges in.
    """

    def __init__(self, load_s: float = 0.2) -> None:
        self.load_s = load_s
        self.loads = 0
        self.saved: list[tuple[str, str, str]] = []
        self.futures: list[concurrent.futures.Future[str]] = []

    def load(self) -> list[tool_pin.PersistedPin]:
        self.loads += 1
        time.sleep(self.load_s)
        return []

    def save(self, server: str, tool: str, fingerprint: str) -> Any:
        self.saved.append((server, tool, fingerprint))
        fut: concurrent.futures.Future[str] = concurrent.futures.Future()
        self.futures.append(fut)
        return fut

    def touch(self, server: str, tool: str, fingerprint: str) -> None:
        pass

    def clear(self) -> None:
        pass


class _EmptyBackend:
    """A PinBackend with an empty table (load returns nothing)."""

    def load(self) -> list[tool_pin.PersistedPin]:
        return []

    def save(self, server: str, tool: str, fingerprint: str) -> None:
        return None

    def touch(self, server: str, tool: str, fingerprint: str) -> None:
        pass

    def clear(self) -> None:
        pass


async def _drain_write_tasks(timeout_s: float = 5.0) -> None:
    """Wait until every scheduled write task has left _WRITE_TASKS."""
    deadline = time.monotonic() + timeout_s
    while tool_pin._WRITE_TASKS and time.monotonic() < deadline:
        await asyncio.sleep(0.01)


async def test_observe_from_worker_thread_keeps_loop_alive_and_confirms_save() -> None:
    """observe() in asyncio.to_thread: the loop keeps ticking AND the save is confirmed.

    The Z1/Z4/Z5 move puts the relay's pin gates behind asyncio.to_thread; the
    worker thread must NOT block the event loop during the (slow) load, and the
    FIRST_SEEN durable write must still be scheduled and confirmed.
    """
    backend = _SlowBackend(load_s=0.2)
    store = tool_pin.PinStore(backend=backend)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.02)
            ticks += 1

    tick_task = asyncio.create_task(ticker())
    try:
        verdict = await asyncio.to_thread(store.observe, "srv", "tool", FP)
        ticks_during = ticks
    finally:
        tick_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await tick_task

    assert verdict.verdict == tool_pin.FIRST_SEEN
    assert backend.loads == 1
    assert ticks_during >= 3, f"event loop was starved during the load (only {ticks_during} ticks)"
    assert backend.saved == [("srv", "tool", FP)]
    # The save is UNCONFIRMED until the durable write lands...
    assert ("srv", "tool") in store._unconfirmed
    # ...and confirming the future confirms the save (add_done_callback path).
    backend.futures[0].set_result("INSERT 0 1")
    assert ("srv", "tool") not in store._unconfirmed


async def test_db_write_on_loop_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop-bound path is byte-identical: create_task on THIS loop.

    Returns an asyncio.Task tracked in _WRITE_TASKS; drained by _write_done.
    """
    fake = _FakeExecDB()
    monkeypatch.setattr(tool_pin, "db", fake)

    task = tool_pin._DbPinBackend._write("UPDATE t SET x = 1 WHERE id = $1", 7)
    assert isinstance(task, asyncio.Task)
    assert task in tool_pin._WRITE_TASKS
    assert await asyncio.wait_for(task, 5) == "UPDATE 1"
    assert fake.executed == [("UPDATE t SET x = 1 WHERE id = $1", (7,))]
    await _drain_write_tasks()
    assert not tool_pin._WRITE_TASKS


async def test_db_write_from_worker_thread_schedules_on_captured_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """THE FIX: a worker-thread write schedules on the captured MAIN loop.

    PRE-FIX this path DROPPED the write ("no running event loop"): with the
    gateway loop captured, _write bridges it there via call_soon_threadsafe
    and returns a concurrent.futures.Future resolving with the task's result.
    """
    fake = _FakeExecDB()
    monkeypatch.setattr(tool_pin, "db", fake)
    main = asyncio.get_running_loop()
    tool_pin._capture_main_loop()
    assert tool_pin._MAIN_LOOP is main

    fut = await asyncio.to_thread(tool_pin._DbPinBackend._write, "UPDATE t SET x = 1 WHERE id = $1", 7)
    assert isinstance(fut, concurrent.futures.Future)
    result = await asyncio.wait_for(asyncio.wrap_future(fut), 5)
    assert result == "UPDATE 1", "the bridged future must resolve with the task result"
    assert fake.executed == [("UPDATE t SET x = 1 WHERE id = $1", (7,))]
    # The task was tracked on the LOOP thread and drained after completion.
    await _drain_write_tasks()
    assert not tool_pin._WRITE_TASKS


async def test_db_write_from_worker_thread_drops_without_captured_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No running loop AND nothing captured: the documented in-memory drop."""
    fake = _FakeExecDB()
    monkeypatch.setattr(tool_pin, "db", fake)
    assert tool_pin._MAIN_LOOP is None

    out = await asyncio.to_thread(tool_pin._DbPinBackend._write, "UPDATE t SET x = 1")
    # CV2 P2-1: a DROPPED write is reported as a resolved-FAILED future (never None),
    # so _persist_save leaves FIRST_SEEN unconfirmed instead of confirming a drop.
    assert out is not None and out.done() and isinstance(out.exception(), RuntimeError)
    assert fake.executed == []


async def test_db_write_from_worker_thread_drops_closed_main_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A captured-but-CLOSED loop is refused safely (no raise into the caller)."""
    fake = _FakeExecDB()
    monkeypatch.setattr(tool_pin, "db", fake)
    dead = asyncio.new_event_loop()
    tool_pin._MAIN_LOOP = dead
    dead.close()

    out = await asyncio.to_thread(tool_pin._DbPinBackend._write, "UPDATE t SET x = 1")
    assert out is not None and out.done() and isinstance(out.exception(), RuntimeError)
    assert fake.executed == []


async def test_observe_worker_thread_db_backend_confirms_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """END TO END: to_thread(observe) through the REAL _DbPinBackend.

    The store is pre-loaded (no asyncpg connect in tests) and the pool seam is
    a fake; the FIRST_SEEN save must schedule on the captured gateway loop,
    execute there, and confirm the save through the bridged future — the exact
    production path Z1/Z4/Z5's asyncio.to_thread move will exercise.
    """
    fake = _FakeExecDB(result="INSERT 0 1")
    monkeypatch.setattr(tool_pin, "db", fake)
    # The load reads the (empty) table without a connection: patched at the class.
    monkeypatch.setattr(tool_pin._DbPinBackend, "load", lambda self: [])
    tool_pin._capture_main_loop()

    store = tool_pin.PinStore(backend=tool_pin._DbPinBackend())
    store._loaded = True
    store._persist_ok = True

    verdict = await asyncio.to_thread(store.observe, "srv", "tool", FP)
    assert verdict.verdict == tool_pin.FIRST_SEEN
    # NOTE: the fake pool is instantaneous, so by the time observe() returns the
    # save may ALREADY be scheduled, executed and confirmed — the UNCONFIRMED
    # window is raced by design (the deterministic unconfirmed->confirmed
    # transition is pinned by test_observe_from_worker_thread_keeps_loop_alive_
    # and_confirms_save, where the test controls when the future resolves).
    # What must hold here is the CONTRACT: the write was scheduled on the
    # captured loop, executed there, and the save ends up confirmed.

    deadline = time.monotonic() + 5.0
    while not fake.executed and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert fake.executed == [(tool_pin._SAVE_SQL, ("srv", "tool", FP))], (
        "the worker-thread FIRST_SEEN save must be scheduled on the captured gateway loop, not dropped"
    )

    # The bridged future resolved -> _persist_save's callback confirmed the save.
    deadline = time.monotonic() + 5.0
    while ("srv", "tool") in store._unconfirmed and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert ("srv", "tool") not in store._unconfirmed
    await _drain_write_tasks()
    assert not tool_pin._WRITE_TASKS


async def test_awarm_captures_main_loop() -> None:
    """awarm() (awaited on the gateway loop at boot) captures the main loop.

    Capture also happens on the already-loaded early return, so re-arming
    keeps the worker-thread write target fresh.
    """
    tool_pin._MAIN_LOOP = None
    store = tool_pin.PinStore(backend=_EmptyBackend())
    await store.awarm()
    assert tool_pin._MAIN_LOOP is asyncio.get_running_loop()

    tool_pin._MAIN_LOOP = None
    await store.awarm()  # already loaded: early return STILL re-captures
    assert tool_pin._MAIN_LOOP is asyncio.get_running_loop()
