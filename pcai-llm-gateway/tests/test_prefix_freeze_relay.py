"""Frozen relay prompt prefix (2026-12-17): the gateway never rewrites a prefix.

The prefix a relay conversation's model calls see - agent prompt + recalled
playbook block + relay surface hint - AND the gateway half of the tools array
are rendered ONCE on the conversation's first turn and reused byte-for-byte on
every later turn (prefix_freezes, first writer wins). These tests drive the
REAL relay_stream loop against in-memory fakes for the freeze store and the
promotion store, so what is pinned is the bytes the model actually receives.

WHY THIS INVARIANT: the upstream prefix cache matches from token 0, so one
changed byte before the conversation tail re-prefills the whole 100k-400k-token
history. The 2026-12-15/17 cache collapse was a per-turn prefix rewrite (a
random nonce in the tool-result screen header); the playbook block (evidence
counters/order from a live store) and the surface hint / offered tool set are
the other per-turn mutators, and this freeze removes them by construction.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from typing import Any

import pytest
from prometheus_client import generate_latest

from pcai_llm.config import settings
from pcai_llm.core import metrics, playbook, toolrelay

TASK = "recover a stuck pod that will not terminate"
KEY = uuid.UUID("11111111-1111-1111-1111-111111111111")

RECORD: dict[str, Any] = {
    "memory_id": "m1",
    "playbook_key": "k1",
    "task_signature": "recover a stuck pod",
    "steps": ["check finalizers", "delete the pod", "verify it reschedules"],
    "failure_modes": ["forcing deletion before the finalizer clears"],
    "success_count": 6,
    "fail_count": 1,
    "score": 7 / 9,
    "evidence": "proven",
}

CATALOG: list[dict[str, Any]] = [
    {"server": "logsearch", "tool": "search_logs", "description": "search logs v1"},
    {"server": "aegis", "tool": "scan", "description": "run a scan"},
]
GRANTS: set[tuple[str, str]] = {("logsearch", "search_logs"), ("aegis", "scan")}


def _envelope(records: list[dict[str, Any]]) -> str:
    return json.dumps({"dataset": "mem", "task": TASK, "count": len(records), "records": records, "conflicts": []})


class _Recall:
    """Stub recall client: records calls, returns a mutable scripted answer."""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, task: str, k: int) -> str:
        self.calls.append((task, k))
        return self.answer


class _FakeFreezeStore:
    """In-memory prefix_freeze_store: first writer wins, optional race/fault."""

    def __init__(self, *, winner: dict[str, Any] | None = None, broken: bool = False) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.winner = winner
        self.winner_visible = False
        self.broken = broken
        self.loads = 0
        self.saves = 0
        self.saved: list[dict[str, Any]] = []

    async def load(self, key_id: Any, thread: Any) -> dict[str, Any] | None:
        self.loads += 1
        if self.broken:
            raise RuntimeError("db down")
        if self.winner is not None and self.winner_visible:
            return dict(self.winner)
        row = self.rows.get((str(key_id), str(thread)))
        return dict(row) if row is not None else None

    async def save(self, key_id: Any, thread: Any, **kwargs: Any) -> bool:
        self.saves += 1
        if self.broken:
            raise RuntimeError("db down")
        if self.winner is not None:
            # A concurrent first turn already froze the scope: INSERT DO
            # NOTHING loses, and the row becomes visible to the follow-up load.
            self.winner_visible = True
            return False
        key = (str(key_id), str(thread))
        if key in self.rows:
            return False
        entry = {
            "prefix_text": kwargs["prefix_text"],
            "prefix_sha256": kwargs["prefix_sha256"],
            "promoted": list(kwargs["promoted"]),
            "playbook_ids": list(kwargs["playbook_ids"]),
            "meta": dict(kwargs.get("meta") or {}),
        }
        self.rows[key] = entry
        self.saved.append(entry)
        return True


def _env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    recall_answer: str | None = None,
    store: _FakeFreezeStore | None = None,
    promoted: set[str] | None = None,
    freeze_enabled: bool = True,
    surface: str = "hybrid",
    tail_updates: bool = True,
) -> dict[str, Any]:
    """Wire the relay against fakes; return handles the tests assert on."""
    state: dict[str, Any] = {
        "recall": _Recall(recall_answer if recall_answer is not None else _envelope([RECORD])),
        "store": store if store is not None else _FakeFreezeStore(),
        "promoted": set(promoted or set()),
        "promoted_saves": [],
    }
    monkeypatch.setattr(settings, "playbook_inject_enabled", True)
    monkeypatch.setattr(settings, "playbook_inject_require_match", False)
    monkeypatch.setattr(settings, "playbook_inject_timeout_ms", 500)
    monkeypatch.setattr(settings, "playbook_score_enabled", False)
    monkeypatch.setattr(settings, "agent_eval_enabled", False)
    monkeypatch.setattr(settings, "tool_prefix_freeze_enabled", freeze_enabled)
    monkeypatch.setattr(settings, "tool_relay_surface", surface)
    monkeypatch.setattr(settings, "tool_relay_surface_hint", True)
    monkeypatch.setattr(settings, "playbook_tail_updates_enabled", tail_updates)

    async def _client(_key_id: Any) -> Any:
        return state["recall"]

    async def fake_settle(*a: Any, **k: Any) -> None:
        return None

    async def fake_trace(*a: Any, **k: Any) -> None:
        return None

    async def fake_effective(*a: Any, **k: Any) -> None:
        return None

    async def fake_budgets(key_id: Any, model: str, est: Any, memo: Any = None) -> Any:
        from pcai_llm.core.budgets import GateResult

        return GateResult(True)

    async def fake_promoted_load(scope: Any) -> set[str]:
        return set(state["promoted"])

    async def fake_promoted_save(scope: Any, servers: set[str]) -> None:
        state["promoted_saves"].append(sorted(servers))
        state["promoted"] = set(servers)

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _client)
    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay.effective, "record", fake_effective)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)
    monkeypatch.setattr(toolrelay, "_promoted_load", fake_promoted_load)
    monkeypatch.setattr(toolrelay, "_promoted_save", fake_promoted_save)
    monkeypatch.setattr(toolrelay.prefix_freeze_store, "load", state["store"].load)
    monkeypatch.setattr(toolrelay.prefix_freeze_store, "save", state["store"].save)

    # Evidence-update queue for the tail note (playbook_evidence_store): a test
    # queues (memory_id, outcome) rows as the scorer would, and claim() is an
    # atomic take-all in this fake (it clears the pending list).
    evidence: dict[str, Any] = {"pending": [], "claims": 0}

    async def fake_claim(key_id: Any, thread: Any) -> list[tuple[str, str]]:
        evidence["claims"] += 1
        out = list(evidence["pending"])
        evidence["pending"].clear()
        return out

    monkeypatch.setattr(toolrelay.playbook_evidence_store, "claim", fake_claim)
    state["evidence"] = evidence
    return state


def _drive(
    messages: list[dict[str, Any]],
    seen: list[dict[str, Any]],
    *,
    model: list[dict[str, Any]] | None = None,
    key_id: Any = KEY,
    system_prefix: str = "AGENT PROMPT",
    grants: set[tuple[str, str]] | None = None,
    catalog: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> str:
    """Drive the PRODUCTION relay loop; seen records every model call's
    messages AND tools array (the bytes the prompt is built from)."""
    script = model or [{"content": "done"}]
    counters = {"model": 0}

    def stream_once(msgs: list[dict], tools: Any, pool_for: Any = None) -> Any:
        seen.append({"messages": [dict(m) for m in msgs], "tools": tools})
        response = script[min(counters["model"], len(script) - 1)]
        counters["model"] += 1

        async def raw_chunks() -> Any:
            if response.get("content"):
                chunk = {"choices": [{"delta": {"content": response["content"]}}]}
                yield b"data: " + json.dumps(chunk).encode() + b"\n\n"
            for call in response.get("tool_calls") or []:
                chunk = {"choices": [{"delta": {"tool_calls": [{"index": 0, **call}]}}]}
                yield b"data: " + json.dumps(chunk).encode() + b"\n\n"
            if "usage" in response:
                yield b"data: " + json.dumps({"usage": response["usage"]}).encode() + b"\n\n"

        class _Raw:
            async def aiter_bytes(self) -> Any:
                async for chunk in raw_chunks():
                    yield chunk

        async def gen() -> Any:
            async for event in toolrelay.stream_model_call(_Raw()):  # type: ignore[arg-type]
                yield event

        return gen()

    async def execute(server: str, tool: str, arguments: dict) -> tuple[bool, Any]:
        return True, {"hits": 1}

    async def run() -> Any:
        return [
            chunk
            async for chunk in toolrelay.relay_stream(
                messages,
                grants if grants is not None else set(),
                catalog if catalog is not None else [],
                stream_once,
                execute,
                "rid",
                "m1",
                key_id=key_id,
                tool_weights={},
                system_prefix=system_prefix,
                **kwargs,
            )
        ]

    return b"".join(asyncio.run(run())).decode()


def _system_text(call: dict[str, Any]) -> str:
    first = call["messages"][0]
    assert first["role"] == "system"
    return first["content"]


def _tool_names(call: dict[str, Any]) -> list[str]:
    return [str((t.get("function") or {}).get("name") or "") for t in (call["tools"] or [])]


# ---------------------------------------------------------------------------
# 1. the freeze itself: first turn renders, every later turn reuses the bytes
# ---------------------------------------------------------------------------


def test_first_turn_freezes_and_second_turn_reuses_the_same_prefix(monkeypatch: Any) -> None:
    state = _env(monkeypatch)
    messages = [{"role": "user", "content": TASK}]

    seen1: list[dict[str, Any]] = []
    telemetry1: dict[str, Any] = {}
    ids1: list[str] = []
    _drive(
        messages,
        seen1,
        model=[
            {
                "content": "done",
                "usage": {"prompt_tokens": 120, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 96}},
            }
        ],
        telemetry_out=telemetry1,
        playbook_ids_out=ids1,
    )
    prefix1 = _system_text(seen1[0])
    assert prefix1.startswith("AGENT PROMPT\n" + playbook.PLAYBOOK_BLOCK_HEADER)
    assert "recover a stuck pod" in prefix1
    assert len(state["recall"].calls) == 1
    assert state["store"].saves == 1
    assert state["store"].saved[0]["prefix_text"] == prefix1
    assert ids1 == ["m1"]

    # First-turn telemetry.
    assert telemetry1["prefix_outcome"] == "frozen-created"
    assert telemetry1["prefix_frozen"] is False
    assert telemetry1["prefix_sha256"] == hashlib.sha256(prefix1.encode()).hexdigest()
    assert telemetry1["prompt_tokens"] == 120
    assert telemetry1["cached_tokens"] == 96
    assert telemetry1["first_call_monotonic"] <= telemetry1["first_token_monotonic"]

    # The store's recall answer now CHANGES (new evidence counters/order, a
    # different playbook). A live re-render would produce a different block.
    state["recall"].answer = _envelope(
        [
            {
                **RECORD,
                "memory_id": "m9",
                "success_count": 99,
                "fail_count": 0,
                "score": 100 / 101,
                "task_signature": "different task",
            }
        ]
    )
    seen2: list[dict[str, Any]] = []
    telemetry2: dict[str, Any] = {}
    ids2: list[str] = []
    _drive(messages, seen2, telemetry_out=telemetry2, playbook_ids_out=ids2)

    prefix2 = _system_text(seen2[0])
    assert prefix2 == prefix1, "a frozen conversation must reuse the exact first-turn prefix bytes"
    assert state["recall"].calls == [(TASK, settings.playbook_inject_k)], "no recall on a frozen hit"
    assert state["store"].saves == 1, "an existing frozen row is never rewritten"
    assert ids2 == ["m1"], "the evidence loop scores the ids the FROZEN block rendered"
    assert telemetry2["prefix_outcome"] == "frozen-hit"
    assert telemetry2["prefix_frozen"] is True
    assert telemetry2["prefix_sha256"] == telemetry1["prefix_sha256"]


# ---------------------------------------------------------------------------
# 2. the offered tool set is part of the frozen prelude
# ---------------------------------------------------------------------------


def _describe(server: str) -> dict[str, Any]:
    return {
        "id": "c1",
        "function": {"name": "pcai_tools", "arguments": json.dumps({"action": "describe", "server": server})},
    }


def test_frozen_offer_keeps_the_tools_array_stable_mid_conversation(monkeypatch: Any) -> None:
    """A mid-conversation describe must NOT change this conversation's tools
    array (the chat template renders tool definitions into the prompt); the
    promotion is saved for the NEXT conversation and the description still
    reaches the model so the newly described tool can be called by name."""
    state = _env(monkeypatch, promoted={"logsearch"})
    messages = [{"role": "user", "content": TASK}]
    model = [
        {"content": None, "tool_calls": [_describe("aegis")], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        {"content": "done", "usage": {"prompt_tokens": 20, "completion_tokens": 2}},
    ]
    seen1: list[dict[str, Any]] = []
    telemetry1: dict[str, Any] = {}
    out = _drive(
        messages,
        seen1,
        model=model,
        grants=GRANTS,
        catalog=CATALOG,
        telemetry_out=telemetry1,
    )
    assert "done" in out
    names1 = _tool_names(seen1[0])
    assert names1 == ["pcai_tools", "logsearch__search_logs"]
    assert _tool_names(seen1[1]) == names1, "the tools array must not change after a mid-turn describe"
    assert state["promoted_saves"], "the discovery is still saved for the next conversation"
    assert "aegis" in state["promoted_saves"][-1]
    assert telemetry1["offered_tool_count"] == 2
    prefix1 = _system_text(seen1[0])
    assert "logsearch__search_logs" in prefix1 and "aegis__scan" not in prefix1

    # Next turn of the same conversation: the key-level promotion state now
    # includes aegis, but the conversation's frozen offer and prefix do not budge.
    seen2: list[dict[str, Any]] = []
    _drive(messages, seen2, grants=GRANTS, catalog=CATALOG)
    assert _tool_names(seen2[0]) == names1
    assert _system_text(seen2[0]) == prefix1
    assert len(state["recall"].calls) == 1, "the second turn (frozen hit) did not recall again"


def test_offered_tools_are_frozen_as_definitions_not_only_server_names(monkeypatch: Any) -> None:
    """A catalog definition edit while a conversation is frozen must not change
    the frozen tools bytes; the drift is logged + counted so it is attributable."""
    state = _env(monkeypatch, promoted={"logsearch"})
    messages = [{"role": "user", "content": TASK}]
    seen1: list[dict[str, Any]] = []
    _drive(messages, seen1, grants=GRANTS, catalog=CATALOG)
    tools1 = seen1[0]["tools"]

    edited = [dict(t) for t in CATALOG]
    edited[0] = {**edited[0], "description": "search logs v2 — REWRITTEN"}
    before = metrics.PREFIX_FREEZE.labels(outcome="offer_drift")._value.get()  # type: ignore[attr-defined]
    seen2: list[dict[str, Any]] = []
    _drive(messages, seen2, grants=GRANTS, catalog=edited)
    after = metrics.PREFIX_FREEZE.labels(outcome="offer_drift")._value.get()  # type: ignore[attr-defined]
    assert seen2[0]["tools"] == tools1, "the frozen tools array is served verbatim despite the catalog edit"
    assert after - before == 1, "the frozen/live offer drift is counted"
    assert state["store"].saves == 1


# ---------------------------------------------------------------------------
# 3. first-turn race + fail-open
# ---------------------------------------------------------------------------


def test_lost_first_turn_race_adopts_the_winners_bytes(monkeypatch: Any) -> None:
    winner_prefix = "WINNER FROZEN PREFIX\n"
    winner = {
        "prefix_text": winner_prefix,
        "prefix_sha256": hashlib.sha256(winner_prefix.encode()).hexdigest(),
        "promoted": [],
        "playbook_ids": ["w7"],
        "meta": {"offered_tools": []},
    }
    state = _env(monkeypatch, store=_FakeFreezeStore(winner=winner))
    seen: list[dict[str, Any]] = []
    telemetry: dict[str, Any] = {}
    ids: list[str] = []
    _drive([{"role": "user", "content": TASK}], seen, telemetry_out=telemetry, playbook_ids_out=ids)
    assert _system_text(seen[0]) == winner_prefix
    assert telemetry["prefix_outcome"] == "frozen-race"
    assert telemetry["prefix_frozen"] is True
    assert telemetry["prefix_sha256"] == winner["prefix_sha256"]
    assert ids == ["w7"]
    assert state["store"].saves == 1, "the losing insert never overwrote the winner"


def test_freeze_store_fault_fails_open_to_a_per_request_render(monkeypatch: Any) -> None:
    state = _env(monkeypatch, store=_FakeFreezeStore(broken=True))
    seen: list[dict[str, Any]] = []
    telemetry: dict[str, Any] = {}
    out = _drive([{"role": "user", "content": TASK}], seen, telemetry_out=telemetry)
    assert "done" in out, "a prefix-store fault must never fail the turn"
    assert _system_text(seen[0]).startswith("AGENT PROMPT\n" + playbook.PLAYBOOK_BLOCK_HEADER)
    assert telemetry["prefix_outcome"] == "frozen-save-failed"
    assert telemetry["prefix_frozen"] is False
    assert len(state["recall"].calls) == 1
    assert state["store"].loads == 2, "initial load + adopt-after-failed-save load"
    assert state["store"].saves == 1


def test_freeze_disabled_restores_per_request_rendering(monkeypatch: Any) -> None:
    state = _env(monkeypatch, freeze_enabled=False)
    messages = [{"role": "user", "content": TASK}]
    seen1: list[dict[str, Any]] = []
    telemetry1: dict[str, Any] = {}
    _drive(messages, seen1, telemetry_out=telemetry1)
    prefix1 = _system_text(seen1[0])
    state["recall"].answer = _envelope(
        [{**RECORD, "memory_id": "m9", "success_count": 99, "fail_count": 0, "score": 100 / 101}]
    )
    seen2: list[dict[str, Any]] = []
    _drive(messages, seen2)
    assert _system_text(seen2[0]) != prefix1, "disabled = the old live per-request render"
    assert telemetry1["prefix_outcome"] == "disabled"
    assert state["store"].loads == 0 and state["store"].saves == 0


def test_recorded_evidence_is_postpended_as_a_tail_note_not_a_prefix_change(monkeypatch: Any) -> None:
    """A recorded score outcome reaches the NEXT turn as a trailing user-role
    note appended AFTER the conversation; the frozen prefix stays byte-identical
    and the note is never streamed to the client."""
    state = _env(monkeypatch)
    messages = [{"role": "user", "content": TASK}]
    seen1: list[dict[str, Any]] = []
    _drive(messages, seen1)
    prefix1 = _system_text(seen1[0])
    assert prefix1.startswith("AGENT PROMPT\n" + playbook.PLAYBOOK_BLOCK_HEADER)

    # The evidence loop scored m1 successfully: the writer queues the outcome.
    state["evidence"]["pending"].append(("m1", "success"))
    seen2: list[dict[str, Any]] = []
    out2 = _drive(messages, seen2)
    assert _system_text(seen2[0]) == prefix1, "the frozen prefix is untouched by the update"
    assert state["evidence"]["claims"] == 1
    last = seen2[0]["messages"][-1]
    assert last["role"] == "user"
    assert last["content"].startswith(TASK)
    assert playbook.TAIL_NOTE_PREFIX in last["content"]
    assert "m1: 7 ok / 1 failed (was 6 ok / 1 failed)" in last["content"]
    assert "Playbook evidence update" not in out2, "the note is model-facing, never streamed to the client"

    # Nothing new recorded: the next turn is byte-identical to the first.
    seen3: list[dict[str, Any]] = []
    _drive(messages, seen3)
    assert state["evidence"]["claims"] == 2
    assert seen3[0]["messages"] == seen1[0]["messages"]


def test_tail_evidence_updates_are_skipped_when_disabled(monkeypatch: Any) -> None:
    state = _env(monkeypatch, tail_updates=False)
    messages = [{"role": "user", "content": TASK}]
    seen1: list[dict[str, Any]] = []
    _drive(messages, seen1)
    state["evidence"]["pending"].append(("m1", "success"))
    seen2: list[dict[str, Any]] = []
    _drive(messages, seen2)
    assert seen2[0]["messages"][-1]["content"] == TASK
    assert state["evidence"]["claims"] == 0


# ---------------------------------------------------------------------------
# 4. the playbook already_present false positive (DSH AGENTS.md preamble)
# ---------------------------------------------------------------------------


def test_inline_mention_of_the_header_is_not_a_playbook_block() -> None:
    agents_md = (
        "PLAYBOOK MEMORY - THE GATEWAY SCORES WHAT IT INJECTS.\n\n"
        "A \u0060## Recalled playbooks\u0060 block in your preamble is procedural memory from\n"
        "prior sessions: the gateway recalled it for the task you are about to do.\n"
    )
    assert playbook.contains_playbook_block([{"role": "user", "content": agents_md}]) is False
    # A real rendered block on its own line IS detected (even mid-message).
    block = playbook.render_playbook_block([RECORD])
    assert block.startswith(playbook.PLAYBOOK_BLOCK_HEADER + "\n")
    assert playbook.contains_playbook_block([{"role": "system", "content": "intro\n" + block}]) is True
    # A prompt that merely QUOTES the header inline inside a sentence is not one.
    quoted = "The header looks like this: ## Recalled playbooks and then TASK lines.\n"
    assert playbook.contains_playbook_block([{"role": "user", "content": quoted}]) is False


def test_cache_reuse_telemetry_is_usage_based_not_estimated(monkeypatch: Any) -> None:
    """A turn whose upstream omitted usage must not read as a zero-cache miss:
    no prompt/cache numbers are recorded and usage_seen stays 0 (the access
    line logs usage_calls=0 and dashes instead of a misleading 0%)."""
    _env(monkeypatch)
    messages = [{"role": "user", "content": TASK}]
    seen: list[dict[str, Any]] = []
    telemetry: dict[str, Any] = {}
    _drive(messages, seen, telemetry_out=telemetry)
    assert telemetry.get("usage_seen", 0) == 0
    assert telemetry.get("prompt_tokens", 0) == 0
    assert telemetry.get("cached_tokens", 0) == 0
    assert "first_token_monotonic" in telemetry

    # With usage reported, the turn's numbers are the sums of those reports.
    _env(monkeypatch)
    telemetry2: dict[str, Any] = {}
    seen2: list[dict[str, Any]] = []
    _drive(
        messages,
        seen2,
        model=[
            {
                "content": "done",
                "usage": {"prompt_tokens": 120, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 96}},
            }
        ],
        telemetry_out=telemetry2,
    )
    assert telemetry2["usage_seen"] == 1
    assert telemetry2["prompt_tokens"] == 120
    assert telemetry2["cached_tokens"] == 96


# ---------------------------------------------------------------------------
# 5. the relay observability series exist and the helpers are well-behaved
# ---------------------------------------------------------------------------


def test_relay_observability_series_are_registered() -> None:
    text = generate_latest().decode()
    for name in (
        "gateway_relay_ttft_seconds",
        "gateway_relay_pre_upstream_seconds",
        "gateway_relay_turn_seconds",
        "gateway_relay_prompt_tokens",
        "gateway_relay_cache_reuse_ratio",
        "gateway_prefix_freeze_total",
        "gateway_playbook_recall_seconds",
    ):
        assert "# TYPE " + name in text, name
    assert metrics.PREFIX_FREEZE._labelnames == ("outcome",)  # type: ignore[attr-defined]
    assert metrics.RELAY_TTFT._labelnames == ("model",)  # type: ignore[attr-defined]
    assert "frozen" in metrics.PLAYBOOK_INJECTION_OUTCOMES
    assert "frozen" in playbook.INJECTION_OUTCOMES


def test_relay_access_line_is_lossless_and_explicit_when_usage_is_missing(caplog: Any) -> None:
    """The per-turn INFO line is the lossless record: timings, counts, hashes.
    Missing usage is explicit (usage_calls=0 + dashes), never a 0% cache read."""
    from pcai_llm.api import routes_proxy

    started = 100.0
    telemetry = {
        "first_call_monotonic": 100.25,
        "first_token_monotonic": 101.5,
        "usage_seen": 2,
        "prompt_tokens": 1000,
        "cached_tokens": 800,
        "prefix_sha256": "a" * 64,
        "prefix_frozen": True,
        "prefix_outcome": "frozen-hit",
        "offered_tools_sha256": "b" * 64,
        "offered_tool_count": 3,
    }
    with caplog.at_level(logging.INFO, logger="pcai_llm.api.routes_proxy"):
        routes_proxy._observe_relay_turn("m1", "rid", "pref", started, 100.0, telemetry, 2, "ok")
    line = [r.getMessage() for r in caplog.records if "relay turn" in r.getMessage()][-1]
    assert "usage_calls=2" in line and "pre_upstream_ms=250" in line and "ttft_ms=1500" in line
    assert "turn_ms=" in line and "turn_ms=-1" not in line
    assert "prompt_tokens=1000 cached_tokens=800 cache_reuse_pct=80" in line
    assert "prefix_sha=" + "a" * 16 in line and "prefix_frozen=True prefix_outcome=frozen-hit" in line
    assert "offered_tools=3 offered_sha=" + "b" * 16 in line

    # usage missing on every call: the ratios are UNKNOWN, not zero.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="pcai_llm.api.routes_proxy"):
        routes_proxy._observe_relay_turn("m1", "rid2", "pref", started, 100.0, {"first_call_monotonic": 100.2}, 1, "ok")
    line2 = [r.getMessage() for r in caplog.records if "relay turn" in r.getMessage()][-1]
    assert "usage_calls=0" in line2 and "prompt_tokens=- cached_tokens=- cache_reuse_pct=-" in line2
    assert "ttft_ms=-1" in line2 and "turn_ms=-1" not in line2


def test_relay_metric_helpers_never_raise_on_bad_input() -> None:
    metrics.observe_relay_ttft("m", 1.5)
    metrics.observe_relay_pre_upstream("m", 0.2)
    metrics.observe_relay_turn("m", 3.0)
    metrics.observe_relay_cache("m", 1000, 900)
    metrics.observe_relay_cache("m", 1000, 5000)  # cached > prompt: clamped, never > 1.0
    metrics.observe_relay_cache("m", 0, 10)  # nothing to reuse: no observation
    metrics.observe_prefix_freeze("hit")
    metrics.observe_playbook_recall("injected", 0.05)
    for bad in (None, "x", float("nan"), -1.0):
        metrics.observe_relay_ttft("m", bad)  # type: ignore[arg-type]
        metrics.observe_relay_pre_upstream("m", bad)  # type: ignore[arg-type]
        metrics.observe_relay_turn("m", bad)  # type: ignore[arg-type]
        metrics.observe_playbook_recall("timeout", bad)  # type: ignore[arg-type]
