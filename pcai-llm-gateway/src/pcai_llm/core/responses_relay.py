"""Server-side tool loop for the Responses API route (2026-12-04).

WHAT THIS IS: the Responses-API twin of the chat relay's tool loop. The gateway
calls an upstream `/v1/responses`; the model answers with `function_call` OUTPUT
ITEMS; the GATEWAY executes those tools itself (MCP) and calls again with the
results as `function_call_output` items; the loop ends on the first response that
carries no tool call.

WHY A SEPARATE LOOP instead of a branch inside core.toolrelay: the two wires share
the guards and the `<server>__<tool>` name algebra and nothing else. A chat
iteration streams chunk deltas and keys results by `tool_calls[i].id`; a Responses
iteration is whole `output` items, keyed by `call_id`, and the transcript is an ITEM
ARRAY rather than a role-based message list. Folding one into the other would be a
second implementation of both inside one function.

PURE ORCHESTRATION, NO I/O: `call_model` (one upstream call) and `execute` (one
gateway tool execution) are injected. This module owns no client, no store, no
budget and no policy - which is exactly what makes the loop testable without a
network, a DB, or an MCP server.

Wire contract this loop implements (OpenAI Responses API):
  * a tool call is an output item
    `{"type": "function_call", "call_id": ..., "name": "<server>__<tool>",
      "arguments": "<json string>"}`;
  * its result is an input item
    `{"type": "function_call_output", "call_id": ..., "output": "<string>"}`;
  * the assistant's own non-tool items (`message`, `reasoning`) are echoed back
    BEFORE the calls, or the upstream loses what it said on the turn that asked
    for the tools.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from . import toolrelay

log = logging.getLogger(__name__)

__all__ = ["RelayExhausted", "run_tool_loop", "screen_client_function_outputs"]

# Prefix that marks a tool result as a FAILURE the model must read as one. A
# `function_call_output` item has no is_error field (unlike MCP's
# CallToolResult), so the output STRING is the only channel the model has.
_ERROR_PREFIX = "ERROR: "


class RelayExhausted(RuntimeError):
    """The loop stopped without a final answer: iteration cap, wall clock, or a repeated call.

    Carries BOTH the reason (short, log/event-friendly) and the last upstream
    response: the caller still needs that response's `usage` to settle the ledger
    and its `id` to close the trace, so a guard that threw the response away would
    bill the turn at zero.
    """

    def __init__(self, reason: str, response: dict) -> None:
        super().__init__(reason)
        self.reason = reason
        self.response = response


def _body_input(body: dict) -> list[Any]:
    """`body`'s `input` as an ITEM ARRAY, ready to be extended.

    The API allows a bare string as the whole user turn, so that shorthand is
    expanded into the single user item it means; anything else (missing, a dict,
    None) contributes no items. Returns a COPY of the list: the caller's body is
    never mutated, and neither is the list it hands in.
    """
    inp = body.get("input")
    if isinstance(inp, list):
        return list(inp)
    if isinstance(inp, str):
        return [{"role": "user", "content": inp}]
    return []


def _serialize(content: Any) -> str:
    """One tool result as the `output` string on the wire.

    Strings are passed through untouched (an MCP text result is already the text
    the model should read); everything else is JSON, with `default=str` so a
    non-serializable value degrades to its repr instead of killing the turn.
    """
    return content if isinstance(content, str) else json.dumps(content, default=str)


def _call_key(item: dict) -> tuple[str, str]:
    """Loop fingerprint for one call: (name, canonical arguments JSON).

    Arguments are CANONICALISED through a JSON parse before fingerprinting, the
    same way core.toolrelay's guard does: `{"a": 1}` and `{ "a" : 1 }` are the same
    call, and hashing the raw model string let whitespace re-issues evade the
    abort. Unparseable arguments fall back to the raw string (still dedupes exact
    repeats).
    """
    name = item.get("name")
    key_name = name if isinstance(name, str) else ""
    raw = item.get("arguments")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return key_name, json.dumps(parsed, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return key_name, str(raw)


def _screen_wire(wire: str, *, server: str, tool: str, unwrapped: str = "") -> str:
    """Run the shared tool-result injection screen on one Responses output.

    Delegates to the chat relay's `_screen_tool_text` so the Responses loop and
    the chat loop apply ONE policy: block -> refusal placeholder, annotate ->
    provenance header + body, warn -> log and pass, off -> inert; clean text is
    returned byte-identically. NEVER raises: a screening fault passes the wire
    text through (the same fail-open contract as the chat relay).
    """
    try:
        return toolrelay._screen_tool_text(wire, server=server, tool=tool, unwrapped=unwrapped)
    except Exception:
        log.exception("responses relay: tool-result screen failed (%s/%s) - passing through", server, tool)
        return wire


# Item types whose `output` is a client-supplied tool result the model reads
# back on the next Responses turn (the Responses-API twin of a chat role=tool
# message), and the call-item types that name the tool that produced it.
_OUTPUT_ITEM_TYPES = ("function_call_output", "custom_tool_call_output")
_CALL_ITEM_TYPES = ("function_call", "custom_tool_call")


def _output_tool_identity(name: Any) -> tuple[str, str]:
    """(server, tool) for one client tool-output item. PURE.

    The preceding call item's `name` parses to the gateway pair; anything
    else (a client-local tool, an unprefixed name, a missing call item) rides
    under the generic client/tool identity.
    """
    if isinstance(name, str) and name:
        parsed = toolrelay.parse_tool_name(name)
        if parsed is not None:
            return parsed
    return "client", "tool"


def screen_client_function_outputs(input_items: Any) -> Any:
    """Screen client-supplied Responses tool outputs before the model sees them.

    RESPONSES-API TWIN of toolrelay.screen_plain_chat_messages: the Responses
    relay path screened only the tool outputs IT produced
    (responses_relay._run_one); a client-supplied `function_call_output` /
    `custom_tool_call_output` item in the request `input` reached the model
    unscreened (open residual from AUDIT-2026-12-15, listed again in
    AUDIT-2026-12-21). The proxy calls this helper on the request's `input`
    value before driving the loop.

    `input_items` is the Responses `input`: a list of item dicts or the
    plain-string shorthand for one user turn. Only items whose `type` is
    `function_call_output` or `custom_tool_call_output` and whose `output`
    is a str or a list of content parts are screened; every other item (the
    user/assistant messages, `function_call` items, `reasoning`, ...) passes
    through untouched, and a bare string input is returned as-is.

    Tool identity: the `name` of the PRECEDING `function_call` /
    `custom_tool_call` item with the same `call_id`, parsed through
    toolrelay.parse_tool_name; when there is no such name (or it is not a
    gateway-shaped name) the identity is generic ("client", "tool").

    Screening runs through toolrelay._screen_incoming_tool_content — the same
    idempotent incoming-screen path as the chat relay's input boundary: block
    -> withheld placeholder string, annotate -> provenance header + body,
    warn -> log only, off -> inert; a clean body keeps its original output
    object, and re-screening an already gateway-annotated output is
    byte-identical (genuine-annotation verification via _gateway_annotation).

    Returns a NEW input list and never mutates the caller's list or its item
    dicts: an untouched item is the same object, a rewritten item is a SHALLOW
    COPY with the screened `output`. FAIL-OPEN: an internal fault logs ONE
    error and returns the caller's input unchanged — a screen defect must
    never fail a Responses request.
    """
    if not isinstance(input_items, list):
        return input_items
    try:
        call_names: dict[str, str] = {}
        out: list[Any] = []
        for item in input_items:
            if not isinstance(item, dict):
                out.append(item)
                continue
            item_type = item.get("type")
            if item_type in _CALL_ITEM_TYPES:
                call_id = item.get("call_id")
                name = item.get("name")
                if call_id and isinstance(name, str) and name:
                    call_names[str(call_id)] = name
                out.append(item)
                continue
            if item_type not in _OUTPUT_ITEM_TYPES:
                out.append(item)
                continue
            output = item.get("output")
            if not isinstance(output, (str, list)):
                out.append(item)
                continue
            server, tool = _output_tool_identity(call_names.get(str(item.get("call_id") or ""), ""))
            screened = toolrelay._screen_incoming_tool_content(output, server=server, tool=tool)
            out.append(item if screened is output else {**item, "output": screened})
        return out
    except Exception:
        log.exception("responses relay: client function-output screening failed — passing input through")
        return input_items


async def _run_one(
    item: dict,
    execute: Callable[[str, str, dict], Awaitable[tuple[bool, Any]]],
) -> str:
    """Execute ONE `function_call` item and return the string for its output item.

    NEVER raises for anything the model can fix: an unparseable name, arguments
    that are not a JSON object, a name that is not a gateway tool, an MCP server
    that refused or blew up - each becomes an `ERROR: ` result, so the next model
    turn sees what went wrong and can correct itself instead of the whole request
    dying at iteration one. Cancellation is NOT caught (it is a BaseException).
    """
    name = item.get("name")
    if not isinstance(name, str) or not name:
        return _ERROR_PREFIX + "function_call item carries no tool name"
    target = toolrelay.parse_tool_name(name)
    if target is None:
        return _ERROR_PREFIX + (f"unknown tool {name!r}: gateway tools are named <server>{toolrelay.TOOLSEP}<tool>")
    raw = item.get("arguments")
    if isinstance(raw, str):
        try:
            args = json.loads(raw)
        except ValueError as exc:
            return _ERROR_PREFIX + f"arguments for {name!r} are not valid JSON: {exc}"
    else:
        # Not the documented shape (the API sends a JSON string), but an upstream
        # that already parsed it is not worth failing a whole turn over.
        args = raw
    if not isinstance(args, dict):
        return _ERROR_PREFIX + f"arguments for {name!r} must be a JSON object, got {type(args).__name__}"
    server, tool = target
    try:
        ok, content = await execute(server, tool, args)
    except Exception as exc:  # a tool failure is DATA for the model, not a 500
        # The exception text can echo upstream/attacker-controlled bytes, so
        # it is screened on the SAME channel as an isError result (P1-2, audit
        # 2026-12-21): under block the model gets the withheld placeholder, not
        # the raw exception message; clean error text is unchanged.
        detail = f"{server}{toolrelay.TOOLSEP}{tool} raised {type(exc).__name__}: {exc}"
        return _ERROR_PREFIX + _screen_wire(detail, server=server, tool=tool, unwrapped=detail)
    wire = _serialize(content)
    # Tool-result injection screen, Responses parity (audit P1-7, cross-
    # validation follow-up): the chat relay screens every model-facing tool
    # result in _prepare_tool_content; this loop had NO screen, so a
    # prompt-injected MCP result reached the model verbatim. Screen the wire
    # text with the unwrapped candidate, same modes (block / annotate / warn /
    # off) and same worst-wins combine.
    #
    # P1-2 (audit 2026-12-21): screen BOTH outcomes. The screen used to sit
    # inside `if ok:`, so an MCP `CallToolResult(isError=True, ...)` carrying
    # reflected/attacker text was returned as `ERROR: ` + the RAW wire and
    # bypassed block/annotate entirely (the chat relay calls
    # _prepare_tool_content unconditionally for both). An error result is the
    # MOST likely place for reflected input to appear, so it gets the same
    # screen; on block the withheld placeholder rides after `ERROR: ` and the
    # raw text never reaches the model.
    try:
        _, candidate = toolrelay._compressible_text(content)
    except Exception:
        log.exception("responses relay: tool-result unwrap failed (%s/%s)", server, tool)
        candidate = ""
    wire = _screen_wire(wire, server=server, tool=tool, unwrapped=candidate if candidate != wire else "")
    return wire if ok else _ERROR_PREFIX + wire


async def run_tool_loop(
    first_body: dict,
    *,
    call_model: Callable[[dict], Awaitable[dict]],
    execute: Callable[[str, str, dict], Awaitable[tuple[bool, Any]]],
    max_iterations: int = 16,
    wall_clock_s: float = 600.0,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[dict, int]:
    """Drive one Responses conversation to its final answer.

    `call_model(body)` performs ONE upstream `/v1/responses` call and returns the
    parsed response dict (`output`, `usage`, `status`). `execute(server, tool,
    args)` performs ONE gateway tool execution and returns `(ok, content)`. Both
    are injected: this function does no I/O and holds no policy.

    Returns `(final_response, model_calls_made)`. `final_response` is the first
    response whose `output` carries no `function_call` item; the count includes
    every upstream call the loop made, including that last one, so the caller can
    settle the ledger once per call.

    Raises `RelayExhausted` - carrying the LAST response seen - when:
      * `max_iterations` upstream calls have been made and the model still wants a
        tool (the cap is a call count: N means at most N calls);
      * `wall_clock_s` seconds have elapsed on the injected `clock` before the next
        call (a spinner must not hold the request open past the ingress timeout);
      * the model repeats an identical `(name, arguments)` call, which is a loop,
        not progress.

    `first_body` is never mutated: every iteration builds a NEW body from it,
    because the caller keeps reading its `model`/`tools`/`input` afterwards (the
    admission estimate, the trace and the ledger all do).
    """
    started = clock()
    base_input = _body_input(first_body)
    body = first_body
    calls_made = 0
    seen: set[tuple[str, str]] = set()
    last: dict = {}

    while True:
        # Guards run BEFORE the next upstream call, so a cap of N makes AT MOST N
        # model calls and the exception always carries the last real response.
        if calls_made >= max_iterations:
            raise RelayExhausted(f"iteration cap reached ({max_iterations} model calls)", last)
        if clock() - started >= wall_clock_s:
            raise RelayExhausted(f"wall clock exceeded ({wall_clock_s:g}s)", last)

        response = await call_model(body)
        calls_made += 1
        last = response
        items = [item for item in response.get("output") or [] if isinstance(item, dict)]
        calls = [item for item in items if item.get("type") == "function_call"]
        if not calls:
            return response, calls_made

        # Repeated-call guard, checked BEFORE anything executes: a model that
        # re-issues a call it already made is looping, and running it again only
        # burns the wall clock. Batch-internal duplicates abort too.
        for item in calls:
            key = _call_key(item)
            if key in seen:
                raise RelayExhausted(
                    f"repeated call: {key[0] or '<unnamed>'} was already issued with identical arguments",
                    last,
                )
            seen.add(key)

        outputs = [await _run_one(item, execute) for item in calls]

        # The transcript grows in WIRE ORDER: what the caller sent, then what the
        # assistant said, then the calls it made, then their results.
        assistant_items = [item for item in items if item.get("type") not in ("function_call", "function_call_output")]
        body = {
            **first_body,
            "input": [
                *base_input,
                *assistant_items,
                *calls,
                *[
                    {"type": "function_call_output", "call_id": item.get("call_id"), "output": output}
                    for item, output in zip(calls, outputs, strict=True)
                ],
            ],
        }
