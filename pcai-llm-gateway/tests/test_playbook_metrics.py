"""Pre-task playbook injection is OBSERVABLE: one counter, one bounded outcome enum.

WHY THIS FILE EXISTS (2026-11-24, handoff residual "no playbook_injections_total"):
pre-task injection (core.playbook's read half, wired at the relay seam) was only
provable through effective_prompts. A timeout, an empty store, a missing memory
server and a turn with no task all produced the SAME observable outcome (no block
in the prompt), so "injection is enabled and yielding nothing" had to be diagnosed
from log lines - which is exactly what happened on 2026-11-23 (register item A1:
the production timeout was 800ms and every recall timed out invisibly).

The counter gateway_playbook_injections_total{outcome} closes that gap. This file
pins the four things an operator depends on:

  1. the series EXISTS in the registry with exactly one label (outcome), and every
     value it can ever carry comes from the closed enum - never a task signature,
     model name or key id (core.metrics design rule 3: a label that can hold
     caller text is a cardinality bomb and a tenant-name leak);
  2. each recall outcome path ticks the RIGHT value (injected, empty_recall,
     timeout, error, no_client, no_task) and EXACTLY ONE value per attempt;
  3. the relay seam ticks its own two outcomes (already_present, error) and a
     turn with the feature OFF ticks NOTHING, so the outcomes partition the
     turns the feature actually covers;
  4. with prometheus_client absent the shims stay no-ops - a metrics outage can
     never fail a turn (the fail-open shape core.metrics exists to provide).

No database, no network: the recall callable is stubbed the same way
tests/test_playbook_injection.py does, and the relay seam is driven directly.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from typing import Any

import pytest

from pcai_llm.config import settings
from pcai_llm.core import metrics, playbook, toolrelay

TASK = "recover a stuck pod that will not terminate"

RECORD: dict[str, Any] = {
    "memory_id": "m1",
    "playbook_key": "k1",
    "task_signature": "recover a stuck pod",
    "steps": ["check finalizers", "delete the pod", "verify it reschedules"],
    "failure_modes": ["forcing deletion before the finalizer clears"],
    "success_count": 6,
    "fail_count": 1,
    "score": 7 / 9,
}


class _Recall:
    """Stub recall client: records calls, returns (or raises) a scripted answer."""

    def __init__(self, answer: Any = "") -> None:
        self.answer = answer
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, task: str, k: int) -> str:
        self.calls.append((task, k))
        if isinstance(self.answer, Exception):
            raise self.answer
        return str(self.answer)


def _envelope(records: list[dict]) -> str:
    """The mm-rag recall_playbooks JSON envelope around these records."""
    return json.dumps({"dataset": "mem", "task": TASK, "count": len(records), "records": records})


def _outcomes_seen() -> dict[str, float]:
    """Every label value the counter currently carries, with its value.

    Read through collect() rather than the private child map so the test also
    proves the series is in the DEFAULT registry under the name an operator
    scrapes (a typo in the metric name would otherwise pass a direct-attribute
    test and be invisible on /metrics).
    """
    from prometheus_client import REGISTRY

    seen: dict[str, float] = {}
    for family in REGISTRY.collect():
        if family.name != "gateway_playbook_injections":
            continue
        for sample in family.samples:
            if sample.name == "gateway_playbook_injections_total":
                seen[str(sample.labels["outcome"])] = sample.value
    return seen


def _delta(before: dict[str, float], after: dict[str, float], outcome: str) -> float:
    return after.get(outcome, 0.0) - before.get(outcome, 0.0)


def _total_delta(before: dict[str, float], after: dict[str, float]) -> float:
    """How many ticks this action added across EVERY label value."""
    keys = set(before) | set(after)
    return sum(after.get(key, 0.0) - before.get(key, 0.0) for key in keys)


def _recall_block(recall: Any, task: str = TASK, **kwargs: Any) -> str:
    """Run the REAL recall with the REAL metric helper bound as its reporter."""
    return asyncio.run(
        playbook.recall_playbook_block(task, recall=recall, on_outcome=metrics.observe_playbook_injection, **kwargs)
    )


# ---------------------------------------------------------------------------
# 1. the series: registered, one label, a closed enum
# ---------------------------------------------------------------------------


def test_counter_is_registered_with_only_the_outcome_label() -> None:
    """The series an operator scrapes exists, is a counter, and carries ONE
    label named outcome - the enum is the whole cardinality story."""
    from prometheus_client import generate_latest

    text = generate_latest().decode()
    assert "# TYPE gateway_playbook_injections_total counter" in text
    assert "# HELP gateway_playbook_injections_total Pre-task playbook injection outcomes" in text
    assert metrics.PLAYBOOK_INJECTIONS._labelnames == ("outcome",)  # type: ignore[attr-defined]


def test_the_label_vocabulary_is_a_bounded_outcome_enum() -> None:
    """core.playbook classifies the outcome but cannot import core.metrics (it
    is stdlib-only), so the strings are defined in both places - and this pins
    the two copies equal, so drift is a test failure rather than a metric that
    silently loses an outcome."""
    assert tuple(playbook.INJECTION_OUTCOMES) == tuple(metrics.PLAYBOOK_INJECTION_OUTCOMES)
    assert len(set(metrics.PLAYBOOK_INJECTION_OUTCOMES)) == len(metrics.PLAYBOOK_INJECTION_OUTCOMES)
    for outcome in metrics.PLAYBOOK_INJECTION_OUTCOMES:
        assert outcome == outcome.lower() and " " not in outcome, outcome
    # A cardinality bound, not a style rule: an enum that keeps growing is how
    # a label becomes a leak. Seven values cover every path this feature has.
    assert len(metrics.PLAYBOOK_INJECTION_OUTCOMES) <= 10


# ---------------------------------------------------------------------------
# 2. every recall outcome path ticks exactly its own label
# ---------------------------------------------------------------------------


def test_injected_outcome() -> None:
    """The block reached the caller: the one outcome that proves the feature
    works, so a zero here with the flag ON is the alertable condition."""
    before = _outcomes_seen()
    block = _recall_block(_Recall(_envelope([RECORD])))
    after = _outcomes_seen()
    assert block, "a renderable record must still produce a block"
    assert _delta(before, after, "injected") == 1
    assert _total_delta(before, after) == 1, "one attempt reports exactly one outcome"


def test_empty_recall_outcome() -> None:
    """The store answered but nothing was renderable (empty, filtered by the
    success-rate floor, or all stale) - distinct from a fault, because the
    operator action is different (look at the store, not the network)."""
    before = _outcomes_seen()
    assert _recall_block(_Recall(_envelope([]))) == ""
    assert _recall_block(_Recall("not json")) == ""
    after = _outcomes_seen()
    assert _delta(before, after, "empty_recall") == 2
    assert _total_delta(before, after) == 2


def test_timeout_outcome() -> None:
    """A slow store is the 2026-11-23 production failure: it must be countable
    without reading logs (the fix is a timeout knob, not a code change)."""

    async def slow(_task: str, _k: int) -> str:
        await asyncio.sleep(1.0)
        return _envelope([RECORD])

    before = _outcomes_seen()
    assert _recall_block(slow, timeout_ms=20) == ""
    after = _outcomes_seen()
    assert _delta(before, after, "timeout") == 1
    assert _total_delta(before, after) == 1


def test_error_outcome() -> None:
    """A transport/parse fault is its own outcome: the memory server is broken,
    which is not the same operator action as an empty store."""
    before = _outcomes_seen()
    assert _recall_block(_Recall(RuntimeError("memory store down"))) == ""
    after = _outcomes_seen()
    assert _delta(before, after, "error") == 1
    assert _total_delta(before, after) == 1


def test_no_client_outcome() -> None:
    """No usable memory server: the feature is ON but has nothing to call, so
    the turn must be distinguishable from an empty store (the fix is the
    distiller_memory_server registry row, not the playbook store)."""
    before = _outcomes_seen()
    assert _recall_block(None) == ""
    after = _outcomes_seen()
    assert _delta(before, after, "no_client") == 1
    assert _total_delta(before, after) == 1


def test_a_misconfigured_bound_is_an_error_not_an_empty_store() -> None:
    """A non-numeric or non-positive k/max_chars is a CONFIGURATION fault: counted as
    error (the knob is wrong), never as empty_recall (the store is empty). Conflating
    the two sends an operator to inspect a healthy memory store."""
    before = _outcomes_seen()
    assert _recall_block(_Recall(_envelope([RECORD])), k="not-an-int") == ""
    assert _recall_block(_Recall(_envelope([RECORD])), k=0) == ""
    assert _recall_block(_Recall(_envelope([RECORD])), max_chars=0) == ""
    after = _outcomes_seen()
    assert _delta(before, after, "error") == 3
    assert _total_delta(before, after) == 3


def test_no_task_outcome() -> None:
    """A short ask (or a tool notice) has no task signature to recall for: the
    ordinary outcome for non-task turns, NOT a fault - so it must not be
    counted as error (an operator would chase a healthy store)."""
    recall = _Recall(_envelope([RECORD]))
    before = _outcomes_seen()
    assert _recall_block(recall, task="tiny") == ""
    after = _outcomes_seen()
    assert recall.calls == [], "no signature means no store call at all"
    assert _delta(before, after, "no_task") == 1
    assert _total_delta(before, after) == 1


def test_a_reporter_fault_never_breaks_the_recall() -> None:
    """FAIL OPEN applies to observability too: the reporter is caller-supplied
    (the relay binds the gateway metric helper), so a raising reporter must
    leave the block untouched rather than fail the turn."""

    def _broken(_outcome: str) -> None:
        raise RuntimeError("metrics pipeline down")

    block = asyncio.run(playbook.recall_playbook_block(TASK, recall=_Recall(_envelope([RECORD])), on_outcome=_broken))
    assert block.startswith(playbook.PLAYBOOK_BLOCK_HEADER)


# ---------------------------------------------------------------------------
# 3. the relay seam: its own two outcomes, and NOTHING when the feature is off
# ---------------------------------------------------------------------------


def _seam(monkeypatch: pytest.MonkeyPatch, recall: Any) -> str:
    """Run the real relay seam with the feature ON and a stubbed recall client."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", True)

    async def _client(_key_id: Any) -> Any:
        return recall

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _client)
    return asyncio.run(
        toolrelay._with_playbook_block(
            "AGENT PROMPT\n", [{"role": "user", "content": TASK}], request_id="rid", key_id=None
        )
    )


def test_relay_seam_counts_injected(monkeypatch: pytest.MonkeyPatch) -> None:
    """The end-to-end path an operator cares about: feature ON, store answers,
    the block is in the system prefix, one injected tick."""
    before = _outcomes_seen()
    out = _seam(monkeypatch, _Recall(_envelope([RECORD])))
    after = _outcomes_seen()
    assert out.startswith("AGENT PROMPT\n" + playbook.PLAYBOOK_BLOCK_HEADER)
    assert _delta(before, after, "injected") == 1
    assert _total_delta(before, after) == 1


def test_relay_seam_counts_already_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """A turn that already carries the block is never injected twice. Counted
    because it means injection did not happen HERE - a rising rate is the
    observable signature of a harness handing back a prefix that already has a
    block, which the old log-free path could not show."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", True)

    async def _must_not_be_built(_key_id: Any) -> Any:
        raise AssertionError("a turn already carrying the block must not recall again")

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _must_not_be_built)
    messages = [
        {"role": "system", "content": playbook.PLAYBOOK_BLOCK_HEADER + "\n- TASK: x"},
        {"role": "user", "content": TASK},
    ]
    before = _outcomes_seen()
    out = asyncio.run(toolrelay._with_playbook_block("P", messages, request_id="rid", key_id=None))
    after = _outcomes_seen()
    assert out == "P"
    assert _delta(before, after, "already_present") == 1
    assert _total_delta(before, after) == 1


def test_relay_seam_counts_a_failed_open_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fault BEFORE the recall (the memory-server registry read) never reaches
    the recall reporter, so the seam must tick error itself - otherwise the
    turn is invisible in the counter and looks like "the feature is off"."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", True)

    async def _registry_down(_key_id: Any) -> Any:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _registry_down)
    before = _outcomes_seen()
    out = asyncio.run(
        toolrelay._with_playbook_block("P", [{"role": "user", "content": TASK}], request_id="rid", key_id=None)
    )
    after = _outcomes_seen()
    assert out == "P"
    assert _delta(before, after, "error") == 1
    assert _total_delta(before, after) == 1


def test_feature_off_ticks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The counter covers turns the feature is ON for. A disabled turn is not an
    outcome (the settings flag already says why), so it must not pollute the
    partition an operator reads as "where did the enabled turns go"."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", False)

    async def _must_not_be_built(_key_id: Any) -> Any:
        raise AssertionError("the recall client must not be built when the feature is off")

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _must_not_be_built)
    before = _outcomes_seen()
    out = asyncio.run(
        toolrelay._with_playbook_block("P", [{"role": "user", "content": TASK}], request_id="rid", key_id=None)
    )
    after = _outcomes_seen()
    assert out == "P"
    assert _total_delta(before, after) == 0


# ---------------------------------------------------------------------------
# 4. the no-dependency shape: prometheus_client absent is a no-op, never a fault
# ---------------------------------------------------------------------------


def test_missing_prometheus_client_degrades_to_noops(monkeypatch: pytest.MonkeyPatch) -> None:
    """A FRESH module instance loaded with prometheus_client absent yields
    shims: the outcome vocabulary still exists (it is plain Python) and every
    call site is a silent no-op. Loaded under a private module name so the
    DEFAULT registry is untouched (a plain reload would re-register every
    collector and raise DuplicateTimeseries for every later import)."""
    saved = {name: module for name, module in sys.modules.items() if "prometheus" in name}
    for name in list(saved):
        monkeypatch.delitem(sys.modules, name, raising=False)
    # A None entry makes `import prometheus_client` raise ImportError inside the
    # module - exactly the no-dependency path.
    monkeypatch.setitem(sys.modules, "prometheus_client", None)

    spec = importlib.util.spec_from_file_location("pcai_llm.core.metrics_noop_shim_playbook", metrics.__file__)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.undo()
    for name, saved_module in saved.items():
        sys.modules.setdefault(name, saved_module)

    assert module._REAL is False
    assert tuple(module.PLAYBOOK_INJECTION_OUTCOMES) == tuple(metrics.PLAYBOOK_INJECTION_OUTCOMES)
    module.PLAYBOOK_INJECTIONS.labels(outcome="injected").inc()
    module.observe_playbook_injection("timeout")
    module.observe_playbook_injection("not-in-the-enum")
