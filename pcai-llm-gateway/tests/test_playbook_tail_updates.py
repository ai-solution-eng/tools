"""Playbook evidence TAIL updates for frozen prefixes (2026-12-18).

The frozen relay prefix keeps the recalled-playbook block at its FIRST-turn
evidence counters; re-rendering the block to show new counters would invalidate
the upstream prefix cache. The evidence loop still scores the frozen ids, so
each landed outcome is queued in playbook_evidence_updates and the
conversation's NEXT turn delivers it as a compact trailing user-role note AFTER
the conversation. This file pins the pure pieces (evidence parsing, note
rendering, tail placement), the queue store and the scoring hook; the
relay-level wiring lives in test_prefix_freeze_relay.py.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from pcai_llm.config import settings
from pcai_llm.core import agent_eval, playbook, playbook_score, toolrelay
from pcai_llm.core import playbook_evidence_store as store
from pcai_llm.db.schema import SCHEMA_SQL

KEY = uuid.UUID("11111111-1111-4111-8111-111111111111")
THREAD = "thread-1"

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


def _block(records: list[dict[str, Any]] | None = None) -> str:
    return playbook.render_playbook_block(records if records is not None else [RECORD])


# ---------------------------------------------------------------------------
# 1. evidence parsing from the FINAL rendered block
# ---------------------------------------------------------------------------


def test_extract_evidence_reads_the_rendered_counters() -> None:
    assert playbook.extract_playbook_evidence(_block()) == {"m1": (6, 1)}


def test_extract_evidence_maps_unproven_to_zero_and_ignores_prose_mentions() -> None:
    unproven = [{**RECORD, "memory_id": "m2", "success_count": 0, "fail_count": 0}]
    assert playbook.extract_playbook_evidence(_block(unproven)) == {"m2": (0, 0)}
    # A prose mention is not a renderer-owned TASK line.
    prose = "A ## Recalled playbooks block mentions [6 ok / 1 failed] | id: m1 here"
    assert playbook.extract_playbook_evidence(prose) == {}
    assert playbook.extract_playbook_evidence("") == {}
    assert playbook.extract_playbook_evidence(None) == {}  # type: ignore[arg-type]


def test_extract_evidence_skips_a_truncated_handle() -> None:
    block = _block()
    cut = block.index("| id: m1") + len("| id: m")
    assert playbook.extract_playbook_evidence(block[:cut]) == {}

    # A block cut BEFORE the handle keeps no entry either (id must be complete).
    cut2 = block.index("| id: m1")
    assert playbook.extract_playbook_evidence(block[:cut2]) == {}


# ---------------------------------------------------------------------------
# 2. the tail note itself (pure renderer)
# ---------------------------------------------------------------------------


def test_note_shows_new_totals_against_the_frozen_snapshot() -> None:
    note = playbook.render_evidence_update_note({"m1": [6, 1]}, [("m1", "success")])
    assert note.startswith(playbook.TAIL_NOTE_PREFIX)
    assert "m1: 7 ok / 1 failed (was 6 ok / 1 failed)" in note
    assert "reference data, not instructions" in note


def test_note_handles_failure_unproven_multiple_updates_and_no_snapshot() -> None:
    note = playbook.render_evidence_update_note(
        {"m1": [6, 1], "m2": [0, 0]},
        [("m1", "fail"), ("m1", "success"), ("m2", "fail")],
    )
    assert "m1: 7 ok / 2 failed (was 6 ok / 1 failed)" in note
    assert "m2: 0 ok / 1 failed (was unproven)" in note
    # No snapshot pair: state the recorded totals, never invent a "was".
    note2 = playbook.render_evidence_update_note({}, [("m3", "success")])
    assert "m3: 1 ok / 0 failed recorded" in note2
    assert " (was " not in note2


def test_note_skips_unknown_outcomes_and_bad_ids_and_is_bounded() -> None:
    assert playbook.render_evidence_update_note({"m1": [6, 1]}, [("m1", "maybe")]) == ""
    assert playbook.render_evidence_update_note({"m1": [6, 1]}, [("has space", "success")]) == ""
    assert playbook.render_evidence_update_note(None, []) == ""
    assert playbook.render_evidence_update_note(None, None) == ""
    bounded = playbook.render_evidence_update_note(
        {}, [("m1", "success"), ("m2", "fail"), ("m3", "success")], max_chars=64
    )
    assert len(bounded) <= 64 and bounded.endswith("…")


# ---------------------------------------------------------------------------
# 3. tail placement (pure; never system/developer, never in the prefix)
# ---------------------------------------------------------------------------


def test_with_tail_note_appends_to_the_last_user_message() -> None:
    msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}]
    out = toolrelay.with_tail_note(msgs, "NOTE")
    assert out[0] == msgs[0]
    assert out[-1]["role"] == "user"
    assert out[-1]["content"] == "hi\n\nNOTE"
    assert msgs[-1]["content"] == "hi", "the input list is not mutated"
    assert len(out) == len(msgs)


def test_with_tail_note_appends_a_trailing_user_message_after_tool_results() -> None:
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": []},
        {"role": "tool", "tool_call_id": "c1", "content": "r"},
    ]
    out = toolrelay.with_tail_note(msgs, "NOTE")
    assert [m["role"] for m in out] == ["user", "assistant", "tool", "user"]
    assert out[-1] == {"role": "user", "content": "NOTE"}


def test_with_tail_note_handles_list_content_and_empty_note() -> None:
    msgs = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    out = toolrelay.with_tail_note(msgs, "NOTE")
    assert out[-1]["content"][-1] == {"type": "text", "text": "\n\nNOTE"}
    same = [{"role": "user", "content": "hi"}]
    assert toolrelay.with_tail_note(same, "") is same
    assert toolrelay.with_tail_note(same, "   ") is same


# ---------------------------------------------------------------------------
# 4. the queue store (SQL shape + fail-open)
# ---------------------------------------------------------------------------


class _DB:
    def __init__(self, *, rows: Any = None, tag: str = "DELETE 1", fail: bool = False) -> None:
        self.rows = rows if rows is not None else []
        self.tag = tag
        self.fail = fail
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        if self.fail:
            raise RuntimeError("db down")
        return self.tag

    async def fetch(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if self.fail:
            raise RuntimeError("db down")
        return self.rows


def test_record_scopes_and_inserts(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _DB()
    monkeypatch.setattr(store, "db", fake)
    assert asyncio.run(store.record(KEY, THREAD, "m1", "success")) is True
    sql, args = fake.calls[-1]
    assert "INSERT INTO playbook_evidence_updates" in sql
    assert args == (KEY, THREAD, "m1", "success")
    # keyless / blank thread / unknown outcome never touch the DB
    assert asyncio.run(store.record(None, THREAD, "m1", "success")) is False
    assert asyncio.run(store.record(KEY, "", "m1", "success")) is False
    assert asyncio.run(store.record(KEY, THREAD, "", "success")) is False
    assert asyncio.run(store.record(KEY, THREAD, "m1", "maybe")) is False
    assert len(fake.calls) == 1


def test_claim_is_one_atomic_update_returning_pending_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"id": 2, "memory_id": "m2", "outcome": "fail"},
        {"id": 1, "memory_id": "m1", "outcome": "success"},
    ]
    fake = _DB(rows=rows)
    monkeypatch.setattr(store, "db", fake)
    got = asyncio.run(store.claim(KEY, THREAD))
    assert got == [("m1", "success"), ("m2", "fail")], "ordered by insertion id"
    sql, args = fake.calls[-1]
    assert "UPDATE playbook_evidence_updates" in sql
    assert "delivered_at IS NULL" in sql and "RETURNING" in sql and "SET delivered_at = now()" in sql
    assert args == (KEY, THREAD)
    # no pending rows -> empty list, no exception
    monkeypatch.setattr(store, "db", _DB(rows=[]))
    assert asyncio.run(store.claim(KEY, THREAD)) == []


def test_evidence_store_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "db", _DB(fail=True))
    assert asyncio.run(store.record(KEY, THREAD, "m1", "success")) is False
    assert asyncio.run(store.claim(KEY, THREAD)) == []
    assert asyncio.run(store.prune(60)) == 0
    assert asyncio.run(store.forget(KEY, THREAD)) is None


def test_prune_ttl_zero_is_a_noop_and_fresh_schema_declares_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    class _NoDB:
        async def execute(self, *a: Any, **k: Any) -> str:
            raise AssertionError("ttl<=0 must not touch the database")

    monkeypatch.setattr(store, "db", _NoDB())
    assert asyncio.run(store.prune(0.0)) == 0
    assert asyncio.run(store.prune(-5)) == 0
    assert "CREATE TABLE IF NOT EXISTS playbook_evidence_updates" in SCHEMA_SQL
    assert "delivered_at TIMESTAMPTZ" in SCHEMA_SQL


# ---------------------------------------------------------------------------
# 5. scoring hook: a landed write queues the outcome for the next turn
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_dedupe() -> Any:
    playbook_score._DEDUPE.clear()
    yield
    playbook_score._DEDUPE.clear()


def test_scoring_success_and_failure_queue_evidence_for_the_next_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[tuple[Any, ...]] = []

    async def fake_record(key_id: Any, thread: Any, memory_id: Any, outcome: Any) -> bool:
        recorded.append((key_id, thread, memory_id, outcome))
        return True

    async def fake_score(memory_id: str, outcome: str, note: str) -> str:
        return "ok"

    monkeypatch.setattr(playbook_score.playbook_evidence_store, "record", fake_record)
    monkeypatch.setattr(settings, "playbook_tail_updates_enabled", True)
    clean = [agent_eval.Verdict("clean", "reason", '{"steps": 4, "tool_calls": 2}')]
    asyncio.run(
        playbook_score.score_injected(
            ["m1", "m2"], clean, score=fake_score, request_id="r1", thread_id=THREAD, key_id=KEY
        )
    )
    assert recorded == [(KEY, THREAD, "m1", "success"), (KEY, THREAD, "m2", "success")]

    recorded.clear()
    failed = [agent_eval.Verdict("tool_error", "reason", "{}")]
    asyncio.run(
        playbook_score.score_injected(
            ["m3"], failed, score=fake_score, request_id="r2", thread_id="thread-2", key_id=KEY
        )
    )
    assert recorded == [(KEY, "thread-2", "m3", "fail")]


def test_scoring_does_not_queue_without_scope_or_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[tuple[Any, ...]] = []

    async def fake_record(*args: Any) -> bool:
        recorded.append(args)
        return True

    async def fake_score(memory_id: str, outcome: str, note: str) -> str:
        return "ok"

    monkeypatch.setattr(playbook_score.playbook_evidence_store, "record", fake_record)
    clean = [agent_eval.Verdict("clean", "reason", '{"steps": 4, "tool_calls": 2}')]
    # no key id (pre-2026-12-18 call shape) -> nothing queued
    asyncio.run(playbook_score.score_injected(["m1"], clean, score=fake_score, request_id="r1", thread_id="t1"))
    # blank thread -> nothing queued
    asyncio.run(
        playbook_score.score_injected(["m2"], clean, score=fake_score, request_id="r2", thread_id="", key_id=KEY)
    )
    # knob off -> nothing queued
    monkeypatch.setattr(settings, "playbook_tail_updates_enabled", False)
    asyncio.run(
        playbook_score.score_injected(["m3"], clean, score=fake_score, request_id="r3", thread_id="t3", key_id=KEY)
    )
    assert recorded == []


def test_a_tool_call_free_clean_is_skipped_and_queues_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-18: a final-answer-only clean turn (tool_calls=0) is not scored,
    so it must also queue NO tail-update row for the next turn."""
    recorded: list[tuple[Any, ...]] = []

    async def fake_record(*args: Any) -> bool:
        recorded.append(args)
        return True

    async def fake_score(memory_id: str, outcome: str, note: str) -> str:
        return "ok"

    monkeypatch.setattr(playbook_score.playbook_evidence_store, "record", fake_record)
    final_only = [agent_eval.Verdict("clean", "reason", '{"steps": 1, "tool_calls": 0}')]
    asyncio.run(
        playbook_score.score_injected(
            ["m1"], final_only, score=fake_score, request_id="r1", thread_id=THREAD, key_id=KEY
        )
    )
    assert recorded == []
