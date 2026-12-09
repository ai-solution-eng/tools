"""Responses-API server-side tool loop: item ordering, ERROR results, guards.

The loop is pure orchestration (two injected async callables), so every test here
is a scripted model + a scripted executor: no network, no DB, no MCP server.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from pcai_llm.core.responses_relay import RelayExhausted, run_tool_loop

TOOL = "logsearch__search_logs"
ARGS = '{"query": "boom", "limit": 5}'


def _function_call(call_id: str, name: str = TOOL, arguments: Any = ARGS) -> dict[str, Any]:
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
    }


def _message(text: str = "thinking") -> dict[str, Any]:
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def _answer(text: str = "final answer") -> dict[str, Any]:
    return {"id": "resp_answer", "status": "completed", "output": [_message(text)], "usage": {"total_tokens": 7}}


def _tool_turn(
    *calls: dict[str, Any], preamble: dict[str, Any] | None = None, rid: str = "resp_tool"
) -> dict[str, Any]:
    output = [preamble] if preamble is not None else []
    return {"id": rid, "status": "completed", "output": [*output, *calls], "usage": {"total_tokens": 3}}


class Scripted:
    """`call_model` stand-in: hands back the scripted responses in order."""

    def __init__(self, *responses: dict[str, Any]) -> None:
        self.responses = list(responses)
        self.bodies: list[dict[str, Any]] = []

    async def __call__(self, body: dict[str, Any]) -> dict[str, Any]:
        self.bodies.append(body)
        if not self.responses:
            raise AssertionError("call_model was called more times than the test scripted")
        return self.responses.pop(0)


class Exec:
    """`execute` stand-in: hands back the scripted (ok, content) results in order."""

    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def __call__(self, server: str, tool: str, args: dict[str, Any]) -> tuple[bool, Any]:
        self.calls.append((server, tool, args))
        if not self.results:
            raise AssertionError("execute was called more times than the test scripted")
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _tool_outputs(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in body["input"] if item.get("type") == "function_call_output"]


# --- the happy path -------------------------------------------------------


async def test_plain_answer_makes_one_call_and_returns_it() -> None:
    answer = _answer()
    model = Scripted(answer)
    exec_ = Exec()
    first_body = {"model": "m", "input": [{"role": "user", "content": "hi"}]}

    final, calls = await run_tool_loop(first_body, call_model=model, execute=exec_)

    assert final is answer
    assert calls == 1
    assert len(model.bodies) == 1
    assert exec_.calls == []
    assert model.bodies[0]["input"] == [{"role": "user", "content": "hi"}]


async def test_tool_call_then_answer_echoes_call_and_output_in_order() -> None:
    call = _function_call("call_1")
    message = _message("let me look")
    first_input = [{"role": "user", "content": "search the logs"}]
    first_body = {"model": "m", "tools": [{"type": "function", "name": TOOL}], "input": first_input}
    model = Scripted(_tool_turn(call, preamble=message), _answer())
    exec_ = Exec((True, {"hits": ["boom"], "count": 1}))

    final, calls = await run_tool_loop(first_body, call_model=model, execute=exec_)

    assert calls == 2
    assert final["id"] == "resp_answer"
    assert exec_.calls == [("logsearch", "search_logs", {"query": "boom", "limit": 5})]
    second = model.bodies[1]
    assert second["model"] == "m"
    assert second["tools"] == first_body["tools"]
    assert second["input"] == [
        first_input[0],
        message,
        call,
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": json.dumps({"hits": ["boom"], "count": 1}),
        },
    ]


async def test_parallel_calls_produce_one_output_each_in_order() -> None:
    first = _function_call("call_1", TOOL, '{"query": "a"}')
    second = _function_call("call_2", "applygate__plan_apply", '{"manifest": "m"}')
    model = Scripted(_tool_turn(first, second), _answer())
    exec_ = Exec((True, "first-result"), (True, {"plan": "ok"}))

    _final, calls = await run_tool_loop({"model": "m", "input": []}, call_model=model, execute=exec_)

    assert calls == 2
    assert [call[:2] for call in exec_.calls] == [
        ("logsearch", "search_logs"),
        ("applygate", "plan_apply"),
    ]
    assert _tool_outputs(model.bodies[1]) == [
        {"type": "function_call_output", "call_id": "call_1", "output": "first-result"},
        {"type": "function_call_output", "call_id": "call_2", "output": json.dumps({"plan": "ok"})},
    ]


async def test_string_input_is_expanded_to_one_user_item() -> None:
    model = Scripted(_tool_turn(_function_call("call_1")), _answer())
    exec_ = Exec((True, "ok"))

    await run_tool_loop({"model": "m", "input": "plain user turn"}, call_model=model, execute=exec_)

    second_input = model.bodies[1]["input"]
    assert second_input[0] == {"role": "user", "content": "plain user turn"}
    assert len(second_input) == 3  # user item + call + its output


# --- results the model has to read as errors -------------------------------


async def test_invalid_json_arguments_become_an_error_result_and_loop_continues() -> None:
    model = Scripted(_tool_turn(_function_call("call_1", TOOL, "{not json")), _answer())
    exec_ = Exec()

    final, calls = await run_tool_loop({"model": "m", "input": []}, call_model=model, execute=exec_)

    assert calls == 2
    assert final["id"] == "resp_answer"
    assert exec_.calls == []
    output = _tool_outputs(model.bodies[1])[0]
    assert output["call_id"] == "call_1"
    assert output["output"].startswith("ERROR: ")
    assert "JSON" in output["output"]


async def test_non_object_arguments_become_an_error_result() -> None:
    for arguments in ('["not", "an", "object"]', "null", '"just a string"', None):
        model = Scripted(_tool_turn(_function_call("call_1", TOOL, arguments)), _answer())
        exec_ = Exec()

        _final, calls = await run_tool_loop({"model": "m", "input": []}, call_model=model, execute=exec_)

        assert calls == 2
        assert exec_.calls == [], f"execute must not run for arguments={arguments!r}"
        assert _tool_outputs(model.bodies[1])[0]["output"].startswith("ERROR: ")


async def test_unknown_tool_name_becomes_an_error_result() -> None:
    model = Scripted(_tool_turn(_function_call("call_1", "plain_tool_name")), _answer())
    exec_ = Exec()

    _final, calls = await run_tool_loop({"model": "m", "input": []}, call_model=model, execute=exec_)

    assert calls == 2
    assert exec_.calls == []
    output = _tool_outputs(model.bodies[1])[0]["output"]
    assert output.startswith("ERROR: ")
    assert "plain_tool_name" in output


async def test_failing_execute_is_reported_as_an_error_result() -> None:
    model = Scripted(_tool_turn(_function_call("call_1")), _answer())
    exec_ = Exec((False, {"error": "ACL denies logsearch__search_logs"}))

    _final, calls = await run_tool_loop({"model": "m", "input": []}, call_model=model, execute=exec_)

    assert calls == 2
    output = _tool_outputs(model.bodies[1])[0]["output"]
    assert output == 'ERROR: {"error": "ACL denies logsearch__search_logs"}'


async def test_execute_that_raises_is_reported_as_an_error_result() -> None:
    model = Scripted(_tool_turn(_function_call("call_1")), _answer())
    exec_ = Exec(RuntimeError("mcp server unreachable"))

    final, calls = await run_tool_loop({"model": "m", "input": []}, call_model=model, execute=exec_)

    assert calls == 2
    assert final["id"] == "resp_answer"
    output = _tool_outputs(model.bodies[1])[0]["output"]
    assert output.startswith("ERROR: ")
    assert "RuntimeError" in output
    assert "mcp server unreachable" in output


# --- guards ---------------------------------------------------------------


async def test_repeated_identical_call_raises_relay_exhausted() -> None:
    first_turn = _tool_turn(_function_call("call_1"), rid="resp_1")
    repeated = _tool_turn(_function_call("call_2"), rid="resp_2")
    model = Scripted(first_turn, repeated)
    exec_ = Exec((True, "same"), (True, "same"))

    with pytest.raises(RelayExhausted) as excinfo:
        await run_tool_loop({"model": "m", "input": []}, call_model=model, execute=exec_)

    assert "repeated" in excinfo.value.reason
    assert excinfo.value.response is repeated
    assert len(model.bodies) == 2
    assert len(exec_.calls) == 1  # the repeat is caught BEFORE it executes


async def test_iteration_cap_raises_carrying_the_last_response() -> None:
    turns = [_tool_turn(_function_call(f"call_{i}", TOOL, json.dumps({"query": str(i)}))) for i in range(4)]
    model = Scripted(*turns)
    exec_ = Exec(*[(True, "ok")] * 4)

    with pytest.raises(RelayExhausted) as excinfo:
        await run_tool_loop({"model": "m", "input": []}, call_model=model, execute=exec_, max_iterations=3)

    assert "iteration" in excinfo.value.reason
    assert len(model.bodies) == 3  # AT MOST max_iterations model calls
    assert excinfo.value.response is turns[2]
    assert len(exec_.calls) == 3


async def test_wall_clock_raises_before_the_next_model_call() -> None:
    turns = [_tool_turn(_function_call(f"call_{i}", TOOL, json.dumps({"query": str(i)}))) for i in range(4)]
    model = Scripted(*turns)
    exec_ = Exec(*[(True, "ok")] * 4)
    ticks = [0.0]

    def clock() -> float:
        ticks[0] += 100.0
        return ticks[0]

    with pytest.raises(RelayExhausted) as excinfo:
        await run_tool_loop(
            {"model": "m", "input": []},
            call_model=model,
            execute=exec_,
            wall_clock_s=250.0,
            clock=clock,
        )

    assert "wall clock" in excinfo.value.reason
    assert len(model.bodies) == 2
    assert excinfo.value.response is turns[1]


# --- body hygiene and the returned count -----------------------------------


async def test_first_body_is_not_mutated() -> None:
    first_body = {
        "model": "m",
        "input": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "name": TOOL}],
    }
    snapshot = copy.deepcopy(first_body)
    model = Scripted(_tool_turn(_function_call("call_1")), _answer())
    exec_ = Exec((True, "ok"))

    await run_tool_loop(first_body, call_model=model, execute=exec_)

    assert first_body == snapshot
    assert len(first_body["input"]) == 1
    assert model.bodies[1] is not first_body
    assert model.bodies[1]["input"] is not first_body["input"]
    assert len(model.bodies[1]["input"]) == 3


async def test_returned_call_count_covers_every_model_call() -> None:
    model = Scripted(
        _tool_turn(_function_call("call_1", TOOL, '{"query": "one"}')),
        _tool_turn(_function_call("call_2", TOOL, '{"query": "two"}')),
        _answer(),
    )
    exec_ = Exec((True, "one"), (True, "two"))

    _final, calls = await run_tool_loop({"model": "m", "input": []}, call_model=model, execute=exec_)

    assert calls == 3
    assert len(model.bodies) == 3
    assert len(exec_.calls) == 2
