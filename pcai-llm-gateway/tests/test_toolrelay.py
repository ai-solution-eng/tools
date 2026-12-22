"""Server-side tool-use relay: guards, ACL enforcement inside the loop,
ledger settle per hop, and the SSE event stream."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest

from pcai_llm.core import toolrelay
from pcai_llm.core.toolrelay import RelayGuard, parse_tool_name, tools_payload

CATALOG = [
    {"server": "logsearch", "tool": "search_logs", "description": "search"},
    {"server": "applygate", "tool": "plan_apply", "description": "plan"},
]


# --- pure pieces ---


def test_tools_payload_uses_double_underscore() -> None:
    tools = tools_payload(CATALOG)
    assert tools[0]["function"]["name"] == "logsearch__search_logs"
    assert tools[1]["function"]["name"] == "applygate__plan_apply"


def test_parse_tool_name() -> None:
    assert parse_tool_name("logsearch__search_logs") == ("logsearch", "search_logs")
    assert parse_tool_name("no_separator") is None
    assert parse_tool_name("__bad") is None


def test_alias_granted_gateway_name_resolves_harness_prefix() -> None:
    """The name-duality fix: a model call under the harness's own connection
    prefix (opencode registers the gateway as mcp__pcai-llm-gateway__...) that
    suffix-matches a GRANTED gateway tool resolves to that (server, tool)."""
    catalog = [{"server": "mm-rag", "tool": "search_memory", "description": "d"}]
    assert toolrelay.alias_granted_gateway_name("mm-rag__search_memory", catalog) == ("mm-rag", "search_memory")
    assert toolrelay.alias_granted_gateway_name("mcp__pcai-llm-gateway__mm-rag__search_memory", catalog) == (
        "mm-rag",
        "search_memory",
    )
    # one-hop client convention still aliases (parse already strips mcp__, but
    # a bare mcp__logsearch__search_logs call must resolve, not error)
    assert toolrelay.alias_granted_gateway_name("mcp__mm-rag__search_memory", catalog) == ("mm-rag", "search_memory")


def test_alias_granted_gateway_name_never_guesses() -> None:
    """Only UNIQUE full-name matches alias: a name matching no grant, or a
    bare tool name (substring luck must not hijack a call), stays None — the
    unknown-tool path. Server-qualified tails disambiguate (a__search and
    b__search are different full names), but a name whose tails collapse to
    SEVERAL different grants is ambiguous and aliases nothing."""
    catalog = [
        {"server": "mm-rag", "tool": "search_memory", "description": "d"},
        {"server": "mm-rag", "tool": "get_dataset_info", "description": "d"},
    ]
    assert toolrelay.alias_granted_gateway_name("ghost__x", catalog) is None
    assert toolrelay.alias_granted_gateway_name("search_memory", catalog) is None  # bare tool: no full-name match
    # same TOOL name on two servers: mcp__conn__search's left-trimmed tails
    # collapse ambiguously — but the server-qualified spelling still resolves
    dual = [
        {"server": "a", "tool": "search", "description": "d"},
        {"server": "b", "tool": "search", "description": "d"},
    ]
    assert toolrelay.alias_granted_gateway_name("mcp__conn__a__search", dual) == ("a", "search")
    assert toolrelay.alias_granted_gateway_name("mcp__conn__b__search", dual) == ("b", "search")


def test_guard_max_iterations() -> None:
    # The legacy max_iterations NAME is now a BUDGET in fractional units: one
    # neutral call charges 1.0, so a 2.0 budget runs two calls and aborts on
    # the third. Distinct arguments — the identical-call loop guard must not
    # be what fires here.
    g = RelayGuard(max_iterations=2, wall_clock_s=60)
    assert g.check(0, [{"function": {"name": "a__b", "arguments": '{"i": 0}'}}]) == ""
    assert g.check(1, [{"function": {"name": "a__b", "arguments": '{"i": 1}'}}]) == ""
    assert g.check(2, [{"function": {"name": "a__b", "arguments": '{"i": 2}'}}]) == (
        "tool budget exhausted (3.00/2.00 units)"
    )


def test_guard_loop_detection() -> None:
    g = RelayGuard(max_iterations=10, wall_clock_s=60)
    tc = [{"function": {"name": "a__b", "arguments": '{"x":1}'}}]
    assert g.check(0, tc) == ""
    assert "loop detected" in g.check(1, tc)  # identical call repeated
    # different args -> not a loop
    g2 = RelayGuard(10, 60)
    assert g2.check(0, tc) == ""
    assert g2.check(1, [{"function": {"name": "a__b", "arguments": '{"x":2}'}}]) == ""


def test_guard_wall_clock() -> None:
    import time

    g = RelayGuard(max_iterations=10, wall_clock_s=0.0)
    time.sleep(0.01)
    assert "wall-clock" in g.check(0, [])


# --- full loop (async, mocked model + executor) ---


def _stream_relay(model_side_effects, exec_side_effects, **kwargs):
    """Drive relay_stream (the PRODUCTION loop — run_relay was deleted as a
    drifted duplicate, audit finding 20) with scripted SSE model responses
    + executor results; returns the full SSE text + executor call count."""
    calls = {"exec": 0}
    idx = {"n": 0}  # PER-RELAY model-call counter (a stream_once-local reset
    # would replay the first effect on every iteration)
    # Optional capture of the tools array offered on EACH model call. The
    # hybrid tool surface's whole contract is "what the model was offered",
    # and that is only observable here (2026-10-28).
    offered = kwargs.pop("offered", None)
    # Optional capture of the MESSAGE LIST each model call saw: the gateway's
    # system prefix (playbook block, relay-surface hint) is only observable here.
    msgs_seen = kwargs.pop("msgs_seen", None)

    def stream_once(msgs, tools):
        if offered is not None:
            offered.append(tools)
        if msgs_seen is not None:
            msgs_seen.append(msgs)
        call_idx = idx["n"]
        idx["n"] += 1
        r = model_side_effects[min(call_idx, len(model_side_effects) - 1)]

        async def raw_chunks():
            chunks = []
            if r.get("content"):
                chunks.append({"choices": [{"delta": {"content": r["content"]}}]})
            for tc in r.get("tool_calls") or []:
                chunks.append({"choices": [{"delta": {"tool_calls": [{"index": 0, **tc}]}}]})
            if "usage" in r:
                chunks.append({"usage": r["usage"]})
            for c in chunks:
                yield b"data: " + json.dumps(c).encode() + b"\n\n"

        class R:
            async def aiter_bytes(self):
                async for b in raw_chunks():
                    yield b

        async def gen():
            async for ev in toolrelay.stream_model_call(R()):
                yield ev

        return gen()

    async def execute(server, tool, args):
        r = exec_side_effects[min(calls["exec"], len(exec_side_effects) - 1)]
        calls["exec"] += 1
        return r

    import asyncio

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                kwargs.pop("messages", [{"role": "user", "content": "go"}]),
                kwargs.pop("grants"),
                kwargs.pop("catalog", CATALOG),
                stream_once,
                execute,
                "rid",
                kwargs.pop("model", "m1"),
                **kwargs,
            )
        ]

    text = b"".join(asyncio.run(run())).decode()
    return text, calls


def test_relay_executes_tool_and_returns_final() -> None:
    model = [
        {
            "content": None,
            "tool_calls": [{"id": "c1", "function": {"name": "logsearch__search_logs", "arguments": '{"q":"gpu"}'}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        {"content": "found 3 results"},
    ]
    text, _calls = _stream_relay(
        model,
        [(True, {"hits": 3})],
        grants={("logsearch", "search_logs")},
    )
    # the tool result was fed back and the final answer streamed
    assert '"event": "tool_call"' in text and '"ok": true' in text
    assert "found 3 results" in text
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_denies_ungranted_tool_inside_loop() -> None:
    model = [
        {
            "content": None,
            "tool_calls": [{"id": "c1", "function": {"name": "applygate__apply_manifest", "arguments": "{}"}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        {"content": "ok, skipping"},
    ]
    text, calls = _stream_relay(
        model,
        [(True, "should never run")],
        grants={("logsearch", "search_logs")},  # applygate NOT granted
    )
    assert calls["exec"] == 0, "ungranted tool must NOT execute"
    assert '"detail": "denied by ACL"' in text
    assert "ok, skipping" in text
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_aborts_on_loop_and_asks_model_to_wrap_up() -> None:
    model = [
        {
            "content": None,
            "tool_calls": [{"id": "c1", "function": {"name": "logsearch__search_logs", "arguments": '{"q":"same"}'}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        {
            "content": None,
            "tool_calls": [{"id": "c2", "function": {"name": "logsearch__search_logs", "arguments": '{"q":"same"}'}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },  # identical -> loop
        {"content": "final wrap-up"},
    ]
    text, _ = _stream_relay(model, [(True, "r")], grants={("logsearch", "search_logs")})
    assert '"event": "guard"' in text and "loop detected" in text
    # protocol compliance (audit finding 13): the wrap-up answer is ONE
    # chunk carrying THE terminal finish_reason — not per-delta stops
    assert '"finish_reason": "stop"' in text
    assert text.count('"finish_reason": "stop"') == 1
    assert "final wrap-up" in text
    assert text.rstrip().endswith("data: [DONE]")


# ---------------------------------------------------------------------------
# streaming machinery
# ---------------------------------------------------------------------------


def _sse(chunks: list[dict]) -> Any:
    async def gen():
        for c in chunks:
            yield b"data: " + json.dumps(c).encode() + b"\n\n"

    return gen()


def test_parse_sse_handles_split_lines() -> None:
    """Line reassembly across chunk boundaries. The pre-filter (perf audit)
    applies to REASSEMBLED lines: the first fragment carries no marker, the
    completed line does — it must still parse (regression guard for the
    filter running per-chunk by mistake)."""
    import asyncio

    async def raw():
        yield b'data: {"a":'
        yield b'1, "usage": {"total_tokens": 5}}\n'
        yield b'data: {"a": 2, "choices": [{"delta": {"content": "x"}}]}\n\n'
        yield b"data: [DONE]\n"

    async def run():
        return [o async for o in toolrelay.parse_sse_payloads(raw())]

    assert asyncio.run(run()) == [
        {"a": 1, "usage": {"total_tokens": 5}},
        {"a": 2, "choices": [{"delta": {"content": "x"}}]},
    ]


def test_parse_sse_skips_comments_but_parses_every_data_line() -> None:
    """SSE comment/keepalive lines are skipped; every `data:` line is parsed.

    REPLACES the old prefilter test (audit 2026-10-26, CUT 1). That test pinned a
    raw BYTE-marker gate which ran BEFORE json.loads and dropped any line that did
    not contain one of four literal markers. The gate was unsound: a reasoning
    delta under the `reasoning` or `reasoning_text` spelling (both accepted by
    pi-ai, the DSH client library) matched no marker and was discarded unparsed,
    so the model's thinking vanished silently. Any field added later would be
    lost the same way. The cheap, sound gate is the `data:` prefix itself.
    """
    import asyncio

    async def raw():
        yield b": ping\n\n"
        yield b'data: {"choices":[{"delta":{},"finish_reason":null}]}\n\n'
        yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        yield b'data: {"usage": {"prompt_tokens": 1, "completion_tokens": 2}}\n\n'

    async def run():
        return [o async for o in toolrelay.parse_sse_payloads(raw())]

    parsed = asyncio.run(run())
    # The comment line is dropped; the empty-delta line now parses (it is a
    # no-op downstream) rather than being silently skipped.
    assert parsed == [
        {"choices": [{"delta": {}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": "hi"}}]},
        {"usage": {"prompt_tokens": 1, "completion_tokens": 2}},
    ]


@pytest.mark.parametrize("key", ["reasoning_content", "reasoning", "reasoning_text"])
def test_parse_sse_keeps_every_reasoning_key_spelling(key: str) -> None:
    """Regression (audit 2026-10-26, CUT 1): the relay must relay a reasoning
    delta under ANY spelling pi-ai accepts. The old byte-marker prefilter kept
    only `reasoning_content` and silently dropped the other two."""
    import asyncio
    import json as _json

    payload = {"choices": [{"delta": {key: "thinking..."}}]}

    async def raw():
        yield ("data: " + _json.dumps(payload) + "\n\n").encode()

    async def run():
        return [o async for o in toolrelay.parse_sse_payloads(raw())]

    assert asyncio.run(run()) == [payload]


@pytest.mark.parametrize("key", ["reasoning_content", "reasoning", "reasoning_text"])
def test_stream_model_call_emits_reasoning_for_every_key(key: str) -> None:
    """The assembled stream must surface reasoning under any accepted spelling."""
    import asyncio
    import json as _json

    chunks = [
        {"choices": [{"delta": {key: "because..."}}]},
        {"choices": [{"delta": {"content": "done"}}]},
    ]

    class R:
        async def aiter_bytes(self):
            for c in chunks:
                yield ("data: " + _json.dumps(c) + "\n\n").encode()

    async def run():
        return [ev async for ev in toolrelay.stream_model_call(R())]

    events = asyncio.run(run())
    assert ("reasoning", "because...") in events
    assert ("content", "done") in events


def test_stream_model_call_assembles_fragmented_tool_calls() -> None:
    """vLLM streams tool_calls as argument FRAGMENTS across deltas — the
    assembler must reconstruct them (regression for the streaming relay)."""
    import asyncio

    chunks = [
        {"choices": [{"delta": {"reasoning_content": "thinking..."}}]},
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "c1",
                                "type": "function",
                                "function": {"name": "logsearch__search_logs", "arguments": '{"q":'},
                            }
                        ]
                    }
                }
            ]
        },
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"gpu"}'}}]}}]},
        {
            "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4},
        },
    ]

    class R:
        async def aiter_bytes(self):
            for c in chunks:
                yield b"data: " + json.dumps(c).encode() + b"\n\n"

    async def run():
        return [e async for e in toolrelay.stream_model_call(R())]

    events = asyncio.run(run())
    kinds = [k for k, _ in events]
    assert kinds == ["reasoning", "usage", "tool_calls"]
    tc = dict(events)["tool_calls"][0]
    assert tc["id"] == "c1"
    assert tc["function"]["name"] == "logsearch__search_logs"
    assert json.loads(tc["function"]["arguments"]) == {"q": "gpu"}


def test_relay_stream_emits_thinking_and_final() -> None:
    import asyncio

    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1
        if calls["n"] == 1:

            async def gen1():
                class R:
                    async def aiter_bytes(self):
                        yield b'data: {"choices":[{"delta":{"reasoning_content":"hmm"}}]}\n\n'
                        yield b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c","function":{"name":"logsearch__search_logs","arguments":"{}"}}]}}]}\n\n'

                resp = R()
                async for ev in toolrelay.stream_model_call(resp):
                    yield ev

            return gen1()

        async def gen2():
            class R:
                async def aiter_bytes(self):
                    yield b'data: {"choices":[{"delta":{"content":"done"}}]}\n\n'

            resp = R()
            async for ev in toolrelay.stream_model_call(resp):
                yield ev

        return gen2()

    async def execute(server, tool, args):
        return True, {"ok": 1}

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "m",
            )
        ]

    out = asyncio.run(run())
    text = b"".join(out).decode()
    assert '"thinking"' in text and '"iteration": 0' in text
    assert '"event": "tool_call"' in text.replace("tool_call", "tool_call") or '"tool_call"' in text
    assert "done" in text and "[DONE]" in text
    # mixed-mode visibility: thinking AND tool steps dual-emit as native
    # reasoning_content deltas so OpenAI-compatible clients render the loop
    assert "reasoning_content" in text
    assert "[tool] logsearch__search_logs" in text


def test_relay_stream_merges_client_tools() -> None:
    """The caller's own tools ride along UNDER the MCP catalog at every model
    call — the relay must not silently strip the harness's tools."""
    import asyncio

    seen: list[list[dict] | None] = []

    def stream_once(msgs, tools):
        seen.append(tools)

        async def gen():
            yield ("content", "ok")
            yield ("usage", {"prompt_tokens": 1, "completion_tokens": 1})

        return gen()

    async def execute(server, tool, args):
        return True, {}

    client_tools = [{"type": "function", "function": {"name": "bash"}}]
    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                set(),
                [],
                stream_once,
                execute,
                "rid",
                "m",
                client_tools=client_tools,
            )
        )
    )
    assert b"[DONE]" in b"".join(out)
    names = [t["function"]["name"] for t in (seen[0] or [])]
    assert "bash" in names


def test_relay_stream_hands_back_client_tool_calls() -> None:
    """A mixed batch (client tool + MCP tool in one model turn) runs the MCP
    half IN-LOOP and hands back the client half, with the MCP results
    injected as content so they survive into the client's replayed history —
    the old drop-the-MCP-half design silently ate those calls."""
    import asyncio

    executed: list[tuple[str, str]] = []

    def stream_once(msgs, tools):
        async def gen():
            yield ("content", "editing the file now")
            yield (
                "tool_calls",
                [
                    {"id": "c1", "type": "function", "function": {"name": "edit", "arguments": '{"path": "x"}'}},
                    {"id": "c2", "type": "function", "function": {"name": "logsearch__search_logs", "arguments": "{}"}},
                ],
            )

        return gen()

    async def execute(server, tool, args):
        executed.append((server, tool))
        return True, {"found": "stuff"}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
                client_tools=[{"type": "function", "function": {"name": "edit"}}],
            )
        )
    )
    text = b"".join(out).decode()
    assert executed == [("logsearch", "search_logs")]  # MCP half executed in-loop
    assert '"handback"' in text and '"name": "edit"' in text
    assert '"delta": {"content": "editing the file now"}' in text  # narration streamed live
    assert "[tool result] logsearch__search_logs" in text  # result survives the handback
    assert '{\\"found\\": \\"stuff\\"}' in text  # result payload (JSON-escaped inside the SSE frame)
    assert '"finish_reason": "tool_calls"' in text
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_streams_content_live() -> None:
    """The final answer must stream piece-by-piece as the model writes it —
    not arrive as one post-generation blob ('I typically start reading the
    output when it comes')."""
    import asyncio

    def stream_once(msgs, tools):
        async def gen():
            yield ("content", "part one. ")
            yield ("content", "part two. ")
            yield ("content", "part three.")
            yield ("usage", {"prompt_tokens": 1, "completion_tokens": 3})

        return gen()

    async def execute(server, tool, args):
        return True, {}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                set(),
                [],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    text = b"".join(out).decode()
    content_deltas = [line for line in text.splitlines() if '"delta": {"content": "part' in line]
    assert len(content_deltas) == 3  # three live pieces, not one blob
    assert '"finish_reason": "stop"' in text
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_stuck_model_call_closes_cleanly(monkeypatch) -> None:
    """A queued/wedged upstream must NOT park the relay for the full 600s
    upstream timeout: the per-call budget (wall-clock guard) fires, the client
    gets a guard event + visible error chunk + [DONE] — never a silent dead
    socket (the 'relay model appears to hang' incident)."""
    import asyncio
    import time as _time

    from pcai_llm.config import settings as _settings

    monkeypatch.setattr(_settings, "tool_relay_wall_clock_s", 0.05)  # budget floor is 1.0s

    def stream_once(msgs, tools):
        async def gen():
            await asyncio.sleep(30)  # wedged upstream: never yields
            yield ("content", "unreachable")

        return gen()

    async def execute(server, tool, args):
        return True, {}

    started = _time.monotonic()
    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                set(),
                [],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    elapsed = _time.monotonic() - started
    text = b"".join(out).decode()
    assert elapsed < 10, f"relay parked {elapsed:.1f}s on a wedged upstream"
    assert '"event": "guard"' in text and "timed out" in text
    assert "relay model call timed out" in text
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_guard_clamps_to_ingress_timeout(monkeypatch) -> None:
    """Guardrail for the 600s default: a wall clock at/above the Istio
    virtualService timeout (600s) would make a burned budget RACE the ingress
    504 — the client gets an unparseable gateway error instead of the relay's
    clean guard event + error chunk + [DONE]. RelayGuard must clamp its
    deadline to upstream_timeout_s minus headroom, whatever the env says."""
    import time as _time

    from pcai_llm.config import settings as _settings

    monkeypatch.setattr(_settings, "tool_relay_wall_clock_s", 99999.0)
    g = toolrelay.RelayGuard(8, _settings.tool_relay_wall_clock_s)
    assert g.deadline - _time.monotonic() <= (
        _settings.upstream_timeout_s - _settings.tool_relay_ingress_headroom_s + 0.1
    )
    # small values pass through untouched (the clamp is a CEILING only)
    monkeypatch.setattr(_settings, "tool_relay_wall_clock_s", 5.0)
    g2 = toolrelay.RelayGuard(8, 5.0)
    assert g2.deadline - _time.monotonic() <= 5.1


def test_relay_stream_wedged_upstream_closes_inside_ingress_budget(monkeypatch) -> None:
    """The 600s-default variant of the wedge test: even with the raised
    budget, a wedged upstream must hit the (clamped) guard and close the
    stream cleanly well inside the ingress timeout — guard event, error
    chunk, [DONE]."""
    import asyncio
    import time as _time

    from pcai_llm.config import settings as _settings

    monkeypatch.setattr(_settings, "tool_relay_wall_clock_s", 600.0)
    monkeypatch.setattr(_settings, "upstream_timeout_s", 2.0)  # clamp -> ~1.7s guard
    monkeypatch.setattr(_settings, "tool_relay_ingress_headroom_s", 0.3)

    def stream_once(msgs, tools):
        async def gen():
            await asyncio.sleep(60)  # wedged: outlives the clamped budget
            yield ("content", "unreachable")

        return gen()

    async def execute(server, tool, args):
        return True, {}

    started = _time.monotonic()
    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                set(),
                [],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    elapsed = _time.monotonic() - started
    text = b"".join(out).decode()
    assert elapsed < _settings.upstream_timeout_s, f"relay parked {elapsed:.1f}s past the ingress clamp"
    assert "relay model call timed out" in text
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_emits_keepalive_during_slow_call(monkeypatch) -> None:
    """While a model call streams slowly, SSE comment keepalives must flow so
    proxy/ingress idle timers don't reap the connection."""
    import asyncio

    monkeypatch.setattr(toolrelay, "KEEPALIVE_S", 0.05)

    def stream_once(msgs, tools):
        async def gen():
            await asyncio.sleep(0.3)  # silent longer than one keepalive slice
            yield ("content", "late")
            yield ("usage", {"prompt_tokens": 1, "completion_tokens": 1})

        return gen()

    async def execute(server, tool, args):
        return True, {}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                set(),
                [],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    text = b"".join(out).decode()
    assert ": keepalive" in text
    assert "late" in text and "[DONE]" in text


def test_relay_stream_timeout_retries_then_succeeds(monkeypatch) -> None:
    """Retry feature: a bounded model call that expired on timeout (the
    prefill-queueing case) gets ONE bounded retry per turn instead of killing
    the turn — a retry guard event announces it, keepalives flow during the
    retry attempt, and its answer completes the turn. Each attempt settles
    separately (the timed-out attempt keeps its error model_usage), and no
    attempt runs after the retry succeeded."""
    import asyncio

    from pcai_llm.config import settings as _settings

    monkeypatch.setattr(_settings, "tool_relay_call_retries", 1)
    monkeypatch.setattr(toolrelay, "KEEPALIVE_S", 0.05)

    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1
        if calls["n"] == 1:

            async def gen1():
                await asyncio.sleep(0.01)  # dies inside the first keepalive slice
                raise TimeoutError("model call exceeded its 570s budget")
                yield ("content", "")  # pragma: no cover — makes this a generator

            return gen1()

        async def gen2():
            await asyncio.sleep(0.3)  # silent longer than one keepalive slice
            yield ("content", "the real answer")
            yield ("usage", {"prompt_tokens": 5, "completion_tokens": 7})

        return gen2()

    async def execute(server, tool, args):
        return True, {}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                set(),
                [],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    text = b"".join(out).decode()
    assert calls["n"] == 2, "exactly one retry; no attempt after the success"
    assert '"event": "guard", "detail": "model call timed out' in text
    assert "retrying (1 of 1 retries left" in text and "s budget)" in text
    assert text.count('"event": "model_usage"') == 2  # per attempt: error settle + retry settle
    assert ": keepalive" in text  # attempt 1 died pre-slice, so these rode the retry
    assert "the real answer" in text
    assert "(model error: relay model call timed out)" not in text
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_retry_timeout_falls_through_to_clean_close(monkeypatch) -> None:
    """The retry is bounded: if the RETRY also expires, the stream falls
    through to today's clean close — guard event carrying the retry's own
    timeout, visible error chunk, [DONE] — and never attempts a third call."""
    import asyncio

    from pcai_llm.config import settings as _settings

    monkeypatch.setattr(_settings, "tool_relay_call_retries", 1)
    monkeypatch.setattr(toolrelay, "KEEPALIVE_S", 0.05)

    calls = {"n": 0}

    def stream_once(msgs, tools):
        n = calls["n"] = calls["n"] + 1

        async def gen():
            await asyncio.sleep(0.01)
            raise TimeoutError(f"model call exceeded its {n} budget")
            yield ("content", "")  # pragma: no cover — makes this a generator

        return gen()

    async def execute(server, tool, args):
        return True, {}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                set(),
                [],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    text = b"".join(out).decode()
    assert calls["n"] == 2, "one retry, never a third attempt"
    assert "retrying (1 of 1 retries left" in text
    assert '"event": "guard", "detail": "model call exceeded its 2 budget"' in text
    assert "(model error: relay model call timed out)" in text
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_no_retry_when_wall_clock_exhausted(monkeypatch) -> None:
    """A timeout with the wall clock already burned gets NO retry (a doomed
    attempt against a still-queued endpoint is worse than failing now):
    straight to today's clean close."""
    import asyncio
    import time as _time

    from pcai_llm.config import settings as _settings

    monkeypatch.setattr(_settings, "tool_relay_call_retries", 1)
    monkeypatch.setattr(_settings, "tool_relay_wall_clock_s", 0.05)  # guard deadline ~now

    def stream_once(msgs, tools):
        async def gen():
            await asyncio.sleep(30)  # wedged upstream: never yields
            yield ("content", "unreachable")

        return gen()

    async def execute(server, tool, args):
        return True, {}

    started = _time.monotonic()
    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                set(),
                [],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    elapsed = _time.monotonic() - started
    text = b"".join(out).decode()
    assert elapsed < 10, f"relay parked {elapsed:.1f}s on a wedged upstream"
    assert "retrying" not in text
    assert "(model error: relay model call timed out)" in text
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_call_retries_zero_is_today_behavior(monkeypatch) -> None:
    """tool_relay_call_retries=0 = pre-retry behavior byte-for-byte: the
    first bounded-call timeout closes the stream immediately — no retry
    event, no second model call."""
    import asyncio

    from pcai_llm.config import settings as _settings

    monkeypatch.setattr(_settings, "tool_relay_call_retries", 0)
    monkeypatch.setattr(toolrelay, "KEEPALIVE_S", 0.05)

    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1

        async def gen():
            await asyncio.sleep(0.01)
            raise TimeoutError("model call exceeded its 570s budget")
            yield ("content", "")  # pragma: no cover — makes this a generator

        return gen()

    async def execute(server, tool, args):
        return True, {}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                set(),
                [],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    text = b"".join(out).decode()
    assert calls["n"] == 1
    assert "retrying" not in text
    assert '"event": "guard", "detail": "model call exceeded its 570s budget"' in text
    assert "(model error: relay model call timed out)" in text
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_hands_back_mcp_prefixed_client_tools() -> None:
    """DSH/opencode expose their OWN MCP servers as mcp__<server>__<tool>.
    parse_tool_name strips that prefix, so the name parses as gateway-shaped —
    handback must test offered-name membership FIRST or the client's MCP
    servers are hijacked into the gateway ACL and denied in-loop (live
    incident: 'denied: k8s-hardened-g2-mcp/triage is not granted' instead of
    local execution)."""
    import asyncio

    executed: list[tuple[str, str]] = []

    def stream_once(msgs, tools):
        async def gen():
            yield (
                "tool_calls",
                [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "mcp__k8s-hardened-g2-mcp__triage", "arguments": "{}"},
                    }
                ],
            )

        return gen()

    async def execute(server, tool, args):
        executed.append((server, tool))
        return True, {}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
                client_tools=[
                    {"type": "function", "function": {"name": "mcp__k8s-hardened-g2-mcp__triage"}},
                ],
            )
        )
    )
    text = b"".join(out).decode()
    assert executed == []  # never touched the gateway executor
    assert '"handback"' in text
    assert "mcp__k8s-hardened-g2-mcp__triage" in text
    assert "denied" not in text  # the ACL path must NOT fire for offered tools
    assert '"finish_reason": "tool_calls"' in text
    assert text.rstrip().endswith("data: [DONE]")


def test_shadow_client_mcp_drops_unambiguous_twins() -> None:
    """A client MCP tool whose tool name matches exactly one granted gateway
    tool is shadowed (dropped from the OFFER) — the model calls the in-cluster
    variant and skips the client's VPN hop. The reverse map enables
    protocol-true handback rewrites on mixed batches."""
    client_tools = [
        {"type": "function", "function": {"name": "mcp__logsearch__search_logs"}},
        {"type": "function", "function": {"name": "bash"}},  # plain: never shadows
        {"type": "function", "function": {"name": "mcp__workbench__write_file"}},  # no twin
    ]
    catalog = [
        {"server": "logsearch", "tool": "search_logs", "description": "d"},
        {"server": "logsearch", "tool": "get_pod_logs", "description": "d"},
    ]
    kept, reverse = toolrelay.shadow_client_mcp(client_tools, catalog)
    names = [t["function"]["name"] for t in kept]
    assert "mcp__logsearch__search_logs" not in names  # shadowed — cloud twin offered instead
    assert "bash" in names and "mcp__workbench__write_file" in names
    assert reverse == {"logsearch__search_logs": "mcp__logsearch__search_logs"}


def test_shadow_client_mcp_drops_double_prefixed_gateway_twins() -> None:
    """opencode wraps the gateway's own /mcp under a connection prefix:
    mcp__pcai-llm-gateway__<server>__<tool>. The one-hop split saw tool name
    '<server>__<tool>' and matched NOTHING, so the model was offered BOTH
    spellings of the same tool and history replay taught it the bare one the
    harness refuses — the live 'unknown tool mm-rag__search_memory' storm.
    Suffix matching dedupes the offer AND populates the mixed-batch rewrite."""
    client_tools = [
        {"type": "function", "function": {"name": "mcp__pcai-llm-gateway__mm-rag__search_memory"}},
        {"type": "function", "function": {"name": "bash"}},  # plain: never shadows
        {"type": "function", "function": {"name": "mcp__other-svc__get_dataset_info"}},  # not a gateway tail
    ]
    catalog = [{"server": "mm-rag", "tool": "search_memory", "description": "d"}]
    kept, reverse = toolrelay.shadow_client_mcp(client_tools, catalog)
    names = [t["function"]["name"] for t in kept]
    assert "mcp__pcai-llm-gateway__mm-rag__search_memory" not in names  # shadowed — suffix twin
    assert "bash" in names and "mcp__other-svc__get_dataset_info" in names
    assert reverse == {"mm-rag__search_memory": "mcp__pcai-llm-gateway__mm-rag__search_memory"}


def test_shadow_client_mcp_keeps_ambiguous_and_respects_kill_switch(monkeypatch) -> None:
    from pcai_llm.config import settings as _settings

    client_tools = [{"type": "function", "function": {"name": "mcp__x__search_logs"}}]
    ambiguous = [
        {"server": "logsearch", "tool": "search_logs", "description": "d"},
        {"server": "other", "tool": "search_logs", "description": "d"},
    ]
    # two gateway servers own the same tool name — not unambiguous, keep client
    kept, reverse = toolrelay.shadow_client_mcp(client_tools, ambiguous)
    assert kept == client_tools and reverse == {}
    # kill switch: shadowing off → the client variant stays offered
    monkeypatch.setattr(_settings, "tool_relay_shadow_mcp", False)
    kept, reverse = toolrelay.shadow_client_mcp(client_tools, [{"server": "logsearch", "tool": "search_logs"}])
    assert kept == client_tools and reverse == {}


def test_relay_stream_mixed_batch_rewrites_twins_for_client_execution() -> None:
    """Mixed batch (client tool + cloud tool with a client twin): NOTHING
    executes in-cluster — the cloud name is REWRITTEN to the client's twin and
    the whole batch hands back, so the client executes everything and the
    replayed history pairs every call with a proper role=tool result. (The
    execute+content-inject design made the history lie — observed live as an
    infinite re-issue loop.)"""
    import asyncio

    executed: list[tuple[str, str]] = []

    def stream_once(msgs, tools):
        async def gen():
            yield (
                "tool_calls",
                [
                    {"id": "c1", "type": "function", "function": {"name": "edit", "arguments": '{"path": "x"}'}},
                    {"id": "c2", "type": "function", "function": {"name": "logsearch__search_logs", "arguments": "{}"}},
                ],
            )

        return gen()

    async def execute(server, tool, args):
        executed.append((server, tool))
        return True, {"found": "stuff"}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
                client_tools=[
                    {"type": "function", "function": {"name": "edit"}},
                    {"type": "function", "function": {"name": "mcp__logsearch__search_logs"}},
                ],
            )
        )
    )
    text = b"".join(out).decode()
    assert executed == []  # nothing ran in-cluster — the client executes both
    assert '"handback"' in text
    assert '"name": "edit"' in text
    assert '"name": "mcp__logsearch__search_logs"' in text  # rewritten to the client's twin
    assert "[tool result]" not in text  # no in-loop execution, nothing to inject
    assert '"finish_reason": "tool_calls"' in text
    assert text.rstrip().endswith("data: [DONE]")


def test_loop_guard_blocks_identical_calls_across_requests(monkeypatch) -> None:
    """The relay's in-loop detection is per-request; the handback moved part
    of the loop into the HARNESS (each handback = a new request). Identical
    (server, tool, args) calls >=5x in 10 minutes must be refused without
    executing — the cross-request circuit breaker."""
    from pcai_llm.api import routes_proxy

    monkeypatch.setattr(routes_proxy, "_loop_guard", {})
    kid = "key-1"
    args = {"q": "same"}
    for _ in range(routes_proxy._LOOP_GUARD_MAX_HITS):
        assert routes_proxy.loop_guard_check(kid, "logsearch", "search_logs", args) is None
    reason = routes_proxy.loop_guard_check(kid, "logsearch", "search_logs", args)
    assert reason is not None and "loop guard" in reason and "logsearch/search_logs" in reason
    # different args → different fingerprint → allowed
    assert routes_proxy.loop_guard_check(kid, "logsearch", "search_logs", {"q": "different"}) is None
    # different key → allowed
    assert routes_proxy.loop_guard_check("key-2", "logsearch", "search_logs", args) is None


def test_relay_stream_offer_shadows_but_handback_still_accepts_old_name() -> None:
    """Shadowing changes only the OFFER: the model is shown the in-cluster
    twin, but a history-imitating call under the client's original name still
    handbacks (correct, just slower) — never a denial."""
    import asyncio

    offered: list[list[dict] | None] = []
    executed: list[tuple[str, str]] = []

    calls = {"n": 0}

    def stream_once(msgs, tools):
        offered.append(tools)
        calls["n"] += 1

        async def gen():
            if calls["n"] == 1:  # model takes the bait: cloud twin
                yield (
                    "tool_calls",
                    [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "logsearch__search_logs", "arguments": "{}"},
                        }
                    ],
                )
            else:  # next turn replays history: model imitates the OLD name
                yield (
                    "tool_calls",
                    [
                        {
                            "id": "c2",
                            "type": "function",
                            "function": {"name": "mcp__logsearch__search_logs", "arguments": "{}"},
                        }
                    ],
                )

        return gen()

    async def execute(server, tool, args):
        executed.append((server, tool))
        return True, {}

    out1 = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
                client_tools=[{"type": "function", "function": {"name": "mcp__logsearch__search_logs"}}],
            )
        )
    )
    # turn 1: twin offered (client variant shadowed); the model called the
    # CLOUD name in a PURE cloud batch → executes IN-CLUSTER (the shadowing
    # payoff — no VPN hop, and the loop guard sees the call)
    offered_names = [t["function"]["name"] for t in (offered[0] or [])]
    assert "logsearch__search_logs" in offered_names
    assert "mcp__logsearch__search_logs" not in offered_names
    text1 = b"".join(out1).decode()
    assert executed == [("logsearch", "search_logs")]
    assert b'"event": "tool_call"' in b"".join(out1)
    # iteration 1 yields the OLD-name call (scripted) → that one handbacks
    assert '"handback"' in text1 and '"name": "mcp__logsearch__search_logs"' in text1
    assert "denied" not in text1
    assert text1.rstrip().endswith("data: [DONE]")

    # turn 2 (simulated): old name NOT offered anymore — but still handbacks
    out2 = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
                client_tools=[{"type": "function", "function": {"name": "mcp__logsearch__search_logs"}}],
            )
        )
    )
    text2 = b"".join(out2).decode()
    assert executed == [
        ("logsearch", "search_logs")
    ]  # unchanged since phase 1 — old-name call handbacks, never executes
    assert '"handback"' in text2 and "mcp__logsearch__search_logs" in text2
    assert "denied" not in text2


def test_relay_stream_pure_cloud_batch_executes_incluster_despite_twins() -> None:
    """Regression (found live): a batch containing ONLY cloud-named calls with
    client twins must execute IN-CLUSTER — rewriting it into a handback sent
    every shadowed call over the client's VPN, starved the executor, and the
    loop guard never armed. Twin-rewrite is for MIXED batches only."""
    import asyncio

    executed: list[tuple[str, str]] = []

    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1

        async def gen():
            if calls["n"] == 1:
                yield (
                    "tool_calls",
                    [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "logsearch__search_logs", "arguments": "{}"},
                        }
                    ],
                )
            else:
                yield ("content", "done")
                yield ("usage", {"prompt_tokens": 1, "completion_tokens": 1})

        return gen()

    async def execute(server, tool, args):
        executed.append((server, tool))
        return True, {"ok": 1}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
                client_tools=[{"type": "function", "function": {"name": "mcp__logsearch__search_logs"}}],
            )
        )
    )
    text = b"".join(out).decode()
    assert executed == [("logsearch", "search_logs")]  # executed IN-CLUSTER
    assert '"event": "tool_call"' in text
    assert '"handback"' not in text  # pure cloud batch — no handback
    assert "done" in text and text.rstrip().endswith("data: [DONE]")


def test_relay_stream_aliases_harness_prefixed_ghost_call() -> None:
    """The name-duality failure (observed live): a conversation replayed after
    the offer-merge teaches the model the harness's own prefixed spelling —
    it calls mcp__pcai-llm-gateway__mm-rag__search_memory, which parses to a
    bogus server 'mcp' and errored 'unknown tool'. A call whose suffix
    matches a GRANTED gateway tool now executes the in-cluster twin instead
    (still grant-gated) — the model gets its result, the harness gets no
    unknown-tool error."""
    import asyncio

    executed: list[tuple[str, str]] = []

    def stream_once(msgs, tools):
        async def gen():
            yield (
                "tool_calls",
                [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "mcp__pcai-llm-gateway__mm-rag__search_memory", "arguments": '{"q": "x"}'},
                    }
                ],
            )

        return gen()

    async def execute(server, tool, args):
        executed.append((server, tool))
        return True, {"hits": 1}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("mm-rag", "search_memory")},
                [{"server": "mm-rag", "tool": "search_memory", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    text = b"".join(out).decode()
    assert executed == [("mm-rag", "search_memory")]  # aliased to the granted twin
    assert '"event": "tool_call"' in text
    assert "unknown tool" not in text


def test_relay_stream_unknown_gateway_shaped_call_hints_granted_names() -> None:
    """A gateway-SHAPED call that matches NO granted tool denies with the
    granted-name list appended — the model can self-correct in one step
    instead of re-trying spellings blind. (ghost__tool parses to
    (ghost, tool); the alias leaves it; the ACL gate refuses with the hint.)"""
    import asyncio

    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1

        async def gen():
            if calls["n"] == 1:
                yield (
                    "tool_calls",
                    [{"id": "c1", "type": "function", "function": {"name": "ghost__tool", "arguments": "{}"}}],
                )
            else:
                yield ("content", "giving up")
                yield ("usage", {"prompt_tokens": 1, "completion_tokens": 1})

        return gen()

    async def execute(server, tool, args):
        return True, {}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    text = b"".join(out).decode()
    # the SSE wire carries the short pcai event; the GRANTED hint rides the
    # role=tool message the next model call consumes — drive one more turn to
    # see the hint in the history the loop replays upstream.
    assert '"tool_error"' in text and '"denied by ACL"' in text

    seen: list[list[dict]] = []
    calls2 = {"n": 0}

    def stream_once2(msgs, tools):
        seen.append(list(msgs))
        calls2["n"] += 1

        async def gen():
            if calls2["n"] == 1:
                yield (
                    "tool_calls",
                    [{"id": "c1", "type": "function", "function": {"name": "ghost__tool", "arguments": "{}"}}],
                )
            else:
                yield ("content", "giving up")
                yield ("usage", {"prompt_tokens": 1, "completion_tokens": 1})

        return gen()

    asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once2,
                execute,
                "rid",
                "m",
            )
        )
    )
    history = [m for m in seen[1] if m.get("role") == "tool"]
    assert history and "granted tools: logsearch__search_logs" in history[0]["content"]


def test_relay_stream_aliases_double_prefixed_ungranted_parse() -> None:
    """The actual live shape: mcp__pcai-llm-gateway__mm-rag__search_memory
    PARSES (single-strip yields a bogus 'pcai-llm-gateway' server) and would
    deny by ACL. The alias must also fire on the parsed-but-ungranted path —
    the suffix resolves to the granted twin, which then executes."""
    import asyncio

    executed: list[tuple[str, str]] = []

    def stream_once(msgs, tools):
        async def gen():
            yield (
                "tool_calls",
                [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "mcp__pcai-llm-gateway__logsearch__search_logs", "arguments": "{}"},
                    }
                ],
            )

        return gen()

    async def execute(server, tool, args):
        executed.append((server, tool))
        return True, {"ok": 1}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
            )
        )
    )
    text = b"".join(out).decode()
    assert executed == [("logsearch", "search_logs")]
    assert "denied" not in text and "unknown tool" not in text


def test_relay_stream_client_loop_guard_blocks_handback_loop() -> None:
    """Handback-path calls never reach the executor's loop guard — a harness
    loop repeating the same client call was invisible. The client-side guard
    refuses the fingerprint and feeds the refusal to the model IN-LOOP (a
    self-correction signal), so the turn ends with an answer, not another
    blind handback."""
    import asyncio

    executed: list[tuple[str, str]] = []
    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1

        async def gen():
            if calls["n"] == 1:
                yield (
                    "tool_calls",
                    [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"cmd": "same"}'}}],
                )
            else:
                yield ("content", "wrapping up")
                yield ("usage", {"prompt_tokens": 1, "completion_tokens": 1})

        return gen()

    async def execute(server, tool, args):
        executed.append((server, tool))
        return True, {}

    def guard(name: str, args: dict) -> str | None:
        if name == "bash":
            return "loop guard: identical call bash made 6x in 10m — change approach"
        return None

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                set(),
                [],
                stream_once,
                execute,
                "rid",
                "m",
                client_tools=[{"type": "function", "function": {"name": "bash"}}],
                client_loop_guard=guard,
            )
        )
    )
    text = b"".join(out).decode()
    assert executed == []  # refused in-loop — never handed back
    assert '"event": "guard"' in text and "loop guard" in text
    assert "wrapping up" in text  # the model self-corrected and answered
    assert '"finish_reason": "tool_calls"' not in text  # no handback happened
    assert text.rstrip().endswith("data: [DONE]")


# ---------------------------------------------------------------------------
# No-op run_code guard (2026-12-15)
# ---------------------------------------------------------------------------
# Measured live: the model had all 18 aegis + 8 seaweedfs tools offered on
# every step and still emitted 17 consecutive run_code programs whose body was
# inspect("..."). The gateway handed each one back; the harness executed it and
# answered "ok", which was indistinguishable from progress. These tests pin the
# relay-side fix: refuse the placeholder IN-LOOP (role=tool corrective result),
# abort after a bounded number of refusals, and leave tool-using programs alone.

RUN_CODE_CLIENT_TOOL = {"type": "function", "function": {"name": "run_code"}}


def test_run_code_noop_reason_flags_only_the_placeholder_shape() -> None:
    """The placeholder screen is narrow: literal print calls only (even when
    the printed prose or a comment mentions tools/return/new), never a program
    that can reach a tool, a retained variable/helper, or do other work."""
    for code in (
        'inspect("get_scan next");',
        '// placeholder removed\ninspect("x");\n',
        'inspect("call tools directly at top level")',
        'inspect("the aegis tools will answer next; return the result")',
        "inspect(12345)",
        'console.log("next")',
        "inspect(`waiting for approval`)",
        "inspect(`I will call the aegis tools next and return`)",
        "inspect(`see http://example.invalid/x`)",
    ):
        reason = toolrelay.run_code_noop_reason("run_code", {"code": code, "description": "x"})
        assert reason is not None, code
        assert "invokes no tool" in reason
    for code in (
        # can reach a tool
        'inspect(await tools.bash({description: "x", command: "ls"}))',
        'const { bash } = tools; await bash({description: "x", command: "ls"});',
        "inspect(await tools.__schema())",
        'const t = tools; await t.bash({description: "x", command: "ls"});',
        # retained REPL state / helpers / local variables
        "await myHelper();",
        "inspect(await myHelper())",
        "inspect(myHelper())",
        "inspect(retainedVar)",
        "inspect(state.count)",
        "state.count += 1; inspect(state.count)",
        'const text = fs.readFileSync(p, "utf8"); inspect(text)',
        'const msg = "next"; inspect(msg)',
        "inspect(`${x} items`)",
        # a // inside a template literal must not swallow the real call after it
        'inspect(`see http://x`); inspect(await tools.bash({description: "x", command: "ls"}))',
        "const f = () => 1; f();",
        "",
    ):
        assert toolrelay.run_code_noop_reason("run_code", {"code": code}) is None, code
    # only a client tool named run_code with a code argument is screened
    assert toolrelay.run_code_noop_reason("bash", {"code": 'inspect("x")'}) is None
    assert toolrelay.run_code_noop_reason("run_code", {}) is None
    assert toolrelay.run_code_noop_reason("run_code", {"code": 42}) is None


def test_relay_stream_refuses_noop_run_code_in_loop_and_model_recovers() -> None:
    """A placeholder run_code handback is answered in-loop with a role=tool
    refusal, never handed to the client; the model can then make the relay call
    it had reasoned about."""
    seen: list = []
    model = [
        {
            "content": None,
            "tool_calls": [
                {
                    "id": "noop1",
                    "function": {
                        "name": "run_code",
                        "arguments": json.dumps(
                            {"code": 'inspect("I will call aegis__get_scan next");', "description": "Placeholder"}
                        ),
                    },
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        {
            "content": None,
            "tool_calls": [
                {
                    "id": "relay1",
                    "function": {"name": "logsearch__search_logs", "arguments": json.dumps({"q": "aegis"})},
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        {"content": "found the scan result"},
    ]
    text, calls = _stream_relay(
        model,
        [(True, {"hits": 1})],
        grants={("logsearch", "search_logs")},
        client_tools=[RUN_CODE_CLIENT_TOOL],
        msgs_seen=seen,
    )
    assert calls["exec"] == 1, "the follow-up relay call must run in-cluster"
    assert '"handback"' not in text
    assert "invokes no tool" in text and '"event": "guard"' in text
    assert "found the scan result" in text
    # the model saw the refusal as a role=tool result before its next call
    second = [m for m in seen[1] if m.get("role") == "tool"]
    assert any("invokes no tool" in str(m.get("content", "")) for m in second)
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_aborts_after_repeated_noop_run_code() -> None:
    """A model that keeps emitting placeholders is bounded: the third no-op in
    one relay request aborts the turn (guard event + wrap-up), so the harness
    never receives the no-op loop at all."""
    seen: list = []

    def noop(call_id: str, text: str) -> dict:
        return {
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "function": {
                        "name": "run_code",
                        "arguments": json.dumps({"code": f'inspect("{text}");', "description": "Placeholder"}),
                    },
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        }

    model = [
        noop("n1", "next"),
        noop("n2", "still next"),
        noop("n3", "again"),
        {"content": "stopped: only placeholders were emitted"},
    ]
    text, calls = _stream_relay(
        model,
        [],
        grants=set(),
        client_tools=[RUN_CODE_CLIENT_TOOL],
        msgs_seen=seen,
    )
    assert calls["exec"] == 0
    assert '"handback"' not in text
    assert text.count("invokes no tool") >= 2  # the two under-cap refusals
    assert "loop guard:" in text and "no-op run_code" in text
    assert "stopped: only placeholders were emitted" in text
    # the third placeholder was answered by the abort (halt instruction), and
    # the wrap-up call saw it as a role=tool result.
    wrap = [m for m in seen[3] if m.get("role") == "tool"]
    assert any("Tool use halted: loop guard:" in str(m.get("content", "")) for m in wrap)
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_repeated_identical_noop_aborts_without_duplicate_results() -> None:
    """Repeating the SAME placeholder must not both answer it and then abort
    the same batch (which would emit two role=tool entries for one id): the
    answered ids are excluded from the guard check and the abort hygiene."""
    seen: list = []

    def noop(call_id: str) -> dict:
        return {
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "function": {
                        "name": "run_code",
                        "arguments": json.dumps({"code": 'inspect("same placeholder");', "description": "Placeholder"}),
                    },
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        }

    model = [noop("dup1"), noop("dup2"), noop("dup3"), {"content": "stopped after duplicate placeholders"}]
    text, calls = _stream_relay(
        model,
        [],
        grants=set(),
        client_tools=[RUN_CODE_CLIENT_TOOL],
        msgs_seen=seen,
    )
    assert calls["exec"] == 0
    assert '"handback"' not in text
    assert "loop guard:" in text and "no-op run_code" in text
    assert "stopped after duplicate placeholders" in text
    wrap_tools = [m for m in seen[3] if m.get("role") == "tool"]
    ids = [m.get("tool_call_id") for m in wrap_tools]
    assert sorted(ids) == ["dup1", "dup2", "dup3"], "one role=tool result per call, no duplicates"
    assert "invokes no tool" in str(wrap_tools[0].get("content")) + str(wrap_tools[1].get("content"))
    assert "Tool use halted: loop guard:" in str(wrap_tools[2].get("content"))
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_still_hands_back_a_tool_using_run_code() -> None:
    """A run_code program that can reach local tools is a real handback; the
    no-op screen must not touch it."""
    model = [
        {
            "content": None,
            "tool_calls": [
                {
                    "id": "local1",
                    "function": {
                        "name": "run_code",
                        "arguments": json.dumps(
                            {
                                "code": 'inspect(await tools.bash({description: "list", command: "ls"}))',
                                "description": "List files",
                            }
                        ),
                    },
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        {"content": "never reached"},
    ]
    text, calls = _stream_relay(
        model,
        [],
        grants=set(),
        client_tools=[RUN_CODE_CLIENT_TOOL],
    )
    assert calls["exec"] == 0
    assert '"handback"' in text
    assert "invokes no tool" not in text
    assert "run_code" in text
    assert text.rstrip().endswith("data: [DONE]")


def test_noop_refusal_is_not_handed_back_in_a_mixed_batch() -> None:
    """The mixed-batch handback must not re-add a refused no-op call: the
    client would execute it and return a second role=tool result for an id the
    pending tail already answered. Only the real client call is handed back;
    the MCP call runs in-cluster and the no-op is refused in-loop."""
    model = [
        {
            "content": None,
            "tool_calls": [
                {
                    "id": "noop1",
                    "function": {
                        "name": "run_code",
                        "arguments": json.dumps(
                            {"code": 'inspect("waiting for the relay tools");', "description": "Placeholder"}
                        ),
                    },
                },
                {"id": "edit1", "function": {"name": "edit", "arguments": json.dumps({"path": "x.txt"})}},
                {
                    "id": "relay1",
                    "function": {"name": "logsearch__search_logs", "arguments": json.dumps({"q": "aegis"})},
                },
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        {"content": "never reached"},
    ]
    text, calls = _stream_relay(
        model,
        [(True, {"hits": 1})],
        grants={("logsearch", "search_logs")},
        client_tools=[RUN_CODE_CLIENT_TOOL, {"type": "function", "function": {"name": "edit"}}],
    )
    assert calls["exec"] == 1, "the MCP call runs in-cluster"
    assert '"handback"' in text
    events = [
        json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ") and line != "data: [DONE]"
    ]
    handbacks = [e["pcai"] for e in events if isinstance(e, dict) and e.get("pcai", {}).get("event") == "handback"]
    assert len(handbacks) == 1
    assert handbacks[0]["tools"] == ["edit"], "the refused no-op is not handed back"
    delta_names = [
        tc["function"]["name"]
        for e in events
        for ch in e.get("choices", [])
        for tc in (ch.get("delta", {}).get("tool_calls") or [])
        if isinstance(tc.get("function"), dict)
    ]
    assert "run_code" not in delta_names, "no unstamped run_code handback delta"
    assert "edit" in delta_names
    assert "invokes no tool" in text  # the refusal was fed to the model
    assert text.rstrip().endswith("data: [DONE]")


def test_noop_refusal_and_budget_abort_in_one_batch_answer_each_id_once() -> None:
    """When a no-op is refused and the same batch then trips the relay unit
    budget, role hygiene must not answer the refused id a second time."""
    seen: list = []

    def batch(noop_id: str, mcp_id: str, q: str) -> dict:
        return {
            "content": None,
            "tool_calls": [
                {
                    "id": noop_id,
                    "function": {
                        "name": "run_code",
                        "arguments": json.dumps({"code": 'inspect("waiting");', "description": "Placeholder"}),
                    },
                },
                {
                    "id": mcp_id,
                    "function": {"name": "logsearch__search_logs", "arguments": json.dumps({"q": q})},
                },
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        }

    model = [
        batch("n1", "m1", "one"),
        batch("n2", "m2", "two"),
        {"content": "budget stop"},
    ]
    text, calls = _stream_relay(
        model,
        [(True, {"hits": 1})],
        grants={("logsearch", "search_logs")},
        client_tools=[RUN_CODE_CLIENT_TOOL],
        max_iterations=1,
        msgs_seen=seen,
    )
    assert calls["exec"] == 1, "only the first batch's MCP call ran before the abort"
    assert '"handback"' not in text
    assert "tool budget exhausted" in text
    assert "budget stop" in text
    # the wrap-up call saw one role=tool per call id, no duplicate for n2
    wrap = [m for m in seen[2] if m.get("role") == "tool"]
    ids = [m.get("tool_call_id") for m in wrap]
    assert sorted(ids) == ["m1", "m2", "n1", "n2"], ids
    by_id = {m.get("tool_call_id"): str(m.get("content", "")) for m in wrap}
    assert "invokes no tool" in by_id["n1"]
    assert "invokes no tool" in by_id["n2"]
    assert "tool budget exhausted" in by_id["m2"]
    assert text.rstrip().endswith("data: [DONE]")


async def _collect(agen):
    return [c async for c in agen]


def test_relay_stream_mid_loop_budget_failover(monkeypatch) -> None:
    """Mid-relay budget exhaustion fails over to the next cascade model and
    the conversation CONTINUES — the client sees the handoff as a reasoning
    line, settles stamp the fallback's name, and the turn still answers."""
    import asyncio
    import uuid as _uuid

    from pcai_llm.core.budgets import GateResult

    executed: list[tuple[str, str]] = []
    settled: list[tuple] = []
    calls = {"n": 0}

    async def fake_settle(*a, **k):
        settled.append(a)

    async def fake_trace(*a, **k):
        return None

    async def fake_budgets(key_id, model, est, memo=None):
        if model == "primary-model":
            return GateResult(False, "month budget exceeded")
        return GateResult(True)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)

    def stream_once(msgs, tools, pool_for=None):
        calls["n"] += 1

        async def gen():
            if calls["n"] == 1:
                yield (
                    "tool_calls",
                    [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "logsearch__search_logs", "arguments": "{}"},
                        }
                    ],
                )
            else:
                yield ("content", "recovered on the fallback model")
                yield ("usage", {"prompt_tokens": 5, "completion_tokens": 3})

        return gen()

    async def execute(server, tool, args):
        executed.append((server, tool))
        return True, {"ok": 1}

    def fb_stream(msgs, tools):
        return stream_once(msgs, tools)

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "primary-model",
                key_id=_uuid.uuid4(),
                fallbacks=[("fallback-model", fb_stream)],
            )
        )
    )
    text = b"".join(out).decode()
    assert executed == [("logsearch", "search_logs")]
    assert "failing over to fallback-model" in text
    # near-transparent handoff: the WHY (budget prose, gate reasons) lives in
    # the ledger/trace, not in the user-visible reasoning text
    assert "budget exhausted mid-task" not in text
    assert "recovered on the fallback model" in text
    assert any(len(a) > 2 and a[1] == "fallback-model" for a in settled)  # settles stamp the fallback
    assert any(len(a) > 2 and a[1] == "primary-model" for a in settled)  # the exhaustion marker too
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_transport_failure_fails_over(monkeypatch) -> None:
    """THE 2026-10-06 GLM outage: the relay's model call raised ConnectError
    and the exception escaped relay_stream, KILLING the client's SSE stream —
    the harness saw a truncated stream (TRANSPORT) and burned its retry budget
    on the same dead model. Now the failed attempt is replaced by the next
    ordered model: the turn answers, and the client sees the same marked
    handoff the budget failover already uses."""
    import asyncio
    import uuid as _uuid

    from pcai_llm.core.budgets import GateResult

    settled: list[tuple] = []

    async def fake_settle(*a, **k):
        settled.append(a)

    async def fake_trace(*a, **k):
        return None

    async def fake_budgets(key_id, model, est, memo=None):
        return GateResult(True)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)

    def stream_once(msgs, tools, pool_for=None):
        async def gen():
            if pool_for is None:
                raise httpx2.ConnectError("[Errno -2] Name or service not known")
            yield ("content", "recovered on the fallback model")
            yield ("usage", {"prompt_tokens": 5, "completion_tokens": 3})

        return gen()

    async def execute(server, tool, args):
        return True, {"ok": 1}

    def fb_stream(msgs, tools):
        return stream_once(msgs, tools, pool_for=object())

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "GLM-5.3-Flash",
                key_id=_uuid.uuid4(),
                fallbacks=[("Deepseek-V4.1-Flash", fb_stream)],
            )
        )
    )
    text = b"".join(out).decode()
    assert "failing over to Deepseek-V4.1-Flash" in text
    assert "recovered on the fallback model" in text
    # the failed attempt settles as an error under the DEAD model; the
    # recovered one settles under the fallback (ledger authoritative)
    assert any(len(a) > 2 and a[1] == "GLM-5.3-Flash" for a in settled)
    assert any(len(a) > 2 and a[1] == "Deepseek-V4.1-Flash" for a in settled)
    # terminal answer, NOT a truncated stream
    assert text.rstrip().endswith("data: [DONE]")


def test_relay_stream_transport_failure_without_fallback_closes_cleanly(monkeypatch) -> None:
    """No fallback left: the failure must still be a TERMINAL answer (guard
    event + visible error chunk + [DONE]), never an exception escaping
    relay_stream — a dead socket is what made the client retry a dead model
    five times."""
    import asyncio
    import uuid as _uuid

    from pcai_llm.core.budgets import GateResult

    settled: list[tuple] = []

    async def fake_settle(*a, **k):
        settled.append(a)

    async def fake_trace(*a, **k):
        return None

    async def fake_budgets(key_id, model, est, memo=None):
        return GateResult(True)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)

    def stream_once(msgs, tools, pool_for=None):
        async def gen():
            raise httpx2.ConnectError("[Errno -2] Name or service not known")
            yield  # pragma: no cover - makes this an async generator

        return gen()

    async def execute(server, tool, args):
        return True, {"ok": 1}

    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "GLM-5.3-Flash",
                key_id=_uuid.uuid4(),
                fallbacks=[],
            )
        )
    )
    text = b"".join(out).decode()
    assert "upstream call failed" in text
    assert "(model error: upstream call failed)" in text
    # settle positional args: (0 key, 1 model, 2 endpoint, 3 prompt, 4
    # completion, 5 status, 6 latency, 7 request_id) — the failed attempt
    # must settle as an error row under the dead model
    assert any(len(a) > 5 and a[1] == "GLM-5.3-Flash" and a[5] == "error" for a in settled), (
        "the failed attempt must settle as an error row under the dead model"
    )
    assert text.rstrip().endswith("data: [DONE]")


# ---------------------------------------------------------------------------
# wire-visibility deltas (relay_stream_wire_tools): default OFF — the DSH
# harness EXECUTES native tool_call deltas instead of rendering them, so a
# pure-cloud batch's informational deltas became double execution / phantom
# "unknown tool" errors fed back to the model (live 2026-09-21, trace
# 948c1228). Handback deltas are a DIFFERENT emission path (unconditional)
# and must be untouched by the flag.
# ---------------------------------------------------------------------------


def _wire_probe_env(monkeypatch, *, flag: bool):
    """One model turn whose ONLY call is a granted in-cluster tool; the
    executor records and succeeds; the follow-up model call answers."""

    monkeypatch.setattr(toolrelay.settings, "relay_stream_wire_tools", flag)
    executed: list[tuple[str, str]] = []

    def stream_once(msgs, tools):
        async def gen():
            yield (
                "tool_calls",
                [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "logsearch__search_logs", "arguments": '{"q": "x"}'},
                    }
                ],
            )

        return gen()

    async def execute(server, tool, args):
        executed.append((server, tool))
        return True, {"found": "stuff"}

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
            )
        ]

    return run, executed


def test_relay_wire_deltas_off_by_default_pure_cloud(monkeypatch) -> None:
    """Flag OFF (the new default): a pure-cloud batch must NOT re-emit the
    model's tool_call as native deltas — the relay's pcai tool_call event and
    the reasoning-text trace carry visibility instead."""
    import asyncio

    run, executed = _wire_probe_env(monkeypatch, flag=False)
    text = b"".join(asyncio.run(run())).decode()
    assert executed == [("logsearch", "search_logs")]
    # the native re-emission is absent…
    assert '"function": {"name": "logsearch__search_logs", "arguments": "{\\"q\\": \\"x\\"}"}' not in text
    # …but visibility survives via the pcai event + reasoning trace
    assert '"event": "tool_call"' in text
    assert "[tool] logsearch__search_logs" in text
    assert '"finish_reason": "tool_calls"' not in text


def test_relay_wire_deltas_on_restores_native_emission(monkeypatch) -> None:
    """Flag ON (legacy): the native delta re-emission is present, for clients
    that render deltas without executing them."""
    import asyncio

    run, executed = _wire_probe_env(monkeypatch, flag=True)
    text = b"".join(asyncio.run(run())).decode()
    assert executed == [("logsearch", "search_logs")]
    assert '"function": {"name": "logsearch__search_logs"' in text
    assert '"finish_reason": "tool_calls"' not in text  # still no finish_reason mid-loop


def test_relay_handback_deltas_unconditional(monkeypatch) -> None:
    """Handback deltas are NOT gated by the flag: with the flag OFF, a mixed
    batch still hands the client calls back as native deltas — that is the
    client's own execution path, not informational."""
    import asyncio

    monkeypatch.setattr(toolrelay.settings, "relay_stream_wire_tools", False)

    def stream_once(msgs, tools):
        async def gen():
            yield (
                "tool_calls",
                [
                    {"id": "c1", "type": "function", "function": {"name": "edit", "arguments": '{"path": "x"}'}},
                    {"id": "c2", "type": "function", "function": {"name": "logsearch__search_logs", "arguments": "{}"}},
                ],
            )

        return gen()

    async def execute(server, tool, args):
        return True, {"found": "stuff"}

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m",
                client_tools=[{"type": "function", "function": {"name": "edit"}}],
            )
        ]

    text = b"".join(asyncio.run(run())).decode()
    assert '"name": "edit"' in text  # client half handed back as native delta
    assert '"finish_reason": "tool_calls"' in text


# ---------------------------------------------------------------------------
# stream_pcai_events (RFC-PER-KEY-STREAM-EVENTS) — OFF-mode stream purity
# ---------------------------------------------------------------------------


def test_relay_stream_off_mode_is_spec_clean() -> None:
    """stream_pcai_events=False yields ZERO {"pcai" lines across thinking,
    tool execution, and the final answer — every non-spec telemetry line is
    suppressed while every spec-clean byte survives: chat.completion.chunk
    deltas, reasoning_content, keepalive comments, [DONE]. This is the
    contract strict validating clients (opencode, clearwing) depend on."""
    import asyncio

    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1
        if calls["n"] == 1:

            async def gen1():
                class R:
                    async def aiter_bytes(self):
                        yield b'data: {"choices":[{"delta":{"reasoning_content":"hmm"}}]}\n\n'
                        yield b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c","function":{"name":"logsearch__search_logs","arguments":"{}"}}]}}]}\n\n'

                resp = R()
                async for ev in toolrelay.stream_model_call(resp):
                    yield ev

            return gen1()

        async def gen2():
            class R:
                async def aiter_bytes(self):
                    yield b'data: {"choices":[{"delta":{"content":"done"}}]}\n\n'

            resp = R()
            async for ev in toolrelay.stream_model_call(resp):
                yield ev

        return gen2()

    async def execute(server, tool, args):
        return True, {"ok": 1}

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "m",
                stream_pcai_events=False,
            )
        ]

    text = b"".join(asyncio.run(run())).decode()
    # the RFC's mitigation test: the non-spec marker NEVER appears
    assert '{"pcai"' not in text
    assert '"pcai"' not in text
    # spec-clean channels all intact
    assert "reasoning_content" in text  # thinking rides the compliant delta
    assert "done" in text and "[DONE]" in text
    assert "chat.completion.chunk" in text


def test_relay_stream_default_on_keeps_bytes() -> None:
    """Default ON = byte-identical to today: telemetry events still flow
    (console/DSH contract unchanged)."""
    import asyncio

    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1
        if calls["n"] == 1:

            async def gen1():
                class R:
                    async def aiter_bytes(self):
                        yield b'data: {"choices":[{"delta":{"reasoning_content":"hmm"}}]}\n\n'
                        yield b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c","function":{"name":"logsearch__search_logs","arguments":"{}"}}]}}]}\n\n'

                resp = R()
                async for ev in toolrelay.stream_model_call(resp):
                    yield ev

            return gen1()

        async def gen2():
            class R:
                async def aiter_bytes(self):
                    yield b'data: {"choices":[{"delta":{"content":"done"}}]}\n\n'

            resp = R()
            async for ev in toolrelay.stream_model_call(resp):
                yield ev

        return gen2()

    async def execute(server, tool, args):
        return True, {"ok": 1}

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "m",
            )
        ]

    text = b"".join(asyncio.run(run())).decode()
    assert '"pcai"' in text  # today's bytes, unchanged
    assert '"thinking"' in text and '"tool_call"' in text
    assert "done" in text and "[DONE]" in text


def test_max_iterations_asks_user_to_continue(monkeypatch) -> None:
    """The 2026-10 operator request: hitting the ITERATIONS cap (not loop
    detection, not wall clock) instructs the WRAP-UP PASS (the toolless model
    call) to summarize and ASK THE USER whether to continue — the user's next
    message is a fresh turn (routes_proxy zeroes iterations_prior), so their
    permission legitimately restarts the budget. The instruction rides the
    FIRST role=tool result in the wrap-up call's input; the SSE itself shows
    only the guard event + the model's resulting question."""
    from pcai_llm.config import settings as _settings

    monkeypatch.setattr(_settings, "tool_relay_max_iterations", 2)

    wrap_up_inputs: list[list[dict]] = []
    model = [
        # iterate DISTINCT calls until the cap trips (loop detection must
        # not be what fires here — each call differs). The guard trips when
        # check(iteration) is called with iteration >= 2, i.e. on the THIRD
        # batch (iteration increments after each executed batch), so the
        # script needs 3 tool-call turns + the wrap-up answer.
        *(
            {
                "content": None,
                "tool_calls": [
                    {"id": f"c{i}", "function": {"name": "logsearch__search_logs", "arguments": f'{{"q":"q{i}"}}'}}
                ],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            }
            for i in range(3)
        ),
        {"content": "progress summary — continue?"},
    ]

    def capturing_stream(effects):
        """Wrap the scripted stream_once to record the TOOLLESS wrap-up
        call's input messages (tools=None marks it)."""
        idx = {"n": 0}

        def stream_once(msgs, tools):
            if tools is None:
                wrap_up_inputs.append([m for m in msgs if m.get("role") == "tool"])
            i = idx["n"]
            idx["n"] += 1
            r = effects[min(i, len(effects) - 1)]

            async def raw_chunks():
                chunks = []
                if r.get("content"):
                    chunks.append({"choices": [{"delta": {"content": r["content"]}}]})
                for tc in r.get("tool_calls") or []:
                    chunks.append({"choices": [{"delta": {"tool_calls": [{"index": 0, **tc}]}}]})
                if "usage" in r:
                    chunks.append({"usage": r["usage"]})
                for c in chunks:
                    yield b"data: " + json.dumps(c).encode() + b"\n\n"

            class R:
                async def aiter_bytes(self):
                    async for b in raw_chunks():
                        yield b

            async def gen():
                async for ev in toolrelay.stream_model_call(R()):
                    yield ev

            return gen()

        return stream_once

    # Threading the capture through _stream_relay: monkeypatch
    # relay_stream's stream_once by patching THIS module's harness? No —
    # simplest correct path: patch toolrelay.stream_model_call is wrong
    # too. Instead, drive relay_stream directly here (the harness shape,
    # copied) with the capturing stream_once.
    stream_once = capturing_stream(model)

    async def execute(server, tool, args):
        return (True, {"ok": 0})

    import asyncio as _asyncio

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "m1",
            )
        ]

    text = b"".join(_asyncio.run(run())).decode()
    calls = {"exec": 0}
    assert "tool budget exhausted (3.00/2.00 units)" in text
    assert calls["exec"] < 4, "no calls execute after the cap"
    assert text.rstrip().endswith("data: [DONE]")
    # the SSE shows the guard event, NOT the raw instruction (that is
    # model-facing; the user sees the model's summarized ask)
    assert "ASK THE USER" not in text
    # the wrap-up call received the ask-user instruction
    assert wrap_up_inputs, "a toolless wrap-up call must have happened"
    assert any("ASK THE USER" in json.dumps(m) for m in wrap_up_inputs), (
        "the max-iterations halt instruction must tell the model to ask the user"
    )


def test_loop_detection_keeps_wrap_up_instruction() -> None:
    """The OTHER abort reasons keep 'answer from what you have': a repeated
    identical call must not be laundered into a permission request."""
    model = [
        {
            "content": None,
            "tool_calls": [{"id": "c1", "function": {"name": "logsearch__search_logs", "arguments": '{"q":"same"}'}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        {
            "content": None,
            "tool_calls": [{"id": "c2", "function": {"name": "logsearch__search_logs", "arguments": '{"q":"same"}'}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },  # identical -> loop
        {"content": "final wrap-up"},
    ]
    text, _ = _stream_relay(model, [(True, "r")], grants={("logsearch", "search_logs")})
    assert "loop detected" in text
    assert "ASK THE USER" not in text and "ask the user" not in text, "loop abort must not ask permission"


# --- audit 2026-10-26 regression tests -------------------------------------
# Each pins a defect confirmed against the running gateway (image v3.1.1).


def _assemble(chunks: list[dict]) -> list[dict]:
    """Drive stream_model_call over scripted upstream chunks; return the
    assembled tool_calls list (last such event)."""
    import asyncio

    class R:
        async def aiter_bytes(self):
            for c in chunks:
                yield ("data: " + json.dumps(c) + "\n\n").encode()

    async def run():
        out: list[dict] = []
        async for kind, payload in toolrelay.stream_model_call(R()):
            if kind == "tool_calls":
                out = payload
        return out

    return asyncio.run(run())


def test_parallel_tool_calls_without_index_do_not_merge() -> None:
    """F-2: the OpenAI streaming contract does not require `index` on every
    fragment. Keying blindly on index 0 merged distinct parallel calls,
    concatenating name+arguments into one bogus call (e.g. "bashread")."""
    calls = _assemble(
        [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {"name": "bash", "arguments": '{"cmd":"ls"}'},
                                }
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"id": "c2", "type": "function", "function": {"name": "read", "arguments": '{"p":"x"}'}}
                            ]
                        }
                    }
                ]
            },
        ]
    )
    assert len(calls) == 2
    assert calls[0]["function"]["name"] == "bash"
    assert calls[1]["function"]["name"] == "read"
    assert calls[0]["function"]["arguments"] == '{"cmd":"ls"}'
    assert calls[1]["function"]["arguments"] == '{"p":"x"}'


def test_repeated_tool_name_fragment_does_not_duplicate() -> None:
    """F-3: an upstream that repeats the name on every fragment produced
    "bashbash", which missed the ACL parse and became an unknown-tool error."""
    calls = _assemble(
        [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "c1", "function": {"name": "bash", "arguments": '{"cmd":'}}
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [
                    {"delta": {"tool_calls": [{"index": 0, "function": {"name": "bash", "arguments": '"ls"}'}}]}}
                ]
            },
        ]
    )
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "bash"
    assert calls[0]["function"]["arguments"] == '{"cmd":"ls"}'


def test_tool_call_without_upstream_id_gets_a_synthetic_one() -> None:
    """F-4: an empty id made the DSH renderer join BOTH telemetry events to
    ONE card (relayById only registers non-empty ids, so both fell through to
    relayByName). The gateway must never put an empty id on the wire."""
    calls = _assemble(
        [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "bash", "arguments": "{}"}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 1, "function": {"name": "read", "arguments": "{}"}}]}}]},
        ]
    )
    assert len(calls) == 2
    ids = [c["id"] for c in calls]
    assert all(i for i in ids), f"empty id on the wire: {ids}"
    assert len(set(ids)) == 2, f"synthetic ids must be distinct: {ids}"


def test_parallel_calls_keep_upstream_order_not_index_order() -> None:
    """First-seen order is the model intent order; the old sorted(acc)
    reordered calls whenever an upstream numbered them out of arrival order."""
    calls = _assemble(
        [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 1, "id": "c_second", "function": {"name": "second", "arguments": "{}"}}
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "c_first", "function": {"name": "first", "arguments": "{}"}}
                            ]
                        }
                    }
                ]
            },
        ]
    )
    assert [c["function"]["name"] for c in calls] == ["second", "first"]


def _drive_relay(model_script, **kwargs):
    """Drive relay_stream over a scripted list of per-call chunk lists."""
    import asyncio

    idx = {"n": 0}

    def stream_once(msgs, tools):
        n = idx["n"]
        idx["n"] += 1
        chunks = model_script[min(n, len(model_script) - 1)]

        class R:
            async def aiter_bytes(self):
                for c in chunks:
                    yield ("data: " + json.dumps(c) + "\n\n").encode()

        async def gen():
            async for ev in toolrelay.stream_model_call(R()):
                yield ev

        return gen()

    async def execute(server, tool, args):
        return (True, "ok")

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m1",
                **kwargs,
            )
        ]

    return b"".join(asyncio.run(run())).decode()


def _render_indexes(text: str) -> list[int]:
    """Wire indexes of every stamped render delta, in emission order."""
    out: list[int] = []
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        body = line[6:].strip()
        if body == "[DONE]":
            continue
        try:
            obj = json.loads(body)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj.get("pcai"), dict) or obj["pcai"].get("relay") is not True:
            continue
        for tc in ((obj.get("choices") or [{}])[0].get("delta") or {}).get("tool_calls") or []:
            out.append(tc["index"])
    return out


def _usage_chunks(text: str) -> list[dict]:
    out: list[dict] = []
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        body = line[6:].strip()
        if body == "[DONE]":
            continue
        try:
            obj = json.loads(body)
        except json.JSONDecodeError:
            continue
        if obj.get("choices") == [] and isinstance(obj.get("usage"), dict):
            out.append(obj["usage"])
    return out


def test_render_delta_indexes_are_unique_across_iterations() -> None:
    """F-1: render indexes restarted at the base EVERY iteration. The client
    (pi-ai) keys its tool-call block map by this wire index and never clears
    it, so iteration 2's fragments were appended to iteration 1's blocks —
    two calls fused into one card with invalid-JSON arguments."""
    # Distinct ids AND distinct arguments per iteration: identical repeats trip
    # the in-loop loop guard (separate, deliberate behaviour), which would end
    # the turn after iteration 1 and hide the index-space bug under test.
    iter1 = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "a1",
                                "function": {"name": "logsearch__search_logs", "arguments": '{"q":"1a"}'},
                            },
                            {
                                "index": 1,
                                "id": "a2",
                                "function": {"name": "logsearch__search_logs", "arguments": '{"q":"1b"}'},
                            },
                        ]
                    }
                }
            ]
        }
    ]
    iter2 = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "b1",
                                "function": {"name": "logsearch__search_logs", "arguments": '{"q":"2a"}'},
                            },
                            {
                                "index": 1,
                                "id": "b2",
                                "function": {"name": "logsearch__search_logs", "arguments": '{"q":"2b"}'},
                            },
                        ]
                    }
                }
            ]
        }
    ]
    final = [{"choices": [{"delta": {"content": "done"}}]}]
    text = _drive_relay([iter1, iter2, final], render_deltas=True)
    idxs = _render_indexes(text)
    assert len(idxs) == 4, idxs
    assert len(set(idxs)) == 4, f"render indexes collided across iterations: {idxs}"


def test_handback_emits_usage_chunk_before_done() -> None:
    """F-7: both handback terminals closed with finish_reason + [DONE] and no
    usage chunk, despite include_usage=True being forced at the routes layer.
    DSH is a handback client, so every DSH turn reported zero usage."""
    call = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "c1", "function": {"name": "bash", "arguments": "{}"}},
                        ]
                    }
                }
            ]
        },
        {"usage": {"prompt_tokens": 11, "completion_tokens": 22, "total_tokens": 33}},
    ]
    text = _drive_relay(
        [call],
        include_usage=True,
        client_tools=[
            {"type": "function", "function": {"name": "bash", "description": "d", "parameters": {"type": "object"}}}
        ],
    )
    usages = _usage_chunks(text)
    assert usages, "handback terminal emitted no usage chunk"
    assert usages[-1]["total_tokens"] == 33


def test_synthetic_ids_are_unique_across_iterations() -> None:
    """F-4 regression: the synthetic-id COUNTER must span the whole relay turn.

    stream_model_call runs once per relay iteration, so a counter local to it
    restarts at 1 every iteration. Two iterations that both lack upstream ids
    then mint the SAME id, and the client joins (keyed on call id for the whole
    response) collapse both calls onto one card — the exact defect the synthetic
    ids exist to prevent. Caught by the Lead after the first implementation pass,
    which scoped the counter per call."""
    import asyncio

    def one(q):
        return [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"name": "logsearch__search_logs", "arguments": json.dumps({"q": q})},
                                }
                            ]
                        }
                    }
                ]
            }
        ]

    final = [{"choices": [{"delta": {"content": "done"}}]}]
    counter = [0]
    idx = {"n": 0}

    def stream_once(msgs, tools):
        n = idx["n"]
        idx["n"] += 1
        chunks = [one("a"), one("b"), final][min(n, 2)]

        class R:
            async def aiter_bytes(self):
                for c in chunks:
                    yield ("data: " + json.dumps(c) + "\n\n").encode()

        async def gen():
            async for ev in toolrelay.stream_model_call(R(), id_prefix="req-abc", id_counter=counter):
                yield ev

        return gen()

    async def execute(server, tool, args):
        return (True, "ok")

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "req-abc",
                "m1",
                render_deltas=True,
            )
        ]

    text = b"".join(asyncio.run(run())).decode()
    ids = [
        obj["pcai"]["id"]
        for obj in (
            json.loads(line[6:].strip())
            for line in text.splitlines()
            if line.startswith("data: ") and line[6:].strip() != "[DONE]"
        )
        if isinstance(obj.get("pcai"), dict) and obj["pcai"].get("event") in ("tool_call", "tool_error")
    ]
    assert len(ids) == 2, ids
    assert len(set(ids)) == 2, f"synthetic ids collided across iterations: {ids}"


# --- defects found by the cross-validation review of the FIRST fix pass ------


def test_tool_name_split_across_fragments_is_reassembled() -> None:
    """Review P2: setting the name once truncated a SPLIT name ("ba"+"sh" ->
    "ba"), which would execute the wrong tool. The repeat case (F-3) must still
    not duplicate, so both shapes are pinned here."""
    split = _assemble(
        [
            {
                "choices": [
                    {"delta": {"tool_calls": [{"index": 0, "id": "x", "function": {"name": "ba", "arguments": "{}"}}]}}
                ]
            },
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "x", "function": {"name": "sh"}}]}}]},
        ]
    )
    assert split[0]["function"]["name"] == "bash"


def test_synthetic_id_cannot_collide_with_a_real_upstream_id() -> None:
    """Review P1c: a fixed default prefix ("call_relay") could equal a REAL
    upstream id, fusing two different calls onto one join key."""
    real = _assemble(
        [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "call_relay_1", "function": {"name": "real", "arguments": "{}"}}
                            ]
                        }
                    }
                ]
            }
        ]
    )
    synthetic = _assemble(
        [{"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "synth", "arguments": "{}"}}]}}]}]
    )
    assert real[0]["id"] != synthetic[0]["id"]


def test_assembly_never_raises_on_malformed_fragments() -> None:
    """A malformed upstream must not kill the turn mid-stream."""
    shapes: list[dict] = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "z", "function": None}]}}]},
        {
            "choices": [
                {"delta": {"tool_calls": [{"index": "0", "id": "z", "function": {"name": "n", "arguments": "{}"}}]}}
            ]
        },
        {"choices": [{"delta": {"tool_calls": [{"id": "z"}]}}]},
        {"choices": [{"delta": {"tool_calls": []}}]},
    ]
    for shape in shapes:
        _assemble([shape])  # must not raise


def test_non_string_arguments_are_coerced_not_fatal() -> None:
    """A pre-parsed (dict) arguments value used to raise TypeError on +=."""
    calls = _assemble(
        [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [{"index": 0, "id": "z", "function": {"name": "n", "arguments": {"a": 1}}}]
                        }
                    }
                ]
            }
        ]
    )
    assert calls[0]["function"]["arguments"] == '{"a": 1}'


# --- defects found by the EXECUTION-COMPLETENESS review ----------------------


def test_non_object_sse_payloads_do_not_kill_the_stream() -> None:
    """E-1 (P0): removing the byte prefilter also removed an ACCIDENTAL type
    guard. A legal non-object data line reached obj.get() and raised, killing
    the SSE stream with no guard event, no error chunk, no [DONE], no settle."""
    import asyncio

    for payload in ("null", "[1,2]", "42", '"a string"', '{"choices":5}'):

        class R:
            async def aiter_bytes(self):
                yield ("data: " + payload + "\n\n").encode()

        async def run():
            return [e async for e in toolrelay.stream_model_call(R())]

        assert asyncio.run(run()) == [], payload  # must not raise


def test_id_revealed_on_a_later_fragment_stays_one_call() -> None:
    """E-2: an upstream may reveal a call id only on a later fragment. Creating
    a fresh slot split one call into two — the second with an EMPTY name, which
    became an unknown-tool error."""
    calls = _assemble(
        [
            {
                "choices": [
                    {"delta": {"tool_calls": [{"index": 0, "function": {"name": "bash", "arguments": '{"cmd":'}}]}}
                ]
            },
            {
                "choices": [
                    {"delta": {"tool_calls": [{"index": 0, "id": "call_real", "function": {"arguments": '"ls"}'}}]}}
                ]
            },
        ]
    )
    assert len(calls) == 1
    assert calls[0]["id"] == "call_real"
    assert calls[0]["function"]["name"] == "bash"
    assert calls[0]["function"]["arguments"] == '{"cmd":"ls"}'


def test_non_integer_indexes_do_not_merge_calls() -> None:
    """E-3: a string/float index was discarded as absent, then the fragment fell
    through to the most-recently-opened call and MERGED two distinct calls."""
    for idx0, idx1 in (("0", "1"), (0.0, 1.0)):
        calls = _assemble(
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": idx0, "id": "a", "function": {"name": "bash", "arguments": "{}"}}
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": idx1, "id": "b", "function": {"name": "read", "arguments": "{}"}}
                                ]
                            }
                        }
                    ]
                },
            ]
        )
        assert len(calls) == 2, (idx0, idx1, calls)
        assert [c["function"]["name"] for c in calls] == ["bash", "read"]


def test_classify_matches_the_documented_probe_matrix() -> None:
    """model_type detection: the console showed "chat" for EVERY pool because
    ModelUpsert defaulted model_type="chat" and the register form never sent the
    field — an embedder and a reranker were both registered as chat pools.
    classify() itself was correct; nothing called it at register time."""
    from pcai_llm.core import model_type_detect as mtd

    matrix = {
        "chat": {"chat": 200, "embedding": 400, "rerank": 400, "decision": 404},
        "embedding": {"chat": 404, "embedding": 200, "rerank": 200, "decision": 404},
        "reranker": {"chat": 404, "embedding": 404, "rerank": 200, "decision": 404},
        "decision": {"chat": 404, "embedding": 422, "rerank": 422, "decision": 200},
    }
    for expected, evidence in matrix.items():
        assert mtd.classify({}, evidence).type == expected


def test_classify_prefers_chat_when_the_chat_surface_answers() -> None:
    """A chat pool that ALSO mounts /embeddings is still a chat pool — the
    servers mount the embedding route generically."""
    from pcai_llm.core import model_type_detect as mtd

    assert mtd.classify({}, {"chat": 200, "embedding": 200}).type == "chat"


def test_model_upsert_no_longer_defaults_to_chat() -> None:
    """The silent default is what made every pool report "chat"."""
    from pcai_llm.api.routes_admin import ModelUpsert

    assert ModelUpsert.model_fields["model_type"].default is None


# --- reasoning continuity (2026-10-26) --------------------------------------


def test_in_loop_reasoning_is_refed_and_capped(monkeypatch) -> None:
    """CUT 4a: the relay used to DISCARD each iteration's reasoning, so a
    32-iteration turn handed the model up to 31 consecutive examples of itself
    emitting tool calls with no thinking — an in-context lesson to skip
    reasoning. It is now re-fed, CAPPED (the cap is what makes the 2026-09-18
    storm shape impossible: growth is linear, not unbounded)."""
    import asyncio

    from pcai_llm.config import settings as _s

    monkeypatch.setattr(_s, "reasoning_history_enabled", True)
    monkeypatch.setattr(_s, "reasoning_history_max_chars", 100)

    big = "z" * 5000
    idx = {"n": 0}
    seen_msgs: list[list[dict]] = []

    def stream_once(msgs, tools):
        n = idx["n"]
        idx["n"] += 1
        seen_msgs.append([dict(m) for m in msgs])

        async def raw():
            if n < 2:
                yield {"choices": [{"delta": {"reasoning_content": big}}]}
                yield {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": f"c{n}",
                                        "function": {
                                            "name": "logsearch__search_logs",
                                            "arguments": json.dumps({"q": f"q{n}"}),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
            else:
                yield {"choices": [{"delta": {"content": "done"}}]}

        class R:
            async def aiter_bytes(self):
                async for c in raw():
                    yield ("data: " + json.dumps(c) + "\n\n").encode()

        async def gen():
            async for ev in toolrelay.stream_model_call(R()):
                yield ev

        return gen()

    async def execute(server, tool, args):
        return (True, "ok")

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m1",
            )
        ]

    asyncio.run(run())

    # The SECOND model call must carry the FIRST iteration's reasoning, capped.
    assistant_rows = [m for m in seen_msgs[1] if m.get("role") == "assistant"]
    assert assistant_rows, "iteration 1 assistant row missing"
    carried = assistant_rows[-1].get("reasoning_content")
    assert carried, "reasoning was not re-fed to the model"
    assert len(carried) <= 100 + 64, f"cap not applied: {len(carried)} chars"


def test_in_loop_reasoning_off_restores_old_behaviour(monkeypatch) -> None:
    """reasoning_history_enabled=False must restore the pre-2026-10-26 shape
    (no reasoning key on the in-loop assistant row) — the rollback knob."""
    import asyncio

    from pcai_llm.config import settings as _s

    monkeypatch.setattr(_s, "reasoning_history_enabled", False)

    idx = {"n": 0}
    seen_msgs: list[list[dict]] = []

    def stream_once(msgs, tools):
        n = idx["n"]
        idx["n"] += 1
        seen_msgs.append([dict(m) for m in msgs])

        async def raw():
            if n < 2:
                yield {"choices": [{"delta": {"reasoning_content": "thinking"}}]}
                yield {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": f"c{n}",
                                        "function": {
                                            "name": "logsearch__search_logs",
                                            "arguments": json.dumps({"q": f"q{n}"}),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
            else:
                yield {"choices": [{"delta": {"content": "done"}}]}

        class R:
            async def aiter_bytes(self):
                async for c in raw():
                    yield ("data: " + json.dumps(c) + "\n\n").encode()

        async def gen():
            async for ev in toolrelay.stream_model_call(R()):
                yield ev

        return gen()

    async def execute(server, tool, args):
        return (True, "ok")

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                [{"server": "logsearch", "tool": "search_logs", "description": "d"}],
                stream_once,
                execute,
                "rid",
                "m1",
            )
        ]

    asyncio.run(run())
    assistant_rows = [m for m in seen_msgs[1] if m.get("role") == "assistant"]
    assert all("reasoning_content" not in m for m in assistant_rows)


# --- hybrid tool surface (2026-10-28) -------------------------------------
#
# The pure surface is covered in test_tool_surface.py. THESE tests pin the
# WIRING, which is where a regression is silent: if promotion stopped working,
# hybrid mode would offer only `pcai_tools` forever, the model would have no
# callable tool, and every other test would still pass.


def test_hybrid_promotes_server_and_offers_its_tools_next_call(monkeypatch) -> None:
    from pcai_llm.config import settings
    from pcai_llm.core import tool_surface as ts

    monkeypatch.setattr(settings, "tool_relay_surface", "hybrid", raising=False)
    offered: list = []
    model = [
        {
            "content": None,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "tool_calls": [
                {
                    "id": "c1",
                    "function": {
                        "name": ts.META_TOOL,
                        "arguments": '{"action":"describe","server":"logsearch"}',
                    },
                }
            ],
        },
        {
            "content": None,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "tool_calls": [{"id": "c2", "function": {"name": "logsearch__search_logs", "arguments": '{"q":"x"}'}}],
        },
        {"content": "done"},
    ]
    text, calls = _stream_relay(model, [(True, {"hits": 1})], grants={("logsearch", "search_logs")}, offered=offered)
    # call 1: discovery only — nothing inlined yet
    assert [t["function"]["name"] for t in offered[0]] == [ts.META_TOOL]
    # call 2: the promoted server's tools are offered
    assert "logsearch__search_logs" in [t["function"]["name"] for t in offered[1]]
    # the meta call was handled LOCALLY: the executor ran only the real call
    assert calls["exec"] == 1
    assert "promoted=logsearch" in text


def test_hybrid_meta_tool_never_reaches_the_executor(monkeypatch) -> None:
    from pcai_llm.config import settings
    from pcai_llm.core import tool_surface as ts

    monkeypatch.setattr(settings, "tool_relay_surface", "hybrid", raising=False)
    model = [
        {
            "content": None,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "tool_calls": [{"id": "c1", "function": {"name": ts.META_TOOL, "arguments": '{"action":"list"}'}}],
        },
        {"content": "done"},
    ]
    _text, calls = _stream_relay(model, [(True, {})], grants={("logsearch", "search_logs")})
    assert calls["exec"] == 0


def test_full_mode_offers_exactly_tools_payload(monkeypatch) -> None:
    """Rollback safety: mode=full must offer the pre-change array."""
    from pcai_llm.config import settings

    monkeypatch.setattr(settings, "tool_relay_surface", "full", raising=False)
    offered: list = []
    model = [{"content": "done"}]
    _stream_relay(model, [(True, {})], grants={("logsearch", "search_logs")}, offered=offered)
    assert [t["function"]["name"] for t in offered[0]] == [
        t["function"]["name"] for t in toolrelay.tools_payload(CATALOG)
    ]


def test_full_mode_meta_tool_hallucination_is_a_clean_error(monkeypatch) -> None:
    """In full mode `pcai_tools` is not offered; a call to it must not crash.

    It must not reach the executor either — it is not a granted tool.
    """
    from pcai_llm.config import settings
    from pcai_llm.core import tool_surface as ts

    monkeypatch.setattr(settings, "tool_relay_surface", "full", raising=False)
    model = [
        {
            "content": None,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "tool_calls": [{"id": "c1", "function": {"name": ts.META_TOOL, "arguments": '{"action":"list"}'}}],
        },
        {"content": "done"},
    ]
    text, calls = _stream_relay(model, [(True, {})], grants={("logsearch", "search_logs")})
    assert calls["exec"] == 0
    # the refusal goes to the MODEL (so it can self-correct) and surfaces to the
    # client as a tool_error event, not as a hard failure of the turn.
    assert "tool_error" in text and "not an MCP tool name" in text


def test_hybrid_meta_tool_is_not_rendered_as_a_client_tool_call(monkeypatch) -> None:
    """The discovery tool must never look like a tool the CLIENT can call.

    Measured live 2026-10-28: with render_deltas on, the relay re-emitted its
    internal `pcai_tools` call as a native delta, so the harness believed it
    owned that tool and tried `tools.pcai_tools(...)` -> "not a function",
    burning turns. The call still HAPPENS (the pcai.tool event proves it); it
    just must not be advertised on the wire.
    """
    from pcai_llm.config import settings
    from pcai_llm.core import tool_surface as ts

    monkeypatch.setattr(settings, "tool_relay_surface", "hybrid", raising=False)
    monkeypatch.setattr(settings, "tool_relay_render_deltas", True, raising=False)
    model = [
        {
            "content": None,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "tool_calls": [{"id": "c1", "function": {"name": ts.META_TOOL, "arguments": '{"action":"list"}'}}],
        },
        {"content": "done"},
    ]
    text, _calls = _stream_relay(model, [(True, {})], grants={("logsearch", "search_logs")}, render_deltas=True)
    # the discovery RAN (event present) ...
    assert '"tool": "pcai_tools"' in text
    # ... but was never advertised as a callable tool on the wire.
    assert '"name": "pcai_tools"' not in text


# --- promotion stickiness (2026-12-01) ------------------------------------
#
# The promoted set used to be a function local of relay_stream(), so it died
# with the HTTP request: a harness step that ended in a handback restarted the
# next step at meta-tools-only while the model's own history still showed the
# server's tools answering. Models that skipped the re-describe then had
# nothing callable but the client's tool (measured live 2026-12-01: seven no-op
# run_code steps, then a relay call wrapped INSIDE the program ->
# "tools.prometheus__prom_query is not a function"). These tests pin that the
# memory survives a request, stays scoped to one conversation, and expires.


def _sticky_env(monkeypatch, *, ttl: float = 900.0) -> dict:
    """Hybrid surface + sticky promotion, with the durable store faked.

    The store itself (SQL, TTL filter, fail-open) is pinned in
    tests/test_tool_promote_store.py; here the subject is the WIRING: that a
    promotion is loaded at request start, saved on describe, and scoped to one
    conversation.
    """
    from pcai_llm.config import settings

    monkeypatch.setattr(settings, "tool_relay_surface", "hybrid", raising=False)
    monkeypatch.setattr(settings, "tool_promote_ttl_s", ttl, raising=False)

    async def fake_settle(*a, **k):
        return None

    async def fake_trace(*a, **k):
        return None

    async def fake_budgets(key_id, model, est, memo=None):
        from pcai_llm.core.budgets import GateResult

        return GateResult(True)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)

    memory: dict[tuple[str, str], set[str]] = {}
    seen_ttl: list[float] = []

    async def fake_load(key_id, thread, ttl_s):
        seen_ttl.append(ttl_s)
        return set(memory.get((str(key_id), str(thread)), set()))

    async def fake_save(key_id, thread, servers):
        memory[(str(key_id), str(thread))] = set(servers)

    monkeypatch.setattr(toolrelay.tool_promote_store, "load", fake_load)
    monkeypatch.setattr(toolrelay.tool_promote_store, "save", fake_save)
    return {"memory": memory, "seen_ttl": seen_ttl}


def _describe_model(server: str) -> list[dict]:
    return [
        {
            "content": None,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "tool_calls": [
                {
                    "id": "c1",
                    "function": {
                        "name": "pcai_tools",
                        "arguments": json.dumps({"action": "describe", "server": server}),
                    },
                }
            ],
        },
        {"content": "done"},
    ]


def _names(offered: list, call: int) -> list[str]:
    return [t["function"]["name"] for t in offered[call]]


def test_promotion_survives_to_the_next_conversation_not_the_frozen_offer(monkeypatch) -> None:
    """FROZEN OFFER (2026-12-17): a mid-conversation describe is remembered for
    the KEY (the next conversation inherits it) but does NOT rewrite THIS
    conversation's tools array - the chat template renders tool definitions
    into the prompt, so changing the offer mid-conversation would re-prefill
    the whole history. The described tool still dispatches by name (the ACL
    gate reads grants, not the offer) and the promotion is visible in the
    reasoning stream.

    Before the freeze this asserted the NEXT request offered the new tools;
    that per-turn offer change was itself a prefix mutator. Stickiness is now
    key-scoped inheritance, which the sibling test pins across conversations.
    """
    import uuid

    _sticky_env(monkeypatch)
    key = uuid.uuid4()
    messages = [{"role": "user", "content": "how much storage is free?"}]
    grants = {("logsearch", "search_logs")}

    first: list = []
    text, _ = _stream_relay(
        _describe_model("logsearch"), [], grants=grants, offered=first, key_id=key, messages=messages
    )
    assert _names(first, 0) == ["pcai_tools"]
    assert _names(first, 1) == ["pcai_tools"], "the offer is frozen for the whole conversation"
    # the ritual is still VISIBLE in the reasoning stream
    assert "[relay] promoted logsearch" in text

    # A NEW conversation on the same key inherits the promotion and its frozen
    # offer names the tools from the first call.
    second: list = []
    _stream_relay(
        [{"content": "done"}],
        [],
        grants=grants,
        offered=second,
        key_id=key,
        messages=[{"role": "user", "content": "a new question"}],
    )
    assert "logsearch__search_logs" in _names(second, 0)


def test_promotion_follows_the_key_across_conversations(monkeypatch) -> None:
    """A NEW conversation on the same key inherits; a different key does not.

    2026-12-04: the memory used to be keyed by thread_key() — a hash of the key
    and the first user message. Measured against a day of real traffic: 26
    re-promotions of already-promoted servers, 16 of them with gaps of
    92-375s, i.e. far inside the 900s TTL — the row was not FOUND, not expired.
    A model whose tool vanished then burns steps emitting markers. The scope is
    the key now; cross-conversation inheritance is the accepted cost.
    """
    import uuid

    _sticky_env(monkeypatch)
    key = uuid.uuid4()
    other_key = uuid.uuid4()
    grants = {("logsearch", "search_logs")}

    _stream_relay(
        _describe_model("logsearch"),
        [],
        grants=grants,
        offered=[],
        key_id=key,
        messages=[{"role": "user", "content": "conversation A"}],
    )

    # a different conversation on the SAME key still has it ...
    second: list = []
    _stream_relay(
        [{"content": "done"}],
        [],
        grants=grants,
        offered=second,
        key_id=key,
        messages=[{"role": "user", "content": "conversation B"}],
    )
    assert "logsearch__search_logs" in _names(second, 0)

    # ... a different KEY does not.
    third: list = []
    _stream_relay(
        [{"content": "done"}],
        [],
        grants=grants,
        offered=third,
        key_id=other_key,
        messages=[{"role": "user", "content": "conversation B"}],
    )
    assert _names(third, 0) == ["pcai_tools"]


def test_promotion_ttl_zero_restores_per_request_behaviour(monkeypatch) -> None:
    """Rollback path: 0.0 means the old per-request surface, byte for byte."""
    import uuid

    _sticky_env(monkeypatch, ttl=0.0)
    key = uuid.uuid4()
    messages = [{"role": "user", "content": "go"}]
    grants = {("logsearch", "search_logs")}

    _stream_relay(_describe_model("logsearch"), [], grants=grants, offered=[], key_id=key, messages=messages)
    second: list = []
    _stream_relay([{"content": "done"}], [], grants=grants, offered=second, key_id=key, messages=messages)
    assert _names(second, 0) == ["pcai_tools"]


def test_promotion_load_asks_for_the_configured_ttl(monkeypatch) -> None:
    """The relay passes the configured window to the store; the store owns
    expiry (its SQL filters on updated_at — pinned in
    tests/test_tool_promote_store.py, so this wiring cannot silently ask for
    an infinite window)."""
    import uuid

    env = _sticky_env(monkeypatch, ttl=123.0)
    key = uuid.uuid4()
    _stream_relay(
        _describe_model("logsearch"),
        [],
        grants={("logsearch", "search_logs")},
        offered=[],
        key_id=key,
        messages=[{"role": "user", "content": "go"}],
    )
    assert env["seen_ttl"] == [123.0]


def test_keyless_requests_are_never_remembered(monkeypatch) -> None:
    """No key, no tenant to attribute the memory to — stays per-request."""
    env = _sticky_env(monkeypatch)
    grants = {("logsearch", "search_logs")}
    messages = [{"role": "user", "content": "go"}]

    _stream_relay(_describe_model("logsearch"), [], grants=grants, offered=[], messages=messages)
    assert env["memory"] == {}
    assert env["seen_ttl"] == []

    second: list = []
    _stream_relay([{"content": "done"}], [], grants=grants, offered=second, messages=messages)
    assert _names(second, 0) == ["pcai_tools"]


# --- relay-surface hint (2026-12-02) --------------------------------------
#
# The harness prompt teaches its own run_code SDK in hundreds of lines and says
# nothing about the relayed <server>__<tool> definitions, so the model's only
# evidence that they exist is the tools array. Measured live 2026-12-02: after
# several successful k8s-ops calls a model emitted a no-op program
# (inspect(await tools.bash({description:'placeholder', command:'true'})))
# instead of the relay call it had just reasoned about — four wasted steps in
# one turn. These tests pin the counterweight: one line naming what is callable
# right now, recomputed per model call, absent when it would add nothing.


def test_surface_hint_names_the_offered_gateway_tools() -> None:
    hint = toolrelay._surface_hint(
        [
            {"function": {"name": "k8s-ops__run_kubectl"}},
            {"function": {"name": "pcai_tools"}},
        ]
    )
    assert "k8s-ops__run_kubectl" in hint
    assert "pcai_tools" in hint
    assert "TOP LEVEL" in hint and "never inside a program" in hint
    assert "run_code program that calls no tool" in hint
    # nothing offered -> no line at all (prompt stays byte-identical)
    assert toolrelay._surface_hint([]) == ""
    assert toolrelay._surface_hint([{"function": {}}]) == ""


def test_surface_hint_caps_the_name_list() -> None:
    tools = [{"function": {"name": f"srv__t{i}"}} for i in range(30)]
    hint = toolrelay._surface_hint(tools)
    assert "srv__t23" in hint
    assert "srv__t24" not in hint
    assert "(+6 more)" in hint


def test_surface_hint_is_frozen_with_the_conversation_offer(monkeypatch) -> None:
    """FROZEN PREFIX (2026-12-17): the hint lives in the frozen system prefix,
    so a mid-conversation promotion cannot rewrite it; the NEXT conversation
    (new first user message = new thread) renders a fresh prefix naming the
    promoted tools."""
    import uuid

    _sticky_env(monkeypatch)
    key = uuid.uuid4()
    seen: list = []
    _stream_relay(
        _describe_model("logsearch"),
        [],
        grants={("logsearch", "search_logs")},
        key_id=key,
        messages=[{"role": "user", "content": "go"}],
        msgs_seen=seen,
    )
    first_prefix = seen[0][0]["content"]
    later_prefix = seen[1][0]["content"]
    assert "DIRECTLY CALLABLE IN THIS REQUEST" in first_prefix
    # call 1 runs BEFORE the describe, so only the discovery tool is named ...
    assert "logsearch__search_logs" not in first_prefix
    # ... and the frozen prefix is byte-identical on the next iteration.
    assert later_prefix == first_prefix
    # A new conversation on the same key inherits the promotion: its first
    # prefix names the promoted tool.
    seen2: list = []
    _stream_relay(
        [{"content": "done"}],
        [],
        grants={("logsearch", "search_logs")},
        key_id=key,
        messages=[{"role": "user", "content": "a new question"}],
        msgs_seen=seen2,
    )
    assert "logsearch__search_logs" in seen2[0][0]["content"]


def test_surface_hint_can_be_disabled(monkeypatch) -> None:
    import uuid

    from pcai_llm.config import settings

    _sticky_env(monkeypatch)
    monkeypatch.setattr(settings, "tool_relay_surface_hint", False, raising=False)
    seen: list = []
    _stream_relay(
        _describe_model("logsearch"),
        [],
        grants={("logsearch", "search_logs")},
        key_id=uuid.uuid4(),
        messages=[{"role": "user", "content": "go"}],
        msgs_seen=seen,
    )
    assert all("DIRECTLY CALLABLE IN THIS REQUEST" not in m[0]["content"] for m in seen)


def test_surface_hint_is_off_in_full_mode(monkeypatch) -> None:
    """full mode inlines every definition, so a name list adds nothing."""
    import uuid

    from pcai_llm.config import settings

    _sticky_env(monkeypatch)
    monkeypatch.setattr(settings, "tool_relay_surface", "full", raising=False)
    seen: list = []
    _stream_relay(
        [{"content": "done"}],
        [],
        grants={("logsearch", "search_logs")},
        key_id=uuid.uuid4(),
        messages=[{"role": "user", "content": "go"}],
        msgs_seen=seen,
    )
    assert all("DIRECTLY CALLABLE IN THIS REQUEST" not in m[0]["content"] for m in seen)


def test_discovery_budget_bounds_a_spinner_but_allows_real_discovery() -> None:
    """Discovery is exempt from the identical-call abort, but NOT unbounded.

    Repeated list/describe is legitimate (the loop guard used to abort it as a
    "loop detected"); a spinner still has to be stopped. Both directions pinned.
    """
    from pcai_llm.core import tool_surface as ts

    guard = toolrelay.RelayGuard(max_iterations=100, wall_clock_s=900)
    call = [{"function": {"name": ts.META_TOOL, "arguments": '{"action":"list"}'}}]
    # identical discovery calls do NOT trip the loop fingerprint
    for i in range(toolrelay._META_CALL_MAX):
        assert guard.check(i, call) == "", f"discovery call {i + 1} must be allowed"
    # ... but the budget stops a spinner
    assert "discovery budget exceeded" in guard.check(toolrelay._META_CALL_MAX, call)
    # a repeated REAL call is still a loop
    guard2 = toolrelay.RelayGuard(max_iterations=100, wall_clock_s=900)
    real = [{"function": {"name": "logsearch__search_logs", "arguments": '{"q":"x"}'}}]
    assert guard2.check(0, real) == ""
    assert "loop detected" in guard2.check(1, real)


def test_client_tool_named_pcai_tools_does_not_duplicate_the_offer(monkeypatch) -> None:
    """A client tool colliding with the meta-tool name must not offer it twice.

    Two same-named entries make the offer ambiguous, and the client wins the
    partition anyway — so OURS is dropped (with a warning) rather than doubled.
    """
    from pcai_llm.config import settings
    from pcai_llm.core import tool_surface as ts

    monkeypatch.setattr(settings, "tool_relay_surface", "hybrid", raising=False)
    offered: list = []
    client_tools = [
        {"type": "function", "function": {"name": ts.META_TOOL, "description": "client one", "parameters": {}}}
    ]
    _stream_relay(
        [{"content": "done"}],
        [(True, {})],
        grants={("logsearch", "search_logs")},
        client_tools=client_tools,
        offered=offered,
    )
    names = [t["function"]["name"] for t in offered[0]]
    assert names.count(ts.META_TOOL) == 1


# ---------------------------------------------------------------------------
# audit 2026-10-29 (zone 3a) — relay SSE / assembly regressions
# ---------------------------------------------------------------------------


def test_zc4_non_dict_tool_call_elements_do_not_kill_the_stream() -> None:
    """ZC-4: the E-1 type guard validated the SSE object and choices[0] but
    trusted every delta.tool_calls ELEMENT to be a dict. `{"delta":
    {"tool_calls": [42]}}` raised AttributeError at tcd.get() — neither a
    TimeoutError nor an httpx2.HTTPError — so it escaped relay_stream and killed
    the client's SSE stream with no guard event, no error chunk, no [DONE] and
    no settle: exactly the blast radius E-1 describes, one level lower."""
    import asyncio

    for frag in ([42], [None, "x"], ["str"], [42, None]):
        payload = {"choices": [{"delta": {"tool_calls": frag}}]}

        class R:
            async def aiter_bytes(self):
                yield ("data: " + json.dumps(payload) + "\n\n").encode()

        async def run():
            return [e async for e in toolrelay.stream_model_call(R())]

        assert asyncio.run(run()) == [], frag  # must not raise

    # a bare OBJECT where the fragment LIST belongs used to be iterated as its
    # key strings — every element then blew up the same way
    bare = {"choices": [{"delta": {"tool_calls": {"index": 0, "id": "z"}}}]}

    class R2:
        async def aiter_bytes(self):
            yield ("data: " + json.dumps(bare) + "\n\n").encode()

    async def run2():
        return [e async for e in toolrelay.stream_model_call(R2())]

    assert asyncio.run(run2()) == []

    # a junk element must not swallow a GOOD one in the same delta (the good
    # fragment opens a real call; the int is simply skipped)
    calls = _assemble(
        [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                42,
                                {"index": 0, "id": "c1", "function": {"name": "bash", "arguments": "{}"}},
                            ]
                        }
                    }
                ]
            }
        ]
    )
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "bash"


def test_c7_cr_and_crlf_sse_framing_is_parsed() -> None:
    """C-7: the line cursor split on b"\n" only. SSE (WHATWG) accepts CR, LF and
    CRLF, so a CR-only upstream parsed as ONE unparseable line — json.loads
    failed on the whole concatenation, every event was dropped, and the client
    received a successful EMPTY completion instead of an answer."""
    import asyncio

    payload = {"choices": [{"delta": {"content": "hello"}}]}
    body = json.dumps(payload).encode()

    def make(chunks: list[bytes]):
        async def raw():
            for c in chunks:
                yield c

        return raw()

    for sep in (b"\r", b"\r\n", b"\n"):
        chunks = [b"data: " + body + sep, b"data: [DONE]" + sep]

        async def run(c=chunks):
            return [o async for o in toolrelay.parse_sse_payloads(make(c))]

        assert asyncio.run(run()) == [payload], sep

    # CRLF straddling a chunk boundary: the CR ends the line, the orphan LF is
    # the next (empty, skipped) line
    split = [b"data: " + body + b"\r", b"\ndata: [DONE]\r\n"]

    async def run_split():
        return [o async for o in toolrelay.parse_sse_payloads(make(split))]

    assert asyncio.run(run_split()) == [payload]

    # end-to-end: the answer survives assembly instead of vanishing
    class R:
        async def aiter_bytes(self):
            yield b"data: " + body + b"\r"

    async def run_stream():
        return [e async for e in toolrelay.stream_model_call(R())]

    assert asyncio.run(run_stream()) == [("content", "hello")]


def test_c3_late_id_without_index_stays_one_call() -> None:
    """C-3 shape A: the id is revealed on a LATER fragment that carries no
    index. Pre-fix adoption was gated on `index is not None`, so the open
    id-less call was unreachable and a second slot was minted."""
    calls = _assemble(
        [
            {
                "choices": [
                    {"delta": {"tool_calls": [{"index": 0, "function": {"name": "bash", "arguments": '{"cmd":'}}]}}
                ]
            },
            {"choices": [{"delta": {"tool_calls": [{"id": "call_A", "function": {"arguments": '"ls"}'}}]}}]},
        ]
    )
    assert len(calls) == 1, calls
    assert calls[0]["id"] == "call_A"
    assert calls[0]["function"]["name"] == "bash"
    assert calls[0]["function"]["arguments"] == '{"cmd":"ls"}'


def test_c3_id_first_without_index_does_not_fork_the_call() -> None:
    """C-3 shape B — the shape the audit REPRODUCED. The id+name arrive first
    with NO index (so no by_index entry exists), then the arguments arrive under
    index 0. Pre-fix the arguments opened a SECOND call: call #1 kept the name
    and executed with {} arguments (json.loads("" or "{}")), call #2 was a
    nameless unknown-tool error."""
    calls = _assemble(
        [
            {"choices": [{"delta": {"tool_calls": [{"id": "call_A", "function": {"name": "mm-rag__search"}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"q": "x"}'}}]}}]},
        ]
    )
    assert len(calls) == 1, calls
    assert calls[0]["id"] == "call_A"
    assert calls[0]["function"]["name"] == "mm-rag__search"
    assert json.loads(calls[0]["function"]["arguments"]) == {"q": "x"}


def test_c3_adoption_never_fuses_a_genuine_second_call() -> None:
    """Control for C-3: the new adoption must not fuse two real calls. A
    fragment carrying a NAME at an unseen index opens a new call, and a nameless
    fragment at an unseen index does not adopt a call that already has
    arguments."""
    named = _assemble(
        [
            {
                "choices": [
                    {"delta": {"tool_calls": [{"id": "a", "function": {"name": "bash", "arguments": '{"cmd":"ls"}'}}]}}
                ]
            },
            {
                "choices": [
                    {"delta": {"tool_calls": [{"index": 1, "function": {"name": "read", "arguments": '{"p":"x"}'}}]}}
                ]
            },
        ]
    )
    assert [c["function"]["name"] for c in named] == ["bash", "read"]

    argumented = _assemble(
        [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "a", "function": {"name": "bash", "arguments": '{"cmd":"ls"}'}}
                            ]
                        }
                    }
                ]
            },
            {"choices": [{"delta": {"tool_calls": [{"index": 3, "function": {"arguments": '{"p":1}'}}]}}]},
        ]
    )
    assert len(argumented) == 2, argumented


def test_zc1_zero_completion_retry_transport_error_closes_cleanly(monkeypatch) -> None:
    """ZC-1: the zero-completion RETRY attempt caught only TimeoutError. An
    httpx2 transport error on the retry escaped relay_stream — the SSE died with
    no [DONE] and no error envelope, and the retry never settled (the exact
    ledger under-count the settle-in-finally discipline exists to prevent)."""
    import asyncio
    import uuid as _uuid

    from pcai_llm.core.budgets import GateResult

    monkeypatch.setattr(toolrelay.settings, "zero_completion_retry", True)

    settled: list[tuple] = []

    async def fake_settle(*a, **k):
        settled.append(a)

    async def fake_trace(*a, **k):
        return None

    async def fake_budgets(key_id, model, est, memo=None):
        return GateResult(True)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)

    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1

        async def gen():
            if calls["n"] == 1:
                # the empty answer that arms the zero-completion retry
                yield ("usage", {"prompt_tokens": 7, "completion_tokens": 0})
                return
            raise httpx2.ConnectError("[Errno -2] Name or service not known")
            yield  # pragma: no cover - makes this an async generator

        return gen()

    async def execute(server, tool, args):
        return (True, "ok")

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "m1",
                key_id=_uuid.uuid4(),
            )
        ]

    text = b"".join(asyncio.run(run())).decode()
    assert calls["n"] == 2, "the zero-completion retry must have run"
    assert text.rstrip().endswith("data: [DONE]"), "the SSE must close cleanly, not die mid-flight"
    assert "(model error: upstream call failed)" in text
    # settle positional args: (0 key, 1 model, 2 endpoint, 3 prompt, 4
    # completion, 5 status, ...). BOTH attempts are real spend: the empty one
    # settled before the retry, the failed retry settles as an error row.
    assert len(settled) == 2, settled
    assert settled[-1][5] == "error"


def _zc2_harness(monkeypatch, *, stream_thinking: bool):
    """One attempt that streams reasoning and then dies on the wire, with a
    budget-clean fallback armed; returns (sse text, fallback call count)."""
    import asyncio
    import uuid as _uuid

    from pcai_llm.core.budgets import GateResult

    async def fake_settle(*a, **k):
        return None

    async def fake_trace(*a, **k):
        return None

    async def fake_budgets(key_id, model, est, memo=None):
        return GateResult(True)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)

    fb_calls = {"n": 0}

    def stream_once(msgs, tools, pool_for=None):
        async def gen():
            if pool_for is not None:
                yield ("content", "recovered on the fallback model")
                yield ("usage", {"prompt_tokens": 5, "completion_tokens": 3})
                return
            yield ("reasoning", "reasoning the client may not have seen")
            raise httpx2.ConnectError("[Errno -2] Name or service not known")

        return gen()

    def fb_stream(msgs, tools):
        fb_calls["n"] += 1
        return stream_once(msgs, tools, pool_for=object())

    async def execute(server, tool, args):
        return (True, "ok")

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "GLM-5.3-Flash",
                key_id=_uuid.uuid4(),
                fallbacks=[("Deepseek-V4.1-Flash", fb_stream)],
                stream_thinking=stream_thinking,
            )
        ]

    return b"".join(asyncio.run(run())).decode(), fb_calls


def test_zc2_transport_failover_ignores_client_suppressed_reasoning(monkeypatch) -> None:
    """ZC-2: the transport-failover gate keyed on the RAW reasoning_acc while its
    twin (the timeout gate) filters by CLIENT visibility. With
    X-PCAI-Stream-Thinking: 0 — DSH's live posture — reasoning deltas are
    suppressed, so an attempt that reasoned before the endpoint died reached the
    client as NOTHING yet was never replaced: the 2026-10-06 outage protection
    was silently disabled exactly where it is deployed."""
    text, fb_calls = _zc2_harness(monkeypatch, stream_thinking=False)
    assert fb_calls["n"] == 1, "a silent failed attempt must be replaced by the fallback"
    assert "recovered on the fallback model" in text
    # the handoff marker rides the reasoning channel, which is exactly the
    # channel this client opted out of — the answer itself must still arrive
    assert '"model": "Deepseek-V4.1-Flash"' in text
    assert text.rstrip().endswith("data: [DONE]")


def test_zc2_transport_failover_declines_when_reasoning_reached_the_client(monkeypatch) -> None:
    """Control for ZC-2: with thinking STREAMING the client already saw the
    reasoning, so the attempt cannot be replayed on another model — the turn
    closes with the clean error terminal instead (today's behaviour)."""
    text, fb_calls = _zc2_harness(monkeypatch, stream_thinking=True)
    assert fb_calls["n"] == 0, "an attempt the client SAW must never be replaced"
    assert "(model error: upstream call failed)" in text
    assert text.rstrip().endswith("data: [DONE]")


def test_zc6_guard_abort_wrap_up_emits_usage_chunk() -> None:
    """ZC-6: the guard-abort wrap-up terminal was the THIRD terminal and the only
    one without the OpenAI include_usage chunk (F-7 fixed the handback and
    final-answer ones), so every aborted turn reported zero usage to
    OpenAI-compatible clients (DSH's context meter)."""
    model = [
        {
            "content": None,
            "tool_calls": [{"id": "c1", "function": {"name": "logsearch__search_logs", "arguments": '{"q":"same"}'}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        {
            "content": None,
            "tool_calls": [{"id": "c2", "function": {"name": "logsearch__search_logs", "arguments": '{"q":"same"}'}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },  # identical -> loop abort -> wrap-up pass
        {
            "content": "final wrap-up",
            "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
        },
    ]
    text, _ = _stream_relay(
        model,
        [(True, "r")],
        grants={("logsearch", "search_logs")},
        include_usage=True,
    )
    assert "loop detected" in text
    usages = _usage_chunks(text)
    assert usages, "the wrap-up terminal emitted no usage chunk"
    assert usages[-1]["total_tokens"] == 13
    assert text.rstrip().endswith("data: [DONE]")


def test_c8_relay_publishes_its_iteration_count() -> None:
    """C-8 (audit 2026-10-29): the routes layer used to derive the relay
    iteration histogram by byte-matching the emitted `pcai model_usage` event,
    which reads 0 for every X-PCAI-Stream-Events: 0 client (i.e. every strict
    OpenAI client). The loop now publishes its OWN completed-call count through
    `iterations_out`, so the metric is the loop's accounting rather than a
    re-derivation from the wire.
    """
    import asyncio

    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1
        n = calls["n"]

        async def gen():
            class R:
                async def aiter_bytes(self):
                    if n == 1:
                        yield (
                            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
                            b'"function":{"name":"logsearch__search_logs","arguments":"{}"}}]}}]}\n\n'
                        )
                    else:
                        yield b'data: {"choices":[{"delta":{"content":"done"}}]}\n\n'

            async for ev in toolrelay.stream_model_call(R()):
                yield ev

        return gen()

    async def execute(server, tool, args):
        return True, {"ok": 1}

    published: list[int] = []

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "m",
                iterations_out=published,
            )
        ]

    out = asyncio.run(run())
    assert b"[DONE]" in b"".join(out)
    assert published == [2], f"two completed model calls must publish 2, got {published}"


# ---------------------------------------------------------------------------
# audit w6 (mcp-relay zone): the guard-abort WRAP-UP terminal
# ---------------------------------------------------------------------------


def test_w6_wrapup_transport_failure_closes_cleanly_and_settles(monkeypatch) -> None:
    """W6 finding 1 (P2): the guard-abort wrap-up call handled only
    TimeoutError — a mid-turn transport failure (ConnectError/DNS/reset, the
    classes ZC-1/ZC-2 taught the other two attempt loops to expect) escaped
    relay_stream: the client's SSE died with no error chunk and no [DONE],
    and the wrap-up settle never ran (the turn's largest prefill went
    unbilled). The wrap-up must get the zero-completion retry's treatment:
    record the failure, settle it as an error row, close the SSE cleanly."""
    import asyncio
    import uuid as _uuid

    from pcai_llm.core.budgets import GateResult

    settled: list[tuple] = []

    async def fake_settle(*a, **k):
        settled.append(a)

    async def fake_trace(*a, **k):
        return None

    async def fake_budgets(key_id, model, est, memo=None):
        return GateResult(True)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)

    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1
        n = calls["n"]

        async def gen():
            if n <= 2:
                # two identical calls -> loop abort -> the wrap-up pass next
                yield (
                    "tool_calls",
                    [
                        {
                            "id": f"c{n}",
                            "type": "function",
                            "function": {"name": "logsearch__search_logs", "arguments": '{"q":"same"}'},
                        }
                    ],
                )
                yield ("usage", {"prompt_tokens": 2, "completion_tokens": 1})
                return
            # the WRAP-UP model call: the upstream transport dies
            raise httpx2.ConnectError("[Errno -2] Name or service not known")

        return gen()

    async def execute(server, tool, args):
        return True, "ok"

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "m1",
                key_id=_uuid.uuid4(),
                include_usage=True,
            )
        ]

    # pre-fix this line re-raised the ConnectError out of relay_stream
    text = b"".join(asyncio.run(run())).decode()
    assert calls["n"] == 3, "the wrap-up call must have been attempted"
    assert "loop detected" in text
    assert "wrap-up model call failed" in text, "the failed wrap-up must surface its guard event"
    assert text.rstrip().endswith("data: [DONE]"), "the SSE must close cleanly, not die mid-flight"
    # settle positional args: (0 key, 1 model, 2 endpoint, 3 prompt, 4
    # completion, 5 status, ...): two loop iterations + the failed wrap-up
    assert len(settled) == 3, settled
    assert settled[-1][5] == "error", "the wrap-up transport failure must settle as an error row"


def test_w6_wrapup_http_status_error_closes_cleanly_and_settles(monkeypatch) -> None:
    """W6 xval (execution-completeness gap): HTTPStatusError is the ONE
    httpx2.HTTPError subclass whose constructor is (message, *, request,
    response). The arms used to rebuild the caught exception with
    type(exc)(str(exc)) — dead code (nothing re-raises `exc`) that RAISED
    TypeError inside this arm, where the sibling `except Exception` cannot
    catch it: the stream died with no terminal chunk, no [DONE], and the
    wrap-up settle never ran. The arm must survive the subclass intact."""
    import asyncio
    import uuid as _uuid

    from pcai_llm.core.budgets import GateResult

    settled: list[tuple] = []

    async def fake_settle(*a, **k):
        settled.append(a)

    async def fake_trace(*a, **k):
        return None

    async def fake_budgets(key_id, model, est, memo=None):
        return GateResult(True)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)

    calls = {"n": 0}

    def stream_once(msgs, tools):
        if tools is not None:
            calls["n"] += 1
            n = calls["n"]

            async def gen():
                # two identical calls -> loop abort -> the wrap-up pass next
                yield (
                    "tool_calls",
                    [
                        {
                            "id": f"c{n}",
                            "type": "function",
                            "function": {"name": "logsearch__search_logs", "arguments": '{"q":"same"}'},
                        }
                    ],
                )
                yield ("usage", {"prompt_tokens": 2, "completion_tokens": 1})

            return gen()

        async def gen():
            # the WRAP-UP model call dies with the status-error subclass.
            # MUST be a real async GENERATOR failing on its FIRST anext (the
            # shape of an upstream fault mid-call): a bare `async def` with
            # only a raise is a COROUTINE — _bounded_call calls .__aiter__()
            # on it and the AttributeError would exercise the generic arm
            # instead of the httpx2 one (the bug this pin initially had).
            if False:  # pragma: no cover - generator-marker yield only
                yield ("content", "")
            raise httpx2.HTTPStatusError(
                "server error",
                request=httpx2.Request("POST", "http://upstream/v1/chat/completions"),
                response=httpx2.Response(502),
            )

        return gen()

    async def execute(server, tool, args):
        return True, "ok"

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "m1",
                key_id=_uuid.uuid4(),
            )
        ]

    # pre-fix the arm's rebuild raised TypeError OUT of relay_stream here
    text = b"".join(asyncio.run(run())).decode()
    assert calls["n"] == 2, "the wrap-up call must have been attempted"
    assert "wrap-up model call failed" in text, "the failed wrap-up must surface its guard event"
    assert "HTTPStatusError" in text, "the fault's class name must reach the wire detail"
    # The DISCRIMINATING assertion: ONLY the HTTPError arm's detail names the
    # upstream status (the generic arm renders the bare class name), so this
    # fails if the fault were handled by the wrong arm (mutation-verified).
    assert "(upstream status 502)" in text, (
        "the httpx2 HTTPError arm must have handled the fault — only its detail names the status"
    )
    assert text.rstrip().endswith("data: [DONE]"), "the SSE must close cleanly, not die mid-flight"
    assert len(settled) == 3, settled
    assert settled[-1][5] == "error", "the wrap-up failure must settle as an error row"


def test_w6_wrapup_generic_exception_closes_cleanly_and_settles(monkeypatch) -> None:
    """W6 xval coverage pin: the wrap-up's GENERIC `except Exception` arm
    (XV-2 wording: the relay must never die on an upstream fault) — a
    non-httpx fault on the wrap-up call must take the same clean path:
    guard event, [DONE], and an error settle row."""
    import asyncio
    import uuid as _uuid

    from pcai_llm.core.budgets import GateResult

    settled: list[tuple] = []

    async def fake_settle(*a, **k):
        settled.append(a)

    async def fake_trace(*a, **k):
        return None

    async def fake_budgets(key_id, model, est, memo=None):
        return GateResult(True)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)

    calls = {"n": 0}

    def stream_once(msgs, tools):
        if tools is not None:
            calls["n"] += 1
            n = calls["n"]

            async def gen():
                yield (
                    "tool_calls",
                    [
                        {
                            "id": f"c{n}",
                            "type": "function",
                            "function": {"name": "logsearch__search_logs", "arguments": '{"q":"same"}'},
                        }
                    ],
                )
                yield ("usage", {"prompt_tokens": 2, "completion_tokens": 1})

            return gen()

        async def gen():
            # real async GENERATOR failing on its first anext (see the
            # HTTPStatusError pin for why a bare raise would be a coroutine)
            if False:  # pragma: no cover - generator-marker yield only
                yield ("content", "")
            raise RuntimeError("simulated non-httpx executor fault")

        return gen()

    async def execute(server, tool, args):
        return True, "ok"

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "m1",
                key_id=_uuid.uuid4(),
            )
        ]

    text = b"".join(asyncio.run(run())).decode()
    assert "wrap-up model call failed" in text
    assert text.rstrip().endswith("data: [DONE]"), "the SSE must close cleanly, not die mid-flight"
    assert len(settled) == 3, settled
    assert settled[-1][5] == "error", "the wrap-up failure must settle as an error row"


def test_w6_wrapup_never_extends_the_wall_clock(monkeypatch) -> None:
    """W6 finding 2 (P3): the wrap-up budget was max(30.0, remaining) — a
    fresh 30 s floor that re-armed AFTER the guard aborted for exceeding the
    wall clock (defaults: deadline +570 s of a 600 s VS budget, +30 s = zero
    margin). The wrap-up must spend min(30 s, REMAINING) — never new time: an
    exhausted clock bottoms out at _bounded_call's 1 s attempt floor, so a
    wedged wrap-up times out on the deadline's remainder instead of running
    its full sleep."""
    import asyncio
    import time as _time
    import uuid as _uuid

    from pcai_llm.config import settings as _settings
    from pcai_llm.core.budgets import GateResult

    # Race-free shaping: the deadline (0.4 s) sits BETWEEN the instant first
    # call (tripping it would need a >400 ms stall on a trivial generator)
    # and the second call's 0.45 s sleep (sleeps never finish early, so the
    # wall-clock abort at check(1) is certain). The wrap-up branch keys on
    # tools is None — the abort path calls it TOOLLESS — so it can never be
    # confused with a loop iteration whichever check trips.
    monkeypatch.setattr(_settings, "tool_relay_wall_clock_s", 0.4)

    async def fake_settle(*a, **k):
        return None

    async def fake_trace(*a, **k):
        return None

    async def fake_budgets(key_id, model, est, memo=None):
        return GateResult(True)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)

    calls = {"n": 0}

    def stream_once(msgs, tools):
        # Branch on TOOLS, not a call counter: the abort path calls the
        # wrap-up TOOLLESS (_bounded_call(relay_msgs, None, …)), so the
        # wedged branch can never be taken by a loop iteration.
        if tools is not None:
            calls["n"] += 1
            args_json = '{"q":"a"}' if calls["n"] == 1 else '{"q":"b"}'
            call_id = "c1" if calls["n"] == 1 else "c2"

            async def gen():
                if calls["n"] == 1:
                    # instant: check(0) cannot trip the 0.4 s deadline
                    yield (
                        "tool_calls",
                        [
                            {
                                "id": call_id,
                                "type": "function",
                                "function": {"name": "logsearch__search_logs", "arguments": args_json},
                            }
                        ],
                    )
                else:
                    # 0.45 s sleep > 0.4 s deadline: the wall-clock abort at
                    # check(1) is certain (a sleep never finishes early)
                    await asyncio.sleep(0.45)
                    yield (
                        "tool_calls",
                        [
                            {
                                "id": call_id,
                                "type": "function",
                                "function": {"name": "logsearch__search_logs", "arguments": args_json},
                            }
                        ],
                    )

            return gen()

        async def gen():
            # the WRAP-UP call on an exhausted clock: a wedged upstream
            await asyncio.sleep(3.0)
            yield ("content", "wrap-up answer")

        return gen()

    async def execute(server, tool, args):
        return True, "ok"

    started = _time.monotonic()
    out = asyncio.run(
        _collect(
            toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("logsearch", "search_logs")},
                CATALOG,
                stream_once,
                execute,
                "rid",
                "m1",
                key_id=_uuid.uuid4(),
            )
        )
    )
    elapsed = _time.monotonic() - started
    text = b"".join(out).decode()
    assert "wall-clock" in text, "the guard must abort on the wall clock for this pin"
    # pre-fix the wrap-up ran its full 3 s sleep under a fresh 30 s budget
    # (~3.5 s total); post-fix it bottoms out at _bounded_call's 1 s attempt
    # floor (~1.5 s total) — the floor cannot extend past the deadline
    assert elapsed < 2.5, f"the wrap-up extended the turn past the deadline: {elapsed:.2f}s"
    assert "wrap-up model call timed out" in text, "the clamped wrap-up must time out, not complete"
    assert "wrap-up answer" not in text, "a timed-out wrap-up must not ship its answer"
    assert text.rstrip().endswith("data: [DONE]")


def test_w6_f2_in_loop_acl_denial_settles_metrics_and_audits(monkeypatch) -> None:
    """F2 (audit w6 follow-up): an in-loop ACL-DENIED tool call used to
    vanish — no ledger row, no metric, no mcp_call_audit row — while the
    SAME denial via the executor and /mcp settles "denied". A relay turn
    full of denials must be visible in the ledger and the audit trail with
    the executor's exact status vocabulary (never a new status: the
    usage_ledger CHECK constraint would reject it)."""
    import asyncio
    import uuid as _uuid
    from types import SimpleNamespace

    from pcai_llm.core import chain_audit
    from pcai_llm.core.budgets import GateResult

    settled: list[tuple] = []
    traces_rows: list[dict] = []
    audit_rows: list[dict] = []
    metric_rows: list[tuple] = []

    async def fake_settle(*a, **k):
        settled.append(a)

    async def fake_trace_many(rows):
        # P2-12: relay step traces are flushed as ONE record_many batch at turn
        # end (the per-step traces.record await is gone); collect the rows.
        traces_rows.extend(rows)

    async def fake_budgets(key_id, model, est, memo=None):
        return GateResult(True)

    async def fake_audit(**k):
        audit_rows.append(k)

    monkeypatch.setattr(toolrelay, "settle", fake_settle)
    monkeypatch.setattr(toolrelay.traces, "record_many", fake_trace_many)
    monkeypatch.setattr(toolrelay, "check_budgets", fake_budgets)
    monkeypatch.setattr(chain_audit, "write_mcp_call", fake_audit)
    # raising=False: pre-fix the module has no _metrics import at all — the
    # pin must fail on the BEHAVIORAL assertion (no settle row), not at setup
    monkeypatch.setattr(
        toolrelay,
        "_metrics",
        SimpleNamespace(
            observe_mcp_call=lambda *a: metric_rows.append(a),
            # prefix-freeze counters ride the same sink (2026-12-17)
            observe_prefix_freeze=lambda *a: None,
            observe_playbook_injection=lambda *a: None,
        ),
        raising=False,
    )

    catalog = [
        {"server": "s", "tool": "t", "description": "d", "inputSchema": {"type": "object", "properties": {}}},
    ]
    calls = {"n": 0}

    def stream_once(msgs, tools):
        calls["n"] += 1
        n = calls["n"]

        async def gen():
            if n == 1:
                # the model reaches for a tool the key is NOT granted
                yield (
                    "tool_calls",
                    [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "s__secret_tool", "arguments": '{"q":"x"}'},
                        }
                    ],
                )
                yield ("usage", {"prompt_tokens": 2, "completion_tokens": 1})
            else:
                yield ("content", "done without it")

        return gen()

    async def execute(server, tool, args):
        raise AssertionError("an ungranted tool must never reach the executor")

    async def run():
        return [
            c
            async for c in toolrelay.relay_stream(
                [{"role": "user", "content": "go"}],
                {("s", "t")},
                catalog,
                stream_once,
                execute,
                "rid",
                "m1",
                key_id=_uuid.uuid4(),
            )
        ]

    text = b"".join(asyncio.run(run())).decode()
    assert '"detail": "denied by ACL"' in text
    # the denial is a LEDGER row (executor vocabulary: endpoint mcp:s:t,
    # status "denied"), a metric tick, and a hash-chain audit row
    assert any(a[2] == "mcp:s:secret_tool" and a[5] == "denied" for a in settled), settled
    assert any(k.get("status") == "denied" and k.get("server") == "s" for k in traces_rows), traces_rows
    assert any(m[1] == "denied" for m in metric_rows), metric_rows
    assert any(r["outcome"] == "denied" and r["tool"] == "secret_tool" for r in audit_rows), audit_rows
    assert "done without it" in text, "the turn must continue after the denial"
    assert text.rstrip().endswith("data: [DONE]")
