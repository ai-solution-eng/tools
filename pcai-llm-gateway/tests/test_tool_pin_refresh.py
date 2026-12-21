"""Cross-replica pin re-approval: the refusal-path re-read of the durable record.

WHY: tool-definition pins are durable and the admin panel / CLI clear the DB row
from one process. A sibling gateway replica still holds the retired digest in
process memory. Before issuing a refusal the store now re-reads the durable
approval record (rate-limited, full-table reconcile), so an operator clear served
by another replica is honoured without a restart. These tests pin:

  * a clear seen by a second store -> FIRST_SEEN and the new digest is saved;
  * the table still holding the approved old digest -> CHANGED stays CHANGED
    (a rewritten definition cannot approve itself);
  * the table already holding the current digest -> MATCH (adopted);
  * clear-all -> one re-read drops every retired pin;
  * refresh fault / degraded store / no backend -> fail-safe refusal;
  * rate limit: a burst of changed tools pays one re-read;
  * recheck() for the vanished / cold-cache / no-verdict refusal paths;
  * forget/forget_all/live_pins/durable/persistence_ok introspection;
  * a pending or failed FIRST_SEEN save is UNCONFIRMED and is never mistaken
    for an operator clear by a concurrent refresh (the self-approval race).
"""

from __future__ import annotations

import logging
import time
from typing import Any

import pytest

from pcai_llm.config import settings
from pcai_llm.core import tool_pin, toolrelay

APPROVED = "0123456789abcdef"
REWRITTEN = "fedcba9876543210"
OTHER = "aaaaaaaaaaaaaaaa"


class FakePinTable:
    """The tool_pins table, in memory, implementing the PinBackend protocol."""

    def __init__(self, *, fail_load: bool = False) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.fail_load = fail_load
        self.loads = 0
        self.saves: list[tuple[str, str, str]] = []
        self.touches: list[tuple[str, str, str]] = []
        self.clears = 0

    def seed(self, server: str, tool: str, fingerprint: str, *, age_s: float = 0.0) -> None:
        first_seen = time.time() - age_s
        self.rows[(server, tool)] = {
            "fingerprint": fingerprint,
            "first_seen": first_seen,
            "last_seen": first_seen,
        }

    def load(self) -> list[tool_pin.PersistedPin]:
        self.loads += 1
        if self.fail_load:
            raise RuntimeError("db down")
        return [
            tool_pin.PersistedPin(
                server=server, tool=tool, fingerprint=row["fingerprint"], first_seen=row["first_seen"]
            )
            for (server, tool), row in self.rows.items()
        ]

    def save(self, server: str, tool: str, fingerprint: str) -> None:
        self.saves.append((server, tool, fingerprint))
        now = time.time()
        self.rows[(server, tool)] = {"fingerprint": fingerprint, "first_seen": now, "last_seen": now}

    def touch(self, server: str, tool: str, fingerprint: str) -> None:
        self.touches.append((server, tool, fingerprint))
        row = self.rows.get((server, tool))
        if row is not None and row["fingerprint"] == fingerprint:
            row["last_seen"] = time.time()

    def clear(self) -> None:
        self.clears += 1
        self.rows.clear()


@pytest.fixture(autouse=True)
def _isolate_module_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_pin, "_FAULT_LOGGED", set())
    monkeypatch.setattr(tool_pin, "_DB_BACKEND", None)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def _loaded_two_replicas(
    table: FakePinTable, fingerprint: str = APPROVED
) -> tuple[tool_pin.PinStore, tool_pin.PinStore]:
    """Two stores (``replicas``) that both loaded the same durable pin."""
    table.seed("logsearch", "search_logs", fingerprint)
    first = tool_pin.PinStore(backend=table)
    second = tool_pin.PinStore(backend=table)
    assert first.observe("logsearch", "search_logs", fingerprint).verdict == tool_pin.MATCH
    assert second.observe("logsearch", "search_logs", fingerprint).verdict == tool_pin.MATCH
    return first, second


# ---------------------------------------------------------------------------
# 1. the cross-replica clear (the whole point)
# ---------------------------------------------------------------------------


def test_a_clear_served_elsewhere_is_honoured_on_the_next_changed_observation() -> None:
    table = FakePinTable()
    _first, second = _loaded_two_replicas(table)
    # The operator's admin request / CLI deleted the durable row elsewhere.
    table.rows.clear()
    before = table.loads

    verdict = second.observe("logsearch", "search_logs", REWRITTEN)

    assert verdict.verdict == tool_pin.FIRST_SEEN
    assert verdict.previous == ""
    assert verdict.current == REWRITTEN
    assert table.loads == before + 1
    assert table.rows[("logsearch", "search_logs")]["fingerprint"] == REWRITTEN
    assert table.saves == [("logsearch", "search_logs", REWRITTEN)]
    assert second.observe("logsearch", "search_logs", REWRITTEN).verdict == tool_pin.MATCH


def test_a_still_approved_definition_stays_changed() -> None:
    """The DB still holding the approved digest re-confirms CHANGED: no self-approval."""
    table = FakePinTable()
    _first, second = _loaded_two_replicas(table)
    before = table.loads

    verdict = second.observe("logsearch", "search_logs", REWRITTEN)

    assert verdict.verdict == tool_pin.CHANGED
    assert verdict.previous == APPROVED
    assert verdict.current == REWRITTEN
    assert table.loads == before + 1
    assert table.saves == []
    assert table.rows[("logsearch", "search_logs")]["fingerprint"] == APPROVED


def test_a_durable_digest_already_moved_is_adopted_as_match() -> None:
    """Another replica recorded the new approval; this one adopts it on the re-read."""
    table = FakePinTable()
    _first, second = _loaded_two_replicas(table)
    table.rows[("logsearch", "search_logs")]["fingerprint"] = REWRITTEN

    verdict = second.observe("logsearch", "search_logs", REWRITTEN)

    assert verdict.verdict == tool_pin.MATCH
    assert verdict.previous == REWRITTEN
    assert table.saves == []
    assert second.pinned("logsearch", "search_logs") == REWRITTEN


def test_a_refresh_that_finds_another_approved_digest_reports_it_as_previous() -> None:
    """CHANGED against the DB's approval, not a stale in-memory digest."""
    table = FakePinTable()
    _first, second = _loaded_two_replicas(table)
    table.rows[("logsearch", "search_logs")]["fingerprint"] = OTHER

    verdict = second.observe("logsearch", "search_logs", REWRITTEN)

    assert verdict.verdict == tool_pin.CHANGED
    assert verdict.previous == OTHER
    assert second.pinned("logsearch", "search_logs") == OTHER


def test_clear_all_drops_every_retired_pin_in_one_refresh() -> None:
    table = FakePinTable()
    table.seed("a", "one", APPROVED)
    table.seed("b", "two", APPROVED)
    store = tool_pin.PinStore(backend=table)
    assert store.observe("a", "one", APPROVED).verdict == tool_pin.MATCH
    assert store.observe("b", "two", APPROVED).verdict == tool_pin.MATCH
    table.rows.clear()
    before = table.loads

    assert store.observe("a", "one", REWRITTEN).verdict == tool_pin.FIRST_SEEN
    assert table.loads == before + 1, "one changed tool pays the single re-read"
    assert table.rows[("a", "one")]["fingerprint"] == REWRITTEN
    # The SAME reconcile dropped b's retired pin too.
    assert store.live_pins() == {("a", "one"): REWRITTEN}

    # b's own observation is a memory miss inside the cooldown: offered as
    # FIRST_SEEN but NOT recorded/persisted yet (the read is retried after 2 s).
    assert store.observe("b", "two", REWRITTEN).verdict == tool_pin.FIRST_SEEN
    assert store.pinned("b", "two") == ""
    assert ("b", "two") not in table.rows

    store._last_refresh = 0.0  # cooldown elapsed; the durable read runs again
    assert store.observe("b", "two", REWRITTEN).verdict == tool_pin.FIRST_SEEN
    assert table.rows[("b", "two")]["fingerprint"] == REWRITTEN
    assert store.pinned("b", "two") == REWRITTEN


# ---------------------------------------------------------------------------
# 2. rate limit, faults, degraded mode
# ---------------------------------------------------------------------------


def test_a_burst_of_changed_tools_pays_one_re_read() -> None:
    table = FakePinTable()
    for tool in ("one", "two", "three"):
        table.seed("s", tool, APPROVED)
    store = tool_pin.PinStore(backend=table)
    for tool in ("one", "two", "three"):
        assert store.observe("s", tool, APPROVED).verdict == tool_pin.MATCH
    before = table.loads

    for tool in ("one", "two", "three"):
        assert store.observe("s", tool, REWRITTEN).verdict == tool_pin.CHANGED

    assert table.loads == before + 1
    assert table.saves == []


def test_a_refresh_fault_keeps_refusing_and_logs_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    table = FakePinTable()
    _first, second = _loaded_two_replicas(table)
    table.fail_load = True
    monkeypatch.setattr(tool_pin, "REFRESH_MIN_INTERVAL_S", 0.0)

    with caplog.at_level(logging.WARNING, logger="pcai_llm.core.tool_pin"):
        assert second.observe("logsearch", "search_logs", REWRITTEN).verdict == tool_pin.CHANGED
        assert second.observe("logsearch", "search_logs", REWRITTEN).verdict == tool_pin.CHANGED

    messages = _warnings(caplog)
    assert len(messages) == 1, messages
    assert "pin persistence refresh failed" in messages[0]
    assert table.saves == []
    assert table.rows[("logsearch", "search_logs")]["fingerprint"] == APPROVED


def test_a_degraded_store_never_refreshes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The boot load failed -> writes disabled -> a refusal re-read must not run."""
    table = FakePinTable()
    table.fail_load = True
    store = tool_pin.PinStore(backend=table)
    with caplog.at_level(logging.WARNING, logger="pcai_llm.core.tool_pin"):
        assert store.observe("logsearch", "search_logs", APPROVED).verdict == tool_pin.FIRST_SEEN
        loads_after_boot = table.loads
        assert store.observe("logsearch", "search_logs", REWRITTEN).verdict == tool_pin.CHANGED

    assert table.loads == loads_after_boot == 1
    assert list(table.saves) == []
    assert store.persistence_ok is False
    assert store.durable is True
    assert len(_warnings(caplog)) == 1, "only the boot-load fault is reported"


def test_an_in_memory_store_never_refreshes() -> None:
    """No backend (the unit-suite default): a change stays CHANGED as before."""
    store = tool_pin.PinStore()
    assert store.observe("s", "t", APPROVED).verdict == tool_pin.FIRST_SEEN
    assert store.observe("s", "t", REWRITTEN).verdict == tool_pin.CHANGED
    assert store.durable is False
    assert store.persistence_ok is False


# ---------------------------------------------------------------------------
# 3. recheck + operator helpers
# ---------------------------------------------------------------------------


def test_recheck_returns_empty_after_a_durable_clear_and_drops_memory() -> None:
    table = FakePinTable()
    store = tool_pin.PinStore(backend=table)
    table.seed("logsearch", "search_logs", APPROVED)
    assert store.recheck("logsearch", "search_logs") == APPROVED

    table.rows.clear()
    store._last_refresh = 0.0  # the operator clear can arrive at any time

    assert store.recheck("logsearch", "search_logs") == ""
    assert store.live_pins() == {}
    assert store.pinned_keys() == []


def test_recheck_keeps_the_approval_when_the_table_still_holds_it() -> None:
    table = FakePinTable()
    store = tool_pin.PinStore(backend=table)
    table.seed("logsearch", "search_logs", APPROVED)
    assert store.recheck("logsearch", "search_logs") == APPROVED
    assert store.recheck("logsearch", "search_logs") == APPROVED
    assert store.live_pins() == {("logsearch", "search_logs"): APPROVED}


def test_forget_and_forget_all_touch_memory_only() -> None:
    table = FakePinTable()
    store = tool_pin.PinStore(backend=table)
    table.seed("a", "one", APPROVED)
    table.seed("b", "two", APPROVED)
    assert store.live_pins() == {("a", "one"): APPROVED, ("b", "two"): APPROVED}

    assert store.forget("a", "one") is True
    assert store.forget("a", "one") is False
    assert store.live_pins() == {("b", "two"): APPROVED}
    assert table.rows and table.clears == 0, "forget is memory-only; the caller owns the DELETE"

    assert store.forget_all() == 1
    assert store.forget_all() == 0
    assert store.live_pins() == {}
    assert table.rows, "forget_all is memory-only too"


def test_durable_and_persistence_ok_reflect_the_store_state() -> None:
    table = FakePinTable()
    table.seed("s", "t", APPROVED)
    store = tool_pin.PinStore(backend=table)
    assert store.durable is True
    assert store.persistence_ok is True

    degraded = tool_pin.PinStore(backend=FakePinTable(fail_load=True))
    assert degraded.durable is True
    assert degraded.persistence_ok is False

    memory_only = tool_pin.PinStore()
    assert memory_only.durable is False
    assert memory_only.persistence_ok is False


# ---------------------------------------------------------------------------
# 4. the relay refusal gates honour a sibling replica's clear
# ---------------------------------------------------------------------------


def test_dispatch_gate_honours_a_clear_on_a_sibling_replica(monkeypatch: pytest.MonkeyPatch) -> None:
    table = FakePinTable()
    table.seed("logsearch", "search_logs", APPROVED)
    store = tool_pin.PinStore(backend=table)
    store.pinned_keys()  # load the approval
    monkeypatch.setattr(toolrelay, "_PIN_STORE", store)
    monkeypatch.setattr(settings, "tool_pin_mode", "block")
    monkeypatch.setattr(tool_pin, "REFRESH_MIN_INTERVAL_S", 0.0)

    # The vanished / no-verdict fallback refuses while the durable pin exists.
    assert toolrelay.pin_dispatch_refusal("logsearch", "search_logs", {}) is not None
    # A CHANGED verdict refuses while the durable pin still holds the old digest.
    changed = {("logsearch", "search_logs"): tool_pin.PinVerdict(tool_pin.CHANGED, APPROVED, REWRITTEN)}
    assert toolrelay.pin_dispatch_refusal("logsearch", "search_logs", changed) is not None

    table.rows.clear()  # operator clear served by another replica

    assert toolrelay.pin_dispatch_refusal("logsearch", "search_logs", {}) is None
    assert toolrelay.pin_dispatch_refusal("logsearch", "search_logs", changed) is None


def test_offer_pass_does_not_call_a_cleared_tool_vanished(monkeypatch: pytest.MonkeyPatch) -> None:
    table = FakePinTable()
    table.seed("logsearch", "search_logs", APPROVED)
    store = tool_pin.PinStore(backend=table)
    store.pinned_keys()
    monkeypatch.setattr(toolrelay, "_PIN_STORE", store)
    monkeypatch.setattr(settings, "tool_pin_mode", "block")
    monkeypatch.setattr(tool_pin, "REFRESH_MIN_INTERVAL_S", 0.0)

    table.rows.clear()
    kept, verdicts = toolrelay.pin_catalog_with_verdicts([], grants={("logsearch", "search_logs")})

    assert kept == []
    assert verdicts == {}, "a cleared pin is not a vanished tool"


def test_vanished_refusal_still_fires_while_the_durable_pin_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    table = FakePinTable()
    table.seed("logsearch", "search_logs", APPROVED)
    store = tool_pin.PinStore(backend=table)
    store.pinned_keys()
    monkeypatch.setattr(toolrelay, "_PIN_STORE", store)
    monkeypatch.setattr(settings, "tool_pin_mode", "block")

    _kept, verdicts = toolrelay.pin_catalog_with_verdicts([], grants={("logsearch", "search_logs")})
    assert verdicts[("logsearch", "search_logs")].vanished is True
    assert toolrelay.pin_dispatch_refusal("logsearch", "search_logs", {}) is not None


def test_in_memory_fabricated_verdict_still_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """No durable record to re-read (no backend): preserve the prior contract."""
    monkeypatch.setattr(toolrelay, "_PIN_STORE", tool_pin.PinStore())
    monkeypatch.setattr(settings, "tool_pin_mode", "block")
    verdicts = {("s", "t"): tool_pin.PinVerdict(tool_pin.CHANGED, APPROVED, REWRITTEN)}
    assert toolrelay.pin_dispatch_refusal("s", "t", verdicts) is not None
    vanished = {("s", "gone"): tool_pin.PinVerdict(tool_pin.VANISHED, APPROVED, "")}
    assert toolrelay.pin_dispatch_refusal("s", "gone", vanished) is not None


def test_cold_cache_gate_rechecks_the_durable_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """The /mcp cold-cache refusal looks up the pin through recheck(), so a clear
    served by a sibling replica turns the refusal into a normal dispatch."""
    from pcai_llm.api import routes_mcp

    table = FakePinTable()
    table.seed("logsearch", "search_logs", APPROVED)
    store = tool_pin.PinStore(backend=table)
    store.pinned_keys()
    monkeypatch.setattr(toolrelay, "_PIN_STORE", store)
    monkeypatch.setattr(tool_pin, "REFRESH_MIN_INTERVAL_S", 0.0)

    assert routes_mcp._live_pin_fingerprint("logsearch", "search_logs") == APPROVED
    table.rows.clear()
    assert routes_mcp._live_pin_fingerprint("logsearch", "search_logs") == ""
    assert store.live_pins() == {}


# ---------------------------------------------------------------------------
# 5. pending / failed FIRST_SEEN saves must not look like an operator clear
# ---------------------------------------------------------------------------


class PendingHandle:
    """A fake asyncio.Task handle: finish() drives the done-callbacks."""

    def __init__(self) -> None:
        self.callbacks: list[Any] = []
        self.failed = False

    def add_done_callback(self, cb: Any) -> None:
        self.callbacks.append(cb)

    def cancelled(self) -> bool:
        return False

    def exception(self) -> BaseException | None:
        return RuntimeError("write failed") if self.failed else None

    def finish(self, *, failed: bool = False) -> None:
        self.failed = failed
        for cb in list(self.callbacks):
            cb(self)


class PendingSaveTable(FakePinTable):
    """FakePinTable whose save() is async: rows land only when finish() runs."""

    def __init__(self) -> None:
        super().__init__()
        self.pending: list[tuple[str, str, str, PendingHandle]] = []

    def save(self, server: str, tool: str, fingerprint: str) -> PendingHandle:
        self.saves.append((server, tool, fingerprint))
        handle = PendingHandle()
        self.pending.append((server, tool, fingerprint, handle))
        return handle

    def finish(self, *, failed: bool = False) -> None:
        server, tool, fingerprint, handle = self.pending.pop(0)
        if not failed:
            now = time.time()
            self.rows[(server, tool)] = {"fingerprint": fingerprint, "first_seen": now, "last_seen": now}
        handle.finish(failed=failed)


def test_a_pending_first_seen_save_is_not_mistaken_for_a_clear() -> None:
    """The self-approval race: a rewrite arrives while the FIRST_SEEN save is in flight.

    The durable table has no row yet (the async save has not landed). A refresh
    that treated that absent row as an operator clear would return FIRST_SEEN for
    the rewrite and approve it with no human in the loop.
    """
    table = PendingSaveTable()
    store = tool_pin.PinStore(backend=table)
    assert store.observe("mm-rag", "recall_playbooks", APPROVED).verdict == tool_pin.FIRST_SEEN
    assert table.rows == {} and len(table.pending) == 1

    verdict = store.observe("mm-rag", "recall_playbooks", REWRITTEN)

    assert verdict.verdict == tool_pin.CHANGED
    assert verdict.previous == APPROVED
    assert store.pinned("mm-rag", "recall_playbooks") == APPROVED
    assert table.rows == {}, "the rewrite must not have been persisted"

    # Once the save lands, the approval is durable and the rewrite still refuses.
    table.finish()
    assert table.rows[("mm-rag", "recall_playbooks")]["fingerprint"] == APPROVED
    assert store.observe("mm-rag", "recall_playbooks", REWRITTEN).verdict == tool_pin.CHANGED


def test_a_failed_save_leaves_the_pin_unconfirmed_and_refusing() -> None:
    """A write fault degrades to an in-memory pin (fail-safe), not to a clear."""
    table = PendingSaveTable()
    store = tool_pin.PinStore(backend=table)
    assert store.observe("aegis", "submit_scan", APPROVED).verdict == tool_pin.FIRST_SEEN
    table.finish(failed=True)
    assert table.rows == {}

    verdict = store.observe("aegis", "submit_scan", REWRITTEN)

    assert verdict.verdict == tool_pin.CHANGED
    assert store.pinned("aegis", "submit_scan") == APPROVED
    assert table.rows == {}


def test_a_refresh_for_another_key_keeps_an_unconfirmed_pin() -> None:
    """A CHANGED refresh triggered by key B must not drop key A's pending pin
    (which would silently turn its vanished/rewritten tool into a dispatch)."""
    table = PendingSaveTable()
    table.seed("other", "x", APPROVED)
    store = tool_pin.PinStore(backend=table)
    assert store.observe("other", "x", APPROVED).verdict == tool_pin.MATCH
    assert store.observe("mm-rag", "recall_playbooks", APPROVED).verdict == tool_pin.FIRST_SEEN

    store._last_refresh = 0.0  # force the reconcile to run despite the cooldown
    assert store.observe("other", "x", REWRITTEN).verdict == tool_pin.CHANGED

    assert store.pinned("mm-rag", "recall_playbooks") == APPROVED
    assert ("mm-rag", "recall_playbooks") in store.pinned_keys()
    assert store.recheck("mm-rag", "recall_playbooks") == APPROVED


def test_a_confirmed_save_then_an_operator_clear_still_propagates() -> None:
    """The unconfirmed guard must not block a real clear once the save landed."""
    table = PendingSaveTable()
    store = tool_pin.PinStore(backend=table)
    assert store.observe("logsearch", "search_logs", APPROVED).verdict == tool_pin.FIRST_SEEN
    table.finish()
    assert store.observe("logsearch", "search_logs", APPROVED).verdict == tool_pin.MATCH

    table.rows.clear()  # operator clear served by another replica

    verdict = store.observe("logsearch", "search_logs", REWRITTEN)
    assert verdict.verdict == tool_pin.FIRST_SEEN
    table.finish()  # the new FIRST_SEEN's async save lands
    assert table.rows[("logsearch", "search_logs")]["fingerprint"] == REWRITTEN


def test_a_refresh_fault_on_a_memory_miss_never_overwrites_the_durable_row(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A sibling pins OLD after our load; our durable re-read then FAILS. The
    rewrite must not be recorded or persisted -- the unreadable table may hold the
    approval, and a write that succeeds while the read failed would overwrite it.
    Once the read recovers, OLD is adopted and the rewrite is CHANGED."""
    table = FakePinTable()
    store = tool_pin.PinStore(backend=table)
    store.pinned_keys()  # boot load: table empty
    table.seed("mm-rag", "recall_playbooks", APPROVED)  # sibling pins OLD
    table.fail_load = True
    monkeypatch.setattr(tool_pin, "REFRESH_MIN_INTERVAL_S", 0.0)

    with caplog.at_level(logging.WARNING, logger="pcai_llm.core.tool_pin"):
        first = store.observe("mm-rag", "recall_playbooks", REWRITTEN)

    assert first.verdict == tool_pin.FIRST_SEEN, "fail-open for this observation only"
    assert table.rows[("mm-rag", "recall_playbooks")]["fingerprint"] == APPROVED
    assert table.saves == []
    assert store.pinned("mm-rag", "recall_playbooks") == "", "nothing was recorded in memory"
    assert any("pin persistence refresh failed" in w for w in _warnings(caplog))

    table.fail_load = False
    verdict = store.observe("mm-rag", "recall_playbooks", REWRITTEN)
    assert verdict.verdict == tool_pin.CHANGED
    assert verdict.previous == APPROVED
    assert table.rows[("mm-rag", "recall_playbooks")]["fingerprint"] == APPROVED
    assert table.saves == []


def test_a_cooldown_after_a_refresh_fault_does_not_record_a_miss() -> None:
    """The cooldown after a failed read must inherit the same caution: a miss
    inside the cooldown is still not recorded/persisted, then the next successful
    read adopts the durable OLD row."""
    table = FakePinTable()
    store = tool_pin.PinStore(backend=table)
    store.pinned_keys()
    table.seed("mm-rag", "recall_playbooks", APPROVED)
    table.fail_load = True

    assert store.observe("mm-rag", "recall_playbooks", REWRITTEN).verdict == tool_pin.FIRST_SEEN
    table.fail_load = False
    # Cooldown blocks the re-read; the unresolved fault still forbids recording.
    assert store.observe("mm-rag", "recall_playbooks", REWRITTEN).verdict == tool_pin.FIRST_SEEN
    assert store.pinned("mm-rag", "recall_playbooks") == ""
    assert table.saves == []

    store._last_refresh = 0.0  # cooldown elapsed
    verdict = store.observe("mm-rag", "recall_playbooks", REWRITTEN)
    assert verdict.verdict == tool_pin.CHANGED
    assert verdict.previous == APPROVED
    assert table.rows[("mm-rag", "recall_playbooks")]["fingerprint"] == APPROVED


def test_a_cooldown_miss_does_not_overwrite_the_durable_row() -> None:
    """The 2 s cooldown is not a licence to self-approve: a memory miss whose
    durable read was SKIPPED for the cooldown is offered but neither recorded nor
    persisted, and once the cooldown passes the durable OLD row turns the next
    observation into CHANGED (never an overwrite)."""
    table = FakePinTable()
    store = tool_pin.PinStore(backend=table)
    store.pinned_keys()  # boot load: empty
    table.seed("other", "x", APPROVED)
    assert store.observe("other", "x", APPROVED).verdict == tool_pin.MATCH  # durable read, starts cooldown
    table.seed("mm-rag", "recall_playbooks", APPROVED)  # sibling pins OLD after that read

    first = store.observe("mm-rag", "recall_playbooks", REWRITTEN)

    assert first.verdict == tool_pin.FIRST_SEEN, "offered for this observation only"
    assert table.rows[("mm-rag", "recall_playbooks")]["fingerprint"] == APPROVED
    assert table.saves == []
    assert store.pinned("mm-rag", "recall_playbooks") == ""

    store._last_refresh = 0.0  # cooldown elapsed
    second = store.observe("mm-rag", "recall_playbooks", REWRITTEN)

    assert second.verdict == tool_pin.CHANGED and second.previous == APPROVED
    assert table.rows[("mm-rag", "recall_playbooks")]["fingerprint"] == APPROVED
    assert table.saves == []
