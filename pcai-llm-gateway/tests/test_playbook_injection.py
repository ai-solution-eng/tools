"""Pre-task playbook injection: recall -> preamble block, fail-open everywhere.

The feature is the READ half of procedural memory: when
settings.playbook_inject_enabled is true the relay entry recalls the top-k
playbooks for the turn task signature and appends a compact block to the
gateway system prefix (with_system_prefix), so every model call of the turn
starts from the recalled procedures. Everything here is DB-free and
network-free: the mm-rag recall call is stubbed, and the integration tests
drive the REAL relay loop with a scripted model stream.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from pcai_llm.config import settings
from pcai_llm.core import playbook, playbook_score, toolrelay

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

TASK = "recover a stuck pod that will not terminate"


def _envelope(records: list[dict], **extra: Any) -> str:
    """The mm-rag recall_playbooks JSON envelope around these records."""
    payload: dict[str, Any] = {
        "dataset": "mem",
        "task": TASK,
        "count": len(records),
        "records": records,
        "conflicts": [],
    }
    payload.update(extra)
    return json.dumps(payload)


class _Recall:
    """Stub recall client: records calls, returns (or raises) a scripted answer."""

    def __init__(self, answer: Any = "") -> None:
        self.answer = answer
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, task: str, k: int) -> str:
        self.calls.append((task, k))
        if isinstance(self.answer, Exception):
            raise self.answer
        if callable(self.answer):
            return str(self.answer(task, k))
        return str(self.answer)


def _block(records: list[dict] | None = None, **kwargs: Any) -> str:
    """The block the helpers render for these records (default: RECORD)."""
    return playbook.render_playbook_block(
        playbook.parse_recall_records(_envelope(records if records is not None else [RECORD])),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# signature derivation (the playbook.py task_signature contract)
# ---------------------------------------------------------------------------


def test_derive_task_signature_collapses_whitespace_to_one_line() -> None:
    assert playbook.derive_task_signature("  recover   a stuck\n pod  ") == "recover a stuck pod"


def test_derive_task_signature_rejects_text_too_short() -> None:
    """Under SIGNATURE_MIN_CHARS there is no task to recall for."""
    assert playbook.derive_task_signature("short") == ""
    assert playbook.derive_task_signature("") == ""
    assert playbook.derive_task_signature(None) == ""  # type: ignore[arg-type]


def test_derive_task_signature_caps_at_the_recall_query_bound() -> None:
    """The 8..200 SIGNATURE bound is for STORED signatures; the recall QUERY is
    the full opening ask, capped at RECALL_TASK_MAX_CHARS (2000) since 2026-12-18."""
    assert playbook.RECALL_TASK_MAX_CHARS == 2000
    assert playbook.RECALL_TASK_MAX_CHARS > playbook.SIGNATURE_MAX_CHARS
    # a ~300-char ask is NOT cut at the stored-signature bound (200) any more
    mid = playbook.derive_task_signature("word " * 60)
    assert len(mid) > playbook.SIGNATURE_MAX_CHARS
    assert mid.startswith("word word")
    # the long ask is capped at the query bound, not left unbounded
    assert len(playbook.derive_task_signature("x" * 2500)) == playbook.RECALL_TASK_MAX_CHARS
    # and the 8-char minimum is unchanged
    assert playbook.derive_task_signature("short") == ""


def test_recall_query_reaches_the_store_beyond_the_signature_bound() -> None:
    """The store's relevance scoring must see more than the first 200 chars:
    recall_playbooks receives the full (collapsed, <=2000) opening ask as task."""
    long_ask = "recover a stuck pod " + "detail " * 60
    assert len(long_ask) > 400
    recall = _Recall(_envelope([RECORD]))
    asyncio.run(playbook.recall_playbook_block(long_ask, recall=recall))
    assert recall.calls, "the store was never called"
    assert recall.calls[0][0] == playbook.derive_task_signature(long_ask)
    assert len(recall.calls[0][0]) > 200
    assert "detail" in recall.calls[0][0]


# ---------------------------------------------------------------------------
# response parsing + success-rate filtering
# ---------------------------------------------------------------------------


def test_success_rate_prefers_store_score_then_recomputes_from_counters() -> None:
    assert playbook.playbook_success_rate({"score": 0.25}) == 0.25
    # no score: the SAME Laplace smoothing the store ranks by
    assert playbook.playbook_success_rate({"success_count": 6, "fail_count": 1}) == 7 / 9
    # untried reads the prior, never 0 or 1
    assert playbook.playbook_success_rate({}) == 0.5
    assert playbook.playbook_success_rate({"score": True}) == 0.5  # a bool is not a rate


def test_parse_records_accepts_envelope_and_bare_list() -> None:
    from_envelope = playbook.parse_recall_records(_envelope([RECORD]))
    from_list = playbook.parse_recall_records(json.dumps([RECORD]))
    assert [r["task_signature"] for r in from_envelope] == ["recover a stuck pod"]
    assert from_envelope == from_list


def test_parse_records_drops_unrenderable_and_malformed_rows() -> None:
    no_steps = {**RECORD, "playbook_key": "k2", "steps": []}
    no_signature = {**RECORD, "playbook_key": "k3", "task_signature": "  "}
    rows = [RECORD, no_steps, no_signature, "not a record", 7]
    assert len(playbook.parse_recall_records(_envelope(rows))) == 1  # type: ignore[arg-type]
    assert playbook.parse_recall_records("not json") == []
    assert playbook.parse_recall_records("") == []
    assert playbook.parse_recall_records("null") == []


def test_parse_records_dedupes_the_same_playbook() -> None:
    """One stored playbook is never injected twice in a turn."""
    dupes = [RECORD, dict(RECORD), {**RECORD, "steps": list(RECORD["steps"])}]
    assert len(playbook.parse_recall_records(_envelope(dupes), k=5)) == 1


def test_parse_records_applies_the_success_rate_floor() -> None:
    weak = {**RECORD, "playbook_key": "weak", "success_count": 1, "fail_count": 5, "score": 2 / 8}
    records = playbook.parse_recall_records(_envelope([RECORD, weak]), min_success_rate=0.5)
    assert len(records) == 1
    assert [r["task_signature"] for r in records] == ["recover a stuck pod"]
    assert playbook.parse_recall_records(_envelope([RECORD]), min_success_rate=0.0) != []
    assert playbook.parse_recall_records(_envelope([RECORD]), min_success_rate=0.99) == []


def test_parse_records_caps_at_k() -> None:
    rows = [{**RECORD, "playbook_key": "k" + str(i), "task_signature": "task number " + str(i)} for i in range(5)]
    assert len(playbook.parse_recall_records(_envelope(rows), k=2)) == 2
    assert playbook.parse_recall_records(_envelope(rows), k=0) == []


def test_parse_records_carries_store_relevance_fields_without_rendering_them() -> None:
    """2026-12-18: the store's matched/relevance/confidence/project ride on the
    parsed record for require_match + diagnostics; the block stays byte-identical."""
    row = {**RECORD, "matched": True, "relevance": 0.82, "confidence": 0.61, "project": "pcai-llm-gateway"}
    (parsed,) = playbook.parse_recall_records(_envelope([row]))
    assert parsed["matched"] is True
    assert parsed["relevance"] == 0.82
    assert parsed["confidence"] == 0.61
    assert parsed["project"] == "pcai-llm-gateway"
    # absent or junk fields read None / "" (NEVER coerced to False/0), and
    # nothing new is rendered: same block as the bare record
    junk = {**RECORD, "matched": "yes", "relevance": True, "confidence": None, "project": None}
    (bare,) = playbook.parse_recall_records(_envelope([junk]))
    assert bare["matched"] is None
    assert bare["relevance"] is None
    assert bare["confidence"] is None
    assert bare["project"] == ""
    assert playbook.render_playbook_block([parsed]) == playbook.render_playbook_block(
        playbook.parse_recall_records(_envelope([RECORD]))
    )
    # out-of-range store numbers are clamped, not echoed
    (clamped,) = playbook.parse_recall_records(_envelope([{**RECORD, "relevance": 7.5, "confidence": -2}]))
    assert clamped["relevance"] == 1.0
    assert clamped["confidence"] == 0.0


# ---------------------------------------------------------------------------
# rendering + the char cap
# ---------------------------------------------------------------------------


def test_render_block_carries_signature_steps_and_failure_modes() -> None:
    block = _block()
    assert block.startswith(playbook.PLAYBOOK_BLOCK_HEADER + "\n")
    assert "recover a stuck pod [6 ok / 1 failed]" in block
    assert "1. check finalizers" in block
    assert "2. delete the pod" in block
    assert "3. verify it reschedules" in block
    assert "AVOID: forcing deletion before the finalizer clears" in block
    assert block.endswith("\n")


def test_render_block_marks_unproven_evidence() -> None:
    fresh = {**RECORD, "success_count": 0, "fail_count": 0, "score": 0.5}
    assert "[unproven]" in _block([fresh])


def test_render_block_empty_store_is_empty() -> None:
    assert playbook.render_playbook_block([]) == ""
    assert playbook.render_playbook_block([{}]) == ""


def test_render_block_caps_and_marks_truncation() -> None:
    rows = [{**RECORD, "playbook_key": "k" + str(i)} for i in range(8)]
    records = playbook.parse_recall_records(_envelope(rows), k=8)
    assert len(records) == 8
    capped = playbook.render_playbook_block(records, max_chars=300)
    assert len(capped) <= 300
    assert playbook.TRUNCATION_MARKER in capped
    full = playbook.render_playbook_block(records, max_chars=100_000)
    assert playbook.TRUNCATION_MARKER not in full
    assert len(full) > 300


def test_render_block_with_no_room_for_the_marker_is_empty() -> None:
    rows = [{**RECORD, "playbook_key": "k" + str(i)} for i in range(8)]
    records = playbook.parse_recall_records(_envelope(rows), k=8)
    assert playbook.render_playbook_block(records, max_chars=5) == ""


# ---------------------------------------------------------------------------
# recall_playbook_block: fail open, always
# ---------------------------------------------------------------------------


def _recall_block(recall: Any, **kwargs: Any) -> str:
    return asyncio.run(playbook.recall_playbook_block(TASK, recall=recall, **kwargs))


def test_recall_block_happy_path() -> None:
    recall = _Recall(_envelope([RECORD]))
    block = _recall_block(recall, k=2, timeout_ms=500)
    assert block == _block()
    assert recall.calls == [(TASK, 2)]


def test_recall_block_empty_store_is_empty() -> None:
    assert _recall_block(_Recall(_envelope([]))) == ""
    assert _recall_block(_Recall("")) == ""
    assert _recall_block(_Recall("not json")) == ""


def test_recall_block_without_a_client_is_empty() -> None:
    assert _recall_block(None) == ""


def test_recall_block_short_task_never_calls_the_store() -> None:
    recall = _Recall(_envelope([RECORD]))
    assert asyncio.run(playbook.recall_playbook_block("tiny", recall=recall)) == ""
    assert recall.calls == []


def test_recall_block_timeout_logs_once_and_fails_open(caplog: Any) -> None:
    async def slow(task: str, k: int) -> str:
        await asyncio.sleep(1.0)
        return _envelope([RECORD])

    with caplog.at_level(logging.WARNING, logger="pcai_llm.core.playbook"):
        block = asyncio.run(playbook.recall_playbook_block(TASK, recall=slow, timeout_ms=20))
    assert block == ""
    warnings = [r for r in caplog.records if r.name == "pcai_llm.core.playbook"]
    assert len(warnings) == 1
    assert "timed out" in warnings[0].getMessage()


def test_recall_block_exception_logs_once_and_fails_open(caplog: Any) -> None:
    with caplog.at_level(logging.WARNING, logger="pcai_llm.core.playbook"):
        block = _recall_block(_Recall(RuntimeError("memory store down")))
    assert block == ""
    warnings = [r for r in caplog.records if r.name == "pcai_llm.core.playbook"]
    assert len(warnings) == 1
    assert "RuntimeError" in warnings[0].getMessage()


# ---------------------------------------------------------------------------
# the relay seam: _with_playbook_block
# ---------------------------------------------------------------------------


def _seam(monkeypatch: Any, recall: Any, **overrides: Any) -> tuple[str, dict[str, int]]:
    """Run the relay seam with the feature ON and a stubbed recall client."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", True)
    for name, value in overrides.items():
        monkeypatch.setattr(settings, name, value)
    calls = {"client": 0}

    async def _client(_key_id: Any) -> Any:
        calls["client"] += 1
        return recall

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _client)
    out = asyncio.run(
        toolrelay._with_playbook_block(
            "AGENT PROMPT\n", [{"role": "user", "content": TASK}], request_id="rid", key_id=None
        )
    )
    return out, calls


def test_disabled_path_is_byte_identical(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "playbook_inject_enabled", False)

    async def _must_not_be_built(_key_id: Any) -> Any:
        raise AssertionError("the recall client must not be built when the feature is off")

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _must_not_be_built)
    prefix = "AGENT PROMPT\nsecond line"
    out = asyncio.run(
        toolrelay._with_playbook_block(prefix, [{"role": "user", "content": TASK}], request_id="rid", key_id=None)
    )
    assert out is prefix  # the very same string: nothing was appended


def test_enabled_path_appends_the_block_after_the_prefix(monkeypatch: Any) -> None:
    recall = _Recall(_envelope([RECORD]))
    out, calls = _seam(monkeypatch, recall)
    assert out == "AGENT PROMPT\n" + _block()
    assert calls["client"] == 1
    assert recall.calls == [(TASK, settings.playbook_inject_k)]


def test_empty_store_returns_the_prefix_untouched(monkeypatch: Any) -> None:
    out, _calls = _seam(monkeypatch, _Recall(_envelope([])))
    assert out == "AGENT PROMPT\n"


def test_no_recall_client_returns_the_prefix_untouched(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "playbook_inject_enabled", True)

    async def _no_server(_key_id: Any) -> Any:
        return None

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _no_server)
    out = asyncio.run(
        toolrelay._with_playbook_block("P", [{"role": "user", "content": TASK}], request_id="rid", key_id=None)
    )
    assert out == "P"


def test_recall_client_failure_fails_open(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "playbook_inject_enabled", True)

    async def _registry_down(_key_id: Any) -> Any:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _registry_down)
    out = asyncio.run(
        toolrelay._with_playbook_block("P", [{"role": "user", "content": TASK}], request_id="rid", key_id=None)
    )
    assert out == "P"


def test_block_already_in_the_conversation_is_never_injected_twice(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "playbook_inject_enabled", True)

    async def _must_not_be_built(_key_id: Any) -> Any:
        raise AssertionError("a turn already carrying the block must not recall again")

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _must_not_be_built)
    messages = [{"role": "system", "content": _block()}, {"role": "user", "content": TASK}]
    out = asyncio.run(toolrelay._with_playbook_block("P", messages, request_id="rid", key_id=None))
    assert out == "P"


def test_relay_seam_honours_the_char_cap(monkeypatch: Any) -> None:
    rows = [{**RECORD, "playbook_key": "k" + str(i)} for i in range(6)]
    out, _calls = _seam(monkeypatch, _Recall(_envelope(rows)), playbook_inject_max_chars=120)
    assert out.startswith("AGENT PROMPT\n")
    block = out[len("AGENT PROMPT\n") :]
    assert 0 < len(block) <= 120
    assert playbook.TRUNCATION_MARKER in block


# ---------------------------------------------------------------------------
# the real relay loop: the prefix reaches every model call, once per turn
# ---------------------------------------------------------------------------


def _drive_relay(
    messages: list[dict],
    seen: list[list[dict]],
    *,
    model: list[dict] | None = None,
    grants: set[tuple[str, str]] | None = None,
    exec_results: list[tuple[bool, Any]] | None = None,
    catalog: list[dict] | None = None,
    **kwargs: Any,
) -> str:
    """Drive the PRODUCTION relay loop with a scripted model stream.

    `seen` collects the exact message list of every model call, which is
    where the gateway system prefix is observable.
    """
    script = model or [{"content": "done"}]
    counters = {"model": 0, "exec": 0}

    def stream_once(msgs: list[dict], tools: Any) -> Any:
        seen.append([dict(m) for m in msgs])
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
            # _Raw is the minimal httpx-shaped double the loop consumes.
            async for event in toolrelay.stream_model_call(_Raw()):  # type: ignore[arg-type]
                yield event

        return gen()

    async def execute(server: str, tool: str, arguments: dict) -> tuple[bool, Any]:
        results = exec_results or [(True, "")]
        result = results[min(counters["exec"], len(results) - 1)]
        counters["exec"] += 1
        return result

    async def run() -> Any:
        return [
            chunk
            async for chunk in toolrelay.relay_stream(
                messages,
                grants or set(),
                catalog or [],
                stream_once,
                execute,
                "rid",
                "m1",
                tool_weights={},
                **kwargs,
            )
        ]

    return b"".join(asyncio.run(run())).decode()


def test_relay_model_calls_are_byte_identical_when_disabled(monkeypatch: Any) -> None:
    """Requirement 1: the OFF path changes nothing the model sees."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", False)
    messages = [{"role": "user", "content": TASK}]
    seen: list[list[dict]] = []
    _drive_relay(messages, seen, system_prefix="AGENT PROMPT")
    assert seen == [toolrelay.with_system_prefix(messages, "AGENT PROMPT")]


def test_relay_injects_the_block_into_every_model_call_once_per_turn(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "playbook_inject_enabled", True)
    recall = _Recall(_envelope([RECORD]))

    async def _client(_key_id: Any) -> Any:
        return recall

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _client)
    arguments = json.dumps({"q": "pod"})
    model: list[dict] = [
        {
            "content": None,
            "tool_calls": [{"id": "c1", "function": {"name": "logsearch__search_logs", "arguments": arguments}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        {"content": "done"},
    ]
    messages = [{"role": "user", "content": TASK}]
    seen: list[list[dict]] = []
    _drive_relay(
        messages,
        seen,
        model=model,
        grants={("logsearch", "search_logs")},
        exec_results=[(True, {"hits": 1})],
        system_prefix="AGENT PROMPT",
    )
    # A prefix with no trailing newline gets a separator, so the operator prompt's
    # last line is never welded onto the injected header (cross-review P2, 2026-11-23).
    expected_prefix = "AGENT PROMPT\n" + _block()
    assert len(seen) == 2, "the tool round must reach a second model call"
    for model_call in seen:
        assert model_call[0] == {"role": "system", "content": expected_prefix}
    assert seen[0][1:] == messages
    assert len(seen[1]) > len(messages), "the tool result rode into the second call"
    # ONE recall for the whole turn: computed once, applied to every model call
    assert recall.calls == [(TASK, settings.playbook_inject_k)]


def test_relay_disabled_path_never_builds_a_recall_client(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "playbook_inject_enabled", False)

    async def _must_not_be_built(_key_id: Any) -> Any:
        raise AssertionError("disabled feature must not touch the memory server")

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _must_not_be_built)
    seen: list[list[dict]] = []
    text = _drive_relay([{"role": "user", "content": TASK}], seen, system_prefix="AGENT PROMPT")
    assert "done" in text
    assert seen == [toolrelay.with_system_prefix([{"role": "user", "content": TASK}], "AGENT PROMPT")]


# ---------------------------------------------------------------------------
# settings wiring at the seam
# ---------------------------------------------------------------------------


def test_relay_seam_wires_the_success_rate_floor(monkeypatch: Any) -> None:
    out, _calls = _seam(monkeypatch, _Recall(_envelope([RECORD])), playbook_inject_min_success_rate=0.99)
    assert out == "AGENT PROMPT\n", "a record under the operator floor must not be injected"


def test_relay_seam_wires_the_timeout(monkeypatch: Any) -> None:
    async def slow(task: str, k: int) -> str:
        await asyncio.sleep(1.0)
        return _envelope([RECORD])

    out, calls = _seam(monkeypatch, slow, playbook_inject_timeout_ms=20)
    assert out == "AGENT PROMPT\n", "a slow memory store must never hold the turn"
    assert calls["client"] == 1


def test_relay_seam_wires_k(monkeypatch: Any) -> None:
    recall = _Recall(_envelope([RECORD]))
    _seam(monkeypatch, recall, playbook_inject_k=7)
    assert recall.calls == [(TASK, 7)]


# ---------------------------------------------------------------------------
# the mm-rag binder: the distiller MCP path, no new client
# ---------------------------------------------------------------------------


class _FakeSession:
    """Records the MCP tools/call the binder makes; answers with one text block."""

    def __init__(self, calls: dict[str, Any], text: str, is_error: bool = False) -> None:
        self.calls = calls
        self.text = text
        self.is_error = is_error

    async def call_tool(self, name: str, arguments: dict) -> Any:
        self.calls["tool"] = name
        self.calls["arguments"] = arguments
        block = type("Block", (), {"text": self.text})()
        return type("Result", (), {"is_error": self.is_error, "content": [block]})()


def _patch_mcp_path(monkeypatch: Any, calls: dict[str, Any], *, text: str, is_error: bool = False) -> None:
    from pcai_llm.api import routes_mcp
    from pcai_llm.core import enroll_memory

    async def _resolve(server_name: str) -> dict[str, Any]:
        calls["server"] = server_name
        return {"name": server_name, "url": "http://mm-rag.test/mcp", "headers": {}}

    async def _headers(target: dict, key_id: Any = None) -> dict[str, str]:
        calls["key_id"] = key_id
        return {"X-API-Key": "k"}

    async def _session(url: str, headers: dict, operation: Any, timeout_s: float | None = None) -> Any:
        calls["url"] = url
        calls["headers"] = headers
        calls["timeout_s"] = timeout_s
        return await operation(_FakeSession(calls, text, is_error))

    monkeypatch.setattr(enroll_memory, "resolve_memory_server", _resolve)
    monkeypatch.setattr(routes_mcp, "resolve_mcp_headers", _headers)
    monkeypatch.setattr(routes_mcp, "_upstream_session", _session)


def test_recall_client_uses_the_distiller_mcp_path(monkeypatch: Any) -> None:
    calls: dict[str, Any] = {}
    _patch_mcp_path(monkeypatch, calls, text=_envelope([RECORD]))
    recall = asyncio.run(toolrelay._playbook_recall_client(None))
    assert recall is not None
    text = asyncio.run(recall("recover a stuck pod", 2))
    assert text == _envelope([RECORD])
    assert calls["server"] == settings.distiller_memory_server
    assert calls["url"] == "http://mm-rag.test/mcp"
    assert calls["headers"] == {"X-API-Key": "k"}
    assert calls["tool"] == playbook.RECALL_TOOL_DEFAULT
    assert calls["arguments"] == {"task": "recover a stuck pod", "k": 2}
    assert calls["timeout_s"] == settings.playbook_inject_timeout_ms / 1000.0


def test_recall_client_is_none_when_the_memory_server_is_absent(monkeypatch: Any) -> None:
    from pcai_llm.core import enroll_memory

    async def _resolve(_server_name: str) -> None:
        return None

    monkeypatch.setattr(enroll_memory, "resolve_memory_server", _resolve)
    assert asyncio.run(toolrelay._playbook_recall_client(None)) is None


def test_recall_client_reads_an_mcp_error_as_no_recall(monkeypatch: Any) -> None:
    calls: dict[str, Any] = {}
    _patch_mcp_path(monkeypatch, calls, text="refused", is_error=True)
    recall = asyncio.run(toolrelay._playbook_recall_client(None))
    assert recall is not None
    assert asyncio.run(recall("recover a stuck pod", 2)) == ""


# ---------------------------------------------------------------------------
# require-match: never inject the store's whole-store fallback (2026-12-12)
# ---------------------------------------------------------------------------
# The evidence loop SCORES what this block carries. The store answers a task it
# has nothing for with its WHOLE STORE (ranked by evidence, with a note saying
# so) - correct for an agent that asked, WRONG in a preamble: an unrelated
# procedure + a clean turn = FALSE SUCCESS evidence. require_match applies the
# store's own token rule and refuses that fallback.

OTHER_RECORD: dict[str, Any] = {
    "memory_id": "m2",
    "playbook_key": "k2",
    "task_signature": "rotate a database password",
    "applies_when": ["a credential expired"],
    "steps": ["rotate the secret in the vault", "restart every consumer"],
    "failure_modes": [],
    "success_count": 1,
    "fail_count": 0,
    "score": 2 / 3,
}


def test_task_tokens_mirror_the_store_tokenisation() -> None:
    """Same regex, same 2-char floor as mm-rag recall_playbooks._tokens."""
    assert playbook._task_tokens("Recover-a STUCK pod! v2") == {"recover", "stuck", "pod", "v2"}
    assert playbook._task_tokens(None) == set()  # type: ignore[arg-type]


def test_records_matching_keeps_only_a_real_token_overlap() -> None:
    records = playbook.parse_recall_records(_envelope([RECORD, OTHER_RECORD]), k=5)
    matched = playbook.records_matching(TASK, records)
    assert [r["memory_id"] for r in matched] == ["m1"]
    assert playbook.records_matching("an unrelated quantum task", records) == []
    assert playbook.records_matching("", records) == [], "no signature never matches"


def test_records_matching_reads_applies_when_too() -> None:
    """The store matches task_signature + applies_when; a fallback record whose
    signature says nothing but whose PRECONDITION names the task can still match
    on the shared CONTENT tokens (>=2 distinct here)."""
    record = {
        **RECORD,
        "task_signature": "handle the incident",
        "applies_when": ["a pod is Terminating on a stuck finalizer"],
    }
    parsed = playbook.parse_recall_records(_envelope([record]))
    assert "pod" not in record["task_signature"]
    # TASK content tokens: recover, stuck, pod, terminate; the precondition
    # shares pod + stuck -> 2 distinct content tokens.
    assert playbook.records_matching(TASK, parsed)


def test_records_matching_refuses_a_stopword_only_overlap() -> None:
    """2026-12-18: the old >=1-raw-token fallback matched on 'the'/'in' - a
    stopword overlap is NOT a match when the store omitted matched."""
    record = {**RECORD, "task_signature": "inspect the pod logs", "applies_when": []}
    parsed = playbook.parse_recall_records(_envelope([record]))
    # raw token overlap exists ("the"), content-token overlap does not
    assert playbook._task_tokens("fix the failing test") & playbook._task_tokens(record["task_signature"])
    assert playbook.records_matching("fix the failing test", parsed) == []
    # content tokens really are stopword-filtered
    assert playbook.content_tokens("fix the failing test") == {"failing", "test"}
    assert playbook.content_tokens("inspect the pod logs") == {"inspect", "pod", "logs"}


def test_records_matching_fallback_content_token_coverage_and_shared_count() -> None:
    """Fallback rule (no store matched): coverage >= 0.34 OR >=2 shared content tokens."""
    (two_of_six,) = playbook.parse_recall_records(
        _envelope([{**RECORD, "task_signature": "alpha beta", "applies_when": []}])
    )
    # 2 of 6 content tokens = 0.333 < 0.34, but >=2 distinct shared tokens -> match
    assert playbook.records_matching("alpha beta gamma delta epsilon zeta", [two_of_six])
    (one_of_four,) = playbook.parse_recall_records(
        _envelope([{**RECORD, "task_signature": "alpha", "applies_when": []}])
    )
    # 1 of 4 content tokens = 0.25, only 1 shared -> no match
    assert playbook.records_matching("alpha beta gamma delta", [one_of_four]) == []
    # 1 of 2 content tokens = 0.5 >= 0.34 -> match
    assert playbook.records_matching("alpha omega", [one_of_four])


def test_records_matching_trusts_a_store_supplied_matched_flag() -> None:
    """2026-12-18: the store's matched flag is authoritative. matched=True wins
    even with no lexical overlap (semantic match); matched=False loses even with
    an overlap; once ANY record carries the flag, unflagged records are not kept."""
    semantic = {**OTHER_RECORD, "memory_id": "m-sem", "matched": True}
    rejected = {**RECORD, "matched": False}
    omitted = {**RECORD, "memory_id": "m-omit", "playbook_key": "k-omit"}
    records = playbook.parse_recall_records(_envelope([semantic, rejected, omitted]), k=5)
    assert [r["memory_id"] for r in playbook.records_matching(TASK, records)] == ["m-sem"]
    # no matched flag anywhere -> the mirrored content-token fallback applies
    fallback = playbook.parse_recall_records(_envelope([RECORD, OTHER_RECORD]), k=5)
    assert [r["memory_id"] for r in playbook.records_matching(TASK, fallback)] == ["m1"]


def test_require_match_refuses_the_whole_store_fallback() -> None:
    """The store answered (records exist), nothing matched, require_match is on:
    no block, and the outcome is the DISTINCT no_match (the store is healthy)."""
    outcomes: list[str] = []
    block = asyncio.run(
        playbook.recall_playbook_block(
            TASK, recall=_Recall(_envelope([OTHER_RECORD])), require_match=True, on_outcome=outcomes.append
        )
    )
    assert block == ""
    assert outcomes == [playbook.INJECTION_NO_MATCH]
    # ... and the same response IS injected when the operator does not require a match
    fallback = asyncio.run(playbook.recall_playbook_block(TASK, recall=_Recall(_envelope([OTHER_RECORD]))))
    assert "rotate a database password" in fallback


def test_require_match_still_renders_the_matching_records() -> None:
    outcomes: list[str] = []
    block = asyncio.run(
        playbook.recall_playbook_block(
            TASK,
            recall=_Recall(_envelope([RECORD, OTHER_RECORD])),
            require_match=True,
            on_outcome=outcomes.append,
        )
    )
    assert "recover a stuck pod" in block
    assert "rotate a database password" not in block, "the off-signature record was injected"
    assert outcomes == [playbook.INJECTION_INJECTED], "one outcome per attempt"


def test_require_match_refuses_a_stopword_only_fallback_record() -> None:
    """Store omitted matched; the record shares only stopwords ('the') with the
    ask -> no injection, no_match. (Before 2026-12-18 this was injected.)"""
    record = {**OTHER_RECORD, "task_signature": "inspect the pod logs", "applies_when": []}
    outcomes: list[str] = []
    block = asyncio.run(
        playbook.recall_playbook_block(
            "fix the failing test",
            recall=_Recall(_envelope([record])),
            require_match=True,
            on_outcome=outcomes.append,
        )
    )
    assert block == ""
    assert outcomes == [playbook.INJECTION_NO_MATCH]


def test_require_match_trusts_the_store_matched_flag() -> None:
    """A semantic match (matched=True, no lexical overlap) IS injected; a
    matched=False record with overlap is not."""
    semantic = {**OTHER_RECORD, "memory_id": "m-sem", "matched": True}
    rejected = {**RECORD, "matched": False}
    outcomes: list[str] = []
    block = asyncio.run(
        playbook.recall_playbook_block(
            TASK,
            recall=_Recall(_envelope([semantic, rejected])),
            require_match=True,
            on_outcome=outcomes.append,
        )
    )
    assert "rotate a database password" in block
    assert "recover a stuck pod" not in block
    assert outcomes == [playbook.INJECTION_INJECTED]


# ---------------------------------------------------------------------------
# rendered-id extraction: score what the model SAW, not what was fetched
# ---------------------------------------------------------------------------


def test_extract_playbook_ids_reads_the_rendered_task_lines() -> None:
    assert playbook.extract_playbook_ids(_block()) == ["m1"]


def test_extract_playbook_ids_ignores_a_truncated_partial_id() -> None:
    """max_chars can cut mid-handle; a fragment cannot address a store row and a
    WRONG id would score someone else's procedure, so it is skipped."""
    block = _block()
    cut = block.index("| id: m1") + len("| id: m")
    assert block[cut - 1] == "m", "the cut landed inside the id"
    assert playbook.extract_playbook_ids(block[:cut]) == []
    assert playbook.extract_playbook_ids(block) == ["m1"], "the full block still parses"


def test_extract_playbook_ids_dedupes_and_preserves_order() -> None:
    block = (
        "## Recalled playbooks\n"
        "- TASK: first | id: m1\n"
        "- TASK: second | id: m2\n"
        "- TASK: first again | id: m1\n"
    )
    assert playbook.extract_playbook_ids(block) == ["m1", "m2"]
    assert playbook.extract_playbook_ids("") == []
    assert playbook.extract_playbook_ids(None) == []  # type: ignore[arg-type]
    assert playbook.extract_playbook_ids("- TASK: dangling | id: \n") == []


def test_ids_follow_the_FINAL_block_not_the_candidate_list() -> None:
    """WHY THE IDS COME FROM THE RENDERED TEXT: the char cap can cut whole records
    out of the block; scoring those would credit a procedure the model never saw."""
    rows = [
        {**RECORD, "playbook_key": "k" + str(i), "memory_id": "m" + str(i), "task_signature": "recover a stuck pod " + str(i)}
        for i in range(6)
    ]
    ids: list[str] = []
    block = asyncio.run(
        playbook.recall_playbook_block(TASK, recall=_Recall(_envelope(rows)), k=6, max_chars=260, ids_out=ids)
    )
    assert playbook.TRUNCATION_MARKER in block
    assert ids, "at least the first record must survive the char cap"
    assert ids == playbook.extract_playbook_ids(block), "ids must be the RENDERED ids"
    assert len(ids) < len(rows), "the cap did not cut any record out of this block (test is blind)"


# ---------------------------------------------------------------------------
# the relay seam + the loop: ids, thread, handback marker
# ---------------------------------------------------------------------------


def _seam_ids(monkeypatch: Any, records: list[dict], **overrides: Any) -> tuple[str, list[str]]:
    """Run the relay seam with the feature ON; return (prefix, rendered ids)."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", True)
    for name, value in overrides.items():
        monkeypatch.setattr(settings, name, value)
    recall = _Recall(_envelope(records))

    async def _client(_key_id: Any) -> Any:
        return recall

    monkeypatch.setattr(toolrelay, "_playbook_recall_client", _client)
    ids: list[str] = []
    out = asyncio.run(
        toolrelay._with_playbook_block(
            "AGENT PROMPT\n",
            [{"role": "user", "content": TASK}],
            request_id="rid",
            key_id=None,
            ids_out=ids,
        )
    )
    return out, ids


def test_relay_seam_publishes_the_rendered_ids(monkeypatch: Any) -> None:
    out, ids = _seam_ids(monkeypatch, [RECORD, OTHER_RECORD])
    assert out.startswith("AGENT PROMPT\n" + playbook.PLAYBOOK_BLOCK_HEADER)
    assert ids == ["m1", "m2"], "every rendered record's id, in block order"


def test_relay_seam_wires_the_require_match_knob(monkeypatch: Any) -> None:
    """The operator knob must reach core.playbook, and an all-fallback response
    must leave the prefix untouched AND publish no ids (nothing was rendered)."""
    out, ids = _seam_ids(monkeypatch, [OTHER_RECORD], playbook_inject_require_match=True)
    assert out == "AGENT PROMPT\n"
    assert ids == []
    # Off (the shipped default) the same response is injected - byte-identical
    # to the pre-2026-12-12 behaviour.
    out_off, ids_off = _seam_ids(monkeypatch, [OTHER_RECORD], playbook_inject_require_match=False)
    assert "rotate a database password" in out_off
    assert ids_off == ["m2"]


def test_relay_publishes_the_thread_fingerprint(monkeypatch: Any) -> None:
    """ONE fingerprint, computed once in the relay: the dedupe key must be the
    SAME stable thread the traces group by, never a second one derived later."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", False)
    messages = [{"role": "user", "content": TASK}]
    threads: list[str] = []
    _drive_relay(messages, [], thread_id_out=threads)
    assert threads == [toolrelay._thread_key(messages, None)]
    assert threads[0], "a user message yields a real fingerprint"


def test_relay_leaves_the_handback_marker_empty_on_a_normal_turn(monkeypatch: Any) -> None:
    """Empty == "this request terminated normally" is the scorer's permission to
    score; a normal turn must never set it."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", False)
    handbacks: list[bool] = []
    _drive_relay([{"role": "user", "content": TASK}], [], handback_out=handbacks)
    assert handbacks == []


def test_relay_marks_a_pure_client_handback(monkeypatch: Any) -> None:
    """A client handback is NOT the turn (the client executes and replays): the
    marker is what stops the scorer from recording success for work not yet done."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", False)
    client_tools = [{"type": "function", "function": {"name": "run_code", "parameters": {"type": "object"}}}]
    model = [
        {
            "content": None,
            "tool_calls": [{"id": "c1", "function": {"name": "run_code", "arguments": "{}"}}],
        }
    ]
    handbacks: list[bool] = []
    seen: list[list[dict]] = []
    _drive_relay(
        [{"role": "user", "content": TASK}],
        seen,
        model=model,
        client_tools=client_tools,
        handback_out=handbacks,
    )
    assert handbacks == [True]


def test_relay_marks_a_mixed_batch_handback(monkeypatch: Any) -> None:
    """The second handback terminal (client + cloud calls in one batch) must mark
    the request too, or that request would be scored as a terminal turn."""
    monkeypatch.setattr(settings, "playbook_inject_enabled", False)
    client_tools = [{"type": "function", "function": {"name": "run_code", "parameters": {"type": "object"}}}]
    catalog = [{"server": "logsearch", "tool": "search_logs", "description": "search"}]
    model = [
        {
            "content": None,
            "tool_calls": [
                {"id": "c1", "function": {"name": "run_code", "arguments": "{}"}},
                {"id": "c2", "function": {"name": "logsearch__search_logs", "arguments": "{}"}},
            ],
        }
    ]
    handbacks: list[bool] = []
    seen: list[list[dict]] = []
    text = _drive_relay(
        [{"role": "user", "content": TASK}],
        seen,
        model=model,
        grants={("logsearch", "search_logs")},
        catalog=catalog,
        client_tools=client_tools,
        exec_results=[(True, {"hits": 1})],
        handback_out=handbacks,
    )
    assert "handback" in text
    # BRANCH PROVER: the mixed terminal is the one under test. It is the only one
    # that emits the consolidated iteration event (the pure-client terminal has no
    # in-cluster results to summarise), so this assertion fails if the scenario
    # drifts onto the pure-client path and leaves the mixed append untested.
    assert '"event": "iteration"' in text
    assert handbacks == [True]


# ---------------------------------------------------------------------------
# the mm-rag outcome binder: same credential path as recall, no second client
# ---------------------------------------------------------------------------


def test_score_client_uses_the_distiller_mcp_path(monkeypatch: Any) -> None:
    calls: dict[str, Any] = {}
    _patch_mcp_path(monkeypatch, calls, text='{"status": "recorded"}')
    score = asyncio.run(toolrelay._playbook_score_client(None))
    assert score is not None
    note = "auto: agent_eval clean (request=rid)"
    text = asyncio.run(score("m1", "success", note))
    assert text == '{"status": "recorded"}'
    assert calls["server"] == settings.distiller_memory_server
    assert calls["url"] == "http://mm-rag.test/mcp"
    assert calls["headers"] == {"X-API-Key": "k"}
    assert calls["tool"] == playbook_score.SCORE_TOOL_DEFAULT
    assert calls["arguments"] == {"memory_id": "m1", "outcome": "success", "note": note}
    assert calls["timeout_s"] == settings.playbook_score_timeout_ms / 1000.0


def test_score_client_is_none_when_the_memory_server_is_absent(monkeypatch: Any) -> None:
    from pcai_llm.core import enroll_memory

    async def _resolve(_server_name: str) -> None:
        return None

    monkeypatch.setattr(enroll_memory, "resolve_memory_server", _resolve)
    assert asyncio.run(toolrelay._playbook_score_client(None)) is None


def test_score_client_reads_an_mcp_error_as_a_failed_write(monkeypatch: Any) -> None:
    """The binder collapses every failure to ""; core.playbook_score treats falsy
    text as a failed write, so the MCP error protocol never crosses that boundary."""
    calls: dict[str, Any] = {}
    _patch_mcp_path(monkeypatch, calls, text="refused", is_error=True)
    score = asyncio.run(toolrelay._playbook_score_client(None))
    assert score is not None
    assert asyncio.run(score("m1", "fail", "note")) == ""


def test_a_stale_record_renders_but_is_never_published_for_scoring() -> None:
    """A stale record still renders a TASK line - steps WITHHELD, line marked
    [stale], so an operator can see what was suppressed - which means its id IS in
    the block while the procedure was NOT injected. Publishing it would let the
    evidence loop score the one record the store deliberately withholds for being
    too old to trust: the model never saw the steps, and a clean turn would then
    credit a procedure it could not have followed."""
    stale_row = {**RECORD, "memory_id": "aged", "memory_ts": 1_600_000_000}  # 2020: far past any limit
    fresh_row = {**RECORD, "memory_id": "fresh"}
    ids: list[str] = []
    block = asyncio.run(
        playbook.recall_playbook_block(
            TASK,
            recall=_Recall(_envelope([fresh_row, stale_row])),
            k=4,
            stale_after_days=90,
            ids_out=ids,
        )
    )
    # Operator visibility: the withheld record is still SHOWN, with its id.
    assert "id: aged" in block, "the stale handle must still render - if it does not, this test is blind"
    # ...but it is not published for scoring. The renderer puts [stale] AFTER the
    # id, so the line-terminator rule already rejects that handle; the record-level
    # filter is what keeps this true if the rendering order ever changes.
    assert ids == ["fresh"], "a stale record's steps were withheld, so it must never be scored"
