"""Server-side tool-use relay: the model's tool_calls executed IN-CLUSTER.

WHY: with client-side loops every tool round-trip crosses the user's VPN
(DSH -> gateway -> MCP -> back, xN). With the relay, the whole loop runs in
the cluster (gateway<->model and gateway<->MCP are in-cluster hops) and only
the final answer + tool events cross to the client.

Protocol (OpenAI-compatible, gateway-specific extensions):
- Client sends the standard `tools` array OR sets header X-PCAI-Execute-Tools
  (tools then injected automatically from the key's MCP grants).
- The gateway iterates: model -> tool_calls -> execute granted MCP tools ->
  append role=tool results -> model again, until a final answer or a guard
  trips.
- Tool naming convention: `<server>__<tool>` (double underscore) — the flat
  OpenAI name maps to the MCP (server, tool) pair.
- Guards (AgentBuilder lessons): max iterations, wall-clock cap, per-call ACL
  (default-deny), loop detection (identical tool+args twice -> abort), and a
  ledger settle for every model call and every executed tool call.
- Client visibility: tool events are emitted as SSE lines
  `data: {"pcai": {...}}` interleaved before the final answer stream.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
import httpx2

from ..config import clamp_max_tokens, settings
from . import (
    clientside,
    effective,
    mcp_weights,
    offpeak,
    playbook_evidence_store,
    prefix_freeze_store,
    tool_injection,
    tool_pin,
    tool_promote_store,
    tool_span,
    tool_surface,
    toolcompress,
    traces,
    tracing,
)
from . import metrics as _metrics
from .budgets import check_budgets, settle
from .canonical import thread_key
from .context_window import text_tokens

# The playbook-injection OUTCOME vocabulary lives in core.playbook (it
# classifies the recall); the two values this seam adds are imported at module
# scope so the FAIL-OPEN catch below can report an outcome even when the
# failure it is handling IS the lazy import inside the try block.
from .playbook import (
    INJECTION_ALREADY_PRESENT,
    INJECTION_ERROR,
    RecordScreenVerdict,
    extract_playbook_evidence,
    render_evidence_update_note,
)

# The EVIDENCE-loop half (2026-12-12): the outcome vocabulary + the injected
# writer's type live in core.playbook_score (pure decision logic, same discipline
# as core.playbook). Imported at module scope so the binder below has the default
# tool name even when the routes layer never reaches core.playbook_score itself.
from .playbook_score import SCORE_TOOL_DEFAULT, PlaybookScore

log = logging.getLogger(__name__)

TOOLSEP = "__"

# The bounded fallback for the gateway_mcp_calls_total{server} label (audit
# 2026-11-10 P1-5). metrics.py states the invariant "server - bounded by the MCP
# registry"; any tick whose server string is CALLER- or MODEL-supplied (an
# unknown server argument, a hallucinated "<random>__x" tool name) uses this
# fixed bucket instead, so one MCP-scoped key cannot mint one Prometheus series
# per RPM unit. The real string still lands in the chained mcp_call_audit row.
UNKNOWN_SERVER_LABEL = "unknown"

# Per-turn ceiling on tool-surface discovery calls. High enough for a real
# agent turn (list, a few server lists, a couple of describes), low enough
# that a spinner cannot burn the wall clock on them.
_META_CALL_MAX = 12

# SSE keepalive cadence inside a relay model call (seconds). A comment line
# every KEEPALIVE_S keeps proxy/VPN idle timers (and the operator's eyes)
# convinced the stream lives while a big generation or a queue wait runs.
KEEPALIVE_S = 15.0

# Minimum remaining wall-clock budget required to ATTEMPT a bounded-call
# timeout retry: the retry only fires when min(remaining wall clock,
# upstream_timeout_s) leaves at least this much — a doomed 3-second attempt
# against a still-queued endpoint is worse than failing now with the clean
# close the client already knows how to render.
TOOL_RELAY_RETRY_MIN_BUDGET_S = 10.0


# Reasoning-delta key spellings an OpenAI-compatible upstream may use. pi-ai
# (the client library DSH uses) accepts all three — "reasoning_content"
# (vLLM/llama.cpp), "reasoning" (many OpenAI-compatible servers) and
# "reasoning_text". The relay recognised ONLY "reasoning_content", and its SSE
# prefilter is a raw BYTE scan that runs BEFORE json.loads — so a delta under
# either other spelling was discarded without ever being parsed: the model's
# thinking was generated, billed upstream, and silently thrown away before it
# reached the client (audit 2026-10-26, CUT 1).
REASONING_KEYS = ("reasoning_content", "reasoning", "reasoning_text")


def _reasoning_text_of(delta: dict) -> str:
    """The reasoning text carried by ONE upstream delta, or "".

    First non-empty spelling wins — an upstream that emits both would
    otherwise duplicate the trace. Mirrors pi-ai's own resolution order.
    """
    for key in REASONING_KEYS:
        value = delta.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _cached_tokens(usage: dict | None) -> int:
    """Upstream prompt-cache hits for one model call (usage detail passthrough
    — parent addendum): vLLM/SGLang report prefix-cache hits as
    prompt_tokens_details.cached_tokens; the relay previously FLATTENED them
    away, so relay-settled ledger rows read cached_tokens=0 even when the
    upstream prefilled from cache (budgets carve cache out of spend, so the
    flat zero overcharged budget burn). Anything absent/odd is 0."""
    if not isinstance(usage, dict):
        return 0
    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        return 0
    try:
        return int(details.get("cached_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def _tool_trace_status(ok: bool, detail: Any) -> str:
    """Map one executed tool call to its trace status.

    The executor collapses its refusals into (False, <detail>): the detail
    text distinguishes a rate-limit refusal / policy denial / cross-request
    loop guard from a genuine upstream failure. Best-effort sniffing of the
    OWNED detail prefixes the routes-layer executor emits — anything
    unrecognized is simply 'error'.
    """
    if ok:
        return "ok"
    text = detail if isinstance(detail, str) else ""
    if text.startswith("rate limited"):
        return "rate_limited"
    if text.startswith("denied"):
        return "denied"
    if text.startswith("loop guard"):
        return "loop_guard"
    return "error"


def _preview(content: Any, cap: int = 4000) -> str:
    """Compact display preview of a tool result (wire-only; the model gets
    the full content via the relayed messages)."""
    text = content if isinstance(content, str) else json.dumps(content, default=str)
    return text if len(text) <= cap else text[:cap] + f" …[truncated, {len(text)} chars total]"


# Tool-result content cap for the RELAYED MESSAGES (audit finding: results
# entered `relay_msgs` at full size — one large result was re-prefilled on
# every remaining iteration (amplified GPU cost), buffered per hop, and
# persisted unbounded into the conversations pending column; client results
# ride in at up to 1 MB × 16 iterations). Chosen well above any legitimate
# tool output a model can act on (a model cannot attend past ~100K tokens);
# the full result still rides the wire events' preview cap and the trace.
RELAY_TOOL_RESULT_CAP_CHARS = 32_000

# Bounded SCREEN WINDOW (audit 2026-12-21 P1-1): the injection screen runs per
# character on non-ASCII text (NFKC + category + homoglyph fold), and incoming
# client/handback role=tool content is NOT capped the way relay-injected results
# are (max body = 32 MB). Screening the whole body froze the event loop for
# seconds (4 MB combining chars = 3.26 s; ~26 s at the ceiling). The screen
# therefore sees a HEAD window (the relay's own cap) plus a short TAIL window,
# joined by a gap that contains periods and newlines so no detector can match
# across the seam (override/send gaps exclude '.', role labels need a blank
# line). A finding in either window blocks/annotates the WHOLE result exactly
# as before; clean text is returned unchanged (the original object, not the
# window). Relay-injected results are already <= RELAY_TOOL_RESULT_CAP_CHARS,
# so their screen coverage is unchanged (head + overlapping tail covers them).
SCREEN_HEAD_CHARS = RELAY_TOOL_RESULT_CAP_CHARS
SCREEN_TAIL_CHARS = 4_000
_SCREEN_WINDOW_GAP = "\n...\n"


def _bounded_screen_text(text: str) -> str:
    """The bounded form of `text` handed to tool_injection.scan(). PURE.

    At most SCREEN_HEAD_CHARS + len(gap) + SCREEN_TAIL_CHARS characters, no
    matter how large the input: head-window (the relay's model-facing cap) +
    short tail window. Inputs whose length is already <= head + tail are
    returned unchanged (full coverage, no gap).
    """
    if len(text) <= SCREEN_HEAD_CHARS + SCREEN_TAIL_CHARS:
        return text
    return text[:SCREEN_HEAD_CHARS] + _SCREEN_WINDOW_GAP + text[-SCREEN_TAIL_CHARS:]


def _serialize_tool_content(content: Any) -> str:
    """The role=tool text for relay_msgs, before any bound is applied."""
    return content if isinstance(content, str) else json.dumps(content, default=str)


def _cap_tool_content(text: str) -> str:
    """The hard model-facing bound: explicit, and the model can re-request.

    Kept as the OUTER bound even when compression ran: compression is a
    best-effort reduction, the cap is the guarantee."""
    if len(text) <= RELAY_TOOL_RESULT_CAP_CHARS:
        return text
    return (
        text[:RELAY_TOOL_RESULT_CAP_CHARS]
        + f" …[truncated by the gateway: tool result was {len(text)} chars; request narrower output]"
    )


def _relay_content(content: Any) -> str:
    """The role=tool content string for relay_msgs: serialized + CAPPED."""
    return _cap_tool_content(_serialize_tool_content(content))


def _screen_tool_text(text: str, *, server: str, tool: str, unwrapped: str = "") -> str:
    """Apply the tool-result injection screen to ONE model-facing result.

    WHERE: every in-cluster / meta-tool / client result passes through here
    (via _prepare_tool_content) before it is appended to relay_msgs, the
    compressed-original retrieval path calls it directly, and incoming
    client/handback role=tool results are screened here at the input boundary
    (via _screen_incoming_tool_messages, P1-6) — the last point at which the
    gateway still owns the text the model is about to read.

    WHY: guardrails cover user text pre-call and assistant text post-call, so
    a tool RESULT (attacker-controlled document/page/log text a server hands
    back) was the unguarded channel into the model's context.

    TWO FORMS, WORST WINS (2026-11-10, cross-validation P1): the model-facing
    text is normally a JSON envelope, where a REAL newline rides as the two
    characters backslash-n. The role-label and prompt-tag detectors anchor on
    a real blank line, so the same injected text scored HIGH raw and NONE
    inside the envelope. The unwrapped argument is the text block inside the
    envelope (the compression candidate); when given it is screened too and
    the worst severity of the two is used.

    Modes (settings.tool_injection_screen): "off" is inert; "warn" logs and
    passes the result through; "annotate" prepends a provenance header and
    keeps the content; "block" substitutes a short refusal. NEVER raises and
    never drops the call: a screening fault returns the text untouched.

    BOUNDED SCAN (audit 2026-12-21 P1-1): tool_injection.scan() is handed the
    bounded window from _bounded_screen_text() (head + short tail), NEVER the
    full multi-MB string. render() still receives the ORIGINAL text, so
    annotate keeps the whole body and block replaces the whole result; only
    the scan input is bounded.
    """
    mode = tool_injection.resolve_mode(getattr(settings, "tool_injection_screen", tool_injection.DEFAULT_MODE))
    if mode == tool_injection.MODE_OFF or not text:
        return text
    try:
        result = tool_injection.scan(_bounded_screen_text(text))
        if unwrapped and unwrapped != text:
            result = tool_injection.combine(result, tool_injection.scan(_bounded_screen_text(unwrapped)))
        if result.severity == tool_injection.SEVERITY_NONE:
            return text
        reasons = "; ".join(result.reasons)
        if mode == tool_injection.MODE_BLOCK:
            log.error("relay: tool-result injection screen WITHHELD %s/%s (%s)", server, tool, reasons)
        elif mode == tool_injection.MODE_ANNOTATE:
            log.info("relay: tool-result injection screen annotated %s/%s (%s)", server, tool, reasons)
        else:
            log.warning(
                "relay: tool-result injection screen hit on %s/%s (%s) — passing through (warn)",
                server,
                tool,
                reasons,
            )
        return tool_injection.render(text, result, server=server, tool=tool, mode=mode)
    except Exception:
        log.exception("relay: tool-result injection screen failed (%s/%s) — passing the result through", server, tool)
        return text


# Content-block type labels are protocol metadata, not model-visible content.
# Including them in the raw-string concatenation would insert e.g. "text"
# between two text blocks and split an injection that straddles the boundary
# ("...\n\nsystem" + ": obey").
_BLOCK_TYPE_LABELS = frozenset(
    {"text", "image", "image_url", "input_audio", "audio", "file", "resource", "resource_link", "video"}
)


def _raw_tool_strings(content: Any) -> str:
    """Raw concatenation of string values in a tool-result payload. PURE.

    P1-7 (audit 2026-12-15): the unwrapped screen body needs the model-visible
    text EVEN when the payload shape is not the standard text-block list (0
    blocks, non-text block dicts, a bare dict). Serialized JSON escapes real
    newlines as backslash-n, which hides the blank-line-anchored detectors;
    walking the structure recovers the strings exactly as the server sent them,
    in encounter order. The structural "type" label of a content block is
    skipped (see _BLOCK_TYPE_LABELS).
    """
    out: list[str] = []
    stack: list[Any] = [content]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            children = [
                value
                for key, value in item.items()
                if not (key == "type" and isinstance(value, str) and value in _BLOCK_TYPE_LABELS)
            ]
            stack.extend(reversed(children))
        elif isinstance(item, (list, tuple)):
            stack.extend(reversed(item))
    return "".join(out)


def _compressible_text(content: Any) -> tuple[str, str]:
    """(model_facing_serialized, text_to_compress) for one tool result.

    WHY THERE ARE TWO (2026-11-05): the relay executes MCP tools and receives a
    LIST of content blocks (routes_proxy.execute dumps `result.content`).
    Serialized, a normal single-text-block result is a ONE-LINE, ONE-ITEM JSON
    array — below every detector's floor (`json_array` wants >= 4 items,
    `logs` wants >= 12 lines) — so the compressors never fired on the traffic
    they were written for: every in-cluster MCP result fell through to the
    blunt 32k head-truncation cap this feature exists to replace. The block's
    own text IS what the model should read, so the compressor is handed it
    directly.

    The serialized envelope is still the PASS-THROUGH form: a result that does
    not compress stays byte-for-byte the pre-fix behavior, and only a rewrite
    the model actually receives drops the envelope.

    P1-7 (audit 2026-12-15): the second element is ALSO the UNWRAPPED screen
    body, so it must cover EVERY shape — not just a single element list.
      * one block: the block's text (unchanged);
      * >=2 blocks: ALL text blocks joined with a blank line, plus the raw
        concatenation of every string value. The blank-line join keeps real
        line boundaries visible to the role-label / prompt-tag detectors,
        while the raw concatenation catches an injection split across a block
        boundary ("...\n\nsystem" + ": obey");
      * 0 blocks (non-text list / dict / other): the raw concatenation of
        string values, not the JSON envelope.
    """
    serialized = _serialize_tool_content(content)
    if isinstance(content, list):
        text_blocks = [
            block["text"]
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        raw = _raw_tool_strings(content)
        if text_blocks:
            joined = "\n\n".join(text_blocks)
            # Single text block with NO other string fields stays the
            # byte-identical pre-fix fast shape; any extra string (annotations,
            # metadata) is appended so it cannot hide an injection from the
            # screen (cross-validation follow-up: an annotation note carrying
            # "\n\nsystem: ..." evaded block mode on the single-block path).
            return serialized, joined if raw == joined else joined + "\n\n" + raw
        return serialized, raw
    if isinstance(content, dict):
        return serialized, _raw_tool_strings(content)
    return serialized, serialized


async def _prepare_tool_content(
    content: Any,
    *,
    mode: str,
    key_id: uuid.UUID | None,
    server: str,
    tool: str,
) -> tuple[str, dict[str, Any] | None]:
    """Serialize, optionally compress, then cap one tool result.

    Order is load-bearing:
      1. serialize — and, for the single-text-block MCP shape, unwrap the
         block's text as the compression CANDIDATE (see _compressible_text);
      2. compress + STORE THE ORIGINAL — the store write must succeed BEFORE
         the rewrite is used, or the model would receive a marker pointing at
         a digest that was never persisted (lossy compression with extra
         steps). A failed write therefore fails the COMPRESSION, not the
         turn: the original passes through untouched;
      3. cap — the hard bound, independent of whether compression ran.

    Returns (text_for_the_model, stats_or_None). `shadow` reports stats and
    rewrites nothing, which is how a site measures the ratio before enabling.
    """
    serialized, candidate = _compressible_text(content)
    text = serialized
    stats: dict[str, Any] | None = None
    if mode in ("on", "shadow") and candidate:
        result = toolcompress.compress_tool_text(
            candidate,
            min_chars=settings.tool_compress_min_chars,
            ratio_floor=settings.tool_compress_ratio_floor,
            # Input ceiling (audit P2-35): the compressors parse the candidate
            # SYNCHRONOUSLY on the event loop, and an original above the
            # store's retention cap can never be retained — the rewrite would
            # be discarded as "not_stored" below, so the parse is pure waste.
            max_input_chars=settings.tool_compress_max_store_chars,
        )
        if result is not None:
            stats = {**result.stats.as_dict(), "server": server, "tool": tool, "mode": mode}
            outcome = "shadow"
            if mode == "on":
                stored = False
                if key_id is not None and len(candidate) <= settings.tool_compress_max_store_chars:
                    from . import toolcompress_store

                    try:
                        await toolcompress_store.save(key_id, result.stats.digest, candidate)
                        stored = True
                    except toolcompress_store.StoreQuotaExceeded:
                        # A POLICY outcome, not a fault (audit P3): the key's
                        # retention quota is full, so this original passes
                        # through. The store already logged the numbers at
                        # WARNING; no traceback for a bounded, expected state.
                        log.info(
                            "relay: tool_compress_store quota reached (%s/%s) — passing the original through",
                            server,
                            tool,
                        )
                    except Exception:
                        log.exception(
                            "relay: tool_compress_store save failed (%s/%s) — passing the original through",
                            server,
                            tool,
                        )
                if stored:
                    # The rewrite REPLACES the serialized envelope: the model
                    # reads the block's own text, and the digest resolves back
                    # to that same text (not to a JSON wrapper around it).
                    text = result.text
                    outcome = "compressed"
                else:
                    # Two causes, one signal: the write failed, or the
                    # original is too large to retain. Either way the model
                    # gets the original — a marker must never point at a
                    # digest the store does not hold. The stats therefore
                    # BLANK the digest (audit P3): this dict is published on
                    # the wire and in the logs, and a digest nothing was
                    # stored under is a dead end the model could be told to
                    # retrieve.
                    stats["stored"] = False
                    stats["digest"] = ""
                    outcome = "not_stored"
            _metrics.observe_tool_compress(
                mode=mode,
                kind=result.stats.kind,
                outcome=outcome,
                saved=result.stats.chars_before - result.stats.chars_after,
            )
    # Injection screening is LAST: it must see exactly the text the model
    # will read (post-compression, post-cap), and a "block" refusal must not
    # be re-truncated by the cap afterwards. The UNWRAPPED candidate is
    # screened too (cross-validation P1): the model-facing envelope escapes
    # real newlines as backslash-n, which hides every blank-line-anchored
    # detector from the raw text.
    final_text = _cap_tool_content(text)
    # P1-7 (audit 2026-12-15): ALWAYS hand the unwrapped body to the screen.
    # The old `candidate != text` guard skipped it whenever compression had
    # not rewired the text (the common case for multi-block results), so a
    # >=2-block payload was screened only as its JSON envelope — where a real
    # newline rides as backslash-n and the blank-line-anchored detectors
    # cannot fire. _screen_tool_text ignores an unwrapped body identical to
    # the model-facing text, so single-form inputs are still scanned once.
    return _screen_tool_text(final_text, server=server, tool=tool, unwrapped=_cap_tool_content(candidate)), stats


def _incoming_tool_identity(name: str, tool_call_id: Any) -> tuple[str, str]:
    """(server, tool) attribution for ONE incoming role=tool result. PURE.

    P1-6 (audit 2026-12-15): a client/handback tool result arrives in the
    request's messages, NOT through _prepare_tool_content, so it never met the
    tool-result injection screen. Attribution comes from the preceding
    assistant tool_calls name when available (the call id -> name map below);
    gateway-shaped names split into (server, tool), client tools ride under
    the "client" namespace the relay's trace/handback vocabulary already uses.
    """
    if isinstance(name, str) and name:
        parsed = parse_tool_name(name)
        if parsed is not None:
            return parsed
        return "client", name
    return "client", str(tool_call_id or "tool")


_GATEWAY_ANNOTATION_RE = re.compile(
    r"^\[pcai:tool-result-screen server=(?P<server>.+?) tool=(?P<tool>.+?) "
    r"severity=(?P<severity>\S+) hits=(?P<hits>\d+) families=(?P<families>\S+) "
    r"token=(?P<token>[0-9a-f]{16})\]$"
)


def _gateway_annotation(content: Any) -> tuple[str, str, str] | None:
    """(server, tool, body) when `content` is a GENUINE gateway-annotated body.

    CV3 P2-1 (2026-12-21): on an X-PCAI-Continue the merged history is
    [stored, pending, incoming]; pending/stored rows can hold an annotated
    result that the gateway's own in-loop `_prepare_tool_content` emitted on
    an earlier turn. Re-screening that whole body would prepend a SECOND
    provenance header and flag the gateway's own header as "forged provenance"
    (and under `block` would withhold the previously-annotated row).

    Verification: strip the first line, re-scan the body, and require the line
    to equal the header `annotation_header` would emit for THAT body right now.
    A matching header is exactly what the gateway renders for this body, so the
    caller strips it and re-runs the normal mode decision on the body alone:
    annotate re-renders the identical header+body (single header), block
    withholds a finding, warn passes the body, off is inert. A forged or
    misplaced header (token mismatch / header not on line 1) falls through to
    the normal screen path unchanged.
    """
    if not isinstance(content, str):
        return None
    first, sep, body = content.partition("\n")
    if not sep:
        return None
    match = _GATEWAY_ANNOTATION_RE.match(first)
    if match is None:
        return None
    server, tool = match.group("server"), match.group("tool")
    result = tool_injection.scan(body)
    expected = tool_injection.annotation_header(server, tool, result, body=body)
    if expected != first:
        return None
    return server, tool, body


def _screen_incoming_tool_content(content: Any, *, server: str, tool: str) -> Any:
    """Apply the tool-result injection screen to ONE incoming role=tool body.

    Reuses _screen_tool_text so the modes match relay-injected results exactly:
    off/warn pass through the SCREEN (warn logs), annotate prepends the
    provenance header, block substitutes the refusal placeholder.

    CV1-F1a / CV4 P3-1 (2026-12-21): the model-visible body is CAPPED to
    RELAY_TOOL_RESULT_CAP_CHARS BEFORE screening, in EVERY mode (including
    off/warn — the cap is a model-facing bound, not a screening effect; the
    relay applies the same cap to its own injected results). A str body is
    capped then screened. A content-part list caps the TEXT parts with one
    shared budget, PRESERVING non-text parts (image/audio/file) in place; a
    clean list is returned as a list (capped text, media intact), and only a
    screening finding rewrites the result to text (block placeholder /
    annotate header + joined text). A small clean body (str or list) is
    returned as the ORIGINAL object; oversized TEXT is never returned whole,
    though a media-only content list (no text parts) is returned by identity —
    non-text parts are preserved and not screened (bounded only by the global
    request-body cap).

    Already-annotated bodies: a leading gateway provenance header whose
    content-bound token verifies against the body is STRIPPED and the body is
    re-screened under the current mode instead of screening the header too
    (CV3 P2-1) — annotate re-renders the identical header+body, block withholds
    a finding, warn passes the body, off is inert.
    """
    _annot = _gateway_annotation(content)
    if _annot is not None:
        _srv, _tl, _body = _annot
        _mode = tool_injection.resolve_mode(getattr(settings, "tool_injection_screen", tool_injection.DEFAULT_MODE))
        if _mode == tool_injection.MODE_OFF:
            return content  # inert: already gateway-screened, keep byte-identical
        _screened = _screen_tool_text(_body, server=_srv, tool=_tl)
        return content if _screened == content else _screened
    if isinstance(content, str):
        capped = _cap_tool_content(content)
        screened = _screen_tool_text(capped, server=server, tool=tool)
        if capped is content and screened is content:
            return content
        return screened
    if isinstance(content, list):
        # Cross-validation F1 (2026-12-21): the incoming body is CAPPED to the
        # relay's model-facing bound BEFORE screening. The P1-1 bounded scan
        # covers head+tail only; on this uncapped handback path a body larger
        # than that would have had its middle [32k, len-4k) reach the model
        # UNSCANNED (the pre-fix whole-body scan caught it). The relay never
        # sends more than RELAY_TOOL_RESULT_CAP_CHARS of one tool result to
        # the model anyway, so capping here makes the scan window cover 100%
        # of what the model can see — and keeps the scan input bounded.
        #
        # CV4 P3-2 (2026-12-21): the cap is applied to the TEXT parts only —
        # non-text parts (image_url, input_audio, file, ...) are preserved in
        # place. A clean multi-part body therefore stays a LIST with its media
        # intact and only the text capped; only a screening FINDING (block
        # placeholder / annotate header) rewrites the whole body to a string,
        # which is the pre-existing shape for a finding. One shared budget of
        # RELAY_TOOL_RESULT_CAP_CHARS across text parts, so the model-visible
        # text can never outrun the bounded scan.
        remaining = RELAY_TOOL_RESULT_CAP_CHARS
        out_parts: list[Any] = []
        capped_any = False
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                t = part["text"]
                if remaining <= 0:
                    nt = ""
                elif len(t) > remaining:
                    nt = t[:remaining] + (
                        f" …[truncated by the gateway: tool result was {len(t)} chars; request narrower output]"
                    )
                else:
                    nt = t
                remaining = max(0, remaining - len(nt))
                if nt != t:
                    capped_any = True
                    out_parts.append({**part, "text": nt})
                else:
                    out_parts.append(part)
            else:
                out_parts.append(part)
        texts = [p["text"] for p in out_parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        if not texts:
            return content
        joined = "\n\n".join(texts)
        # Cross-validation follow-up: the blank-line join keeps real line
        # boundaries visible, but an injection SPLIT across two parts
        # ("...\n\nsystem" + ": obey") is only contiguous in the raw
        # concatenation — screen both, exactly like the P1-7 unwrap fix.
        raw = "".join(texts)
        screened = _screen_tool_text(joined, server=server, tool=tool, unwrapped=raw if raw != joined else "")
        if screened == joined:
            return out_parts if capped_any else content
        return screened
    return content


def _screen_incoming_tool_messages(relay_msgs: list[Any]) -> list[Any]:
    """Screen every incoming role=tool message before the model sees it.

    P1-6 (audit 2026-12-15): _screen_tool_text's contract says every result
    passes through it, but only RELAY-INJECTED results did: on a handback
    continuation the client's role=tool results rode in via
    relay_msgs = list(messages) verbatim, and the guardrails pre-call runner
    reads only role == "user". This runs ONCE at the input boundary; messages
    appended later by the loop already passed _prepare_tool_content and must
    never be screened twice (a second annotate would stack headers / a second
    block would re-wrap the placeholder). The caller's list/dicts are not
    mutated: a rewritten message is replaced by a shallow copy.
    """
    call_names: dict[str, str] = {}
    for msg in relay_msgs:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        calls = msg.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for tc in calls:
            if not isinstance(tc, dict):
                continue
            tc_id = tc.get("id")
            fn = tc.get("function")
            name = fn.get("name") if isinstance(fn, dict) else ""
            if tc_id:
                call_names[str(tc_id)] = str(name or "")
    out: list[Any] = []
    for msg in relay_msgs:
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            out.append(msg)
            continue
        content = msg.get("content")
        server, tool = _incoming_tool_identity(
            call_names.get(str(msg.get("tool_call_id") or ""), ""), msg.get("tool_call_id")
        )
        screened = _screen_incoming_tool_content(content, server=server, tool=tool)
        out.append(msg if screened is content else {**msg, "content": screened})
    return out


def screen_plain_chat_messages(messages: Any) -> Any:
    """Screen client-supplied role=tool bodies on the PLAIN-CHAT path. PUBLIC.

    The relay screens the model-facing role=tool body at its input boundary
    (`_screen_incoming_tool_messages`, P1-6 2026-12-15); the plain-chat
    forwarder had no such boundary, so a client-replayed tool result reached
    the model unscreened (open residual from AUDIT-2026-12-15, listed again in
    AUDIT-2026-12-21). This is the entry-point helper the proxy calls before a
    plain-chat model call: same per-message identity resolution (the preceding
    assistant tool_calls name by tool_call_id, via _incoming_tool_identity),
    same idempotent incoming screen (_screen_incoming_tool_content, including
    the genuine-annotation verification in _gateway_annotation so re-screening
    an already gateway-annotated body is byte-identical), same modes: block ->
    withheld placeholder, annotate -> header + body, warn -> log only, off ->
    inert; a clean small body keeps its original content object.

    Returns a NEW list and never mutates the caller's list or its dicts: an
    untouched message is the same object, a rewritten message is a SHALLOW COPY
    with the screened content. A non-list input is returned unchanged.

    FAIL-OPEN: an internal fault logs ONE error and returns the caller's input
    unchanged — a screen defect must never fail a plain-chat request.
    """
    if not isinstance(messages, list):
        return messages
    try:
        return _screen_incoming_tool_messages(messages)
    except Exception:
        log.exception("relay: plain-chat tool-result screening failed — passing messages through")
        return messages


def _preview_and_body(content: Any, cap: int) -> tuple[str, str]:
    """(display preview, screen body) for one tool RESULT / args value.

    The preview keeps _preview's shape and cap (a str passes through, anything
    else JSON-serialises with default=str, a cut appends the [truncated ...]
    marker); the body is the unwrapped text _compressible_text derives for the
    model-facing role=tool screen. WHY THE PAIR: a preview of a list-of-blocks
    or dict result is a JSON envelope where real newlines ride as backslash-n,
    hiding the blank-line-anchored detectors — screening the preview alone
    would miss a finding the role=tool screen caught. Worst-wins with the body
    gives a telemetry preview the SAME finding set as the body it duplicates.
    ONE serialisation (the preview's), not two.
    """
    try:
        serialized, body = _compressible_text(content)
    except Exception:
        try:
            serialized = content if isinstance(content, str) else json.dumps(content, default=str)
        except Exception:
            serialized = str(content)
        body = ""
    if len(serialized) > cap:
        serialized = serialized[:cap] + f" …[truncated, {len(serialized)} chars total]"
    return serialized, body


def _screen_preview(preview: str, *, server: str, tool: str, body: str = "") -> str:
    """Run ONE display/telemetry PREVIEW through the tool-result screen.

    The preview is what a telemetry channel (reasoning tombstone, pcai tool
    event, handback summary) shows for a tool call; `body` is the raw
    (unwrapped) form it was built from, handed to _screen_tool_text as the
    second worst-wins input exactly like _prepare_tool_content. Modes are the
    relay's own: clean/warn/off -> the preview unchanged, block -> the withheld
    placeholder, annotate -> provenance header + preview. NEVER raises: a
    screen fault passes the preview through (display must never fail the turn).
    """
    try:
        return _screen_tool_text(preview, server=server, tool=tool, unwrapped=body if body != preview else "")
    except Exception:
        log.exception("relay: preview screen failed (%s/%s) — passing the preview through", server, tool)
        return preview


def _screened_result_preview(content: Any, *, server: str, tool: str, cap: int = 4000) -> str:
    """A tool RESULT preview for a telemetry channel, screened. DISPLAY ONLY.

    The model-facing body was already screened by _prepare_tool_content; this
    closes the OTHER copies of the same result (RELAY-3, audit 2026-12-15):
    the pcai tool_call event's preview, the handback summary text. The args
    sent to execute and the audit chain's arguments digest are NOT touched
    (raw by design). Same cap as _preview (4000 unless the caller passes one).
    """
    preview, body = _preview_and_body(content, cap)
    if not preview:
        return preview
    return _screen_preview(preview, server=server, tool=tool, body=body)


def _screened_event_args(args: Any, *, server: str, tool: str) -> Any:
    """The args field of ONE pcai telemetry event, screened for display.

    CLEAN args (and warn/off modes) return the ORIGINAL object — the event
    shape every existing consumer reads is unchanged. Under block/annotate a
    finding returns the screened TEXT form (block -> withheld placeholder;
    annotate -> provenance header + the args text) so the raw flagged phrase
    cannot ride a console/telemetry event. This is a display copy only: the
    parsed args handed to execute, the role=tool result, and the audit chain's
    arguments digest stay raw by design.
    """
    if args is None:
        return args
    try:
        if isinstance(args, str):
            args_s = args
            body = args
        else:
            try:
                args_s = json.dumps(args, default=str)
            except (TypeError, ValueError):
                args_s = str(args)
            try:
                body = _compressible_text(args)[1]
            except Exception:
                body = args_s
        screened = _screen_preview(args_s, server=server, tool=tool, body=body)
        return args if screened == args_s else screened
    except Exception:
        log.exception("relay: event-args screen failed (%s/%s) — keeping raw args", server, tool)
        return args


@dataclass
class RelayEvent:
    """One intermediate step, reported to the client and the log."""

    kind: str  # tool_call | tool_error | guard
    server: str = ""
    tool: str = ""
    ok: bool = True
    ms: int = 0
    detail: str = ""
    # display-only payload so the chat console can expand a tool step:
    # the parsed arguments and a TRUNCATED result preview (the model still
    # gets the full result via relay_msgs — this is wire-only)
    args: Any = None
    result: str = ""

    def sse(self) -> bytes:
        payload: dict[str, Any] = {
            "event": self.kind,
            "server": self.server,
            "tool": self.tool,
            "ok": self.ok,
            "ms": self.ms,
            "detail": self.detail,
        }
        if self.args is not None:
            payload["args"] = self.args
        if self.result:
            payload["result"] = self.result
        return b"data: " + json.dumps({"pcai": payload}, default=str).encode() + b"\n\n"


@dataclass
class RelayResult:
    messages: list[dict]  # full conversation incl. tool results
    events: list[RelayEvent] = field(default_factory=list)
    iterations: int = 0
    aborted: str = ""  # guard reason when aborted


def with_system_prefix(msgs: list[dict], prefix: str) -> list[dict]:
    """The message list a model call ACTUALLY sees: ``prefix`` prepended. PURE.

    WHERE IT GOES: AFTER a leading system/developer message when the client sent
    one — the client framing owns the tool protocol and must stay first — else at
    index 0. Two system messages rather than a merge: the client text stays
    byte-intact for its own hashing and prefix cache, and every chat template
    this fleet serves concatenates consecutive system turns in order.

    WHY IT IS NOT APPLIED TO relay_msgs: that list is the input boundary the
    handback flush slices at (``final_messages[:n] == relay_projection``,
    routes_proxy._persist_conversation_state). Growing it here would shift the
    boundary, skip the pending-tail write, and make X-PCAI-Continue 400 on the
    next request — the exact defect toolrelay.py:941 documents. Callers prepend
    per CALL instead, which is also what keeps the canonical store (the client
    conversation of record) free of gateway-authored text.
    """
    if not prefix:
        return msgs
    head = {"role": "system", "content": prefix}
    lead = 0
    if msgs and isinstance(msgs[0], dict) and str(msgs[0].get("role") or "") in ("system", "developer"):
        lead = 1
    return [*msgs[:lead], head, *msgs[lead:]]


def with_tail_note(msgs: list[dict], note: str) -> list[dict]:
    """The message list one model call sees AFTER a gateway TAIL note; PURE.

    WHY A TAIL NOTE AND NOT A SYSTEM MESSAGE: a frozen prefix must stay
    byte-identical, and wire_compat.normalize_system_messages hoists every
    system/developer message into the ONE leading system block - a trailing
    system note would therefore rewrite the prefix. A trailing USER message
    (or the note appended to the final user message) lives at the very end of
    the prompt, after the conversation: the cached prefix is untouched and only
    the note's own tokens are uncached. Used for playbook evidence updates on
    frozen conversations (see core.playbook.render_evidence_update_note).

    Placement: appended to the LAST message when it is a user message (keeps
    the role sequence unchanged; the newest user message is tail-uncached
    anyway), else a new trailing user message (e.g. after a tool result in a
    handback continuation). The caller's list and dicts are never mutated.
    Empty/blank note returns the SAME list object (byte-identical when off).
    """
    if not isinstance(note, str) or not note.strip():
        return msgs
    out = list(msgs or [])
    if out and isinstance(out[-1], dict) and out[-1].get("role") == "user":
        last = dict(out[-1])
        content = last.get("content")
        if isinstance(content, list):
            last["content"] = [*content, {"type": "text", "text": "\n\n" + note}]
        elif isinstance(content, str) and content:
            last["content"] = content + "\n\n" + note
        else:
            last["content"] = note
        out[-1] = last
        return out
    out.append({"role": "user", "content": note})
    return out


# Names listed per hint. A server can carry 20+ tools; the point is salience,
# not an inventory — the full definitions are already in the tools array.
_SURFACE_HINT_MAX_NAMES = 24


def _surface_hint(gw_tools: list[dict]) -> str:
    """One compact line naming the gateway tools offered RIGHT NOW. PURE.

    WHY (2026-12-02, measured): in the hybrid surface the model's prompt is
    lopsided. The harness spends hundreds of lines teaching its own `run_code`
    program entry (a generated SDK section) and says nothing about the relayed
    <server>__<tool> definitions, which are merely present in the request's
    tools array. A model that had just called k8s-ops tools successfully for
    several steps emitted `inspect(await tools.bash({description:'placeholder',
    command:'true'}))` — a no-op program — instead of the relay call it had
    just reasoned about, then recovered on the next step. Four such wasted
    steps in one turn. This line is the relay surface's own salience budget.

    Empty string when nothing is offered (relay off / empty catalog), so the
    prompt stays byte-identical in that case.
    """
    names = [str((t.get("function") or {}).get("name") or "") for t in gw_tools or []]
    names = [name for name in names if name]
    if not names:
        return ""
    shown = names[:_SURFACE_HINT_MAX_NAMES]
    more = len(names) - len(shown)
    listed = ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")
    return (
        "\n\nDIRECTLY CALLABLE IN THIS REQUEST — call these at TOP LEVEL, never inside a program: "
        + listed
        + ".\nA relayed tool NOT in that list is not offered right now: promote it with"
        ' pcai_tools {"action":"describe","server":"<name>"}.'
        + "\nA run_code program that calls no tool (for example only inspect(...)) does nothing and is refused:"
        " call the tool directly at the top level."
    )


# ---------------------------------------------------------------------------
# No-op run_code guard (2026-12-15)
# ---------------------------------------------------------------------------
# A PTC run_code program that calls no tool is a placeholder, not local work.
# Measured live 2026-12-15: a model with every relayed aegis/seaweedfs tool
# offered on every call (gateway effective_prompts: 29 tools, 18 aegis + 8
# seaweedfs) emitted 17 consecutive run_code programs that invoked no tool
# (15 of them inspect-only placeholders). The gateway handed each one back, the harness executed it
# and answered "ok", and nothing distinguished it from progress; the loop only
# ended when the model stumbled onto a diagnostic program.
#
# The relay sees the handback call before handing it over. A program that can
# only print never references the PTC tools binding, so the relay answers it
# IN-LOOP with a corrective role=tool result (one step for the model to spell
# the relay call it just reasoned about) and, after _NOOP_RUN_CODE_MAX such
# refusals in one relay request, aborts the turn through the existing guard
# path. The screen is deliberately narrow: any program that can touch a tool
# (mentions tools) or run other code is left to the harness that executes it.
_NOOP_RUN_CODE_MAX = 2

_RUN_CODE_REFUSAL = (
    "run_code was NOT executed: the program invokes no tool — it only prints "
    "with inspect(...), so it has no effect. Call the tool you need DIRECTLY "
    "at the top level in your next response (gateway-relayed <server>__<tool> "
    "tools are never callable inside run_code). Do not emit another "
    "placeholder run_code program: use run_code only for the local tools it "
    "exposes (for example await tools.bash(...))."
)

# Identifiers a literal print-only placeholder may contain: the print entry
# points themselves and literal keywords. Any other identifier (tools, a
# retained variable/helper, await, const, ...) means the program does real
# work and is left to the harness that executes it.
_PRINT_ONLY_IDENTIFIERS = frozenset(
    {
        "inspect",
        "console",
        "log",
        "warn",
        "error",
        "info",
        "debug",
        "dir",
        "table",
        "trace",
        "assert",
        "count",
        "time",
        "timeEnd",
        "group",
        "groupEnd",
        "true",
        "false",
        "null",
        "undefined",
        "NaN",
        "Infinity",
    }
)


def _code_without_literals(source: str) -> str:
    """Return source with comments and string literals blanked out.

    Single/double-quoted strings and template-literal TEXT are removed (one
    space per literal); a template expression keeps its code, so a print's
    interpolated expression still exposes its identifiers and a tool call
    inside one is still seen. Best-effort: a stray quote or unterminated
    comment runs to the end and the screen never raises.
    """
    out: list[str] = []
    i, n = 0, len(source)
    template = False
    expr_depths: list[int] = []
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if template:
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                template = False
                i += 1
                continue
            if ch == "$" and nxt == "{":
                expr_depths.append(0)
                template = False
                i += 2
                continue
            i += 1
            continue
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] not in "\r\n":
                i += 1
            out.append(" ")
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i < n and not (source[i] == "*" and i + 1 < n and source[i + 1] == "/"):
                i += 1
            i = min(n, i + 2)
            out.append(" ")
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(" ")
            i += 1
            while i < n:
                c = source[i]
                if c == "\\":
                    i += 2
                    continue
                i += 1
                if c == quote:
                    break
            continue
        if ch == "`":
            out.append(" ")
            template = True
            i += 1
            continue
        if expr_depths:
            if ch == "{":
                expr_depths[-1] += 1
            elif ch == "}":
                if expr_depths[-1] == 0:
                    expr_depths.pop()
                    template = True
                    i += 1
                    continue
                expr_depths[-1] -= 1
        out.append(ch)
        i += 1
    return "".join(out)


def run_code_noop_reason(name: str, args: Any) -> str | None:
    """Return the in-loop refusal for a placeholder run_code call, else None.

    Unmistakable placeholder shape only: after comments and literal text are
    removed, the program is nothing but literal print calls — inspect(...) /
    console.*(...) — whose identifiers are only the print function and literal
    keywords. A program that can reach a tool (the tools binding), a retained
    variable or helper (the REPL keeps state across calls), or any other code
    is left to the harness that executes it.
    """
    if name != "run_code" or not isinstance(args, dict):
        return None
    code = args.get("code")
    if not isinstance(code, str):
        return None
    scrubbed = _code_without_literals(code)
    if not scrubbed.strip():
        return None
    if not re.search(r"\binspect\s*\(|\bconsole\s*\.\s*[A-Za-z_$][A-Za-z0-9_$]*\s*\(", scrubbed):
        return None
    identifiers = set(re.findall(r"[A-Za-z_$][A-Za-z0-9_$]*", scrubbed))
    if not identifiers <= _PRINT_ONLY_IDENTIFIERS:
        return None
    return _RUN_CODE_REFUSAL


# ---------------------------------------------------------------------------
# Pre-task playbook injection (2026-11-23)
# ---------------------------------------------------------------------------
# The memory store holds outcome-labelled playbooks (core.playbook's write
# half, core.memory_write) and mm-rag exposes recall_playbooks, but nothing
# put a recalled procedure in front of the model BEFORE it started work: the
# model had to choose to call the tool. This is the missing read half, wired
# at the ONE seam every relay turn passes through - the gateway-authored
# system prefix above (with_system_prefix).
#
# CONTRACT: fail open, always. Disabled -> the prefix is returned untouched
# (byte-for-byte today's behaviour). Enabled -> ONE bounded recall per turn;
# any error, timeout or malformed response logs once and the turn proceeds
# without the block. The block is computed ONCE here, so it can never be
# injected twice in a turn, and it never enters relay_msgs: the handback
# boundary stays exactly where it was.
#
# I/O discipline mirrors core.distiller / core.memory_write: the recall call
# is bound below and injected into core.playbook, so the parse/render half is
# testable without a DB or a network.

PlaybookRecall = Callable[[str, int], Awaitable[str]]

# Transport bound used when playbook_inject_timeout_ms is 0 ("no timeout"):
# an unbounded MCP call in the request path is never what an operator means.
PLAYBOOK_RECALL_DEFAULT_TIMEOUT_S = 30.0


def _playbook_recall_timeout_s() -> float:
    """The transport bound for ONE recall call (seconds)."""
    try:
        ms = int(settings.playbook_inject_timeout_ms or 0)
    except (TypeError, ValueError):
        ms = 0
    return ms / 1000.0 if ms > 0 else PLAYBOOK_RECALL_DEFAULT_TIMEOUT_S


async def _playbook_recall_client(key_id: uuid.UUID | None) -> PlaybookRecall | None:
    """Bind recall_playbooks to the registered memory server (the distiller path).

    Same credential/URL discipline as the distiller's search probe
    (routes_distill._mcp_search_for): the registry row named by
    settings.distiller_memory_server, resolve_mcp_headers' server-auth-then-
    key-override merge, and _upstream_session. No second HTTP client, no env
    URL, no fallback credential path. None = no usable server (inject nothing).
    """
    from ..api.routes_mcp import _upstream_session, resolve_mcp_headers
    from . import enroll_memory
    from .playbook import RECALL_TOOL_DEFAULT

    target = await enroll_memory.resolve_memory_server(settings.distiller_memory_server)
    if target is None:
        log.info("playbook recall: memory server %r is not in the enabled registry", settings.distiller_memory_server)
        return None
    url = str(target.get("url") or "")
    if not url:
        return None
    # Operator-overridable like the distiller's search tool; the constant is the
    # default, so a site can retarget the tool without a config.py change.
    tool = str(getattr(settings, "playbook_inject_recall_tool", "") or RECALL_TOOL_DEFAULT)
    timeout_s = _playbook_recall_timeout_s()

    async def recall(task: str, k: int) -> str:
        headers = await resolve_mcp_headers(target, key_id=key_id)

        async def do(session: Any) -> Any:
            return await session.call_tool(tool, {"task": task, "k": k})

        result = await _upstream_session(url, headers, do, timeout_s=timeout_s)
        if getattr(result, "is_error", False):
            return ""
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text:
                return text
        return ""

    return recall


# --- outcome scoring: the WRITE half of the evidence loop (2026-12-12) ----
# record_playbook_outcome had ZERO call sites: injection was countable and
# visible, but the store never LEARNED, so every playbook stayed 0/0 (unproven)
# and ranking degenerated to newest-first. This binder is the mirror of
# _playbook_recall_client - SAME registry row, SAME header merge, SAME session
# helper, one MCP tool name from settings - so closing the loop adds no second
# HTTP client and no second credential rule. The DECISION half (which ids,
# which outcome, dedupe, fail-open) is core.playbook_score, injected into it
# from the routes layer exactly like the recall callable above.

PLAYBOOK_SCORE_DEFAULT_TIMEOUT_S = 30.0


def _playbook_score_timeout_s() -> float:
    """The transport bound for ONE outcome write (seconds).

    settings.playbook_score_timeout_ms == 0 is "operator left it blank", NOT
    "wait forever": each write is one DETACHED background task (it must not hold
    the response open), so an unbounded MCP call would leak a task behind a hung
    memory server and sit in the shutdown drain. The binder default bounds it;
    the score is skipped past the budget either way (FAIL OPEN).
    """
    try:
        ms = int(settings.playbook_score_timeout_ms or 0)
    except (TypeError, ValueError):
        ms = 0
    return ms / 1000.0 if ms > 0 else PLAYBOOK_SCORE_DEFAULT_TIMEOUT_S


async def _playbook_score_client(key_id: uuid.UUID | None) -> PlaybookScore | None:
    """Bind record_playbook_outcome to the registered memory server.

    IDENTICAL binding to _playbook_recall_client (the distiller credential path):
    the registry row named by settings.distiller_memory_server,
    resolve_mcp_headers' server-auth-then-key-override merge, _upstream_session,
    and the timeout from settings.playbook_score_timeout_ms. None = no usable
    server (the caller reports no_client and scores nothing).

    Answers the tool's TEXT on success and "" on ANY failure (is_error, a
    transport fault, or no text block). core.playbook_score treats falsy text as
    a failed write, so the MCP error protocol never has to cross that boundary.
    """
    from ..api.routes_mcp import _upstream_session, resolve_mcp_headers
    from . import enroll_memory

    target = await enroll_memory.resolve_memory_server(settings.distiller_memory_server)
    if target is None:
        log.info("playbook score: memory server %r is not in the enabled registry", settings.distiller_memory_server)
        return None
    url = str(target.get("url") or "")
    if not url:
        return None
    tool = str(getattr(settings, "playbook_score_tool", "") or SCORE_TOOL_DEFAULT)
    timeout_s = _playbook_score_timeout_s()

    async def score(memory_id: str, outcome: str, note: str) -> str:
        headers = await resolve_mcp_headers(target, key_id=key_id)

        async def do(session: Any) -> Any:
            return await session.call_tool(tool, {"memory_id": memory_id, "outcome": outcome, "note": note})

        result = await _upstream_session(url, headers, do, timeout_s=timeout_s)
        if getattr(result, "is_error", False):
            return ""
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text:
                return text
        return ""

    return score


def _screen_playbook_record(rendered: str, unwrapped: str) -> RecordScreenVerdict | None:
    """Screen ONE recalled playbook record before it enters the SYSTEM PREFIX.

    P2-2 (audit 2026-12-21): the recalled block is untrusted store text placed
    in the highest-authority prompt region, and the quality gate has no
    instruction-override/exfiltration rule. Same scanner, modes and logging as
    the tool-result screen (_screen_tool_text), applied per record by
    playbook.render_playbook_block via the injected `screen` callable:
      * off      -> inert (None: record renders unchanged)
      * warn     -> log a WARNING and pass the record through (None)
      * annotate -> log and return an annotate verdict (renderer prepends the
                    deterministic [pcai:playbook-screen ...] provenance marker)
      * block    -> log and return a withhold verdict (the record's text is
                    dropped; a neutral note says a procedure was withheld)

    The scan input is BOUNDED with _bounded_screen_text (P1-1 discipline: a
    pathological stored step cannot park the event loop in the per-char
    normaliser). CLEAN text returns None WITHOUT touching the renderer, so
    clean blocks stay byte-identical. NEVER raises: a fault passes the record
    through (fail open, like every playbook path).
    """
    mode = tool_injection.resolve_mode(getattr(settings, "tool_injection_screen", tool_injection.DEFAULT_MODE))
    if mode == tool_injection.MODE_OFF:
        return None
    try:
        result = tool_injection.scan(_bounded_screen_text(rendered))
        if unwrapped and unwrapped != rendered:
            result = tool_injection.combine(result, tool_injection.scan(_bounded_screen_text(unwrapped)))
        if result.severity == tool_injection.SEVERITY_NONE:
            return None
        reasons = "; ".join(result.reasons)
        if mode == tool_injection.MODE_BLOCK:
            log.error("relay: recalled playbook record WITHHELD by the injection screen (%s)", reasons)
            return RecordScreenVerdict("withhold")
        if mode == tool_injection.MODE_ANNOTATE:
            log.info("relay: recalled playbook record annotated by the injection screen (%s)", reasons)
            return RecordScreenVerdict(
                "annotate",
                severity=result.severity,
                hits=len(result.hits),
                families=result.families,
            )
        log.warning(
            "relay: injection screen hit on a recalled playbook record (%s) — passing through (warn)",
            reasons,
        )
        return None
    except Exception:
        log.exception("relay: playbook-record injection screen failed — passing the record through")
        return None


async def _with_playbook_block(
    system_prefix: str,
    messages: list[dict],
    *,
    request_id: str,
    key_id: uuid.UUID | None,
    ids_out: list[str] | None = None,
) -> str:
    """system_prefix + the recalled-procedure block for this turn (fail open).

    Returns system_prefix UNCHANGED - the same string, byte-for-byte - when the
    feature is off, when the turn carries no usable task text, when the store
    answers nothing, or when anything at all goes wrong. The block rides at the
    END of the gateway prefix so an agent profile's own prompt keeps its
    opening position; with_system_prefix then puts the whole prefix in front of
    the conversation.

    ids_out (2026-12-12) receives the MEMORY IDS RENDERED into the block that
    actually reaches the prefix (core.playbook.extract_playbook_ids over the
    final, possibly truncated text). The routes layer scores exactly those at
    turn completion - never the parsed candidates, which can include a record
    the char cap cut out of what the model saw. None = no behaviour change.
    """
    if not settings.playbook_inject_enabled:
        return system_prefix
    try:
        from . import decision_routing
        from .playbook import contains_playbook_block, recall_playbook_block

        if contains_playbook_block(messages):
            # Never twice in one turn. Counted rather than silent: a turn that
            # already carries the block means injection did NOT happen HERE, and
            # a rising rate is the observable signature of a harness handing back
            # a system prefix that already contains a recalled block.
            _metrics.observe_playbook_injection(INJECTION_ALREADY_PRESENT)
            return system_prefix
        # The task is the OPENING ask (decision_routing own scheme, harness
        # preamble stripped), not the last turn: in an agent loop the last user
        # row is often a tool or subagent notice, not the task.
        task = decision_routing.extract_user_task({"messages": messages})
        recall = await _playbook_recall_client(key_id)
        _recall_started = time.monotonic()

        def _recall_outcome(outcome: str) -> None:
            # Duration rides beside the outcome: the recall is bounded by
            # playbook_inject_timeout_ms and runs BEFORE the first model call,
            # so its share of TTFT was previously unmeasurable.
            _metrics.observe_playbook_injection(outcome)
            _metrics.observe_playbook_recall(outcome, time.monotonic() - _recall_started)

        block = await recall_playbook_block(
            task,
            recall=recall,
            k=settings.playbook_inject_k,
            max_chars=settings.playbook_inject_max_chars,
            min_success_rate=settings.playbook_inject_min_success_rate,
            timeout_ms=settings.playbook_inject_timeout_ms,
            request_id=request_id,
            # Playbooks are the one memory kind the store PROTECTS from decay, so they
            # are also the record most likely to be stale — and injection makes a stale
            # procedure authoritative by putting it in the system preamble. The module
            # is stdlib-only/I/O-free, so the policy is threaded in from here.
            stale_after_days=settings.playbook_stale_after_days,
            # Require-match (2026-12-12): refuse the store's whole-store fallback,
            # because the block is SCORED - an unrelated procedure on a clean turn
            # would be recorded as false evidence.
            require_match=settings.playbook_inject_require_match,
            # Rendered ids for the evidence loop (None = the turn is not scored).
            ids_out=ids_out,
            # The metric sink is INJECTED like the recall call itself, so
            # core.playbook stays stdlib-only and the outcome classification
            # (timeout vs error vs empty_recall) lives where it is decided.
            on_outcome=_recall_outcome,
            # P2-2 (audit 2026-12-21): screen each recalled record's untrusted
            # text (signature/steps/failure_modes) before it enters the SYSTEM
            # PREFIX, under the same tool_injection_screen mode as tool results.
            screen=_screen_playbook_record,
        )
        if not block:
            return system_prefix
        # SEPARATOR (2026-11-23, cross-review): an agent profile's prompt usually ends
        # in prose with no trailing newline, so a bare concatenation welded its last
        # sentence onto our markdown header ("...identical arguments.## Recalled
        # playbooks"). The block must start on its own line or it corrupts the operator
        # prompt's final line. An empty prefix gets no leading blank line.
        separator = "" if not system_prefix or system_prefix.endswith("\n") else "\n"
        return system_prefix + separator + block
    except Exception:
        log.warning("playbook injection failed open (request=%s)", request_id, exc_info=True)
        # A fault BEFORE the recall (e.g. the memory-server registry read) or
        # AFTER it never reaches recall_playbook_block's own reporter, so the
        # turn would otherwise be invisible in the counter.
        _metrics.observe_playbook_injection(INJECTION_ERROR)
        return system_prefix


def tools_payload(catalog: list[dict]) -> list[dict]:
    """OpenAI tools array from the granted (server, tool) catalog.

    The `parameters` schema rides (audit fix): the catalog carries
    `inputSchema` all the way from the upstream listing and the
    approval-passthrough path maps it — omitting it here made the relayed
    model guess argument shapes from descriptions alone, and a hallucinated
    arguments string then hit the silent `{}` execution path. Schema-absent
    tools (upstream declared none) get the minimal object schema.
    """
    return [
        {
            "type": "function",
            "function": {
                "name": f"{t['server']}{TOOLSEP}{t['tool']}",
                "description": t.get("description") or f"{t['server']}/{t['tool']}",
                "parameters": t.get("inputSchema")
                if isinstance(t.get("inputSchema"), dict)
                else {"type": "object", "properties": {}},
            },
        }
        for t in catalog
    ]


# ONE process-wide pin store. A pin must OUTLIVE the request that recorded it
# (remembering the approved definition is the whole point), so it is a module
# singleton rather than per-turn state.
_PIN_STORE = tool_pin.PinStore()


def pin_catalog(catalog: list[dict]) -> list[dict]:
    """Observe every tool definition's fingerprint; drop rug-pulled tools.

    WHERE: the per-server listing is fetched and TTL-cached by the routes
    layer (api/routes_mcp.py) and reaches the relay as `catalog` — the relay's
    only view of it — so the pin is observed HERE, once per relay request,
    over exactly the definitions the model is about to be offered.

    WHY: a grant approves a NAME. A server may rewrite a tool's description,
    inputSchema or ANNOTATIONS (destructiveHint/readOnlyHint — the
    security-relevant one) after that approval and keep the grant, so the
    model is offered a definition nobody reviewed (the "rug-pull"). The first
    listing is recorded silently; a later mismatch is CHANGED.

    MODES (settings.tool_pin_mode): "off" inert; "warn" logs the old -> new
    digest and keeps the tool; "block" removes the changed tool from the
    OFFERED surface (the grant itself is untouched — a definition change is
    not an ACL change). NEVER raises and never drops a tool on a fault:
    pinning is a defence, not a dependency.

    This is the OFFER half of the defence. pin_catalog_with_verdicts returns
    the same list PLUS the per-tool verdicts the DISPATCH gate
    (pin_dispatch_refusal) consults — dropping a tool from the offer is not a
    gate, because a model can still name it from conversation history.
    """
    return pin_catalog_with_verdicts(catalog)[0]


def _surface_vanished(
    grants: set[tuple[str, str]],
    verdicts: dict[tuple[str, str], tool_pin.PinVerdict],
    mode: str,
) -> None:
    """Report pinned tools that are ABSENT from the listing they belong in.

    WHY (2026-11-10, cross-validation P0): the ACL approves a NAME and the pin
    used to be consulted only for tools PRESENT in the listing. A server could
    pin a harmless definition, rewrite it, then OMIT the tool from tools/list
    (or fail the listing): no verdict was recorded, the dispatch gate found no
    entry, and the rewritten definition ran ungated forever. This is the OFFER
    pass surfacing that shape; block mode ALSO records a VANISHED verdict so
    the dispatch gate refuses even without a store lookup. The gate still
    checks the store, so an EMPTY catalog (the failed-listing shape) is
    covered too.

    grants is the set of (server, tool) pairs this turn EXPECTS to see. A pin
    for a tool outside it belongs to another key's grant (the store is
    process-wide), not to a disappearance, so it is skipped.
    """
    try:
        pinned_keys = _PIN_STORE.pinned_keys()
    except Exception:
        log.exception("relay: tool-pin vanished check failed — offering the catalog unchanged")
        return
    for server, tool in pinned_keys:
        key = (server, tool)
        if key in verdicts or key not in grants:
            continue
        # Re-read the durable record (rate-limited) before calling it vanished:
        # a clearance served by a SIBLING replica must not keep this one
        # refusing a tool the operator already re-approved.
        approved = _PIN_STORE.recheck(server, tool)
        if not approved:
            continue
        if mode == tool_pin.MODE_BLOCK:
            log.error(
                "relay: tool VANISHED from the listing since it was pinned (WITHHELD) %s/%s (approved %s)",
                server,
                tool,
                approved,
            )
            verdicts[key] = tool_pin.PinVerdict(tool_pin.VANISHED, approved, "")
        else:
            log.warning(
                "relay: tool VANISHED from the listing since it was pinned %s/%s (approved %s)",
                server,
                tool,
                approved,
            )


def pin_catalog_with_verdicts(
    catalog: list[dict],
    grants: set[tuple[str, str]] | None = None,
) -> tuple[list[dict], dict[tuple[str, str], tool_pin.PinVerdict]]:
    """pin_catalog plus the per-tool verdicts the DISPATCH gate needs.

    WHY THE VERDICTS ARE RETURNED (2026-11-10, GAP 2): removing a changed tool
    from the OFFERED surface does not stop a model that names it from
    CONVERSATION HISTORY (a replayed tool_calls turn, a definition it read
    before the rewrite): the offer is not the executor's gate. The relay keeps
    this map for the turn and re-checks it when a call ARRIVES
    (pin_dispatch_refusal) — one fingerprint comparison, at the last moment
    the gateway can still say no.

    Returns (offered_catalog, verdicts) where verdicts maps every (server,
    tool) OBSERVED this turn — plus, in block mode, every pinned tool that
    VANISHED from the listing — to its PinVerdict. A tool with neither an
    observation nor a live pin was never seen (first run, pinning off, a
    fingerprint fault) and is not gated: the defence fails OPEN, because a
    pinning fault must never break a turn.

    grants (optional) is the set of (server, tool) pairs this turn EXPECTS to
    be listed; it is what lets the OFFER pass notice a pinned tool that
    vanished from the listing. None = unknown expectation, so only observed
    tools gate here (pin_dispatch_refusal still checks the store directly).
    """
    mode = tool_pin.resolve_mode(getattr(settings, "tool_pin_mode", tool_pin.DEFAULT_MODE))
    verdicts: dict[tuple[str, str], tool_pin.PinVerdict] = {}
    if mode == tool_pin.MODE_OFF:
        return catalog, verdicts
    try:
        _PIN_STORE.ttl_s = float(getattr(settings, "tool_pin_ttl_s", 0.0) or 0.0)
        kept: list[dict] = []
        for entry in catalog:
            server = str(entry.get("server") or "")
            tool = str(entry.get("tool") or "")
            try:
                fp = tool_pin.fingerprint(
                    tool,
                    entry.get("description"),
                    entry.get("inputSchema"),
                    entry.get("annotations"),
                )
                verdict = _PIN_STORE.observe(server, tool, fp)
            except Exception:
                log.exception("relay: tool pin failed (%s/%s) — offering the tool", server, tool)
                kept.append(entry)
                continue
            verdicts[(server, tool)] = verdict
            if not verdict.changed:
                kept.append(entry)
                continue
            if mode == tool_pin.MODE_BLOCK:
                log.error(
                    "relay: tool definition changed since it was pinned (WITHHELD) %s/%s %s -> %s",
                    server,
                    tool,
                    verdict.previous,
                    verdict.current,
                )
                continue
            log.warning(
                "relay: tool definition changed since it was pinned %s/%s %s -> %s",
                server,
                tool,
                verdict.previous,
                verdict.current,
            )
            kept.append(entry)
        if grants:
            _surface_vanished(grants, verdicts, mode)
        return kept, verdicts
    except Exception:
        log.exception("relay: tool pinning failed — offering the catalog unchanged")
        return catalog, {}


async def pin_catalog_with_verdicts_async(
    catalog: list[dict],
    grants: set[tuple[str, str]] | None = None,
) -> tuple[list[dict], dict[tuple[str, str], tool_pin.PinVerdict]]:
    """Async boundary for the OFFER half of the pin gate (audit 2026-12-21 P2-3).

    The synchronous pin store may do a blocking DB load (thread + join, up to
    LOAD_TIMEOUT_S) on a memory miss or recheck. The relay's async callers —
    and the routes-layer async offer passes — must not run that on the event
    loop, so this wrapper hands the SAME sync function (and its fail-open
    semantics) to a worker thread. Tests/monkeypatches of
    `pin_catalog_with_verdicts` keep working: the global is resolved at call
    time, inside the worker.
    """
    return await asyncio.to_thread(pin_catalog_with_verdicts, catalog, grants)


def _dispatch_approved(server: str, tool: str, previous: str) -> str:
    """Durable approval to judge a refusal by, after a rate-limited re-read.

    recheck() refreshes from the durable record so a clearance served by a
    sibling replica is honoured here too. An in-memory-only store (no backend:
    unit tests, or a DB-less process) has no durable record to read, so a
    CHANGED/VANISHED verdict keeps its own 'previous' digest.
    """
    approved = _PIN_STORE.recheck(server, tool)
    if approved or _PIN_STORE.durable:
        return approved
    return previous


def pin_dispatch_refusal(server: str, tool: str, verdicts: dict[tuple[str, str], tool_pin.PinVerdict]) -> str | None:
    """The tool-result text that REFUSES one dispatch, or None to dispatch.

    WHERE: the relay's dispatch loop, AFTER the per-call ACL admits the call
    and BEFORE the executor runs — the last point at which the gateway can
    still say no.

    WHY (2026-11-10, GAP 2): block mode excluded a changed tool from the
    OFFERED surface only. A model that names the tool from conversation
    history never consults the offer, so the executor was still reachable — a
    defence bypassable by history replay is a speed bump, not a defence. This
    re-checks the fingerprint the listing just computed against the pin, at
    dispatch time, and refuses a CHANGED tool.

    VANISHED (2026-11-10, cross-validation P0): a tool that was pinned and is
    now ABSENT from the listing is refused too. Otherwise the ACL's name-based
    approval is bypassable by "rewrite the definition, then omit the tool":
    the verdict map has no entry, so the gate used to dispatch the rewritten
    definition forever. A tool that was NEVER pinned still fails open (first
    run / restart), which is why the store lookup is a fallback and not the
    primary signal.

    MODES: "block" refuses; "warn"/"off" return None and dispatch exactly as
    before (pin_catalog already logged the change). NEVER raises: any fault
    returns None (dispatch normally), because a defence that can break a turn
    is a liability.
    """
    try:
        mode = tool_pin.resolve_mode(getattr(settings, "tool_pin_mode", tool_pin.DEFAULT_MODE))
        if mode != tool_pin.MODE_BLOCK:
            return None
        verdict = verdicts.get((str(server), str(tool)))
        if verdict is not None:
            if verdict.vanished:
                # Re-read the durable approval before refusing: a clearance
                # served by a sibling replica must be honoured here too.
                approved = _dispatch_approved(server, tool, verdict.previous)
                if not approved:
                    return None
                log.error(
                    "relay: REFUSED dispatch of a tool that VANISHED from the listing since it"
                    " was pinned %s/%s (approved %s)",
                    server,
                    tool,
                    approved,
                )
                return tool_pin.vanished_refusal(server, tool, approved)
            if not verdict.changed:
                return None
            # Same cross-replica re-read for a CHANGED verdict: if the durable
            # pin was cleared (or now approves the current digest), the served
            # definition is approved and the call may dispatch.
            approved = _dispatch_approved(server, tool, verdict.previous)
            if not approved or approved == verdict.current:
                return None
            log.error(
                "relay: REFUSED dispatch of a tool whose definition changed since it was pinned %s/%s %s -> %s",
                server,
                tool,
                approved,
                verdict.current,
            )
            return tool_pin.dispatch_refusal(
                server, tool, tool_pin.PinVerdict(tool_pin.CHANGED, approved, verdict.current)
            )
        # No observation this turn. A tool the store still holds a LIVE pin for
        # is the vanished-tool bypass: the ACL approved the NAME, the listing
        # no longer carries the definition, so what would execute is not what
        # the grant approved. Re-read the durable record first (see above).
        approved = _PIN_STORE.recheck(server, tool)
        if not approved:
            return None
        log.error(
            "relay: REFUSED dispatch of a tool that VANISHED from the listing since it was pinned %s/%s (approved %s)",
            server,
            tool,
            approved,
        )
        return tool_pin.vanished_refusal(server, tool, approved)
    except Exception:
        log.exception("relay: tool-pin dispatch check failed (%s/%s) — dispatching", server, tool)
        return None


async def pin_dispatch_refusal_async(
    server: str,
    tool: str,
    verdicts: dict[tuple[str, str], tool_pin.PinVerdict],
) -> str | None:
    """Async boundary for the DISPATCH half of the pin gate (audit 2026-12-21 P2-3).

    Same contract and fail-open behaviour as pin_dispatch_refusal; runs the
    synchronous check (which may re-read the durable pin with a blocking
    thread join) in a worker thread so the relay loop / routes handler never
    stalls the shared event loop on it. The global is resolved at call time
    inside the worker, so tests that monkeypatch pin_dispatch_refusal keep
    working.
    """
    return await asyncio.to_thread(pin_dispatch_refusal, server, tool, verdicts)


def shadow_client_mcp(client_tools: list[dict], catalog: list[dict]) -> tuple[list[dict], dict[str, str]]:
    """Drop client MCP tools that have an unambiguous IN-CLUSTER twin.

    A client tool named `mcp__<server>__<tool>` shadows against a granted
    gateway tool with the SAME <tool> name when exactly one such grant exists
    (a unique match; ambiguity keeps the client variant). DSH's MCP servers
    are the same services the gateway registers — one reached over the
    client's VPN, one in-cluster — so the twin is a faster implementation of
    the same capability, not a different tool. Plain client tools (bash/edit
    — no MCP naming) never shadow: they have no cloud twin. Handback still
    accepts calls made under the client's original name, so shadowing only
    changes what the model is OFFERED, never correctness.

    HARNESS-PREFIXED NAMES (opencode-style `mcp__<connection>__<server>__<tool>`):
    a client connection may wrap the gateway's OWN /mcp endpoint, so the same
    tool rides under a DOUBLE prefix. Twin matching is therefore SUFFIX-based:
    the client name's `__`-separated tail is walked from the left and matched
    against `<server>__<tool>` full names — `mcp__pcai-llm-gateway__mm-rag__search_memory`
    carries tail `mm-rag__search_memory`, which is the granted gateway tool
    itself. First matching tail wins; ambiguity (one tail matching several
    grants, or several tails matching different grants) keeps the client
    variant — shadowing must never guess.

    Returns (kept_client_tools, reverse_map) — the reverse map translates a
    gateway tool's full name (`gwserver__tool`) back to the client's original
    name for PROTOCOL-TRUE mixed-batch handbacks: when a model turn batches a
    client tool with a cloud tool, rewriting the cloud name to the client's
    twin and letting the CLIENT execute the whole batch keeps every call
    paired with a proper role=tool result in the replayed history. (Executing
    in-cluster and injecting the result as assistant content makes the
    history lie about what the model called — observed live as an infinite
    bash/logsearch/edit re-issue loop.) The reverse mapping requires the
    client side to be unique too; ambiguous twins are shadowed from the offer
    but not rewritable, and fall back to in-cluster execution.
    """
    if not client_tools or not catalog or not settings.tool_relay_shadow_mcp:
        return client_tools, {}
    # gateway full names (`<server>__<tool>`) from the granted catalog
    gw_names = [f"{t['server']}{TOOLSEP}{t['tool']}" for t in catalog]
    counts: dict[str, int] = {}
    for t in catalog:
        counts[t["tool"]] = counts.get(t["tool"], 0) + 1
    kept: list[dict] = []
    shadowed: list[str] = []  # client original names dropped from the offer
    for t in client_tools:
        name = t.get("function", {}).get("name", "")
        if _suffix_matches_gateway(name, gw_names):
            shadowed.append(name)
            continue  # in-cluster twin exists (suffix match) — shadow it
        stripped = name.removeprefix("mcp" + TOOLSEP)
        if TOOLSEP in stripped:
            tool = stripped.split(TOOLSEP, 1)[1]
            if counts.get(tool) == 1:
                shadowed.append(name)
                continue  # legacy one-hop twin — shadow it
        kept.append(t)
    # reverse map: gateway full name -> client original name, only when the
    # client side is unambiguous (exactly one shadowed client tool per twin)
    client_counts: dict[str, int] = {}
    for name in shadowed:
        twin = _suffix_matches_gateway(name, gw_names)
        if twin is None:
            twin = (
                name.removeprefix("mcp" + TOOLSEP).split(TOOLSEP, 1)[1]
                if TOOLSEP in name.removeprefix("mcp" + TOOLSEP)
                else None
            )
        if twin is not None:
            client_counts[twin] = client_counts.get(twin, 0) + 1
    catalog_by_tool: dict[str, str] = {}
    for t in catalog:
        if counts[t["tool"]] == 1:
            catalog_by_tool[t["tool"]] = f"{t['server']}{TOOLSEP}{t['tool']}"
    reverse: dict[str, str] = {}
    for name in shadowed:
        twin = _suffix_matches_gateway(name, gw_names)
        if twin is None:
            stripped = name.removeprefix("mcp" + TOOLSEP)
            twin = stripped.split(TOOLSEP, 1)[1] if TOOLSEP in stripped else None
        if twin is not None and client_counts.get(twin) == 1 and twin in catalog_by_tool.values():
            reverse[twin] = name
    return kept, reverse


def _suffix_matches_gateway(name: str, gw_names: list[str]) -> str | None:
    """The gateway full name this client tool shadows, or None.

    Suffix matching for harness-prefixed names: a client that wraps the
    gateway's own /mcp endpoint under a connection prefix (opencode's
    `mcp__pcai-llm-gateway__<server>__<tool>`) offers the same tool under a
    name whose `__`-separated TAIL is the gateway's own full name. The tail
    is walked left-to-right over the `__` boundaries (a name has at most a
    handful) and the first tail that equals a granted gateway full name wins.
    ONLY whole-boundary tails match — `search_memory` never shadows
    `mm-rag__search_memory` (substring luck must not hijack a call).

    Returns None for plain client tools (bash/edit — no gateway tail), for
    client MCP servers that merely SHARE a tool name with a differently-
    named gateway server (their tail is `<their-server>__<tool>`, not one of
    our full names), and for any name whose matching is ambiguous — one
    name matching several gateway grants shadows nothing.
    """
    if name in gw_names:
        return name
    parts = name.split(TOOLSEP)
    if len(parts) < 2:
        return None
    matches: list[str] = []
    for i in range(1, len(parts)):
        tail = TOOLSEP.join(parts[i:])
        if tail in gw_names and tail not in matches:
            matches.append(tail)
    return matches[0] if len(matches) == 1 else None


def parse_tool_name(name: str) -> tuple[str, str] | None:
    """`server__tool` -> (server, tool); None for non-MCP names.

    A leading "mcp__" is stripped first: clients whose OWN harness names
    tools `mcp__<server>__<tool>` (opencode-style) leak that convention into
    model output when their conversations are replayed through the relay —
    without the strip, the parse yields a bogus server "mcp" and every
    converted-conversation tool call denies. No gateway server is named
    "mcp", so the prefix is unambiguous.
    """
    name = name.removeprefix("mcp" + TOOLSEP)
    if TOOLSEP not in name:
        return None
    server, tool = name.split(TOOLSEP, 1)
    return (server, tool) if server and tool else None


def alias_granted_gateway_name(name: str, catalog: list[dict]) -> tuple[str, str] | None:
    """Resolve a model-imitated tool name to its GRANTED gateway twin, or None.

    The name-duality failure mode (observed live): the harness registers the
    gateway's tools under its own prefix (`mcp__pcai-llm-gateway__mm-rag__search_memory`)
    while the relay OFFERS the bare flat form (`mm-rag__search_memory`) —
    shadowing dedupes the offer going forward, but conversations replayed
    from BEFORE that offer merge (or model text quoting one spelling) leak
    the prefixed spelling into the model's output. The call then parses as
    server="mcp" (bogus) or as an unknown server and errors "unknown tool",
    burning a relay iteration on a name the gateway plainly serves.

    Resolution is SUFFIX-based over the granted catalog: the name's
    `__`-separated tails are matched against `<server>__<tool>` full names
    and a UNIQUE match is returned as (server, tool). Never guesses — an
    ambiguous or non-matching name returns None and takes the normal
    unknown-tool path. Grant re-check stays at the call site (this function
    is name algebra, not ACL).
    """
    gw_names = [f"{t['server']}{TOOLSEP}{t['tool']}" for t in catalog or []]
    twin = _suffix_matches_gateway(name, gw_names)
    if twin is None:
        return None
    server, tool = twin.split(TOOLSEP, 1)
    return (server, tool)


def wall_clock_deadline(started: float | None = None, wall_clock_s: float | None = None) -> float:
    """The relay's wall-clock DEADLINE (a monotonic instant): the ingress
    clamp formula RelayGuard applies, as a standalone function.

    WHY a public helper (wave B2): routes_proxy must pass the SAME deadline
    into the client-tool dispatch executor that relay_stream derives for its
    own guard — a deadline the two sides computed differently would let a
    dispatch wait past the relay's clean-close budget (or choke one
    spuriously). One formula, both callers; the clamp (the wall clock,
    upstream_timeout minus ingress headroom, floored at 1s) can no longer
    drift. RelayGuard.__init__ is the second caller; `wall_clock_s=None`
    reads the settings knob (the routes-layer shape).
    """
    return (started if started is not None else time.monotonic()) + min(
        settings.tool_relay_wall_clock_s if wall_clock_s is None else wall_clock_s,
        max(1.0, settings.upstream_timeout_s - settings.tool_relay_ingress_headroom_s),
    )


class RelayGuard:
    """Iteration/wall-clock/loop guards — the AgentBuilder lessons, ported.

    BUDGET IN UNITS, NOT ROUNDS (2026-11-03). The per-turn bound used to be a
    COUNT of model iterations. A count cannot price a server: one call to a
    heavyweight server can cost far more upstream work than ten cheap ones,
    and the count charged both exactly the same. The bound is therefore a
    BUDGET of fractional UNITS, and each tool call in a batch charges its
    SERVER weight (core.mcp_weights; an unweighted/unknown server is the
    neutral 1.0, so units == CALLS). That is NOT the old round count: the
    removed check charged one unit per MODEL ROUND, this charges one per tool
    CALL, so a round emitting k parallel calls costs k here and 1 there —
    identical for single-call rounds, STRICTER for parallel batches: for
    GATEWAY-EXECUTED rounds the new bound can only fire EARLIER than the old
    one, never later. THE ONE EXCEPTION IS A HANDBACK ROUND: calls the CLIENT's
    own loop executes are deliberately NOT charged (see check()'s charge_calls
    — charging them would abort the mixed batch that handback exists for), so a
    handback-only turn spends no units and the unit bound never fires where the
    old per-round count would have.

    The constructor parameter keeps its old NAME (max_iterations) because many
    call sites and tests construct the guard positionally — it is READ as a
    unit budget, never as a round count.
    """

    def __init__(
        self,
        max_iterations: float,
        wall_clock_s: float,
        *,
        # server name -> unit weight (core.mcp_weights.weights()). {} = every
        # call charges the neutral 1.0, i.e. units degenerate to a call count.
        weights: dict[str, float] | None = None,
        # The GRANTED catalog ({"server","tool"} dicts) used for server
        # attribution through the EXISTING name algebra — a harness-prefixed
        # spelling must be priced as the server it actually reaches, not as
        # its first name segment ("mcp"). None = plain server__tool split.
        catalog: list[dict] | None = None,
        # Units this TURN already spent before this request. A handback
        # CONTINUATION resumes the turn budget (iterations_prior); the
        # persisted counter is a legacy ROUND count, so it is charged at the
        # neutral weight — the same translation the pre-weight cap made.
        spent_prior: float = 0.0,
    ) -> None:
        self.max_iterations = max_iterations
        self.weights = weights or {}
        self.catalog = catalog or []
        # Ingress clamp (the "avoid actual failures" guardrail): the relay's
        # whole response must close INSIDE the Istio virtualService timeout
        # (600s) — a wall clock at/above it means a burned budget races the
        # ingress 504 and the client gets an unparseable gateway error instead
        # of our clean guard event + error chunk + [DONE]. Clamping to the
        # timeout minus headroom keeps the clean close guaranteed; the wedge
        # test (wall_clock_s=0.05) still bottoms out at the 1s budget floor.
        # wall_clock_deadline() is the SAME formula (see its comment); the
        # guard derives its deadline through it so the two cannot drift.
        self.deadline = wall_clock_deadline(wall_clock_s=wall_clock_s)
        self.seen: set[tuple] = set()
        # Discovery calls are counted, not fingerprinted (2026-10-28): the
        # meta-tool is idempotent and REPETITIVE by design (list, then list
        # again for a server, then describe), so the identical-call abort
        # fired on legitimate discovery and killed the turn. A spinner still
        # needs bounding, so a per-turn budget replaces the fingerprint.
        self.meta_calls = 0
        # Fractional UNITS charged so far this turn (see check()). A handback
        # continuation resumes the turn's budget through spent_prior, so the
        # cap cannot be reset by replaying the request.
        self.spent = 0.0
        if spent_prior > 0:
            self.spent = float(spent_prior)

    def _weight_of(self, tc: dict) -> float:
        """Units ONE tool call charges: its server weight (neutral 1.0).

        Server attribution goes through the SAME name algebra the dispatch
        loop uses (alias_granted_gateway_name -> _suffix_matches_gateway), so
        a harness-prefixed spelling ("mcp__pcai-llm-gateway__mm-rag__search_memory")
        is priced as the server it actually reaches instead of as "mcp". The
        plain server__tool split is the FALLBACK: an ungranted or unknown name
        has no catalog twin and charges the neutral default.
        """
        name = str((tc.get("function") or {}).get("name") or "")
        server = ""
        if self.catalog:
            twin = alias_granted_gateway_name(name, self.catalog)
            if twin is not None:
                server = twin[0]
        if not server:
            server = name.split(TOOLSEP, 1)[0]
        try:
            return max(0.0, float(self.weights.get(server, 1.0)))
        except (TypeError, ValueError):
            return 1.0  # a hand-written weight dict cannot break the bound

    def check(self, iteration: int, tool_calls: list[dict], charge_calls: list[dict] | None = None) -> str:
        """Return an abort reason, or '' to continue.

        The turn is bounded by the unit BUDGET below, not by `iteration` (kept
        in the signature because every call site passes it and the wall-clock /
        loop checks are independent of it).

        `charge_calls` is the subset of the batch the GATEWAY will execute
        (the relay loop passes its in-cluster partition). A handback call is
        run by the CLIENT's own loop, so the gateway spends no relay work on
        it and it must not be charged to the gateway's budget — charging it
        would end a mixed batch (one cloud call + one client call) with a
        budget abort instead of the handback that batch exists to perform.
        None = charge the whole batch (pure-function callers/tests).
        """
        # --- BUDGET (fractional units, not rounds) ------------------------
        # Charge the WHOLE chargeable batch before deciding: the abort halts
        # the batch before dispatch, so the reported spend is what the turn
        # actually ASKED for — a batch that overshoots the budget is not
        # silently discounted just because it never ran.
        budget = float(self.max_iterations)
        self.spent += sum(self._weight_of(tc) for tc in (tool_calls if charge_calls is None else charge_calls))
        # TOLERANCE, not an exact compare (cross-review 2026-11-03): fractional
        # weights accumulate in float, so ten 0.7-unit calls sum to
        # 7.000000000000001 and an exact `> budget` aborts a batch whose true
        # cost IS the budget — printing the self-contradicting
        # "tool budget exhausted (7.00/7.00 units)". 1e-9 is far below the
        # 0.01 weight floor, so no real overspend is ever forgiven.
        if self.spent > budget + 1e-9:
            return f"tool budget exhausted ({self.spent:.2f}/{budget:.2f} units)"
        if time.monotonic() > self.deadline:
            return "tool relay wall-clock budget exceeded"
        for tc in tool_calls:
            fn = tc.get("function", {})
            if fn.get("name") == tool_surface.META_TOOL:
                # Local, idempotent discovery: never a "loop", but bounded.
                self.meta_calls += 1
                if self.meta_calls > _META_CALL_MAX:
                    return f"discovery budget exceeded ({_META_CALL_MAX} tool-surface calls)"
                continue
            # PARSE the arguments before fingerprinting (audit finding 20):
            # `arguments` arrives as the model's JSON *string* — hashing the
            # raw string made '{"a":1}' and '{ "a" : 1}' different calls, so
            # whitespace/key-order re-issues evaded the abort. The
            # cross-request guard (routes_proxy.loop_guard_check) parses;
            # this one now matches it. Unparseable → fingerprint the raw
            # string (still dedupes exact repeats).
            raw_args = fn.get("arguments")
            try:
                norm_args = json.dumps(json.loads(raw_args) if isinstance(raw_args, str) else raw_args, sort_keys=True)
            except (json.JSONDecodeError, TypeError):
                norm_args = str(raw_args)
            key = (fn.get("name"), norm_args)
            if key in self.seen:
                return f"loop detected: identical call {key[0]} repeated"
            self.seen.add(key)
        return ""


def _thread_key(msgs: list[dict], key_id: Any) -> str | None:
    """Back-compat alias for canonical.thread_key (same behavior, pinned by
    tests/test_traces.py): the fingerprint implementation moved to
    core.canonical so the relay path's canonical-conversation reconciliation
    shares ONE definition with trace grouping — a fingerprint that disagreed
    between the two would split one conversation across trace threads and
    store rows."""
    return thread_key(msgs, key_id)


# ---------------------------------------------------------------------------
# promotion stickiness (2026-12-01)
# ---------------------------------------------------------------------------
# In "hybrid" the model must `pcai_tools describe <server>` before that
# server's real tools are offered. That set used to be a function local of
# relay_stream(), so it died with the HTTP request: a harness step that ended
# in a handback (run_code) restarted the next step at meta-tools-only while
# the model's own history still showed the server's tools answering. Models
# that skipped the re-describe then had nothing callable but the client tool
# (measured live 2026-12-01: seven no-op run_code steps, then a relay call
# wrapped INSIDE the program -> "tools.prometheus__prom_query is not a
# function"). Remembered in Postgres per (key, conversation) for
# settings.tool_promote_ttl_s seconds (core.tool_promote_store explains why the
# memory is durable: consecutive steps of one conversation land on different
# gateway replicas); 0.0 restores the per-request behaviour.


def _promote_ttl_s() -> float:
    """Configured stickiness window in seconds; 0 (or garbage) = per-request."""
    try:
        return max(0.0, float(getattr(settings, "tool_promote_ttl_s", 0.0) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _promote_scope_key(key_id: Any, thread_id: str | None) -> tuple[Any, str] | None:
    """Scope a promotion is remembered under: the KEY, not the conversation.

    WHY NOT THE CONVERSATION (2026-12-04, measured): the memory was keyed by
    thread_key() — a hash of the key and the FIRST user message — and in the
    real harness that fingerprint moves. Across one day of post-deploy traffic,
    26 re-promotions of servers that were already promoted, 16 of them with a
    gap of 92-375s, i.e. FAR inside the 900s TTL: the row was not found, not
    expired. A model then spends a step emitting markers because the tool it
    wants is not in its list, which is exactly the failure the memory exists to
    prevent. The scope is therefore the API key: a key that has discovered a
    server keeps it offered while the key stays active (load() refreshes the
    window on every relayed request), and an abandoned key's rows expire.

    Cross-conversation inheritance is the accepted cost: a NEW session starts
    with whatever its key discovered recently, which is what a user expects
    from "promote once, then it stays" — and it is bounded by what they actually
    described. Grants still gate every call, and build_tools() only offers
    servers the current catalog lists.

    `thread_id` is kept in the signature (and the row) for observability, not
    for lookup. Keyless turns are never remembered: no key, no tenant.
    """
    if key_id is None:
        return None
    return (key_id, "")


async def _promoted_load(scope: tuple[Any, str] | None) -> set[str]:
    """The servers this conversation already discovered, if still fresh."""
    ttl = _promote_ttl_s()
    if scope is None or ttl <= 0.0:
        return set()
    return await tool_promote_store.load(scope[0], scope[1], ttl)


async def _promoted_save(scope: tuple[Any, str] | None, promoted: set[str]) -> None:
    """Remember a conversation's promoted servers (fail-open, idempotent).

    A remembered server that is later de-granted contributes nothing:
    build_tools() only offers servers the CURRENT request's catalog lists, and
    grants are re-read from the DB on every request.
    """
    if scope is None or _promote_ttl_s() <= 0.0 or not promoted:
        return
    await tool_promote_store.save(scope[0], scope[1], promoted)


# ---------------------------------------------------------------------------
# streaming machinery — the relay loop runs INSIDE the SSE response, so
# thinking + intermediate text + tool events reach the client live.
# ---------------------------------------------------------------------------


async def parse_sse_payloads(byte_iter):
    """Yield parsed JSON objects from an upstream SSE byte stream.

    Handles lines straddling chunk boundaries (same reassembly rule as the
    proxy's _relay_sse) and skips non-data / [DONE] lines.

    NO FIELD PRE-FILTER (audit 2026-10-26, CUT 1). This function used to skip
    any line that did not contain one of four literal BYTE markers
    (`"tool_calls"`, `"usage"`, `"content"`, `"reasoning_content"`) BEFORE
    json.loads ran. That gate was unsound: a delta carrying `reasoning` or
    `reasoning_text` (both accepted by pi-ai, the DSH client library) matched
    no marker and was discarded unparsed, so the model's thinking vanished with
    no error and no log line. Any escaped spelling (`reasoning\u005fcontent`)
    was lost the same way, and so would be any field added later.

    The cheap, sound gate is the `data:` prefix itself — it must be present for
    a line to be parseable at all, and it rejects SSE comment/keepalive lines
    (`: keepalive`) in the same byte comparison. Every remaining line is
    parsed; the per-line cost on the old fast-path majority (`{"delta":{}}`,
    a few dozen bytes) is negligible, and correctness on the reasoning channel
    is worth far more than the micro-optimisation it replaces.
    """
    buf = bytearray()
    async for chunk in byte_iter:
        buf += chunk
        while True:
            # LINE TERMINATORS (audit 2026-10-29, C-7). SSE (WHATWG) accepts
            # CR, LF and CRLF. This cursor split on LF only, so a CR-only
            # upstream — or an intermediary rewriting line endings — parsed as
            # ONE giant unparseable line: json.loads failed on the whole
            # concatenation, every event was dropped, and the client received a
            # successful EMPTY completion instead of an answer. Find whichever
            # terminator comes first; CRLF stays one break (the trailing LF is
            # consumed as the next, empty line and skipped by the prefix test).
            nl = buf.find(b"\n")
            cr = buf.find(b"\r")
            if nl == -1 and cr == -1:
                break
            idx = cr if (cr != -1 and (nl == -1 or cr < nl)) else nl
            line = bytes(buf[:idx])
            del buf[: idx + 1]
            text = line.decode("utf-8", errors="replace").strip()
            if not text.startswith("data:"):
                continue
            payload = text[5:].strip()
            if payload == "[DONE]":
                continue
            try:
                yield json.loads(payload)
            except json.JSONDecodeError:
                continue
    if buf:
        text = buf.decode("utf-8", errors="replace").strip()
        if text.startswith("data:"):
            payload = text[5:].strip()
            if payload and payload != "[DONE]":
                try:
                    yield json.loads(payload)
                except json.JSONDecodeError:
                    pass


def _sole_open_unclaimed(order: list[dict]) -> dict | None:
    """The one still-id-less open call in `order`, when exactly one exists.

    C-3 (audit 2026-10-29): identity adoption used to REQUIRE an index on the
    id-bearing fragment, so an upstream that split id and index across fragments
    forked ONE call into two. Two or more open unclaimed calls is genuinely
    ambiguous — guessing would bind one call's identity to ANOTHER call's
    fragments, which is worse than the fork it replaces — so return None and let
    the caller open a new call.
    """
    open_slots = [s for s in order if not s.get("_claimed")]
    return open_slots[0] if len(open_slots) == 1 else None


async def stream_model_call(
    resp: httpx2.Response,
    id_prefix: str = "",
    id_counter: list[int] | None = None,
) -> AsyncIterator[tuple[str, Any]]:
    """Consume one upstream chat stream (an httpx2 streaming Response); yield
    typed events: ('reasoning', text) | ('content', text) | ('usage', dict) |
    ('tool_calls', [assembled]) — tool_call argument fragments are assembled
    across deltas (vLLM streams them in pieces).

    `id_prefix` + `id_counter` scope the SYNTHETIC ids minted for calls the
    upstream never numbered (see below). Both must span the whole relay TURN,
    not one model call: the relay makes one model call per iteration, so a
    per-call counter restarts at 1 every iteration and two iterations both mint
    "…_1" — which the client's join (keyed on call id for the whole response)
    would collapse onto one card, re-creating the very defect the synthetic ids
    exist to prevent. relay_stream owns the counter (a one-element list, so the
    generator can mutate it) and passes the request id as the prefix; the
    defaults keep direct/test callers working.
    """
    # Assembly state. Order is the upstream's FIRST-SEEN order (a list), never a
    # sort of the index space — see the ordering note at the end of this function.
    order: list[dict] = []
    by_index: dict[int, dict] = {}
    by_id: dict[str, dict] = {}
    # Synthetic ids for calls the upstream never numbered, so the wire deltas,
    # the pcai telemetry events and the client's join all agree on one key
    # (audit 2026-10-26, F-4: an empty id made the DSH renderer join BOTH
    # telemetry events to ONE card, losing one result and mis-attributing the
    # other). Prefixed by the caller's turn-scoped id — see the docstring.
    # Caller-owned across the whole turn; a local counter would restart per
    # model call (see the docstring).
    counter = id_counter if id_counter is not None else [0]
    # A synthetic id must be unmistakably NOT an upstream id (review P1c: the old
    # fixed default "call_relay" could equal a real upstream id such as
    # "call_relay_1", fusing two different calls onto one). The prefix is the
    # caller's turn id; when absent, a per-call random tag keeps it unique.
    mint_prefix = id_prefix or f"relay{uuid.uuid4().hex[:8]}"
    usage = None
    async for obj in parse_sse_payloads(resp.aiter_bytes()):
        # TYPE GUARD (review E-1, P0). parse_sse_payloads yields whatever
        # json.loads returned, so a legal-but-non-object SSE data line
        # (`data: null`, `data: [1,2]`, `data: 42`, `data: "x"`) reaches this
        # loop. The old byte-marker prefilter happened to reject those before
        # parsing — an ACCIDENTAL type guard that vanished when the prefilter
        # was removed, and the resulting AttributeError killed the whole SSE
        # stream with no guard event, no error chunk, no [DONE] and no settle.
        # The guard is now explicit.
        if not isinstance(obj, dict):
            continue
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            choices = []
        first_choice = choices[0] if choices and isinstance(choices[0], dict) else {}
        delta = first_choice.get("delta")
        if not isinstance(delta, dict):
            delta = {}
        reasoning_text = _reasoning_text_of(delta)
        if reasoning_text:
            yield ("reasoning", reasoning_text)
        if delta.get("content"):
            yield ("content", delta["content"])
        # ELEMENT TYPE GUARD (audit 2026-10-29, ZC-4). The E-1 guard above
        # validates the top-level object and choices[0], but the PER-FRAGMENT
        # element was still trusted to be a dict: {"delta":{"tool_calls":[42]}}
        # reached tcd.get() and raised AttributeError, which is neither
        # TimeoutError nor httpx2.HTTPError — so it escaped relay_stream and
        # killed the client's SSE stream (no guard event, no error chunk, no
        # [DONE], no settle): exactly the blast radius E-1 describes, one level
        # lower. The container gets the same treatment (a bare object there
        # would be iterated as its KEY STRINGS). A malformed upstream must
        # never kill the turn.
        _tc_frags = delta.get("tool_calls")
        if not isinstance(_tc_frags, list):
            _tc_frags = []
        for tcd in _tc_frags:
            if not isinstance(tcd, dict):
                continue
            fn = tcd.get("function")
            if not isinstance(fn, dict):
                fn = {}
            raw_id = tcd.get("id")
            frag_id = raw_id if isinstance(raw_id, str) else ("" if raw_id is None else str(raw_id))
            frag_name = fn.get("name") or ""
            # INDEX COERCION (review E-3). A non-int index ("0", 0.0) used to be
            # discarded as "absent", after which the fragment fell through to the
            # most-recently-opened call and MERGED two distinct calls into one —
            # the exact F-2 symptom, on a shape the pre-fix code handled fine.
            # Accept anything that is unambiguously an index.
            raw_index = tcd.get("index")
            index: int | None = None
            if isinstance(raw_index, bool):
                index = None
            elif isinstance(raw_index, int):
                index = raw_index
            elif isinstance(raw_index, float) and raw_index.is_integer():
                index = int(raw_index)
            elif isinstance(raw_index, str) and raw_index.strip().lstrip("-").isdigit():
                index = int(raw_index.strip())

            # Resolve WHICH call this fragment belongs to (audit 2026-10-26,
            # F-2/F-3). The OpenAI streaming contract does not require an index
            # on every fragment, and several servers stamp it only on the first
            # delta — so keying blindly on the index (the old get("index", 0))
            # merged distinct parallel calls into slot 0, CONCATENATING their
            # names and arguments: a call that either fails JSON parsing or,
            # worse, parses as valid JSON and executes the wrong thing.
            # Resolution order:
            #   1. a fragment carrying an id we already know -> that call;
            #   2. an explicit index we already know         -> that call;
            #   3. a fragment carrying a NEW id              -> a NEW call (even
            #      if its index collides with an open slot: the id is the
            #      authoritative identity);
            #   4. otherwise                                 -> the open call at
            #      that index, or, with no index, the most recently opened call.
            #
            # KNOWN LIMIT (review P1a, accepted): if an upstream reuses one index
            # for a second call while the FIRST call is still streaming id-less
            # fragments, those tail fragments land on the newer call. The stream
            # carries no signal that disambiguates them (no id, and the index is
            # shared by construction), so no assignment is derivable — the choice
            # is which call gets corrupted. We take the newer one and never
            # raise: a malformed upstream must not kill the turn. Every
            # well-formed upstream numbers its calls distinctly, so this needs
            # an upstream that reuses indexes AND omits ids on continuations.
            # LATE-ID ADOPTION (review E-2): an upstream may reveal a call's id
            # only on a LATER fragment. The id is then unknown to by_id, but the
            # call is already open under its index — creating a fresh slot would
            # SPLIT one call into two (the second with an empty name, which
            # became an unknown-tool error). So an unknown id adopts the open,
            # still-id-less call at that index when there is one.
            slot = None
            if frag_id and frag_id in by_id:
                # 1. an id we already know -> that call.
                slot = by_id[frag_id]
            elif frag_id:
                # 2. an id we do NOT know. It may be a call that only revealed
                #    its id on a later fragment: adopt the open, still-unclaimed
                #    call at this index. A CLAIMED slot belongs to a different
                #    id, so this really is a new call (slot stays None).
                if index is not None:
                    candidate = by_index.get(index)
                    if candidate is not None and not candidate.get("_claimed"):
                        slot = candidate
                if slot is None and index is None:
                    # C-3: the id-bearing fragment carried NO index at all, so
                    # there was nothing to look up and the E-2 adoption above
                    # could not fire. Without this the fork is exactly the one
                    # the E-2 note describes: the id-less prefix keeps the
                    # arguments and loses the name (unknown-tool error), while
                    # the id-bearing fragment keeps the name with NO arguments —
                    # json.loads("" or "{}") yields {} and the tool EXECUTES with
                    # defaults. Adopt the sole open, unclaimed call.
                    # An index that maps to NOTHING is deliberately NOT adopted:
                    # a new index means a new call (the E-3/parallel-call case),
                    # not a late id.
                    slot = _sole_open_unclaimed(order)
            elif index is not None:
                # 3. no id: continue the call at this index (the ordinary
                #    continuation-fragment case, and the F-3 repeat-name case).
                slot = by_index.get(index)
                if slot is None and not frag_name:
                    # C-3, the MIRROR shape (the one the audit REPRODUCED): the
                    # id+name arrived FIRST and without an index, so no by_index
                    # entry was ever created — this arguments fragment then
                    # forked a second, nameless call while the real one kept the
                    # name and executed with {} arguments. A NAMELESS fragment
                    # cannot be opening a new call (a call is born with its
                    # name), so adopt the open call when it has no arguments
                    # yet. Both guards matter: an already-argumented call
                    # receiving arguments at an unseen index is a DIFFERENT
                    # call, and two open unclaimed calls are ambiguous.
                    # FUSION GUARD (cross-validation XV-1): adopt ONLY while NO
                    # call has claimed an index yet. The mirror shape opens its
                    # call WITHOUT an index, so by_index is still empty when the
                    # arguments arrive. Once any call owns an index, an unseen
                    # index is a GENUINE new call — adopting there fused two
                    # parallel calls into one (name 'tool_atool_b', args of call
                    # 2), and neither tool then executed. This strictly narrows
                    # the adoption surface: the fork fix above (id-bearing
                    # fragment with no index) is untouched.
                    # EXACTLY ONE OPEN CALL, AND NOBODY OWNS AN INDEX YET. The
                    # mirror shape's call carries an id (so it is _claimed and
                    # _sole_open_unclaimed would refuse it), which is why the
                    # rule is positional rather than claim-based. Two or more
                    # calls, or any call already mapped to an index, means this
                    # unseen index is a GENUINE new call — adopting there fused
                    # two parallel calls into one (name 'tool_atool_b', args of
                    # call 2) and neither tool then executed (cross-validation
                    # XV-1).
                    candidate = order[0] if (len(order) == 1 and not by_index) else None
                    if candidate is not None and not candidate["function"]["arguments"]:
                        slot = candidate
                        by_index[index] = slot
            elif order:
                # 4. no id, no index: the most recently opened call.
                slot = order[-1]

            if slot is None:
                counter[0] += 1
                slot = {
                    "id": frag_id or f"{mint_prefix}_call{counter[0]}",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                }
                if frag_id:
                    slot["_claimed"] = True
                order.append(slot)
                if index is not None:
                    by_index[index] = slot
                by_id[slot["id"]] = slot

            if frag_id and slot["id"] != frag_id:
                # The upstream only revealed the id on a later fragment (or this
                # fragment adopted the open call at its index): bind the id and
                # mark the slot claimed so a DIFFERENT id never adopts it.
                slot["id"] = frag_id
                slot["_claimed"] = True
                by_id[frag_id] = slot

            # NAME ASSEMBLY (F-3 + review P2). Two opposite upstream shapes:
            #   * REPEAT — every fragment restates the whole name ("bash","bash"):
            #     concatenating produced "bashbash", which missed both the ACL
            #     parse and the alias path and became an unknown-tool error.
            #   * SPLIT  — the name arrives in pieces ("ba","sh"): setting it
            #     once would truncate to "ba" and execute the wrong tool.
            # Append only when the fragment EXTENDS what we already have (split);
            # ignore it when it merely restates it (repeat).
            if frag_name:
                current_name = slot["function"]["name"]
                piece = str(frag_name)
                if not current_name or (piece != current_name and piece.startswith(current_name)):
                    # Empty slot, or the fragment carries a LONGER form of the
                    # name we have so far (split across fragments).
                    slot["function"]["name"] = piece
                elif not current_name.endswith(piece) and not piece.startswith(current_name):
                    # A genuinely new tail piece: append it.
                    slot["function"]["name"] = current_name + piece
            frag_args = fn.get("arguments")
            if frag_args:
                # Defensive: a non-string `arguments` (some servers send a
                # pre-parsed object) would raise TypeError on += and kill the
                # stream mid-turn. Coerce, and never lose the fragment.
                slot["function"]["arguments"] += (
                    frag_args if isinstance(frag_args, str) else json.dumps(frag_args, default=str)
                )
        if isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
    if usage is not None:
        yield ("usage", usage)
    if order:
        # Strip the internal claim marker: the wire shape must stay a clean
        # OpenAI tool_call.
        for slot in order:
            slot.pop("_claimed", None)
        # FIRST-SEEN order, not a sort of the index space: the upstream arrival
        # order is the model intent order, and a synthetic slot has no index.
        yield ("tool_calls", order)


def sse_event(obj: dict) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


def _message_text_tokens(message: Any) -> int:
    """Text-only token estimate for ONE chat message (len//4 heuristic).

    SOURCE OF TRUTH: ``pcai_llm.api.routes_proxy._message_text_tokens``.
    Both now charge through ``core.context_window.text_tokens`` — ONE
    estimator, so the audit 2026-11-10 P2-21 non-ASCII fix (ascii//4 +
    non_ascii) cannot drift between the admission path and this twin again.
    context_window imports only routing.router, so importing it here adds no
    cycle. The parity test in tests/test_perf_wins.py still pins the two.

    Only the "text" field of dict parts is counted; image_url / input_audio /
    file parts are ignored ENTIRELY (their URLs and base64 are not tokens).
    Never raises.
    """
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return text_tokens(content)
    if isinstance(content, list):
        return sum(
            text_tokens(part["text"])
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return 0


def _estimate_relay_tokens(msgs: list[dict], max_tokens: int | None = None) -> int:
    """Token estimate for one relay model call (same len//4 heuristic as the
    proxy's _estimate_tokens). The settle fallback when an upstream omits
    stream usage — an estimate beats no row (budgets are ledger-derived).

    SECURITY (the routes_proxy._estimate_tokens fixes, ported — this twin
    kept BOTH audited bug shapes):
      * the prompt term counts TEXT ONLY (see _message_text_tokens): the old
        ``len(str(m.get("content")))`` stringified multimodal content-part
        lists, billing a 1.5 MB base64 screenshot as ~501K prompt tokens.
      * max_tokens is coerced EXACTLY like routes_proxy._estimate_tokens
        (falsy -> 1024; ``max(0, min(int(x), 8192))``; a non-numeric value
        or NaN/inf -> 1024). A string used to raise ValueError -> 500, and a
        negative value DECREMENTED the key's TPM window (check_rate_limit
        adds the estimate verbatim) — a denial-of-wallet bypass.
    Never raises, never returns a negative number.
    """
    prompt = sum(_message_text_tokens(m) for m in msgs) if isinstance(msgs, (list, tuple)) else 0
    completion_est = 1024  # absent/falsy max_tokens keeps the default expectation
    if max_tokens:
        try:
            completion_est = max(0, min(int(max_tokens), 8192))  # negatives floor at 0
        except (TypeError, ValueError, OverflowError):
            completion_est = 1024  # non-numeric / NaN / inf -> the default expectation
    return max(0, prompt + completion_est)  # never negative: a negative would credit the window


def _prefix_digest(text: str) -> str:
    """sha256 hex of one prompt-prefix / tool-offer byte string.

    Used only for observability + the frozen-prefix row: a hash is safe to log
    and to label; the bytes themselves stay in Postgres. PURE.
    """
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _offered_digest(specs: list[dict] | None) -> str:
    """Stable sha256 of the gateway-half tools array (canonical JSON).

    Covers the FULL definitions (name, description, parameters), not just the
    server names: a catalog definition edit or a pin withhold changes the
    rendered prompt just as surely as a renamed tool, so the frozen snapshot's
    drift check must hash the bytes the chat template will render.
    """
    try:
        blob = json.dumps(specs or [], sort_keys=True, separators=(",", ":"), default=str)
    except Exception:
        blob = ""
    return _prefix_digest(blob)


def _offered_names_of(specs: list[dict] | None) -> list[str]:
    """Tool function names of an OpenAI tools array, in array order. PURE."""
    return [str((t.get("function") or {}).get("name") or "") for t in (specs or [])]


async def relay_stream(
    messages: list[dict],
    grants: set[tuple[str, str]],
    catalog: list[dict],
    stream_once: Callable[[list[dict], list[dict] | None], Any],
    execute: Callable[[str, str, dict], Awaitable[tuple[bool, Any]]],
    request_id: str,
    model: str,
    key_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    key_name: str | None = None,  # exported as pcai.key on tool spans
    # the KEY's configured off-peak base (profile fraction ?? env default);
    # effective() applies the CURRENT demand state at each settle moment
    key_fraction: float = 1.0,
    started: float | None = None,
    estimate: Callable[[list[dict]], int] | None = None,
    max_tokens: int | None = None,
    client_tools: list[dict] | None = None,
    # Cross-request loop guard for CLIENT (handback) calls: the executor guard
    # never sees handback-path calls, so a harness-side loop repeating the same
    # client call is invisible to it. Same fingerprint semantics, distinct
    # server namespace ("client"). None = unguarded (unit tests).
    client_loop_guard: Callable[[str, dict], str | None] | None = None,
    # Stream thinking/reasoning deltas to the CLIENT. Default ON (the chat
    # console renders them live). Clients whose agent loop re-appends whole
    # reasoning blocks per cycle (DSH 2026-09-18: one stored event grew to
    # 6,630 copies of one line) opt OUT with X-PCAI-Stream-Thinking: 0 —
    # nothing accumulates, nothing amplifies; steps stay fully traced and
    # the console's chips still render.
    stream_thinking: bool = True,
    # --- tool-result compression (X-PCAI-Compress-Tools, 2026-11-04) ------
    # "off" (default) = byte-for-byte the pre-feature behavior. "on" rewrites
    # oversized results with the deterministic selectors in core.toolcompress
    # and offers the synthetic pcai__retrieve tool. "shadow" computes and
    # reports the saving without rewriting — the rollout mode.
    compress_mode: str = "off",
    # OUT-PARAM: per-result stats the routes layer logs after the turn. The
    # in-stream `pcai.compress` event is the live signal; this is post-hoc.
    compress_stats_out: list[dict[str, Any]] | None = None,
    # OpenAI stream_options.include_usage: when the client asked (or the
    # routes layer decides), the standard empty-choices usage chunk rides
    # before [DONE] with the LAST upstream usage verbatim (details intact).
    include_usage: bool = False,
    # Mid-relay failover chain: (model_name, stream_once) pairs from the
    # profile ordering. When the mid-loop budget check exhausts the current
    # model, the relay continues on the first fallback whose budget has
    # headroom instead of ending the turn answerless.
    fallbacks: list[tuple[str, Callable]] | None = None,
    failover_note: str = "",
    # Phase 2A handback-continuation linkage (ROADMAP §7): when the routes
    # layer recognized this request as the client ANSWERING a previous
    # handback (canonical "extend" whose new tail is only the assistant
    # tool_calls message + its role=tool results), it passes
    # {"tool_call_ids": [...], "result_count": N} here so the relay labels
    # the turn as a CONTINUATION of that conversation's relay loop (a
    # linkage log + "continuation": true on the handback event) instead of a
    # fresh one. None (default) = byte-for-byte today's behavior. Known
    # phase-B boundary: the loop guards, the bounded model-call retry and
    # the wall clock stay PER-REQUEST — a continuation does not resume the
    # previous request's iteration counter, retry budget, or deadline; full
    # cross-request loop accounting is the next wave's work.
    continuation: dict | None = None,
    # Per-turn loop accounting (2026-09-25, supersedes the wave-C
    # per-conversation accounting): iterations_prior is the iteration count
    # the CURRENT TURN's prior handback-continuation requests already spent
    # (the routes layer zeroes it on any fresh user turn — the cap bounds
    # ONE turn's relay loop, and a new question starts a new budget); this
    # request's guard starts there, so a handback→result→handback cycle
    # within one turn cannot reset the cap per request and burn unbounded
    # model calls under one logical turn.
    iterations_prior: int = 0,
    # iterations_out: OUT-PARAM (audit C-8, 2026-10-29). The loop publishes the
    # number of COMPLETED model calls here as it goes, so the caller can
    # histogram the depth actually reached on EVERY exit path — normal end,
    # guard abort, client disconnect (the generator is closed mid-stream) —
    # instead of re-deriving it by byte-matching the emitted SSE. The old
    # derivation read 0 for every X-PCAI-Stream-Events: 0 client, i.e. for
    # every strict OpenAI client. None = the caller does not want it.
    iterations_out: list[int] | None = None,
    # --- playbook evidence loop out-params (2026-12-12) -------------------
    # The memory ids of the playbooks that reached THIS request's rendered
    # block: core.playbook.extract_playbook_ids over the FINAL (possibly
    # truncated) text, never the parsed candidate list - a record cut at
    # max_chars was never in front of the model and must not be scored. None =
    # the caller does not want it; left EMPTY = this turn injected nothing.
    playbook_ids_out: list[str] | None = None,
    # The conversation thread fingerprint (core.canonical.thread_key, the same
    # stable thread the traces group by), published once so the routes layer
    # dedupes scored playbooks per THREAD instead of re-deriving a second,
    # different fingerprint there. Left empty when there is no fingerprint (no
    # key or no first user message); the caller then dedupes per request id.
    thread_id_out: list[str] | None = None,
    # Handback marker: appended True at the two HANDBACK terminals (pure-client
    # and mixed batches), where the request ends by handing tool calls to the
    # CLIENT. The list stays EMPTY on every other path, so empty == "this request
    # terminated normally". WHY the routes layer needs it (2026-12-12): a handback
    # request is NOT the turn - the client executes and replays, the work happens
    # in a later request of the same thread. Scoring at stream end there would
    # record an outcome for a procedure the turn had not used yet, and the dedupe
    # would then suppress the actually-terminal scoring: a manufactured success
    # per tool call. The flag lets the scorer skip instead.
    handback_out: list[bool] | None = None,
    # conversation_state(thread_ref, final_messages, iterations_final):
    # called ONCE at loop end (handback terminals) with the FULL final
    # relay_msgs list AND the iteration count the loop reached. The routes
    # layer slices the AWAITING-CLIENT tail off (everything beyond the
    # reconciled input list — the assistant tool_calls message + any
    # in-loop-executed results) and persists that as the pending column;
    # storing the full list would duplicate the prefix and break the
    # result-only continuation's shape check (2026-09-25 live report: the
    # X-PCAI-Continue merge verified a tail that began with the re-appended
    # system message). The routes layer knows the input boundary (it built
    # the relayed list); the relay does not — hence the full list here and
    # the slice there. The iteration count rides the same flush (per-turn
    # loop accounting). None = no persistence (unit tests). Failures are
    # swallowed (logged): state persistence must never break the turn.
    conversation_state: Callable[[str, list[dict], int], Awaitable[None]] | None = None,
    # Phase 2 wave B (ROADMAP §7 — client tool-server, SPIKE behind the
    # default-off flag): the executor for calls routed to the "client"
    # pseudo-server (the key's registered local tools — bash/edit served
    # over the long-poll dispatch channel, core.clientside). When set,
    # a model call naming `client__<tool>` is DISPATCHED to the client and
    # the result returns INTO the loop — the stream continues to a final
    # answer instead of ending in finish_reason=tool_calls. None (default,
    # flag off) = byte-for-byte today's behavior: `client__<name>` was
    # never offered before this wave, so the legacy unknown-tool path
    # already handled it.
    client_tool_execute: Callable[[str, str, dict], Awaitable[tuple[bool, Any]]] | None = None,
    # Wave B2: the relay's wall-clock DEADLINE (a monotonic instant, from
    # toolrelay.wall_clock_deadline()). The routes layer computes it ONCE and
    # passes it BOTH here and into the client-tool executor, so a dispatch's
    # bounded wait is clamped against exactly the budget this loop runs under
    # (identical formula, zero drift — see the helper's comment). None (every
    # pre-B2 caller) = the guard computes it internally, byte-for-byte
    # unchanged.
    wall_clock_deadline: float | None = None,
    # RFC-PER-KEY-STREAM-EVENTS: emit the in-stream {"pcai": …} telemetry
    # events at all. TRUE (default) = today's bytes, every existing consumer
    # (console, DSH) unchanged. FALSE = a byte-clean OpenAI-spec stream —
    # strict validating clients (opencode @ai-sdk/openai-compatible,
    # clearwing openai-py >= 2.45) abort on a {"pcai": …} data: line (it
    # carries neither choices nor error, the entire chunk contract). Both
    # flags coexist: stream_thinking gates the COMPLIANT reasoning_content
    # deltas; this gates the NON-COMPLIANT {"pcai": …} lines. Resolved
    # per-request at the routes layer (key default + X-PCAI-Stream-Events).
    stream_pcai_events: bool = True,
    # Stamped inert tool-call deltas (Wave R1): emit each in-cluster tool
    # call as a NATIVE tool_call delta stamped `pcai.relay: true` (display
    # contract — a client that understands the stamp renders it and never
    # executes; every other client must never see it, so this is gated by
    # the routes layer on BOTH settings.tool_relay_render_deltas AND the
    # request header X-PCAI-Relay-Deltas: 1). Indexes start at
    # render_index_base (>> any handback enumeration) so a legacy client
    # that assembles deltas by index cannot merge rendered and handback
    # calls even if it never notices the stamp.
    render_deltas: bool = False,
    render_index_base: int = 1000,
    # Gateway-authored system text prepended to EVERY model call of this turn
    # (an agent profile's prompt; '' = none, byte-for-byte today's behaviour).
    # Applied per CALL by with_system_prefix — never to relay_msgs, whose length
    # is the handback boundary — and it therefore rides into the effective-prompt
    # capture (the admin's "what the model actually saw" view) and into the
    # settle-time token estimate, so neither under-reports by its size.
    system_prefix: str = "",
    # Per-turn tool-relay BUDGET, in fractional UNITS (2026-11-03) — NOT a
    # count of model rounds. Every tool call charges its server's weight, so
    # a 0.1-weight server costs a tenth of a neutral call. None (default) =
    # settings.tool_relay_max_iterations read as a unit budget — the same
    # NUMBER as the pre-weight bound but a different UNIT (calls, not rounds:
    # a k-call batch costs k), so a parallel-heavy turn is bounded tighter
    # than before; a profile's tool_relay_budget (core.keys) overrides it at
    # the routes layer.
    max_iterations: float | None = None,
    # server name -> unit weight. None (default) = core.mcp_weights.weights()
    # (TTL-cached, never raises; {} degrades every call to the neutral 1.0).
    # An explicit dict is what unit tests and per-request experiments pass.
    tool_weights: dict[str, float] | None = None,
    # Telemetry out-param (2026-12-17): the routes layer reads these after the
    # stream ends to emit the relay TTFT / cache-reuse metrics and the per-turn
    # INFO access line. Filled keys: prefix_sha256, prefix_frozen (bool: the
    # bytes came from the frozen store), prefix_outcome (frozen-hit |
    # frozen-created | frozen-race | frozen-save-failed | disabled),
    # offered_tools_sha256, offered_tool_count, first_call_monotonic (first
    # upstream call start), first_token_monotonic (first reasoning/content
    # delta), usage_seen (model calls whose upstream reported usage) and
    # prompt_tokens + cached_tokens (summed over THOSE usage reports only).
    # None = the caller does not want telemetry and nothing is recorded.
    telemetry_out: dict[str, Any] | None = None,
):
    """The streaming relay loop — yields SSE bytes for the client.

    stream_once(msgs, tools) is an async context manager factory yielding the
    typed events of ONE model call (see stream_model_call). Intermediate
    thinking streams LIVE as pcai events; intermediate content is buffered
    and emitted as a per-iteration event (we only learn an iteration was
    intermediate when its tool_calls arrive); the FINAL answer's content is
    emitted as a normal OpenAI delta once its stream completes.

    Ledger contract (module docstring): EVERY model call is settled —
    `settle(key_id, model, "chat", prompt, completion, ok|error, latency,
    request_id)` with the observed upstream usage, falling back to the token
    estimate when the upstream omits it. Each settle stamps the row with
    offpeak.fraction() read AT the settle moment (off-peak billing: a
    mid-loop flip is honored per iteration; 1.0 when the feature is off).
    Tool calls stay settled by the routes-layer executor as 0-token `mcp:*`
    rows (no double-settle here).

    When `key_id` is set, a budget check also runs before each subsequent
    model call: mid-loop exhaustion stops the loop cleanly, settles a
    `budget_exceeded` marker row for what was already spent in this relay
    (the per-call `ok` rows remain the budget source of truth; budgets SUM
    only ok/error statuses, so the marker is reporting-visible without
    double-counting), and closes the SSE stream with a guard event.
    Unit tests that drive the loop without a key pass key_id=None and get
    neither settle nor budget checks.

    Agent traces (0.3.x observability wave, ADDITIVE): when `key_id` is
    set, one best-effort trace row rides every settle — phase='chat' per
    model iteration (same status the settle writes: ok | error |
    budget_exceeded) and phase='tool' per tool call (ok | error | denied |
    rate_limited). `user_id` threads through from the caller's key record
    for attribution. A trace write failure never affects the stream
    (traces.record swallows + logs); every event, guard and settle here is
    unchanged.

    Mixed-mode relay: `client_tools` (the caller's OWN OpenAI tools — a
    harness's bash/edit/read) are merged UNDER the MCP catalog at every model
    call, and a model call naming a client tool HANDBACKS: the stream ends
    with standard OpenAI tool_calls deltas so the client executes it in its
    own environment and replays the result on the next request (a fresh relay
    turn). Mixed batches (client + cloud calls in one turn) hand back WHOLE
    with cloud names REWRITTEN to the client's twins (twin_rewrite) — the
    client executes everything and every call pairs with a proper role=tool
    result in the replayed history; gateway-only calls (no client twin)
    execute in-cluster and their results are injected as content so they
    survive the handback. Thinking and tool steps are dual-emitted as native
    `reasoning_content` deltas so OpenAI-compatible clients (opencode et al.)
    render the loop live; the `{"pcai": ...}` events remain for the console.

    Handback continuations (§7 phase 2A): the replayed request after a
    handback still arrives as a fresh HTTP request carrying the full
    history — the gateway cannot change that — but when `continuation` is
    set the RELAY's identity carries across the boundary: the turn is logged
    as continuing the conversation's relay loop (same stable `thread_id`,
    which was already per-conversation) and any handback this request
    produces is emitted with `"continuation": true` in its pcai event, so
    one logical conversation reads as one linked loop in the traces/console
    instead of N disconnected requests. Per-request loop accounting
    (iterations, wall clock, retries) intentionally does NOT carry — see
    the parameter comment.
    """
    if continuation and not continuation.get("tool_call_ids"):
        # Boundary normalization: a shaped-empty dict ({"tool_call_ids": [],
        # "result_count": 0} — detect_continuation's NEGATIVE info shape) is
        # truthy but is not a continuation. Only an actually-detected one
        # (>=1 answered call id) may label the turn.
        continuation = None
    # P1-6 (audit 2026-12-15): client/handback role=tool results re-enter the
    # model here for the first time — they never passed _prepare_tool_content.
    # Screen them ONCE at the input boundary (relay-injected results appended
    # later already went through _prepare_tool_content and are not re-screened).
    relay_input = list(messages)  # unscreened input boundary (see _flush_conversation_state)
    relay_msgs = _screen_incoming_tool_messages(relay_input)
    # Conversation fingerprint for trace grouping — one long multi-turn
    # harness session = one trace thread (see _thread_key).
    thread_id = _thread_key(relay_msgs, key_id)
    if thread_id_out is not None and thread_id:
        # Published for the evidence loop's dedupe key: the SAME fingerprint the
        # traces use, so a scored playbook is suppressed per conversation rather
        # than per request. No fingerprint -> nothing published (the caller
        # dedupes per request id instead); a bare None must never reach the list.
        thread_id_out.append(thread_id)
    # --- frozen prompt prefix: resolve the scope FIRST (2026-12-17) ---------
    # A relay conversation gets ONE gateway-authored prefix, rendered on its
    # first turn and reused byte-for-byte forever after: agent prompt +
    # recalled-playbook block + relay-surface hint (plus the offered gateway
    # tool set, see _offer_promoted below). The bytes live in prefix_freezes
    # keyed by (key, thread). WHY: upstream prefix caching matches from token
    # 0, so a single changed byte before the conversation tail re-prefills the
    # whole 100k-400k-token history; the playbook block is re-rendered from a
    # live store (evidence counters and record order move after every scored
    # turn) and the hint names the current offered set, so without this freeze
    # the gateway itself was a per-turn prefix mutator. First turn wins; a lost
    # first-turn race adopts the winner's bytes. Fail-open: a DB fault degrades
    # to a per-request render (logged + counted) and never fails the turn.
    _freeze_enabled = (
        bool(getattr(settings, "tool_prefix_freeze_enabled", True)) and key_id is not None and bool(thread_id)
    )
    _frozen: dict[str, Any] | None = None
    _frozen_prefix = ""
    _prefix_outcome = "disabled"
    _pb_ids: list[str] = []
    if _freeze_enabled:
        try:
            _frozen = await prefix_freeze_store.load(key_id, thread_id)
        except Exception:
            _frozen = None
            log.warning(
                "relay: prefix freeze load failed (request=%s) - rendering per request",
                request_id,
                exc_info=True,
            )
    if _frozen is not None:
        # FROZEN HIT: the stored bytes ARE the prefix. No playbook recall, no
        # hint recompute, no offer change - the first turn already paid for all
        # of that and its render is what the upstream cache holds. The rendered
        # playbook ids ride along so the evidence loop still scores exactly the
        # procedures the model saw.
        _frozen_prefix = str(_frozen.get("prefix_text") or "")
        _prefix_outcome = "frozen-hit"
        _pb_ids = [str(x) for x in (_frozen.get("playbook_ids") or [])]
        _metrics.observe_prefix_freeze("hit")
        if bool(getattr(settings, "playbook_inject_enabled", False)):
            # One tick per relay turn with the feature enabled: a frozen turn
            # did not re-run recall, it carried the block the first turn
            # rendered (possibly none).
            _metrics.observe_playbook_injection("frozen")
    else:
        # Pre-task playbook injection (2026-11-23): the gateway system prefix
        # gains the recalled-procedure block, computed ONCE here and applied to
        # every model call below by with_system_prefix. On the freeze path this
        # runs on the conversation's FIRST turn only; later turns read the
        # frozen text. Disabled => appended "", i.e. the caller's prefix stays
        # byte-for-byte what it was.
        system_prefix = await _with_playbook_block(
            system_prefix, relay_msgs, request_id=request_id, key_id=key_id, ids_out=_pb_ids
        )
    if continuation:
        # §7 phase 2A linkage: this request continues a handback loop, it is
        # not a fresh conversation. Log-only here (the trace dimension needs
        # no new rows — thread_id already groups the conversation, and
        # iteration numbers stay per-request until phase B).
        log.info(
            "toolrelay: handback continuation thread=%s answering tool_calls=%s results=%d",
            thread_id,
            ",".join(str(x) for x in (continuation.get("tool_call_ids") or [])) or "-",
            int(continuation.get("result_count") or 0),
        )
    # Wave B2: when the caller passed an explicit deadline (routes_proxy
    # computes ONE deadline for both the guard and the client-tool executor —
    # see the wall_clock_deadline param comment), convert it back to the
    # remaining wall clock the guard applies verbatim (the internal clamp
    # re-adds the same constants, so the instant is reproduced exactly).
    #
    # BUDGET + WEIGHTS (2026-11-03): the bound is UNITS. An explicit
    # max_iterations (the key's profile budget) wins; otherwise the site
    # default is read as the same unit budget, which is the pre-weight
    # behaviour. Weights come from core.mcp_weights (TTL-cached, never
    # raises) unless the caller pinned a dict.
    # FLOOR (cross-review 2026-11-03): the admin API validates 1..4096, but a
    # 0/negative row written by any future path that skips the Pydantic model
    # would make the budget 0 and abort the FIRST in-cluster batch of every
    # relayed turn ("tool budget exhausted (1.00/0.00 units)") — a silent
    # relay-off for that profile. A non-positive value means "no opinion", so
    # it inherits the site default instead, which is the same fail-safe shape
    # mcp_weights uses on a DB fault.
    _budget = max_iterations if max_iterations is not None and max_iterations > 0 else None
    guard = RelayGuard(
        settings.tool_relay_max_iterations if _budget is None else _budget,
        settings.tool_relay_wall_clock_s
        if wall_clock_deadline is None
        else max(0.0, wall_clock_deadline - time.monotonic()),
        weights=tool_weights if tool_weights is not None else await mcp_weights.weights(),
        # Server attribution needs the GRANTED catalog: a harness-prefixed
        # call must be priced as the server it reaches, not as "mcp".
        catalog=catalog,
        # A handback CONTINUATION resumes the turn budget: iterations_prior
        # is a legacy ROUND count, charged at the neutral weight.
        spent_prior=float(max(0, int(iterations_prior or 0))),
    )
    # --- TOOL-DEFINITION PINNING (rug-pull defence) ----------------------
    # A grant approves a NAME; a server can rewrite the definition behind it
    # after approval. The listing arrives as `catalog`, so the pins are
    # observed here, once per request, over what the model will be offered.
    # block -> a changed tool leaves the offer; warn -> logged and kept.
    # The verdicts are kept for the DISPATCH gate: a model that names a
    # withheld tool from conversation history never sees the offer, so the
    # offer alone cannot refuse it (pin_dispatch_refusal, below).
    catalog, _pin_verdicts = await pin_catalog_with_verdicts_async(catalog, grants)
    # --- TOOL SURFACE (2026-10-28) ---------------------------------------
    # Inlining every granted tool cost 34,459 prompt tokens for a 111-tool /
    # 10-server catalogue (measured) -- a floor on EVERY relayed request, and
    # the reason a 236k conversation overflowed a 262k model window. In hybrid
    # mode the model is offered ONE discovery tool and pays for a server's real
    # definitions only after asking to see them (promotion below).
    #
    # "full" is the pre-change behaviour byte-for-byte, so rollback is config:
    # PCAI_LLM_TOOL_RELAY_SURFACE=full.
    _surface_mode = str(getattr(settings, "tool_relay_surface", "full") or "full").strip().lower()
    if _surface_mode not in tool_surface.MODES:
        log.warning("toolrelay: unknown tool_relay_surface %r - using 'full'", _surface_mode)
        _surface_mode = tool_surface.MODE_FULL
    # Promoted servers for this relay turn, SEEDED from what this
    # conversation already discovered (promotion stickiness, 2026-12-01: the
    # set used to be empty on every request, so a client step that ended in a
    # handback restarted at meta-tools-only). Mutated by the meta-tool handler
    # in the dispatch loop; read by _tools_now() on the next iteration.
    _promote_scope = _promote_scope_key(key_id, thread_id)
    _promoted: set[str]
    if _frozen is not None:
        # Frozen scope: the offered gateway tools are the snapshot's set. The
        # chat template renders tool definitions into the prompt, so letting a
        # mid-conversation promotion change the offer would re-prefill the
        # conversation just like a changed system prefix would.
        _promoted = {str(_s) for _s in (_frozen.get("promoted") or [])}
    else:
        _promoted = await _promoted_load(_promote_scope)
    # The set the OFFER is built from. Frozen for the whole conversation when
    # the prefix freeze is on; None = live (pre-2026-12-17 behaviour). A
    # promotion discovered mid-conversation still DISPATCHES (the ACL gate
    # reads grants, not the offer), still updates _promoted + the key-level
    # promotion memory for the NEXT conversation, and is announced inline -
    # it just does not rewrite this conversation's tools array or hint.
    _offer_promoted: set[str] | None = set(_promoted) if _freeze_enabled else None
    # The frozen gateway tool specs (exact OpenAI function specs first rendered
    # for this conversation), from the snapshot's meta. None = build live from
    # catalog + promoted (pre-freeze behaviour, or the first turn before the
    # snapshot is resolved). Freezing the SPECS rather than only the server set
    # keeps the tools-array bytes stable when a catalog definition changes, a
    # pin withholds a tool, or the compress-mode retrieve tool appears; the
    # dispatch gate still re-checks ACL + pin verdicts on every call, so a
    # stale offer can never execute a de-granted or rug-pulled tool.
    _frozen_offer: list[dict] | None = None

    def _gw_tools_live() -> list[dict]:
        """Build the gateway half of the offer from the CURRENT catalog.

        Separate from _gw_tools_now so the frozen-prefix drift check can see
        what a live offer would be WITHOUT disturbing the frozen bytes it is
        comparing against. Callers outside _gw_tools_now: none (the drift
        check is inside the freeze block).
        """
        _offer_set = _offer_promoted if _offer_promoted is not None else _promoted
        gw = tool_surface.build_tools(catalog, mode=_surface_mode, promoted=_offer_set, sep=TOOLSEP) if grants else []
        # COLLISION: if the client offers its own tool named META_TOOL, our
        # discovery tool can never be called (client_names wins the partition),
        # and two same-named entries would make the offer ambiguous. Drop OURS:
        # the warning below already tells the operator to rename.
        if any(t.get("function", {}).get("name") == tool_surface.META_TOOL for t in offered_client):
            gw = [t for t in gw if t.get("function", {}).get("name") != tool_surface.META_TOOL]
        if compress_mode == "on" and key_id is not None:
            # Offered on EVERY iteration of an ON turn — not only after the
            # first compression. A tools array that changes mid-turn would
            # invalidate the provider's cached prefix on the next call, and
            # the marker is useless to a model that cannot see the tool.
            # Keyless turns are excluded: retrieval needs a key to scope the
            # lookup, so offering the tool there would advertise a call that
            # can never succeed (and keyless turns never rewrite anyway).
            gw = [*gw, *tools_payload([toolcompress.retrieve_catalog_entry()])]
        return gw

    def _gw_tools_now() -> list[dict]:
        """The GATEWAY half of the offer, per model call.

        FROZEN when this conversation has a snapshot: the exact first-turn
        specs are returned verbatim so the tools array (which the chat template
        renders into the prompt) never changes mid-conversation. Otherwise the
        live offer is rebuilt per iteration so a server promoted mid-turn is
        callable on the next model call (pre-2026-12-17 behaviour).
        """
        if _frozen_offer is not None:
            return _frozen_offer
        return _gw_tools_live()

    def _tools_now() -> list[dict]:
        """The tools to offer RIGHT NOW (gateway surface + client tools).

        Recomputed per iteration so a server promoted by a meta-tool call is
        callable on the very next model call. The client half never changes.
        """
        return _gw_tools_now() + offered_client

    # The frozen prefix text. None until resolved below (before the first model
    # call); once non-None _prefix_now() returns exactly these bytes forever.
    _frozen_now: str | None = None
    # The gateway evidence TAIL note for this turn ("" = none). Claimed from
    # playbook_evidence_updates on a frozen hit and appended AFTER the
    # conversation by _model_msgs; it never enters relay_msgs or the prefix.
    _tail_note: str = ""

    def _prefix_now() -> str:
        """system_prefix + the live relay-surface hint, per model call.

        Recomputed (not captured once) so a server promoted mid-turn appears in
        the hint on the very next model call, exactly like the offer itself.
        Off for `full` (every definition is already inline, so a name list adds
        nothing) and for settings.tool_relay_surface_hint=False.

        FROZEN (2026-12-17): once the conversation's prefix is resolved,
        _frozen_now holds the exact bytes and is returned unchanged; the
        per-iteration recomputation is skipped so a promotion or a playbook
        counter change can never rewrite the prefix mid-conversation.
        """
        if _frozen_now is not None:
            return _frozen_now
        if _surface_mode != tool_surface.MODE_HYBRID:
            return system_prefix
        if not getattr(settings, "tool_relay_surface_hint", True):
            return system_prefix
        hint = _surface_hint(_gw_tools_now())
        if not hint:
            return system_prefix
        return system_prefix + hint if system_prefix else hint.lstrip("\n")

    def _model_msgs(msgs: list[dict]) -> list[dict]:
        """The exact message list ONE model call sees: frozen prefix in front,
        evidence tail note (if any) at the very end. PURE (copies). Both the
        wire call and the settle/estimate/capture path go through this ONE
        helper, so what is sent and what is measured cannot drift."""
        return with_tail_note(with_system_prefix(msgs, _prefix_now()), _tail_note)

    # mixed-mode: the caller's OWN tools ride along under the MCP catalog —
    # a model call that names one hands back to the client (partition below).
    # Membership is by EXACT offered name, which also covers harness MCP
    # conventions ("mcp__<server>__<tool>", opencode/DSH-style): parse_tool_name
    # strips that prefix, so a pure name-shape partition would hijack the
    # client's own MCP servers into the gateway ACL and deny them.
    #
    # CLOUD SHADOWING (shadow_client_mcp): client MCP twins of granted
    # in-cluster tools are dropped from the OFFER — the model calls the
    # in-cluster variant and skips the client's VPN hop. client_names keeps
    # the FULL client set, so a history-imitating call under the old name
    # handbacks (correct, just slower) instead of erroring. twin_rewrite is
    # the reverse map: on a MIXED batch the cloud names are rewritten back to
    # the client's twins so the CLIENT executes the whole batch and every
    # call gets a proper role=tool result in the replayed history.
    offered_client, twin_rewrite = shadow_client_mcp(client_tools or [], catalog)
    client_names = {t.get("function", {}).get("name", "") for t in (client_tools or [])}
    # NAME COLLISION (2026-10-28): if the CLIENT offers its own tool called
    # `pcai_tools`, _is_client_call() claims that name (client_names wins the
    # partition), so a discovery call is handed back to the client instead of
    # being handled locally — discovery is unreachable for the whole request and
    # the hybrid surface offers NO MCP tools at all. Granted MCP tools can never
    # collide (they always carry TOOLSEP), so the client is the only vector.
    # Loud, because the symptom (a model that stops reaching for tools) is
    # otherwise indistinguishable from the model just choosing not to.
    if tool_surface.META_TOOL in client_names:
        log.warning(
            "toolrelay: the client offered a tool named %r, shadowing the tool-surface"
            " discovery tool — MCP tools will be unreachable this request. Rename the"
            " client tool, or run this key with tool_relay_surface=full.",
            tool_surface.META_TOOL,
        )
    # --- resolve + persist the frozen prefix (2026-12-17) -------------------
    # Runs ONCE per relay turn, before the first model call. A frozen hit takes
    # the store's bytes (and offered tools) verbatim; a miss renders the prefix
    # (agent prompt + playbook block + hint) and the gateway tools array,
    # persists both (INSERT ... ON CONFLICT DO NOTHING), and uses those exact
    # bytes for every call of this turn. A lost first-turn race adopts the
    # winner's row; a failed save fails open on this turn's own render (nothing
    # persisted, so the next turn retries). Only the sha256 digests are ever
    # logged or labelled - never the prefix or tool bytes.
    _prefix_sha = ""
    _offered_specs: list[dict] = []
    _offered_names: list[str] = []
    _offered_sha = ""
    if _freeze_enabled:
        if _frozen is not None:
            _frozen_now = _frozen_prefix
            _prefix_sha = str(_frozen.get("prefix_sha256") or _prefix_digest(_frozen_now))
            _fmeta_raw = _frozen.get("meta")
            _fmeta: dict[str, Any] = _fmeta_raw if isinstance(_fmeta_raw, dict) else {}
            _raw_offer = _fmeta.get("offered_tools")
            if isinstance(_raw_offer, list) and all(isinstance(t, dict) for t in _raw_offer):
                _frozen_offer = _raw_offer
            _offered_specs = _gw_tools_now()
            _offered_names = _offered_names_of(_offered_specs)
            _offered_sha = _offered_digest(_offered_specs)
            # --- postpend: playbook evidence updates for the FROZEN block -----
            # The block keeps its first-turn counters (re-rendering it would
            # bust the prefix); outcomes the evidence loop recorded since are
            # claimed HERE and delivered as a TAIL note on this turn. The claim
            # is atomic (UPDATE ... RETURNING), so each outcome reaches at most
            # one turn across replicas; fail-open -> no note.
            if _pb_ids and bool(getattr(settings, "playbook_tail_updates_enabled", True)):
                try:
                    _pending_updates = await playbook_evidence_store.claim(key_id, thread_id)
                except Exception:
                    _pending_updates = []
                if _pending_updates:
                    _tail_note = render_evidence_update_note(_fmeta.get("playbook_evidence"), _pending_updates)
                    if _tail_note:
                        log.info(
                            "relay: playbook evidence tail note (%d update(s), request=%s)",
                            len(_pending_updates),
                            request_id,
                        )
            # Drift visibility: the frozen tool specs are what ships (byte
            # stability); the live set is only compared so a catalog edit or a
            # pin withhold while a conversation is frozen is attributable.
            try:
                _live_specs = _gw_tools_live()
                _live_sha = _offered_digest(_live_specs)
                if _live_sha != _offered_sha:
                    log.warning(
                        "relay: frozen offer differs from the live offer (request=%s; frozen_sha=%s live_sha=%s) - serving the frozen bytes; live=%s",
                        request_id,
                        _offered_sha[:16],
                        _live_sha[:16],
                        ",".join(_offered_names_of(_live_specs)) or "-",
                    )
                    _metrics.observe_prefix_freeze("offer_drift")
            except Exception:
                pass
        else:
            _candidate_prefix = _prefix_now()  # _frozen_now is None -> full render
            _candidate_sha = _prefix_digest(_candidate_prefix)
            _offered_specs = _gw_tools_now()
            _offered_names = _offered_names_of(_offered_specs)
            _offered_sha = _offered_digest(_offered_specs)
            _created = False
            try:
                _created = await prefix_freeze_store.save(
                    key_id,
                    thread_id,
                    prefix_text=_candidate_prefix,
                    prefix_sha256=_candidate_sha,
                    promoted=sorted(_offer_promoted or set()),
                    playbook_ids=_pb_ids,
                    meta={
                        "request_id": request_id,
                        "surface_mode": _surface_mode,
                        "offered_tool_count": len(_offered_names),
                        "offered_tools_sha256": _offered_sha,
                        "offered_tools": _offered_specs,
                        "playbook_ids": _pb_ids,
                        "playbook_evidence": {
                            str(_ev_id): [int(_ev_pair[0]), int(_ev_pair[1])]
                            for _ev_id, _ev_pair in extract_playbook_evidence(_candidate_prefix).items()
                        },
                        "has_agent_prompt": bool(system_prefix),
                    },
                )
            except Exception:
                log.warning(
                    "relay: prefix freeze save failed (request=%s) - rendering per request",
                    request_id,
                    exc_info=True,
                )
                _created = False
            if _created:
                _frozen_now = _candidate_prefix
                _frozen_offer = _offered_specs
                _prefix_sha = _candidate_sha
                _prefix_outcome = "frozen-created"
                _metrics.observe_prefix_freeze("created")
            else:
                # Either a first-turn race was lost (another replica froze the
                # scope first) or the save failed. Adopt the stored row when
                # there is one; otherwise fail open on this turn's own render.
                _winner: dict[str, Any] | None = None
                try:
                    _winner = await prefix_freeze_store.load(key_id, thread_id)
                except Exception:
                    _winner = None
                if _winner is not None:
                    _frozen = _winner
                    _frozen_now = str(_winner.get("prefix_text") or "")
                    _prefix_sha = str(_winner.get("prefix_sha256") or _prefix_digest(_frozen_now))
                    _pb_ids = [str(x) for x in (_winner.get("playbook_ids") or [])]
                    _offer_promoted = {str(_s) for _s in (_winner.get("promoted") or [])}
                    _wmeta_raw = _winner.get("meta")
                    _wmeta: dict[str, Any] = _wmeta_raw if isinstance(_wmeta_raw, dict) else {}
                    _wraw = _wmeta.get("offered_tools")
                    _frozen_offer = (
                        _wraw if isinstance(_wraw, list) and all(isinstance(t, dict) for t in _wraw) else None
                    )
                    _offered_specs = []
                    _offered_names = []
                    _prefix_outcome = "frozen-race"
                    _metrics.observe_prefix_freeze("hit")
                else:
                    _frozen_now = _candidate_prefix
                    _frozen_offer = _offered_specs
                    _prefix_sha = _candidate_sha
                    _prefix_outcome = "frozen-save-failed"
                    _metrics.observe_prefix_freeze("error")
            if not _offered_specs:
                _offered_specs = _gw_tools_now()
                _offered_names = _offered_names_of(_offered_specs)
                _offered_sha = _offered_digest(_offered_specs)
    else:
        _prefix_sha = _prefix_digest(_prefix_now())
        _offered_specs = _gw_tools_now()
        _offered_names = _offered_names_of(_offered_specs)
        _offered_sha = _offered_digest(_offered_specs)
    # Publish the rendered ids for the EVIDENCE loop (exactly what the model
    # saw, frozen or freshly rendered).
    if playbook_ids_out is not None and _pb_ids:
        playbook_ids_out.extend(_pb_ids)
    if telemetry_out is not None:
        telemetry_out["prefix_sha256"] = _prefix_sha
        telemetry_out["prefix_frozen"] = _prefix_outcome in ("frozen-hit", "frozen-race")
        telemetry_out["prefix_outcome"] = _prefix_outcome
        telemetry_out["offered_tools_sha256"] = _offered_sha
        telemetry_out["offered_tool_count"] = len(_offered_names)

    # Per-turn baseline (2026-09-25): a handback continuation resumes the
    # TURN's budget (not its request-scoped state — traces, retries stay per
    # request); a fresh user turn arrives with iterations_prior=0 (the
    # routes layer decides — canonical.py owns the turn-boundary shape
    # check). tool_relay_max_iterations bounds one turn's relay work.
    iteration = max(0, int(iterations_prior or 0))
    relay_start = started if started is not None else time.monotonic()
    spent_prompt = 0
    spent_completion = 0
    # the LAST upstream usage dict (verbatim) — re-emitted as the OpenAI
    # standard usage chunk when the client asked for it
    # (stream_options.include_usage). The relay path used to flatten usage
    # into the pcai model_usage event only, starving OpenAI-compatible
    # clients (DSH's context meter) of the detail they consume natively.
    last_usage: dict | None = None
    # Per-TURN retry budget for bounded model calls that expired on timeout
    # (tool_relay_call_retries; 0 = today's behavior byte-for-byte). Spans
    # EVERY iteration of the loop below — worst case stays bounded — and each
    # retry is paid out of the REMAINING wall clock (never new budget), so
    # the ingress clean-close guarantee still holds.
    total_retries = max(0, int(settings.tool_relay_call_retries))
    retries_left = total_retries
    # Zero-completion insurance (review §4c): ONE retry per REQUEST for a
    # final answer that produced no content at all. Default-off flag; the
    # consumption is per-request so a flaky upstream can never multiply the
    # spend by more than one extra call per turn.
    zero_retry_used = False

    # Offered tools of the LAST attempted model call (single-slot cell so
    # the capture hook can record the exact tools array that went upstream
    # without threading it through every generator hop; written at ATTEMPT
    # START by the retry loop / wrap-up path, read at attempt END by the
    # settle path — same coroutine, so the slot is always current).
    _last_offered_tools: list[list[dict] | None] = [None]

    # OTLP trace linkage: (trace_id, span_id) of the most recent model-call
    # span. Single-slot cell, same convention as _last_offered_tools above.
    # Empty until a call settles — a tool span then starts its own trace
    # rather than nesting, which is degraded but never wrong.
    _last_span_ids: list[tuple[str, str]] = []

    # Per-TURN agent-trace rows (P2-12, audit 2026-12-21). _trace_step USED to
    # await traces.record(...) per model call and per tool step — 10-40
    # single-row INSERT round trips on every relayed turn. The rows are now
    # ACCUMULATED here in emission order and flushed in ONE traces.record_many
    # batch by _flush_trace_rows in the relay_stream finally (every exit path).
    _trace_rows: list[dict[str, Any]] = []

    async def _trace_step(
        step_iteration: int,
        phase: str,
        server: str = "",
        tool: str = "",
        ms: int | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        status: str = "ok",
        cached_tokens: int = 0,
        tool_args: Any = None,
        tool_result: Any = None,
    ) -> None:
        """Queue ONE relay step's agent-trace row (P2-12: batched at turn end).

        Traces key on key_id (NOT NULL in the schema), so keyless runs —
        the unit-test path — write nothing: the same gate the settle
        contract uses. Rows are appended in emission order (the order they
        would have been written in) and flushed by ONE traces.record_many
        call in the finally at the bottom of relay_stream; traces.record_many
        swallows its own failures, so a trace fault never fails the turn.
        """
        if key_id is None:
            return
        _trace_rows.append(
            {
                "request_id": request_id,
                "key_id": key_id,
                "user_id": user_id,
                "model": model,
                "iteration": step_iteration,
                "phase": phase,
                "server": server,
                "tool": tool,
                "ms": ms,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "status": status,
                "thread_id": thread_id,
                "cached_tokens": cached_tokens,
                "tool_args": tool_args,
                "tool_result": tool_result,
            }
        )

    def _emit_tool_span(
        server: str,
        tool: str,
        ms: int | None,
        status: str,
        *,
        iteration: int | None = None,
        args: Any = None,
        reason: str | None = None,
    ) -> None:
        """OTLP span for ONE executed tool call. Metadata only, never raises.

        Named '<server>__<tool>' so a backend reads the tool the model actually
        asked for. Arguments and results are deliberately NOT exported — both
        can carry user data, and the gateway already stores a bounded preview
        in its own effective_prompts/agent_traces tables for that need.

        Nests under the model call that requested it via parentSpanId when that
        span was sampled (trace_id+parent_span_id); otherwise it starts its own
        trace. No-op when tracing is off — start_span returns the shared Noop.
        """
        elapsed = ms or 0
        # Key contract lives in core/tool_span.py so the /mcp surface cannot
        # drift from the relay surface (see that module's docstring).
        attrs = tool_span.tool_span_attrs(
            server=server,
            tool=tool,
            status=status,
            ms=elapsed,
            user_id=user_id,
            key_name=key_name,
            session_id=thread_id,
            request_id=request_id,
            iteration=iteration,
            args=args,
            reason=reason,
        )
        linked = _last_span_ids[0] if _last_span_ids else None
        tracing.start_span(
            f"{server}{TOOLSEP}{tool}",
            attrs,
            trace_id=linked[0] if linked else None,
            parent_span_id=linked[1] if linked else None,
            start_ns=time.time_ns() - elapsed * 1_000_000,
        ).end()

    async def _capture_prompt(
        msgs: list[dict],
        tools_arg: list[dict] | None,
        attempt: int,
    ) -> None:
        """Effective-prompt capture (ROADMAP §7 phase 2 wave C): persist what
        THIS model call will actually see. Andrew's transparency requirement —
        with the reasoning strip + canonical reconciliation + context trim in
        the path, "the conversation the user reads is not the conversation the
        model received"; this freezes the received side per call.

        STRICTLY OBSERVATIONAL + fail-safe: effective.record swallows every
        failure; a broken capture is a silent gap in the admin view, never a
        relay-turn effect. Called AFTER the upstream stream closes (from the
        settle path) — capture can never delay or gate the wire. `attempt`
        distinguishes a bounded-call timeout retry from its first try; every
        real call (iterations, retries, the wrap-up pass) gets a row."""
        if key_id is None:
            return  # keyless unit-test runs: same gate the settle contract uses
        await effective.record(
            key_id,
            thread_id,
            request_id,
            iteration,
            attempt,
            model,
            msgs,
            tools_arg,
        )

    async def _settle_model_call(
        msgs: list[dict],
        usage: dict | None,
        call_started: float,
        model_error: bool,
        call_iteration: int = 0,
        call_attempt: int = 1,
    ) -> tuple[int, int]:
        """Settle ONE model call per the documented contract; returns the
        token counts recorded. Also writes the step's agent-trace row
        (phase='chat', status matching the settle) — best-effort.

        The AGENT PROMPT is applied to the message list HERE for the same reason
        _bounded_call applies it to the wire: the estimate fallback and the
        effective-prompt capture must describe the request that was actually
        sent, not the client list without the gateway own prefix.
        """
        msgs = _model_msgs(msgs)
        u = usage or {}
        prompt = int(u.get("prompt_tokens") or 0)
        completion = int(u.get("completion_tokens") or 0)
        if usage is None:
            # upstream did not report usage — fall back to the estimate
            # Per-model max_tokens ceiling: the WIRE body is built by the
            # routes layer's stream_once (the relay never assembles an
            # upstream request itself), so the authoritative clamp lives
            # there — re-evaluated per call with that call's endpoint model.
            # THIS clamp keeps the estimate fallback consistent with what the
            # upstream was actually allowed: `model` is read at call time and
            # the mid-loop failover above rebinds it to the fallback's name,
            # so each iteration estimates against ITS OWN serving model.
            # Computed only in the fallback branch — the common path (upstream
            # reported usage) must not pay for it.
            if estimate is not None:
                prompt = estimate(msgs)
            else:
                capped = clamp_max_tokens({"max_tokens": max_tokens}, model, settings.max_tokens_ceiling)
                prompt = _estimate_relay_tokens(msgs, capped.get("max_tokens"))
        if model_error:
            completion = 0  # a failed call completes nothing
        latency = int((time.monotonic() - call_started) * 1000)
        status = "error" if model_error else "ok"
        if key_id is not None:
            # failed upstream calls still settle (status "error", prompt
            # estimate) — same shape the plain-stream path uses for errors
            # billing_fraction is read at the settle moment: a mid-loop
            # off-peak flip is honored per iteration (1.0 when off — zero
            # behavior change with the feature disabled)
            await settle(
                key_id,
                model,
                "chat",
                prompt,
                completion,
                status,
                latency,
                request_id,
                cached_tokens=_cached_tokens(usage),
                billing_fraction=offpeak.effective_for(model, key_fraction),
                # CV wave-1 P1: fold THIS model call's own settled spend into
                # the turn's budget memo immediately (the memo lives in the
                # enclosing relay_stream scope, assigned before the loop; this
                # closure resolves it at call time). Without it the cached
                # spent stayed frozen for <=_MEMO_TTL_S and a far-from-limit
                # hit could admit past a cap the DB path would refuse.
                memo=_budget_memo,
            )
            # agent trace: one row per model iteration (additive, best-effort)
            await _trace_step(
                call_iteration,
                "chat",
                ms=latency,
                prompt_tokens=prompt,
                completion_tokens=completion,
                status=status,
                cached_tokens=_cached_tokens(usage),
            )
            # effective-prompt capture (additive, best-effort, strictly AFTER
            # the upstream call completed — observation never blocks the wire)
            await _capture_prompt(msgs, _last_offered_tools[0], call_attempt)
        # --- OTLP: one generation span per relay model call -------------------
        # This is the ONLY point every relay iteration passes through, and it
        # already holds the model, the observed usage and the latency — so an
        # agent turn that calls the model five times yields five spans here,
        # instead of the one-per-request shape the plain paths produce.
        # Without this the tool-relay path emitted NOTHING: agent traffic (the
        # bulk of it) never reached a backend, which read as "tracing is broken"
        # while the HTTP middleware span was the only thing arriving.
        # Metadata only — model, token counts, latency, status. Never the
        # prompt or the completion. No-op when tracing is off (the default).
        _span_attrs: dict[str, Any] = {
            "langfuse.observation.type": "generation",
            "langfuse.trace.name": "chat",
            "langfuse.observation.model.name": model,
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": model,
            "gen_ai.usage.input_tokens": prompt,
            "gen_ai.usage.output_tokens": completion,
            "gen_ai.response.id": request_id,
            "duration_ms": latency,
        }
        # Pseudonymous ledger owner (a UUID, not a name or email); omitted when
        # unknown so no blank user rows are created.
        if user_id:
            _span_attrs["user.id"] = str(user_id)
        # Conversation grouping. thread_id is the gateway's OWN fingerprint of
        # the message history (canonical.thread_key), so every turn of one
        # conversation groups into the same Langfuse session — no client change
        # needed. This matters because clients do NOT send X-PCAI-Session: a
        # month of traffic produced 5 pins, all stale, none in the last hour.
        # Omitted when absent so no empty sessions are created.
        if thread_id:
            _span_attrs["langfuse.session.id"] = str(thread_id)
        _chat_span = tracing.start_span(
            "chat",
            _span_attrs,
            start_ns=time.time_ns() - latency * 1_000_000,
        )
        _chat_span.end()
        # Publish the ids so a tool span that follows can nest under THIS call
        # (parentSpanId). getattr: a disabled/unsampled span is a NoopSpan and
        # carries no ids, so the cell simply stays empty.
        _tid = getattr(_chat_span, "trace_id", "")
        _sid = getattr(_chat_span, "span_id", "")
        if _tid and _sid:
            _last_span_ids[:] = [(_tid, _sid)]
        if iterations_out is not None:
            # C-8: publish the completed-call count at the ONE point every
            # model call passes through, so EVERY terminal (plain finish,
            # handback, guard abort, client disconnect) reports the depth it
            # reached. call_iteration is 0-based, so +1 is the count.
            iterations_out[:] = [max(iterations_out[0] if iterations_out else 0, call_iteration + 1)]
        return prompt, completion

    async def _bounded_call(msgs: list[dict], tools_arg: list[dict] | None, budget_s: float):
        """ONE model call, bounded: SSE keepalives every 15s while it runs,
        hard TimeoutError when `budget_s` elapses.

        WHY: a queued/wedged upstream previously parked the relay for the full
        600s upstream timeout per call — the wall-clock guard only evaluates
        BETWEEN calls, so it cannot preempt a stuck one, and the silent
        stretch let proxy/ingress idle timers kill the client stream (the
        "relay model appears to hang" incident). The keepalive is an SSE
        comment line (`: keepalive`) — ignored by every conforming parser.
        The budget keeps the WHOLE relay inside the ingress timeout (istio
        VS: 600s) even in the worst case.
        """
        budget_s = max(1.0, min(budget_s, settings.upstream_timeout_s))
        call_deadline = time.monotonic() + budget_s
        # THE one place a model call is assembled: the agent prompt (if any) is
        # prepended HERE, so what goes upstream and what the capture records are
        # the same list by construction.
        ait = stream_once(_model_msgs(msgs), tools_arg).__aiter__()
        pending = asyncio.ensure_future(anext(ait))
        try:
            while True:
                now = time.monotonic()
                slice_s = min(call_deadline, now + KEEPALIVE_S) - now
                if slice_s <= 0:
                    raise TimeoutError(f"model call exceeded its {budget_s:.0f}s budget")
                done, _ = await asyncio.wait({pending}, timeout=slice_s)
                if pending not in done:
                    yield ("heartbeat", None)
                    continue
                try:
                    ev = pending.result()
                except StopAsyncIteration:
                    return
                pending = asyncio.ensure_future(anext(ait))
                yield ev
        finally:
            # Reap the pending __anext__: cancel it so the underlying stream
            # generator unwinds (its finally acloses the httpx2 response).
            # The CancelledError surfacing here is the CHILD task's — ours
            # (client disconnect) was raised at the asyncio.wait line and
            # keeps propagating after this finally.
            if not pending.done():
                pending.cancel()
            try:
                await pending
            except (asyncio.CancelledError, Exception):
                pass

    async def _next_failover() -> tuple[str, Any, list[bytes]] | None:
        """Pop the next USABLE fallback candidate: (model, stream factory) plus
        the user-visible marker chunks for the handoff, or None when the list
        is exhausted.

        Shared by BOTH mid-relay failover triggers: budget exhaustion BEFORE a
        call and an upstream transport failure ON a call (see the catch in the
        model-call loop below). Eligibility keeps the fail-closed rule: a
        candidate whose budget check RAISES is skipped (log + next), never
        served — a DB incident must not become a spending window.
        """
        markers: list[bytes] = []
        # Keyless runs (unit tests) have no budget identity to gate on — the
        # fail-closed rule leaves no eligible candidate to serve, so the walk
        # ends before the loop (check_budgets requires a real UUID).
        if key_id is None:
            return None
        while fallbacks:
            fb_model, fb_stream = fallbacks.pop(0)
            try:
                # P2-13: share the turn's budget memo (a failover candidate's
                # budget row is reused by the main gate that follows).
                fb_gate = await check_budgets(key_id, fb_model, 0, memo=_budget_memo)
            except Exception:
                log.exception("relay: failover budget check failed for %s — skipping candidate", fb_model)
                markers.append(_reasoning_delta(f"\n[relay] {fb_model} unavailable — trying next\n"))
                continue
            if fb_gate.ok:
                # Near-transparent handoff: ONE compact mention that the switch
                # happened. The why (which model failed, which gate reason)
                # lives in the audit trail — the error settle row + the trace
                # card — not in the user's reading flow.
                markers.append(_reasoning_delta(f"\n[relay] failing over to {fb_model}\n"))
                return fb_model, fb_stream, markers
            markers.append(_reasoning_delta(f"\n[relay] {fb_model} unavailable — trying next\n"))
        return None

    def _pcai(payload: dict[str, Any]) -> bytes:
        """pcai progress/telemetry event. SUPPRESSED ENTIRELY when
        stream_pcai_events is off (RFC-PER-KEY-STREAM-EVENTS): a
        {"pcai": …} payload on a data: line carries neither `choices` nor
        `error` — the entire OpenAI streaming chunk contract — so
        strict-validating clients (opencode, clearwing) abort the stream on
        the FIRST such line. Everything a compliant client needs already
        arrives via spec-clean channels: reasoning deltas
        (reasoning_content), usage (the standard include_usage chunk),
        errors ({"error": …} envelope), termination ([DONE]). Single gate:
        every emitter below routes through this helper so the OFF mode is
        provably clean (a missed site would leak a non-spec line).
        Keepalives are SSE comments (`: …`) — spec-clean for everyone — and
        intentionally bypass this gate."""
        if not stream_pcai_events:
            return b""
        return sse_event(payload)

    def _reasoning_delta(text: str) -> bytes:
        """Native reasoning_content delta: OpenAI-compatible clients render
        this live — dual emission with the pcai event keeps the console rich
        and the user's UI honest about what the loop is doing. SUPPRESSED
        entirely when stream_thinking is off (harness opt-out): clients that
        re-append reasoning blocks per agent-loop cycle turn this stream
        into unbounded UI/session growth — the pcai events carry everything
        they need functionally."""
        if not stream_thinking:
            return b""
        return sse_event(
            {
                "id": request_id,
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [{"index": 0, "delta": {"reasoning_content": text}}],
            }
        )

    def _tc_delta(tc: dict, idx: int, final_name: str | None = None) -> bytes:
        """One assembled tool_call as a complete delta fragment. Clients
        reassemble fragments by index; a single full fragment assembles
        trivially (and vLLM-style assemblers accept it). `final_name`
        overrides the name for twin-rewritten handbacks (cloud name -> the
        client's own name)."""
        fn = tc.get("function", {})
        return sse_event(
            {
                "id": request_id,
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": idx,
                                    "id": tc.get("id", ""),
                                    "type": "function",
                                    "function": {
                                        "name": final_name or fn.get("name", ""),
                                        "arguments": fn.get("arguments", ""),
                                    },
                                }
                            ]
                        },
                    }
                ],
            }
        )

    def _rendered_delta(tc: dict, idx: int) -> bytes:
        """Stamped inert tool-call delta (Wave R1): the SAME wire shape as a
        handback delta plus the top-level `pcai.relay: true` stamp. The
        stamp is the contract — a rendering client shows this call as a
        completed display-only card (the relay owns execution) and NEVER
        executes it; the off-base index (render_index_base, default 1000)
        keeps a stamp-blind client from merging it with handback deltas.
        Only reachable when render_deltas is on, which the routes layer
        gates on settings AND the client's X-PCAI-Relay-Deltas: 1."""
        fn = tc.get("function", {})
        chunk: dict[str, Any] = {
            "id": request_id,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": render_index_base + idx,
                                "id": tc.get("id", ""),
                                "type": "function",
                                "function": {
                                    "name": fn.get("name", ""),
                                    "arguments": fn.get("arguments", ""),
                                },
                            }
                        ]
                    },
                }
            ],
            "pcai": {"relay": True},
        }
        return sse_event(chunk)

    def _trace_call(
        server: str,
        tool: str,
        args: dict | str,
        status: str,
        ms: int | None = None,
        content: Any = None,
    ) -> str:
        """One tombstone line for the reasoning stream. Prefixed exactly
        `[tool] {server}__{tool} →` (tests and humans pattern-match that);
        the enriched form adds the (collapsed) arguments and, on completion,
        a bounded result preview, so the line is self-sufficient for clients
        that never parse the pcai events. Preview/args bounds mirror the
        mcp_summaries discipline (model-facing caps, not display caps).

        RELAY-3 (audit 2026-12-15): the reasoning delta is itself a copy of the
        tool result/args that a client may re-render or re-append — the raw
        flagged text must not ride it while the role=tool body is withheld.
        Both previews are screened through the SAME tool-result screen with
        the same modes (block -> withheld placeholder; annotate -> header +
        preview; clean/warn/off -> byte-identical to the pre-fix tombstone).
        The cap/truncation of each preview is unchanged."""
        line = f"\n[tool] {server}__{tool}"
        if args:
            if isinstance(args, str):
                args_s = args
                args_body = args
            else:
                try:
                    args_s = json.dumps(args, default=str)
                except (TypeError, ValueError):
                    args_s = str(args)
                try:
                    args_body = _compressible_text(args)[1]
                except Exception:
                    args_body = args_s
            if len(args_s) > 200:
                args_s = args_s[:200] + "…"
            screened_args = _screen_preview(args_s, server=server, tool=tool, body=args_body)
            if screened_args == args_s:
                line += f"({args_s})"
            elif "\n" in screened_args:
                # annotate: header line + body — keep the header whole and the
                # body collapsed onto the same parenthetical line
                _head, _, _rest = screened_args.partition("\n")
                line += f"({_head} {' '.join(_rest.split())})"
            else:
                # block: the single-line withheld placeholder replaces the args
                line += f"({screened_args})"
        if status in ("ok", "error"):
            line += f" → {status} ({ms}ms)"
        elif status == "denied":
            line += " → denied by ACL"
        elif status == "invalid arguments":
            line += " → invalid arguments JSON"
        else:
            line += f" → {status}"
        if content is not None:
            preview, body = _preview_and_body(content, 300)
            if preview:
                screened = _screen_preview(preview, server=server, tool=tool, body=body)
                if screened == preview:
                    flat = " ".join(preview.split())
                    line += f"\n  ↳ {flat}"
                elif "\n" in screened:
                    _head, _, _rest = screened.partition("\n")
                    line += f"\n  ↳ {_head}\n  ↳ {' '.join(_rest.split())}"
                else:
                    line += f"\n  ↳ {' '.join(screened.split())}"
        return line + "\n"

    def _reasoning_trace(
        server: str,
        tool: str,
        args: dict | str,
        status: str,
        ms: int | None = None,
        content: Any = None,
    ) -> bytes:
        """The reasoning-channel tombstone for one tool outcome — or b"" when
        the client is rendering the stamped inert deltas (render_deltas). A
        delta-rendering client already shows the call as a native tool-call
        card joined to the tool_call/tool_error pcai event's (uncapped-args,
        ≤4000-char preview) payload, so the text tombstone is redundant
        duplication — and worse, it streams tool information INTO the next
        reasoning block, welding the tool section to the following cycle's
        thinking instead of letting the cycle boundary close the panel
        (the DSH 2026-10-02 stale-panel report). Clients without the deltas
        keep today's tombstone bytes: there it is the only visible view of
        the call."""
        if render_deltas:
            return b""
        return _reasoning_delta(_trace_call(server, tool, args, status, ms=ms, content=content))

    if failover_note:
        yield _reasoning_delta(f"\n[relay] {failover_note}\n")

    done_state: list[dict] | None = None

    # Monotone wire-index cursor for stamped render deltas (see the emission
    # site). MUST NOT reset per iteration — the client's block map is keyed by
    # this index for the whole response.
    render_index_next = 0

    async def _flush_conversation_state(iterations_final: int) -> None:
        """Handback terminals ONLY: persist the awaiting-client
        state — the conversation UP TO AND INCLUDING the assistant
        tool_calls message (plus any in-loop-executed results on a mixed
        batch) — together with this turn's iteration counter. This
        is exactly what the result-only continuation reads back: the
        client answers with X-PCAI-Continue + ONLY the role=tool results,
        no transcript re-send. The counter is PER-TURN (the routes layer
        zeroes it on a fresh user turn — only a detected handback
        continuation resumes it). Final-answer terminals do NOT flush (the
        store keeps the reconciled incoming list — full-history clients
        keep today's byte-stable extend semantics). Failures are swallowed
        (logged): state persistence must never break the turn."""
        nonlocal done_state
        if conversation_state is None or done_state is not None or key_id is None:
            return
        # P1-6: the routes layer compares the list's PREFIX against the
        # relay_projection it built from the RAW incoming messages (and slices
        # the awaiting-client tail off at its length). Screening may have
        # replaced an injected role=tool message with a refusal copy, so hand
        # the unscreened input prefix back for that equality check; only the
        # appended tail is read from the final list.
        final_for_state = [*relay_input, *relay_msgs[len(relay_input) :]]
        done_state = list(final_for_state)
        try:
            await conversation_state(_thread_key(relay_msgs, key_id) or "", final_for_state, int(iterations_final))
        except Exception:
            log.exception("relay: conversation-state persistence failed (turn continues)")

    async def _record_tool_refusal(
        server: str,
        tool: str,
        arguments: Any,
        *,
        outcome: str,
        detail: str = "",
    ) -> None:
        """Best-effort ledger + metric + chained-audit record for ONE in-loop
        refusal (RELAY-8, audit 2026-12-15).

        Mirrors the executor's / ACL-denial record exactly: a 0-token settle
        row under mcp:<server>:<tool>, a gateway_mcp_calls_total tick under a
        REGISTRY-BOUNDED server label (the caller/model-supplied string never
        becomes a label unless it is in this key's grant set), and one
        hash-chained mcp_call_audit row (arguments digest only). A broken
        ledger/audit must never kill the turn: every write is independently
        guarded, and write_mcp_call is best-effort by contract.
        """
        if key_id is None:
            return
        try:
            # Bounded identifiers (cross-validation): a model-chosen
            # <random>__tool name must not become an unbounded ledger endpoint.
            await settle(key_id, "*", f"mcp:{str(server)[:200]}:{str(tool)[:200]}"[:400], 0, 0, outcome, 0, request_id)
        except Exception:
            log.exception("relay: settle failed (%s %s/%s)", outcome, server, tool)
        _granted_servers = {g_server for g_server, _ in grants}
        _metrics.observe_mcp_call(
            server if server in _granted_servers else UNKNOWN_SERVER_LABEL,
            outcome if outcome in ("ok", "error", "denied") else "",
            "",
        )
        try:
            from .chain_audit import write_mcp_call

            await write_mcp_call(
                key_id=key_id,
                server=server,
                tool=tool,
                arguments=arguments,
                outcome=outcome,
                request_id=request_id,
                detail=detail,
            )
        except Exception:
            log.exception("relay: mcp_call_audit write failed (%s %s/%s)", outcome, server, tool)

    # No-op run_code calls refused IN-LOOP during this relay request (see
    # run_code_noop_reason). A bounded self-correction budget: a pure-client
    # batch spends no guard units, so without this count a placeholder loop
    # would spin until the wall-clock budget.
    noop_run_refusals = 0

    async def _flush_trace_rows() -> None:
        """Flush the turn's accumulated agent-trace rows in ONE DB round trip.

        P2-12 (audit 2026-12-21): replaces the per-step traces.record await.
        Called from the relay_stream finally, so EVERY exit flushes what it
        collected — plain finish, handback, guard/budget abort, model error,
        wrap-up, exception, or client disconnect (the caller shields the
        flush). Best-effort: traces.record_many swallows a DB fault, and the
        batch is cleared BEFORE the await so a second call cannot double-write.
        """
        if not _trace_rows:
            return
        rows = list(_trace_rows)
        _trace_rows.clear()
        try:
            await traces.record_many(rows)
        except Exception:
            log.warning("relay: agent-trace batch flush failed (%d rows) — continuing", len(rows), exc_info=True)

    # Per-turn budget memo (P2-13): one dict shared by BOTH check_budgets call
    # sites below (the failover candidate gate and the main iteration gate), so
    # iterations far from every limit reuse the evaluated rows instead of
    # re-probing the ledger. Empty on every turn; behaviour is unchanged when
    # the memo cannot help or budgets treats it as a miss.
    _budget_memo: dict[str, Any] = {}

    try:
        while True:
            # --- mid-loop budget check: exhaustion stops the loop CLEANLY ---
            # (the pre-loop gate in routes_proxy saw only the original body's
            # estimate; iterations 2..N are new model calls that must re-gate)
            # Audit fix (fail CLOSED on gate error): a swallowed exception here
            # let a key spend unbounded tokens during a Postgres incident — the
            # gate exists precisely for iterations 2..N. Admission already
            # happened, so failing closed merely ENDS THE TURN (the same clean
            # guard-event close as exhaustion); never a client-visible crash.
            if key_id is not None and iteration > 0:
                try:
                    # P2-13: the per-turn memo caches budget rows far from
                    # every limit; near-limit rows / a stale memo still run
                    # the full gate (memo=None would be byte-identical today).
                    gate = await check_budgets(key_id, model, 0, memo=_budget_memo)
                except Exception as exc:
                    log.exception("relay: mid-loop budget check failed — ending the turn (fail closed)")
                    gate = None
                    gate_error = str(exc) or type(exc).__name__
                else:
                    gate_error = ""
                if gate is None or not gate.ok:
                    latency = int((time.monotonic() - relay_start) * 1000)
                    await settle(
                        key_id,
                        model,
                        "chat",
                        spent_prompt,
                        spent_completion,
                        "budget_exceeded",
                        latency,
                        request_id,
                        billing_fraction=offpeak.effective_for(model, key_fraction),
                    )
                    # trace mirrors the marker settle (status budget_exceeded)
                    await _trace_step(
                        iteration,
                        "chat",
                        ms=latency,
                        prompt_tokens=spent_prompt,
                        completion_tokens=spent_completion,
                        status="budget_exceeded",
                    )
                    # MID-RELAY FAILOVER: walk the fallback chain before ending
                    # the turn answerless — the harness conversation must survive
                    # a mid-task budget exhaustion. The first fallback whose
                    # budget still has headroom takes over the remaining loop
                    # (settles + traces stamp ITS name from here on).
                    # Failover eligibility keeps the fail-closed rule: a candidate
                    # whose check RAISES is skipped (log + next), not served —
                    # a DB incident must not become a spending window.
                    picked = await _next_failover()
                    if picked is None:
                        detail = (
                            f"budget check unavailable mid-relay ({gate_error}); turn ended fail-closed"
                            if gate is None
                            else f"budget exceeded mid-relay: {gate.reason}"
                        )
                        yield _pcai({"pcai": {"event": "guard", "detail": detail}})
                        yield b"data: [DONE]\n\n"
                        return
                    for marker in picked[2]:
                        yield marker
                    model, stream_once = picked[0], picked[1]
                    # switched: the loop continues on the fallback model — the next
                    # iteration's budget check gates the NEW model, and every
                    # settle/trace from here stamps its name

            # ONE bounded model call, with the per-turn TIMEOUT retry: the loop
            # body runs once for the plain call; a bounded-call timeout with
            # per-turn retries left AND enough remaining wall clock re-runs it
            # (`continue`) — everything else `break`s into the code below exactly
            # as a no-retry run would. Keepalive, settle and the model_usage
            # event run PER ATTEMPT, so the timed-out attempt keeps today's error
            # settle and every retry settles as the model call it really was.
            # `attempt` labels this real upstream call (1 = first try, 2.. = the
            # bounded-call timeout retries) — recomputed at the TOP of the inner
            # loop so a `continue` retry advances it; capture context: this
            # attempt's exact offered tools (see the cell comment above).
            _last_offered_tools[0] = _tools_now() or None
            while True:
                attempt = total_retries - retries_left + 1
                reasoning_acc: list[str] = []
                content_acc: list[str] = []
                tool_calls: list[dict] = []
                usage = None
                model_error = False
                call_started = time.monotonic()
                if telemetry_out is not None:
                    telemetry_out.setdefault("first_call_monotonic", call_started)
                call_timed_out = ""
                call_failed = ""
                settled = False

                async def _settle_this_call() -> tuple[int, int]:
                    """Settle the in-flight model call EXACTLY ONCE per attempt.

                    Cancellation-safe (audit fix, the _relay_sse lesson ported to
                    the relay loop): a mid-relay client disconnect CANCELS this
                    generator, and a plain await after the cancel point would
                    raise before the ledger row is written — under-counting
                    budgets by exactly the biggest prefills. The settle therefore
                    runs in the finally below inside a SHIELDED scope: it
                    completes even under the delivered cancellation; the pending
                    CancelledError is re-raised at scope exit (the abort itself
                    is preserved).
                    """
                    nonlocal settled
                    prompt, completion = await _settle_model_call(
                        relay_msgs, usage, call_started, model_error or bool(call_timed_out), iteration, attempt
                    )
                    settled = True
                    return prompt, completion

                try:
                    async for kind, payload in _bounded_call(
                        relay_msgs, _tools_now() or None, guard.deadline - time.monotonic()
                    ):
                        if kind == "heartbeat":
                            yield b": keepalive\n\n"
                        elif kind == "reasoning":
                            if telemetry_out is not None and "first_token_monotonic" not in telemetry_out:
                                telemetry_out["first_token_monotonic"] = time.monotonic()
                            reasoning_acc.append(payload)
                            yield _pcai({"pcai": {"event": "thinking", "iteration": iteration, "text": payload}})
                            yield _reasoning_delta(payload)
                        elif kind == "content":
                            if telemetry_out is not None and "first_token_monotonic" not in telemetry_out:
                                telemetry_out["first_token_monotonic"] = time.monotonic()
                            content_acc.append(payload)
                            # STREAM LIVE: the client reads as the model writes. These
                            # pieces are between-tool narration on intermediate
                            # iterations and THE ANSWER on the final one — the native
                            # agentic shape (text, tool block, text...). The old
                            # buffer-everything design emitted the final answer as one
                            # post-generation blob ("arrives all at once").
                            yield sse_event(
                                {
                                    "id": request_id,
                                    "object": "chat.completion.chunk",
                                    "model": model,
                                    "choices": [{"index": 0, "delta": {"content": payload}}],
                                }
                            )
                        elif kind == "usage":
                            usage = payload
                            last_usage = payload
                        elif kind == "tool_calls":
                            tool_calls = payload
                        elif kind == "error":
                            # upstream 4xx/5xx surfaced by the routes-layer stream_once
                            model_error = True
                except TimeoutError as exc:
                    call_timed_out = str(exc) or "model call budget exceeded"
                except httpx2.HTTPError as exc:
                    # Upstream TRANSPORT failure (ConnectError / DNS / TLS / a
                    # connection reset between chunks — same class _stream_chat
                    # fails over on). Pre-fix this escaped relay_stream and killed
                    # the client's SSE stream mid-flight: the harness saw a
                    # truncated stream (TRANSPORT), burned its retry budget on the
                    # SAME dead model, and the gateway never tripped the breaker
                    # (report() lives in the routes-layer paths only). Recorded as
                    # a failed attempt (the settle below stamps status=error); the
                    # post-call block decides failover vs a clean close.
                    call_failed = f"{type(exc).__name__}: {exc}".strip() or "upstream call failed"
                    model_error = True
                    # The failure surfaced through _bounded_call's pending
                    # __anext__ task. Double retrieval is already safe WITHOUT any
                    # re-raise here: the task is re-awaited only by _bounded_call's
                    # finally, whose reaper suppresses every Exception it surfaces,
                    # so this arm sees the failure exactly once. (An earlier
                    # revision "consumed and re-raised a fresh instance" via
                    # type(exc)(str(exc)) — that was DEAD CODE: nothing below
                    # re-raises `exc`, and for HTTPStatusError the rebuild itself
                    # raised TypeError INSIDE this arm, where the sibling excepts
                    # cannot catch it. Deleted, audit w6 xval.)
                finally:
                    # Settle in finally (the _relay_sse discipline, audit fix):
                    # the happy path settles here too — the code after the
                    # try/finally just reads the recorded pair. On mid-relay
                    # client disconnect this generator is CANCELLED; a plain
                    # await after the cancel point would skip the ledger row
                    # (under-counting budgets by the biggest prefills). The
                    # settle therefore runs inside a SHIELDED scope: it completes
                    # even under the delivered cancellation, and the pending
                    # CancelledError resumes at scope exit (the abort itself is
                    # preserved). `attempt_prompt/attempt_completion` carry the
                    # per-attempt pair to the code below; the spent_* totals
                    # accumulate inside the scope.
                    attempt_prompt = 0
                    attempt_completion = 0
                    with anyio.CancelScope(shield=True):
                        if not settled:
                            attempt_prompt, attempt_completion = await _settle_this_call()
                            spent_prompt += attempt_prompt
                            spent_completion += attempt_completion
                prompt, completion = attempt_prompt, attempt_completion
                # Cache-reuse telemetry is USAGE-BASED ONLY: a call whose upstream
                # omitted the usage object must not read as "zero cached" (a false
                # miss). The estimate fallback still settles the ledger; usage_seen
                # lets the caller skip the cache observation and say so in the
                # access line (usage_calls=N).
                if telemetry_out is not None and isinstance(usage, dict):
                    telemetry_out["usage_seen"] = int(telemetry_out.get("usage_seen", 0)) + 1
                    _up_raw = usage.get("prompt_tokens")
                    try:
                        _up = int(_up_raw) if _up_raw is not None else 0
                    except (TypeError, ValueError):
                        _up = 0
                    telemetry_out["prompt_tokens"] = int(telemetry_out.get("prompt_tokens", 0)) + max(0, _up)
                    telemetry_out["cached_tokens"] = int(telemetry_out.get("cached_tokens", 0)) + _cached_tokens(usage)
                # model_usage event with the usage-detail passthrough: cached
                # tokens (upstream prompt-cache hits) surface next to the two
                # ints, and the full upstream usage dict rides VERBATIM when the
                # upstream reported one — the console (and any consumer) reads
                # the details instead of re-deriving them from a flattened pair.
                mu_event: dict[str, Any] = {
                    "pcai": {
                        "event": "model_usage",
                        "iteration": iteration,
                        "prompt": prompt,
                        "completion": completion,
                        "cached_tokens": _cached_tokens(usage),
                    }
                }
                if isinstance(usage, dict):
                    mu_event["pcai"]["usage"] = usage
                yield _pcai(mu_event)

                if not call_timed_out:
                    break
                # The bounded call expired (queued/wedged upstream). Retry at most
                # `tool_relay_call_retries` times PER TURN, only while the retry
                # fits inside the REMAINING wall clock (never extends it — the
                # ingress clean-close guarantee is untouched) with at least
                # TOOL_RELAY_RETRY_MIN_BUDGET_S to run in. Only the TIMEOUT class
                # retries: a call that returned an answer (even an error answer)
                # is real work, never re-rolled — duplicate GPU spend on
                # generations that actually completed server-side is why the
                # budget is bounded at all.
                remaining = guard.deadline - time.monotonic()
                retry_budget = min(remaining, settings.upstream_timeout_s)
                # NOTHING-EMITTED GATE (audit 2026-10-26, F-6). Reasoning and content
                # deltas stream LIVE during the attempt, so an attempt that produced
                # output before expiring cannot be re-run without the client seeing
                # that output twice for one logical step — the retry's premise ("the
                # upstream was queued/wedged and said nothing") only holds when the
                # accumulators are empty. The transport-failure path below already
                # gates on exactly this tuple; the timeout path did not, and
                # PCAI_LLM_TOOL_RELAY_CALL_RETRIES=1 is live in the deployment.
                # "Silent" means silent TO THE CLIENT (review E-4): reasoning that was
                # suppressed by stream_thinking never reached anyone, so it does not
                # make the attempt non-retryable.
                reasoning_seen = bool(reasoning_acc) and stream_thinking
                attempt_silent = not (content_acc or reasoning_seen or tool_calls)
                if retries_left > 0 and attempt_silent and retry_budget >= TOOL_RELAY_RETRY_MIN_BUDGET_S:
                    retries_left -= 1
                    detail = (
                        f"model call timed out — retrying "
                        f"({total_retries - retries_left} of {total_retries} retries left, "
                        f"{retry_budget:.0f}s budget)"
                    )
                    yield _pcai({"pcai": {"event": "guard", "detail": detail}})
                    yield _reasoning_delta(f"\n[relay] {detail}\n")
                    continue
                break

            if call_failed:
                # Upstream transport failure. The attempt's deltas stream LIVE, so
                # empty reasoning/content/tool accumulators mean the client saw
                # NOTHING of it — the attempt can be replaced wholesale. Walk the
                # ordering's remaining models (the same walk the budget failover
                # uses); a mid-conversation switch is already an established,
                # marked event here. With nothing emitted and nothing left to try,
                # close CLEANLY (guard event + visible error chunk + [DONE]) —
                # never let the exception kill the stream: a terminal answer lets
                # the client stop retrying a dead model.
                failed_model = model
                # SAME client-visibility predicate as the timeout gate above
                # (audit 2026-10-29, ZC-2). This branch keyed on the RAW
                # reasoning_acc, so an attempt that reasoned before the endpoint
                # died was never replaced — even when stream_thinking is OFF and
                # the client saw NONE of it (X-PCAI-Stream-Thinking: 0 is DSH's
                # live posture, so the 2026-10-06 outage protection was silently
                # disabled there). One concept, one policy: "silent" means silent
                # TO THE CLIENT on both triggers.
                if not (content_acc or (bool(reasoning_acc) and stream_thinking) or tool_calls):
                    picked = await _next_failover()
                    if picked is not None:
                        fb_model, fb_stream, markers = picked
                        for marker in markers:
                            yield marker
                        log.warning(
                            "relay: upstream failure %s on model=%s iteration=%d — failing over to %s (request_id=%s)",
                            call_failed,
                            failed_model,
                            iteration,
                            fb_model,
                            request_id,
                        )
                        model, stream_once = fb_model, fb_stream
                        continue
                detail = f"upstream call failed on {failed_model}: {call_failed}"
                log.error(
                    "relay: upstream failure %s on model=%s iteration=%d, no usable fallback (request_id=%s)",
                    call_failed,
                    failed_model,
                    iteration,
                    request_id,
                )
                yield _pcai({"pcai": {"event": "guard", "detail": detail}})
                yield _reasoning_delta(f"\n[relay] {detail}\n")
                yield sse_event(
                    {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "(model error: upstream call failed)"},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                )
                yield b"data: [DONE]\n\n"
                return

            if call_timed_out:
                # A bounded model call expired (queued/wedged upstream): close the
                # stream CLEANLY — guard event, visible error chunk, [DONE] — so
                # the client never stares at a silent dead socket and the ingress
                # timeout never has to shoot the stream down mid-flight.
                yield _pcai({"pcai": {"event": "guard", "detail": call_timed_out}})
                yield _reasoning_delta(f"\n[relay] {call_timed_out}\n")
                yield sse_event(
                    {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "(model error: relay model call timed out)"},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                )
                yield b"data: [DONE]\n\n"
                return

            if not tool_calls:
                # --- zero-completion insurance (review §4c, flag-gated) -----------
                # The FINAL answer iteration came back with NO content, no
                # tool_calls, zero completion tokens: the model burned GPU time
                # and answered nothing. ONE identical retry (never streamed mid-
                # answer — the retry happens BEFORE anything about this empty
                # answer reaches the client), BOTH attempts settled (the first
                # was real spend), shared request_id. Plain (non-relay) streams
                # are EXCLUDED at the routes layer — buffering breaks
                # transparency; here the relay owns assembly, so the retry is a
                # bounded internal re-roll of one model call.
                # The gate must key on what the CLIENT SAW, not on what the upstream
                # produced (review E-4). Reasoning is only visible to the client when
                # stream_thinking is on — with it off the deltas are suppressed
                # (_reasoning_delta returns b""), so re-rolling cannot duplicate
                # anything the user saw, and suppressing the recovery would turn a
                # recoverable empty answer into a guaranteed empty one.
                # F-8 (audit 2026-10-26): the old predicate checked only content_acc,
                # and its comment ("nothing was emitted yet for it") was false for the
                # reasoning channel whenever thinking WAS streaming. Both halves now
                # hold: no content, and no reasoning the client could have seen.
                reasoning_seen_by_client = bool(reasoning_acc) and stream_thinking
                zero_completion = (
                    settings.zero_completion_retry
                    and not zero_retry_used
                    and not content_acc
                    and not reasoning_seen_by_client
                    and usage is not None
                    and int((usage or {}).get("completion_tokens") or 0) == 0
                )
                if zero_completion:
                    zero_retry_used = True
                    log.info(
                        "relay: zero-completion answer on model=%s iteration=%d — one identical retry (request_id=%s)",
                        model,
                        iteration,
                        request_id,
                    )
                    # re-run THIS iteration's model call once; its events replace
                    # the empty answer (nothing was emitted yet for it)
                    _last_offered_tools[0] = _tools_now() or None
                    retry_started = time.monotonic()
                    retry_usage: dict | None = None
                    retry_failed = ""
                    rp = 0
                    rc = 0
                    try:
                        async for kind, payload in _bounded_call(
                            relay_msgs, _tools_now() or None, guard.deadline - time.monotonic()
                        ):
                            if kind == "heartbeat":
                                yield b": keepalive\n\n"
                            elif kind == "reasoning":
                                reasoning_acc.append(payload)
                                yield _pcai({"pcai": {"event": "thinking", "iteration": iteration, "text": payload}})
                                yield _reasoning_delta(payload)
                            elif kind == "content":
                                content_acc.append(payload)
                                yield sse_event(
                                    {
                                        "id": request_id,
                                        "object": "chat.completion.chunk",
                                        "model": model,
                                        "choices": [{"index": 0, "delta": {"content": payload}}],
                                    }
                                )
                            elif kind == "usage":
                                retry_usage = payload
                                last_usage = payload
                            elif kind == "tool_calls":
                                tool_calls = payload
                            elif kind == "error":
                                model_error = True
                    except TimeoutError as exc:
                        call_timed_out = str(exc) or "model call budget exceeded"
                    except httpx2.HTTPError as exc:
                        # TRANSPORT FAILURE ON THE RETRY (audit 2026-10-29, ZC-1).
                        # This branch had NO httpx2 handling at all: _bounded_call
                        # re-raises the pending __anext__ failure (ConnectError /
                        # DNS / TLS / a reset between chunks) and pre-fix it escaped
                        # relay_stream — the SSE died with no [DONE], no error
                        # envelope, and the retry was never settled (the exact
                        # ledger under-count the settle-in-finally fix exists to
                        # prevent). Same treatment as the main attempt loop above:
                        # record the failure, settle it as an error row below, and
                        # close the stream cleanly.
                        retry_failed = f"{type(exc).__name__}: {exc}".strip() or "upstream call failed"
                        model_error = True
                        # Double retrieval is already safe: the failed task is
                        # re-awaited only by _bounded_call's finally, whose reaper
                        # suppresses every Exception — nothing re-raises `exc`
                        # here. (The old type(exc)(str(exc)) rebuild was dead code
                        # and raised TypeError for HTTPStatusError inside this arm
                        # — deleted, audit w6 xval.)
                    except Exception as exc:  # the relay must never die on an upstream fault
                        # ANYTHING ELSE ON THE RETRY (cross-validation XV-2). The
                        # two clauses above cover the expected transport shapes, but
                        # the retry is a fresh stream parse: a malformed payload, a
                        # client-side error or a cancellation raised between chunks
                        # would still escape relay_stream, killing the SSE with no
                        # [DONE] and leaving THIS attempt unsettled (the first
                        # attempt settles in its own finally; the retry does not).
                        # Same treatment as the transport clause: record, settle
                        # below, close cleanly. The relay's contract is that a
                        # malformed upstream must never kill the turn.
                        retry_failed = f"{type(exc).__name__}: {exc}".strip() or "upstream call failed"
                        model_error = True
                    finally:
                        # settle the RETRY as its own real model call (both attempts
                        # in the ledger; the empty first attempt already settled
                        # above). RELAY-6 (audit 2026-12-15): this ran AFTER the
                        # try and only when the retry did NOT time out, so (1) a
                        # timed-out retry returned at the timeout close with NO
                        # settle row for real prefill spend, and (2) a mid-stream
                        # client disconnect (CancelledError, not caught by the
                        # excepts) skipped the settle too. Shielded finally = the
                        # exact pattern the main attempt uses above (a timeout
                        # settles as an error row; cancellation settles before the
                        # pending CancelledError resumes at scope exit).
                        with anyio.CancelScope(shield=True):
                            rp, rc = await _settle_model_call(
                                relay_msgs,
                                retry_usage,
                                retry_started,
                                model_error or bool(call_timed_out),
                                iteration,
                                attempt + 1,
                            )
                            spent_prompt += rp
                            spent_completion += rc
                    usage = retry_usage
                    if not call_timed_out:
                        mu = {
                            "pcai": {
                                "event": "model_usage",
                                "iteration": iteration,
                                "retry": "zero_completion",
                                "prompt": rp,
                                "completion": rc,
                                "cached_tokens": _cached_tokens(usage),
                            }
                        }
                        if isinstance(usage, dict):
                            mu["pcai"]["usage"] = usage
                        yield _pcai(mu)
                    else:
                        # the retry itself timed out (already settled as error in
                        # the finally above): fall through to today's timeout close
                        # (guard event + error chunk + [DONE])
                        yield _pcai({"pcai": {"event": "guard", "detail": call_timed_out}})
                        yield _reasoning_delta(f"\n[relay] {call_timed_out}\n")
                        yield sse_event(
                            {
                                "id": request_id,
                                "object": "chat.completion.chunk",
                                "model": model,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"content": "(model error: relay model call timed out)"},
                                        "finish_reason": "stop",
                                    }
                                ],
                            }
                        )
                        yield b"data: [DONE]\n\n"
                        return
                    if retry_failed:
                        # ZC-1: the retry's transport failure gets the same CLEAN
                        # close the main attempt loop's failure path gives — guard
                        # event + visible error chunk + [DONE] — never an exception
                        # escaping relay_stream (a dead socket is what made the
                        # client burn its retry budget on a dead model).
                        detail = f"upstream call failed on {model}: {retry_failed}"
                        log.error(
                            "relay: upstream failure %s on model=%s iteration=%d during the zero-completion retry (request_id=%s)",
                            retry_failed,
                            model,
                            iteration,
                            request_id,
                        )
                        yield _pcai({"pcai": {"event": "guard", "detail": detail}})
                        yield _reasoning_delta(f"\n[relay] {detail}\n")
                        yield sse_event(
                            {
                                "id": request_id,
                                "object": "chat.completion.chunk",
                                "model": model,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"content": "(model error: upstream call failed)"},
                                        "finish_reason": "stop",
                                    }
                                ],
                            }
                        )
                        yield b"data: [DONE]\n\n"
                        return
                if not tool_calls:
                    relay_msgs.append({"role": "assistant", "content": "".join(content_acc)})
                    # the answer already streamed live piece-by-piece — just close
                    yield sse_event(
                        {
                            "id": request_id,
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        }
                    )
                if include_usage and last_usage:
                    # OpenAI-standard final usage chunk (choices: []) — the
                    # non-relay proxy path already forwards the upstream's
                    # verbatim; the relay path synthesized none, starving
                    # OpenAI-compatible clients (DSH's context meter) of the
                    # per-call consumption they consume natively.
                    yield sse_event(
                        {
                            "id": request_id,
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [],
                            "usage": last_usage,
                        }
                    )
                yield b"data: [DONE]\n\n"
                return

            # REASONING CONTINUITY (2026-10-26, CUT 4a). The reasoning this iteration
            # produced was collected and then DISCARDED, so across a 32-iteration
            # turn the model saw up to 31 consecutive examples of itself emitting
            # tool calls with no thinking in front of them — an in-context
            # demonstration to stop reasoning. Feeding the block back keeps the
            # chain intact.
            #
            # BOUNDED BY CONSTRUCTION: the block is capped (reasoning_history_max_chars),
            # so the 2026-09-18 storm shape — unbounded per-cycle growth, one event
            # at 6,630 copies / ~401 KB — cannot recur: worst case is
            # 32 x cap (~63 KB at the default) for a whole turn. The cap is applied
            # to the TAIL (the most recent reasoning, which is what the next call
            # actually needs), and the cut is marked so the model can tell.
            _assistant_row: dict[str, Any] = {
                "role": "assistant",
                "content": "".join(content_acc) or None,
                "tool_calls": tool_calls,
            }
            if settings.reasoning_history_enabled:
                _reasoning_block = "".join(reasoning_acc)
                _cap = max(0, int(settings.reasoning_history_max_chars))
                if _reasoning_block and _cap:
                    if len(_reasoning_block) > _cap:
                        _reasoning_block = "…[earlier reasoning trimmed]…" + _reasoning_block[-_cap:]
                    _assistant_row["reasoning_content"] = _reasoning_block
            relay_msgs.append(_assistant_row)
            if content_acc:
                # intermediate text: per-iteration collapsible event
                yield _pcai({"pcai": {"event": "iteration", "iteration": iteration, "text": "".join(content_acc)}})

            # mixed-mode partition: harness tools belong to the CLIENT — but only
            # when the client actually OFFERED tools. Partition by offered-name
            # membership FIRST (covers "mcp__<server>__<tool>" client MCP servers,
            # which parse_tool_name would otherwise treat as gateway-shaped and
            # ACL-deny — the live relay-hijack incident), then by name shape for
            # plain client tools. With client_tools empty, a non-MCP name is a
            # model hallucination: keep the legacy in-loop error path so the
            # model self-corrects (no bogus tool_call handed to a client that
            # never asked for tools).
            def _is_client_call(tc: dict) -> bool:
                # Handback ONLY for names the client actually OFFERED. A parse-None
                # name that was never offered is a model hallucination: it goes to
                # the in-loop unknown-tool error path and self-corrects (handing a
                # bogus call to a client that never offered it would just error
                # there). client_names is empty without client_tools, so the
                # no-client-tools case routes everything to the gateway paths.
                name = tc.get("function", {}).get("name", "")
                # Wave B dispatch: `client__<tool>` calls with a dispatch executor
                # armed NEVER hand back — they execute via the reverse channel and
                # the loop continues (the wave's whole point). Parse-first so the
                # pseudo-server namespace is matched exactly, never by prefix luck.
                if client_tool_execute is not None:
                    parsed_dispatch = parse_tool_name(name)
                    if parsed_dispatch is not None and parsed_dispatch[0] == clientside.CLIENT_PSEUDO_SERVER:
                        return False
                return name in client_names

            client_calls = [tc for tc in tool_calls if _is_client_call(tc)]
            mcp_calls = [tc for tc in tool_calls if not _is_client_call(tc)]

            # NATIVE WIRE VISIBILITY: re-emit the model's tool_calls as native
            # deltas (no finish_reason — the turn's real finish_reason comes at
            # the end). WHY: when every tool executes in-cluster, an OpenAI-
            # shaped client (the harness) sees NOTHING between its request and
            # the answer — a silent gap where its whole agent loop used to be
            # visible ("I see nothing in the harness", 2026-09-18). The deltas
            # are informational: clients reassemble them for display; the relay
            # still owns execution and the turn's one true finish_reason.
            if settings.relay_stream_wire_tools:
                # Same exclusion as the stamped-render path below: the discovery
                # meta-tool is relay-internal and must never be advertised as a
                # callable tool on the wire (2026-10-28).
                for _i, _tc in enumerate(tool_calls):
                    if str(_tc.get("function", {}).get("name", "")) == tool_surface.META_TOOL:
                        continue
                    yield _tc_delta(_tc, _i)

            # Stamped inert render deltas (Wave R1): in-cluster MCP calls re-emitted
            # as `pcai.relay: true` chunks for rendering clients. Only the
            # IN-CLUSTER side — handback deltas below carry NO stamp and remain
            # executable; a client that honors the stamp treats stamped calls as
            # display-only, so double execution stays structurally impossible.
            if render_deltas:
                # INDEX SPACE IS GLOBAL, NOT PER-ITERATION (audit 2026-10-26, F-1).
                # This used to enumerate from 0 on every iteration, so iteration 2's
                # calls reused wire indexes 1000,1001,... — and the client's block
                # map (pi-ai toolCallBlocksByIndex) is keyed by that index and is
                # never cleared, so iteration 2's argument fragments were appended
                # to iteration 1's blocks: two calls fused into one card whose
                # arguments were invalid JSON, while the gateway had really executed
                # both. The counter is now monotone for the whole response; the
                # per-iteration enumeration only decides WITHIN-iteration order.
                for _tc in mcp_calls:
                    # NEVER render the DISCOVERY meta-tool (2026-10-28). Rendering
                    # it tells the client a `pcai_tools` tool exists, and the client
                    # then believes it can call it — measured live: the harness
                    # tried `tools.pcai_tools(...)` and got "not a function",
                    # burning turns on a tool that only exists inside the relay.
                    # Every other relayed call still renders (native visibility).
                    if str(_tc.get("function", {}).get("name", "")) == tool_surface.META_TOOL:
                        continue
                    yield _rendered_delta(_tc, render_index_next)
                    render_index_next += 1

            # CLIENT-side loop guard (see signature): a handback call whose exact
            # fingerprint repeats across requests gets its refusal fed to the model
            # IN-LOOP instead of another blind handback — the loop turns into a
            # self-correction signal. mcp_summaries collects these so a mixed
            # batch's handback still carries them; a pure-client batch that is
            # FULLY guarded falls through to the normal loop (no handback at all).
            mcp_summaries: list[str] = []
            # --- no-op run_code guard (2026-12-15): see run_code_noop_reason ----
            # Answer placeholder run_code handbacks IN-LOOP with a corrective
            # role=tool result so the model can emit the relay call it just
            # reasoned about; after _NOOP_RUN_CODE_MAX refusals in this relay
            # request, hand the existing guard-abort path a reason to halt the
            # turn instead of spinning (a pure-client batch spends no budget, so
            # this count is the only bound).
            noop_abort = ""
            # Loop-guarded client calls answered IN-LOOP this iteration. They are
            # excluded from mcp_calls (never handed to the executor) but charged
            # to the relay unit budget below (RELAY-7, audit 2026-12-15): a model
            # that keeps re-emitting the same loop-guarded client call must hit
            # the budget instead of spinning model calls until the wall clock.
            loop_guarded_calls: list[dict] = []
            # Tool-call ids this iteration already answered with a role=tool result
            # (a refused no-op or a loop-guarded client call). Asked-out ids must
            # not be answered twice if a later guard aborts the same batch.
            answered_ids: set[str] = set()
            if client_calls:
                remaining_client: list[dict] = []
                noop_batch: list[tuple[dict, dict, str]] = []
                for _tc in client_calls:
                    _fn = _tc.get("function", {})
                    try:
                        _args = json.loads(_fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        _args = {"_raw": _fn.get("arguments", "")}
                    _reason = run_code_noop_reason(str(_fn.get("name", "")), _args) if isinstance(_args, dict) else None
                    if _reason is None:
                        remaining_client.append(_tc)
                    else:
                        noop_batch.append((_tc, _args, _reason))
                client_calls = remaining_client
                if noop_batch:
                    if noop_run_refusals + len(noop_batch) > _NOOP_RUN_CODE_MAX:
                        noop_abort = (
                            f"loop guard: {noop_run_refusals + len(noop_batch)} no-op run_code call(s) in this turn — "
                            "each program invoked no tool, so nothing ran. Call the tool you need DIRECTLY at the top "
                            "level (gateway-relayed tools are never callable inside run_code); do not wrap relay calls "
                            "in a program."
                        )
                    else:
                        for _tc, _args, _reason in noop_batch:
                            noop_run_refusals += 1
                            answered_ids.add(str(_tc.get("id", "")))
                            relay_msgs.append({"role": "tool", "tool_call_id": _tc.get("id", ""), "content": _reason})
                            yield _pcai({"pcai": {"event": "guard", "detail": _reason}})
                            yield _reasoning_delta(f"\n[relay] {_reason}\n")
                            mcp_summaries.append(f"[tool result] run_code → {_reason}\n")
                            await _trace_step(
                                iteration,
                                "tool",
                                server="client",
                                tool="run_code",
                                status="denied",
                                tool_args=_args,
                                tool_result=_reason,
                            )
            if client_loop_guard is not None and client_calls and not noop_abort:
                still_client: list[dict] = []
                for tc in client_calls:
                    fn = tc.get("function", {})
                    try:
                        call_args = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        call_args = {"_raw": fn.get("arguments", "")}
                    reason = client_loop_guard(fn.get("name", ""), call_args)
                    if reason is None:
                        still_client.append(tc)
                        continue
                    answered_ids.add(str(tc.get("id", "")))
                    loop_guarded_calls.append(tc)
                    relay_msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": reason})
                    yield _pcai({"pcai": {"event": "guard", "detail": reason}})
                    yield _reasoning_delta(f"\n[relay] {reason}\n")
                    mcp_summaries.append(f"[tool result] {fn.get('name', '')} → {reason}\n")
                    # Payload half (A4, 2026-11-23): the refused ARGUMENTS are what a
                    # red-team set is missing — this row says the call was denied,
                    # the payload says what the model tried to do. call_args is the
                    # already-parsed dict (with the {"_raw": ...} fallback for a
                    # malformed body), reason is the refusal text fed back to it.
                    await _trace_step(
                        iteration,
                        "tool",
                        server="client",
                        tool=str(fn.get("name", "")),
                        status="denied",
                        tool_args=call_args,
                        tool_result=reason,
                    )
                client_calls = still_client

            # Pure-client batch: nothing server-side to run — handback NOW, the
            # client's own loop budget takes over (no guard needed: no relay work).
            # Handbacks TRACE as phase='tool' server='client' rows: a harness
            # running its OWN tool loop (DSH et al.) turns every request into
            # model-call + handback, and without these rows the trace card
            # degenerates to "1 step, 0 tools" — hiding what the agent actually
            # asked to do. ms stays NULL: the client executes it later, the
            # wall-clock belongs to the client.
            if client_calls and not mcp_calls and not noop_abort:
                for tc in client_calls:
                    # Payload half (A4, 2026-11-23): the model's raw argument JSON is
                    # in scope on the call dict, so a handback row can say what the
                    # client was asked to run. NO tool_result: the client executes it
                    # AFTER this turn, so no result exists at trace time — inventing
                    # one (or a placeholder) would be the lie this table must not tell.
                    _handed = str(tc.get("function", {}).get("name", ""))
                    await _trace_step(
                        iteration,
                        "tool",
                        server="client",
                        tool=_handed,
                        status="handed_back",
                        tool_args=tc.get("function", {}).get("arguments"),
                    )
                    # Span too: a handback was DB-only, so Langfuse showed the
                    # turn as "no tools". Duration 0 — the client owns the clock.
                    _emit_tool_span(
                        "client",
                        _handed,
                        None,
                        "handed_back",
                        iteration=iteration,
                        args=tc.get("function", {}).get("arguments"),
                        reason="client_tool",
                    )
                handback_event: dict[str, Any] = {
                    "pcai": {
                        "event": "handback",
                        "tools": [tc.get("function", {}).get("name", "") for tc in client_calls],
                        "iteration": iteration,
                        # Wave C session ref: the client can answer THIS handback
                        # with "result of call X" + this thread ref instead of the
                        # full transcript (the gateway owns the canonical list).
                        # Absent when the request has no fingerprint (no key or
                        # no first user message).
                        "thread": (_thread_key(relay_msgs, key_id) if key_id is not None else None),
                    }
                }
                if continuation:
                    # §7 phase 2A: this request itself ANSWERED a prior handback —
                    # label the new handback as the loop continuing.
                    handback_event["pcai"]["continuation"] = True
                if handback_out is not None:
                    # Handback terminal (see the param): this request did not finish
                    # the turn, so the routes layer must not score it.
                    handback_out.append(True)
                yield _pcai(handback_event)
                # NOTE: no reasoning delta for the handback notice — it used to
                # stream "[relay] handing back to client tools: ..." as thinking
                # text, and the harness (DSH) re-renders/re-appends the reasoning
                # block once per agent-loop cycle, amplifying one line into
                # thousands in the UI and the session store (2026-09-18 storm:
                # one stored event carried 6,630 copies). The information is
                # fully carried by the `handback` event above (rendered as tool
                # chips) and the tool-call deltas below.
                for idx, tc in enumerate(client_calls):
                    yield _tc_delta(tc, idx)
                yield sse_event(
                    {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                )
                # OpenAI-standard final usage chunk (audit 2026-10-26, F-7): the
                # relay forces include_usage=True at the routes layer precisely so
                # OpenAI-compatible clients (DSH's context meter) see per-call
                # consumption — but BOTH handback terminals used to close with
                # finish_reason + [DONE] and no usage chunk at all. DSH is a
                # handback client, so every DSH turn hit it: measured over 140 real
                # sessions, 21,693 of 21,696 relayed tool-call steps reported
                # totalTokens=0 while direct glm53-flash reported usage on all 449.
                if include_usage and last_usage:
                    yield sse_event(
                        {
                            "id": request_id,
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [],
                            "usage": last_usage,
                        }
                    )
                await _flush_conversation_state(iteration + 1)
                yield b"data: [DONE]\n\n"
                return

            guard_calls = [tc for tc in tool_calls if str(tc.get("id", "")) not in answered_ids]
            # RELAY-7 (audit 2026-12-15): charge loop-guarded client refusals to the
            # unit budget. They consumed a relay round (the model call + the refusal
            # fed back in-loop) yet were excluded from mcp_calls, so a repeating
            # loop-guarded client call spent ZERO units and the 16-unit budget never
            # fired — the spin ran until the wall clock. No-op run_code refusals
            # keep their own tighter _NOOP_RUN_CODE_MAX cap (not charged here).
            _charge_calls = [*mcp_calls, *loop_guarded_calls]
            abort = noop_abort or guard.check(iteration, guard_calls, charge_calls=_charge_calls)
            if abort:
                yield _pcai({"pcai": {"event": "guard", "detail": abort}})
                yield _reasoning_delta(f"\n[relay] {abort}\n")
                # Role hygiene (2026-09-24 live report) + protocol compliance
                # (audit finding 13): EVERY tool_call id in the aborted batch
                # gets a role=tool result — an assistant message with N
                # tool_calls followed by fewer than N role=tool messages is
                # invalid OpenAI history and strict upstreams 400 the wrap-up
                # call. The FIRST call carries the halt reason; the rest are
                # answered "halted" (the model never gets to act on them
                # anyway — the loop is over).
                #
                # BUDGET-EXHAUSTION HANDOFF (2026-10 operator request): for the
                # unit budget specifically, the wrap-up instruction tells the
                # model to report progress and ASK THE USER whether to
                # continue with more tool calls — the user's next message is a
                # FRESH TURN (routes_proxy zeroes iterations_prior on any
                # non-continuation shape), so their "yes" restarts the budget
                # legitimately instead of the budget silently growing. The other
                # abort reasons (wall clock, loop detection) keep the original
                # "answer from what you have" instruction — a repeated identical
                # call must not be laundered into a permission request, and a
                # wall-clock stop is not the model's decision to resume.
                # The prefix below is RelayGuard.check's budget message
                # ("tool budget exhausted (x/y units)"); it replaced the old
                # "max tool iterations" prefix when the count became a budget.
                if abort.startswith("tool budget exhausted"):
                    _halt_instruction = (
                        f"Tool use paused: {abort}. Do NOT attempt further tool calls now. "
                        "Briefly summarize the progress made so far and what remains, then ASK THE USER "
                        "whether to continue with more tool calls (their next message starts a fresh "
                        "tool budget)."
                    )
                elif abort.startswith("loop guard:"):
                    _halt_instruction = (
                        f"Tool use halted: {abort}. Do NOT attempt any further tool calls. "
                        "Briefly tell the user that the run was stopped because the model kept emitting "
                        "no-op run_code programs, and what remains to be done."
                    )
                else:
                    _halt_instruction = f"Tool use halted: {abort}. Answer from what you have."
                _all_ids = [
                    tc.get("id", "") for tc in tool_calls if tc.get("id") and str(tc.get("id", "")) not in answered_ids
                ]
                for _i, _tid in enumerate(_all_ids):
                    relay_msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": _tid or f"relay-guard-{_i}",
                            "content": (
                                _halt_instruction if _i == 0 else f"Tool use halted before this call ran: {abort}."
                            ),
                        }
                    )
                # the wrap-up pass is its OWN real model call: toolless (tools=None
                # into the capture cell) and labeled as the next attempt of this
                # iteration for the capture row.
                _last_offered_tools[0] = None
                wrap_attempt = total_retries - retries_left + 1
                wrap_started = time.monotonic()
                wrap_usage = None
                wrap_error = False
                wrap_timed_out = False
                wrap_failed = ""
                _wrap_chunks: list[str] = []
                # W6 audit (finding 2): the budget used to be max(30.0, remaining),
                # which RE-ARMED a fresh 30 s floor after a wall-clock abort — with
                # defaults (deadline +570 s, VS 600 s) a slow wrap-up landed exactly
                # on the ingress timeout the headroom exists to stay under. The
                # wrap-up spends min(30 s, REMAINING) — never new time: a
                # max-iterations/loop abort with a healthy clock keeps today's 30 s,
                # an exhausted clock bottoms out at _bounded_call's 1 s attempt
                # floor (one bounded try, then the clean timeout close).
                _wrap_budget = min(30.0, max(0.0, guard.deadline - time.monotonic()))
                try:
                    try:
                        async for kind, payload in _bounded_call(relay_msgs, None, _wrap_budget):
                            if kind == "heartbeat":
                                yield b": keepalive\n\n"
                            elif kind == "reasoning":
                                yield _pcai(
                                    {"pcai": {"event": "thinking", "iteration": iteration + 1, "text": payload}}
                                )
                                yield _reasoning_delta(payload)
                            elif kind == "content":
                                # Protocol compliance (audit finding 13): buffer the
                                # wrap-up answer and emit ONE terminal chunk — a
                                # finish_reason on EVERY delta treated the first
                                # chunk as terminal for strict clients, truncating
                                # the answer; and per-delta assistant messages
                                # fragmented the canonical history.
                                _wrap_chunks.append(payload)
                            elif kind == "usage":
                                wrap_usage = payload
                            elif kind == "error":
                                wrap_error = True
                    except TimeoutError:
                        wrap_timed_out = True
                    except httpx2.HTTPError as exc:
                        # W6 audit (finding 1, the ZC-1/XV-2 sibling): the wrap-up is the
                        # THIRD real model call of the turn and had NO transport handler —
                        # a ConnectError/DNS/reset here escaped relay_stream, killing the
                        # client's SSE with no error chunk and no [DONE] while the settle
                        # below never ran (the turn's largest prefill went unbilled).
                        # Same treatment as the zero-completion retry: record the
                        # failure, settle it as an error row, close the stream cleanly.
                        wrap_error = True
                        # The upstream status, when the fault carries one, rides the
                        # detail: an operator sees "died on an HTTP status" vs a
                        # transport fault, and the w6 pin can prove THIS arm (not the
                        # generic one) handled the fault — the generic arm cannot name
                        # a status. getattr chain: formatting the refusal must never
                        # itself raise (a raise here escapes the sibling excepts).
                        _status = getattr(getattr(exc, "response", None), "status_code", None)
                        wrap_failed = f"{type(exc).__name__}: {exc}".strip() or "upstream call failed"
                        if _status is not None:
                            wrap_failed += f" (upstream status {_status})"
                        # Double retrieval is already safe: the failed task is
                        # re-awaited only by _bounded_call's finally, whose reaper
                        # suppresses every Exception — nothing re-raises `exc` here.
                        # (The old type(exc)(str(exc)) rebuild was dead code AND the
                        # defect this arm shipped with: for HTTPStatusError it raised
                        # TypeError inside this arm, escaping relay_stream before the
                        # settle — deleted, audit w6 xval.)
                    except Exception as exc:  # the relay must never die on an upstream fault (XV-2)
                        wrap_error = True
                        wrap_failed = f"{type(exc).__name__}: {exc}".strip() or "upstream call failed"
                    if _wrap_chunks:
                        _wrap_text = "".join(_wrap_chunks)
                        relay_msgs.append({"role": "assistant", "content": _wrap_text})
                        yield sse_event(
                            {
                                "id": request_id,
                                "object": "chat.completion.chunk",
                                "model": model,
                                "choices": [{"index": 0, "delta": {"content": _wrap_text}, "finish_reason": "stop"}],
                            }
                        )
                finally:
                    # RELAY-6 (audit 2026-12-15): the wrap-up is a REAL model call,
                    # but its settle used to sit AFTER the try/except with no
                    # finally and no shield: a mid-stream client disconnect raises
                    # CancelledError (NOT caught by the excepts above), escaping
                    # relay_stream with this settle skipped — under-billing the
                    # turn's largest prefill. Same anyio.CancelScope(shield=True)
                    # pattern as the main attempt: the settle completes under the
                    # delivered cancellation and the pending CancelledError resumes
                    # at scope exit (the abort itself is preserved).
                    with anyio.CancelScope(shield=True):
                        wrap_prompt, wrap_completion = await _settle_model_call(
                            relay_msgs,
                            wrap_usage,
                            wrap_started,
                            wrap_error or wrap_timed_out,
                            iteration + 1,
                            wrap_attempt,
                        )
                        spent_prompt += wrap_prompt
                        spent_completion += wrap_completion
                if wrap_timed_out:
                    yield _pcai({"pcai": {"event": "guard", "detail": "wrap-up model call timed out"}})
                    yield _reasoning_delta("\n[relay] wrap-up model call timed out\n")
                elif wrap_failed:
                    # the transport/generic failure arm (W6 finding 1): the same
                    # clean-close shape the timeout arm gives — guard event +
                    # reasoning tombstone; the usage chunk and [DONE] below are shared.
                    yield _pcai({"pcai": {"event": "guard", "detail": "wrap-up model call failed: " + wrap_failed}})
                    yield _reasoning_delta("\n[relay] wrap-up model call failed: " + wrap_failed + "\n")
                # OpenAI-standard final usage chunk (audit 2026-10-29, ZC-6). The
                # F-7 fix covered the handback and final-answer terminals and
                # MISSED this third one: a guard-aborted turn settled the wrap-up
                # call in the ledger but put no usage on the wire, so every aborted
                # turn reported 0 usage to OpenAI-compatible clients (DSH's context
                # meter). Same chunk shape as the other terminals; the wrap-up
                # call's OWN usage, since that is the last real model call of the
                # turn.
                if include_usage and wrap_usage:
                    yield sse_event(
                        {
                            "id": request_id,
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [],
                            "usage": wrap_usage,
                        }
                    )
                yield b"data: [DONE]\n\n"
                return

            # Execute the gateway-only MCP calls (pure-MCP turn: the whole batch).
            # Twin-rewritable calls are NOT executed here — on a mixed batch they
            # are rewritten to the client's own names and handed back, so the
            # CLIENT executes them and every call in the replayed history pairs
            # with a proper role=tool result. (The old execute+content-inject
            # design made the history lie about what the model called — observed
            # live as an infinite bash/logsearch/edit re-issue loop.) Summaries
            # of in-loop executions are injected as content for mixed batches:
            # relay memory dies with this stream, so those results must survive
            # into the client's replayed history.
            exec_idx: set[int] = set()
            rewrite_by_idx: dict[int, str] = {}
            for i, tc in enumerate(tool_calls):
                if _is_client_call(tc):
                    continue
                # Twin-rewrite applies ONLY in mixed batches: a client call in the
                # batch forces the turn to end at a handback, so cloud twins are
                # rewritten for protocol-true client execution. A PURE cloud batch
                # (no client calls) must execute IN-CLUSTER — that is the entire
                # point of shadowing; rewriting here sent every shadowed call over
                # the client's VPN and starved the executor (and the loop guard)
                # entirely. Found live: pure-cloud turns handed back the shadowed
                # calls and the loop guard never armed.
                twin = twin_rewrite.get(tc.get("function", {}).get("name", "")) if client_calls else None
                if twin:
                    rewrite_by_idx[i] = twin
                else:
                    exec_idx.add(i)

            mcp_summaries.clear()  # exec-batch summaries start empty (mypy: no redef)
            for i, tc in enumerate(tool_calls):
                if i not in exec_idx:
                    continue
                fn = tc.get("function", {})
                fn_name = str(fn.get("name", ""))
                # --- discovery meta-tool (hybrid surface, 2026-10-28) ----------
                # Handled LOCALLY: it is not a granted MCP tool, so parse_tool_name
                # returns None and the legacy path would answer "unknown tool".
                # `describe` promotes a server, and _tools_now() then offers that
                # server's real tools on the NEXT model call -- the model pays for
                # definitions only where it needs them.
                if fn_name == tool_surface.META_TOOL and _surface_mode == tool_surface.MODE_HYBRID:
                    _promoted_before = set(_promoted)
                    _meta_text, _promoted = tool_surface.handle_meta_call(fn.get("arguments"), catalog, _promoted)
                    _newly_promoted = sorted(_promoted - _promoted_before)
                    if _newly_promoted:
                        # STICKY PROMOTION (2026-12-01): remember this conversation's
                        # discovery so the next client step does not restart at
                        # meta-tools-only (see _promoted_save).
                        await _promoted_save(_promote_scope, _promoted)
                        # Make the ritual VISIBLE. The meta-tool call itself is
                        # never rendered on the wire (2026-10-28: rendering it made
                        # clients call tools.pcai_tools inside their program), so
                        # without this line the transcript shows a server's tools
                        # answering with no trace of how they became callable.
                        yield _reasoning_delta(
                            "\n[relay] promoted " + ", ".join(_newly_promoted) + " — directly callable now\n"
                        )
                    _meta_out, _meta_stats = await _prepare_tool_content(
                        _meta_text, mode=compress_mode, key_id=key_id, server="pcai", tool="tools"
                    )
                    relay_msgs.append(
                        # Cap like every other tool result: a describe payload is
                        # re-prefilled on every later iteration, so an uncapped one
                        # is exactly the "big result" hazard this cap exists for.
                        {"role": "tool", "tool_call_id": tc.get("id", ""), "content": _meta_out}
                    )
                    if _meta_stats is not None:
                        if compress_stats_out is not None:
                            compress_stats_out.append(_meta_stats)
                        yield _pcai({"pcai": {"event": "compress", **_meta_stats}})
                    yield _pcai(
                        {
                            "pcai": {
                                "event": "tool",
                                "iteration": iteration,
                                "tool": fn_name,
                                "status": "ok",
                                "detail": "promoted=" + ",".join(sorted(_promoted)),
                            }
                        }
                    )
                    continue
                parsed = parse_tool_name(fn_name)
                if parsed is None:
                    # parse-None (no separator): a harness-prefixed ghost name
                    # whose suffix matches a GRANTED gateway tool resolves to
                    # that twin — never guesses (alias returns None otherwise).
                    parsed = alias_granted_gateway_name(fn_name, catalog)
                elif parsed not in grants:
                    # parsed-but-ungranted: the double-prefix shape
                    # (mcp__<connection>__<server>__<tool>) parses to a BOGUS
                    # server after the single mcp__ strip — re-resolve by suffix
                    # before denying, so history replay under the harness's
                    # spelling reaches the tool the offer actually showed.
                    aliased = alias_granted_gateway_name(fn_name, catalog)
                    if aliased is not None:
                        parsed = aliased
                started = time.monotonic()
                if parsed is None:
                    granted_hint = ""
                    if grants and TOOLSEP in fn_name:
                        # the call is gateway-SHAPED but refused: point the model
                        # at what it may call instead of a bare "unknown tool"
                        granted_hint = " — granted tools: " + ", ".join(sorted(f"{s}{TOOLSEP}{t}" for s, t in grants))
                    # Named once so the payload half below stores the SAME text the
                    # model was fed — a refusal payload that differs from the refusal
                    # is worse than none (A4, 2026-11-23).
                    _unknown_text = f"error: unknown tool {fn_name!r}{granted_hint}"
                    # Display identity for screening the event args preview: the
                    # gateway-shaped pair when the hallucinated name parses, else
                    # client/<name> (same attribution _incoming_tool_identity uses).
                    _unk_ev_server, _unk_ev_tool = _incoming_tool_identity(fn_name, tc.get("id"))
                    relay_msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "content": _unknown_text,
                        }
                    )
                    yield _pcai(
                        {
                            "pcai": {
                                "event": "tool_error",
                                "id": tc.get("id", ""),
                                "tool": fn_name,
                                "detail": "not an MCP tool name",
                                "args": _screened_event_args(
                                    _preview(fn.get("arguments") or "{}"),
                                    server=_unk_ev_server,
                                    tool=_unk_ev_tool,
                                ),
                            }
                        }
                    )
                    await _trace_step(
                        iteration,
                        "tool",
                        tool=fn_name,
                        ms=int((time.monotonic() - started) * 1000),
                        status="error",
                        # A4 payload half: the hallucinated call's raw argument JSON
                        # (whatever the model emitted, parseable or not) plus the
                        # refusal text it was handed back.
                        tool_args=fn.get("arguments"),
                        tool_result=_unknown_text,
                    )
                    # RELAY-8 (audit 2026-12-15): an unknown-tool refusal is a real
                    # refusal and is recorded like every other refused call (ledger
                    # row + bounded metric + chained mcp_call_audit row). There is
                    # no granted pair to name, so derive a bounded identity from the
                    # model's string (parse when it splits; else the fixed "unknown"
                    # server bucket).
                    _unk_parsed = parse_tool_name(fn_name)
                    _unk_server, _unk_tool = (
                        (_unk_parsed[0][:200], _unk_parsed[1][:200])
                        if _unk_parsed is not None
                        else ("unknown", (fn_name or "unknown")[:200])
                    )
                    await _record_tool_refusal(
                        _unk_server, _unk_tool, fn.get("arguments"), outcome="error", detail="unknown_tool"
                    )
                    mcp_summaries.append(f"[tool result] {fn_name} → unknown tool (not an MCP name)\n")
                    continue
                server, tool = parsed
                _raw_args = fn.get("arguments")
                _args_error = ""
                try:
                    args = json.loads(_raw_args or "{}")
                except (json.JSONDecodeError, TypeError):
                    _args_error = "not valid JSON"
                    args = None
                else:
                    if not isinstance(args, dict):
                        # RELAY-4 (audit 2026-12-15): json.loads succeeds on null,
                        # arrays, strings and numbers. A tool call's arguments are
                        # an OBJECT: a non-object used to reach the retrieve branch
                        # (AttributeError out of the SSE generator), the arg-policy
                        # stage (destination checks skipped) and the approval gate
                        # (None fingerprinted like {}). Refuse it exactly like
                        # malformed JSON, BEFORE anything executes or is gated.
                        _args_error = "must be a JSON object"
                        args = None
                if _args_error:
                    # Audit fix (no silent {} execution): malformed model output
                    # used to become EMPTY arguments and the tool executed with
                    # defaults — for all-defaulted tools that is an unintended
                    # action. Feed the model an explicit role=tool error instead
                    # so it self-corrects (same shape as the unknown-tool path).
                    if _args_error == "not valid JSON":
                        err_text = f"error: arguments for {server}/{tool} were not valid JSON — re-issue the call with a JSON object"
                        event_detail = "arguments not valid JSON"
                        audit_detail = "invalid_arguments_json"
                        summary = f"[tool result] {server}__{tool} → invalid arguments JSON\n"
                    else:
                        err_text = f"error: arguments for {server}/{tool} must be a JSON object — re-issue the call with a JSON object"
                        event_detail = "arguments must be a JSON object"
                        audit_detail = "invalid_arguments_object"
                        summary = f"[tool result] {server}__{tool} → arguments must be a JSON object\n"
                    relay_msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": err_text})
                    yield _pcai(
                        {
                            "pcai": {
                                "event": "tool_error",
                                "id": tc.get("id", ""),
                                "server": server,
                                "tool": tool,
                                "detail": event_detail,
                                "args": _screened_event_args(_preview(_raw_args or ""), server=server, tool=tool),
                            }
                        }
                    )
                    yield _reasoning_trace(server, tool, _preview(_raw_args or "{}", cap=200), "invalid arguments")
                    await _trace_step(
                        iteration,
                        "tool",
                        server=server,
                        tool=tool,
                        ms=int((time.monotonic() - started) * 1000),
                        status="error",
                        # A4 payload half: the MALFORMED argument text verbatim (it is
                        # the only record of what the model emitted — a parsed {} would
                        # hide the defect) plus the error fed back for self-correction.
                        tool_args=_raw_args,
                        tool_result=err_text,
                    )
                    # RELAY-8: an invalid-arguments refusal is recorded like every
                    # other refused call (ledger + metric + chained audit row).
                    await _record_tool_refusal(server, tool, _raw_args, outcome="error", detail=audit_detail)
                    mcp_summaries.append(summary)
                    continue
                # --- compressed-result retrieval (X-PCAI-Compress-Tools) -------
                # Handled LOCALLY: `pcai__retrieve` is a synthetic tool, never a
                # granted MCP tool, so the ACL path below would deny it. It is
                # offered only on an ON turn, but a HISTORY that still names it
                # from an earlier ON turn resolves too — the alternative is a
                # model that followed the marker's instruction and got "denied".
                if server == toolcompress.RETRIEVE_SERVER and tool == toolcompress.RETRIEVE_TOOL:
                    _digest = str(args.get("digest") or "").strip()
                    _stored: str | None = None
                    if _digest and key_id is not None:
                        try:
                            from . import toolcompress_store

                            _stored = await toolcompress_store.load(key_id, _digest)
                        except Exception:
                            log.exception("relay: tool_compress_store load failed")
                    if not _digest:
                        _retrieve_text = (
                            "error: pcai__retrieve requires a digest — copy it from the compression marker "
                            'on the result you are trying to expand, e.g. {"digest": "ab12cd34ef56"}'
                        )
                    elif _stored is None:
                        _retrieve_text = toolcompress.retrieve_unknown_digest(_digest)
                    else:
                        _retrieve_text = toolcompress.retrieve_slice(
                            _stored,
                            offset=args.get("offset", 0),
                            limit=args.get("limit", toolcompress.RETRIEVE_MAX_CHARS),
                        )
                    relay_msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "content": _screen_tool_text(_relay_content(_retrieve_text), server=server, tool=tool),
                        }
                    )
                    yield _pcai(
                        {
                            "pcai": {
                                "event": "tool_call",
                                "id": tc.get("id", ""),
                                "server": server,
                                "tool": tool,
                                "ok": _stored is not None,
                                "ms": 0,
                                "args": _screened_event_args(args, server=server, tool=tool),
                                "result": _screened_result_preview(_retrieve_text, server=server, tool=tool),
                            }
                        }
                    )
                    await _trace_step(
                        iteration,
                        "tool",
                        server=server,
                        tool=tool,
                        ms=0,
                        status="ok" if _stored is not None else "error",
                        # A4 payload half: the digest/offset/limit the model asked for
                        # and the slice (or the unknown-digest refusal) it got back.
                        tool_args=args,
                        tool_result=_retrieve_text,
                    )
                    if _stored is None:
                        # RELAY-8 (audit 2026-12-15): a retrieve miss (no digest, or
                        # an unknown/expired digest) is a refusal like any other —
                        # record it in the ledger/metric/audit trail so a model
                        # probing for stored results is visible.
                        await _record_tool_refusal(server, tool, args, outcome="error", detail="retrieve_miss")
                    mcp_summaries.append(
                        f"[tool result] {server}__{tool} → "
                        + ("ok" if _stored is not None else "no stored result")
                        + "\n"
                    )
                    continue
                # Wave B dispatch branch (flag-gated by the executor's presence):
                # the "client" pseudo-server is NOT an entry in `grants` — its
                # calls route to the client-tool dispatch executor, which carries
                # its own gate chain (loop guard, rate, settle under
                # local:<tool>, trace under server="client"). The remaining
                # wall-clock budget bounds it below exactly like an MCP call.
                if server == clientside.CLIENT_PSEUDO_SERVER and client_tool_execute is not None:
                    try:
                        async with asyncio.timeout(max(1.0, guard.deadline - time.monotonic())):
                            exec_ok, content = await client_tool_execute(server, tool, args)
                    except TimeoutError:
                        exec_ok, content = False, "error: client tool exceeded the relay wall-clock budget"
                    ms = int((time.monotonic() - started) * 1000)
                    _client_text, _client_stats = await _prepare_tool_content(
                        content, mode=compress_mode, key_id=key_id, server=server, tool=tool
                    )
                    relay_msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "content": _client_text,
                        }
                    )
                    if _client_stats is not None:
                        if compress_stats_out is not None:
                            compress_stats_out.append(_client_stats)
                        yield _pcai({"pcai": {"event": "compress", **_client_stats}})
                    yield _pcai(
                        {
                            "pcai": {
                                "event": "tool_call",
                                "id": tc.get("id", ""),
                                "server": server,
                                "tool": tool,
                                "ok": exec_ok,
                                "ms": ms,
                                "args": _screened_event_args(args, server=server, tool=tool),
                                "result": _screened_result_preview(content, server=server, tool=tool),
                            }
                        }
                    )
                    yield _reasoning_trace(server, tool, args, "ok" if exec_ok else "error", ms=ms, content=content)
                    await _trace_step(
                        iteration,
                        "tool",
                        server=server,
                        tool=tool,
                        ms=ms,
                        status=_tool_trace_status(exec_ok, content),
                        # A4 payload half: the dispatched call's parsed arguments and
                        # whatever the client executor returned (ok or refusal text).
                        tool_args=args,
                        tool_result=content,
                    )
                    continue
                if (server, tool) not in grants:
                    # Named once: the ACL refusal the model reads and the refusal the
                    # payload table stores must be the same text (A4, 2026-11-23).
                    _denied_text = (
                        f"denied: {server}/{tool} is not granted — granted tools: "
                        + ", ".join(sorted(f"{s}{TOOLSEP}{t}" for s, t in grants))
                        if grants
                        else f"denied: {server}/{tool} is not granted"
                    )
                    relay_msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "content": _denied_text,
                        }
                    )
                    yield _pcai(
                        {
                            "pcai": {
                                "event": "tool_error",
                                "id": tc.get("id", ""),
                                "server": server,
                                "tool": tool,
                                "detail": "denied by ACL",
                                "args": _screened_event_args(args, server=server, tool=tool),
                            }
                        }
                    )
                    yield _reasoning_trace(server, tool, args, "denied")
                    # F2 (audit w6 follow-up), via the shared refusal recorder
                    # (RELAY-8): an in-loop ACL denial settles "denied" in the
                    # ledger, ticks the REGISTRY-BOUNDED metric label and writes a
                    # chained mcp_call_audit row — the executor's exact vocabulary,
                    # model "*", 0 tokens, best-effort (a broken ledger must not
                    # kill the turn). The trace row above already recorded the step.
                    await _record_tool_refusal(server, tool, args, outcome="denied")
                    _denied_ms = int((time.monotonic() - started) * 1000)
                    await _trace_step(
                        iteration,
                        "tool",
                        server=server,
                        tool=tool,
                        ms=_denied_ms,
                        status="denied",
                        # A4 payload half — the headline case: what the model asked a
                        # tool to do when the ACL refused it. args is the parsed call
                        # body; the refusal text is what the model was told instead.
                        tool_args=args,
                        tool_result=_denied_text,
                    )
                    _emit_tool_span(server, tool, _denied_ms, "denied", iteration=iteration, args=args)
                    mcp_summaries.append(f"[tool result] {server}__{tool} → denied by ACL\n")
                    continue
                # --- dispatch-time tool-pin gate (GAP 2, 2026-11-10) ----------
                # The ACL admits the NAME; the pin decides whether the DEFINITION
                # is still the one the grant approved. This is deliberately AFTER
                # the grant check (an ungranted tool is an ACL denial, never a pin
                # report) and BEFORE the executor: block mode removed a changed
                # tool from the OFFERED surface, but a call replayed from
                # conversation history never consults the offer, and this is the
                # last point at which the gateway can still refuse it. The
                # refusal is an ORDINARY role=tool error — same shape as every
                # other in-loop tool error — so the loop keeps iterating and the
                # model can self-correct instead of the turn dying.
                _pin_refusal = await pin_dispatch_refusal_async(server, tool, _pin_verdicts)
                if _pin_refusal is not None:
                    _pin_vanished = "vanished from the listing" in _pin_refusal
                    _pin_detail = (
                        "vanished from the listing since approval"
                        if _pin_vanished
                        else "definition changed since approval"
                    )
                    relay_msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": _pin_refusal})
                    yield _pcai(
                        {
                            "pcai": {
                                "event": "tool_error",
                                "id": tc.get("id", ""),
                                "server": server,
                                "tool": tool,
                                "detail": _pin_detail,
                                "args": _screened_event_args(args, server=server, tool=tool),
                            }
                        }
                    )
                    yield _reasoning_trace(
                        server, tool, args, "vanished from listing" if _pin_vanished else "definition changed"
                    )
                    # RELAY-8 (audit 2026-12-15): a dispatch-time pin refusal is a
                    # SECURITY verdict and used to write only a trace step/span —
                    # no ledger row, no metric, no mcp_call_audit row. Mirror the
                    # ACL-denial record exactly: settle "denied", tick the bounded
                    # metric label, and chain the audit row (detail "tool_pin",
                    # the same marker /mcp's dispatch-pin refusal writes).
                    await _record_tool_refusal(server, tool, args, outcome="denied", detail="tool_pin")
                    _pin_ms = int((time.monotonic() - started) * 1000)
                    await _trace_step(
                        iteration,
                        "tool",
                        server=server,
                        tool=tool,
                        ms=_pin_ms,
                        status="error",
                        # A4 payload half: the call that tripped the pin gate and the
                        # exact refusal (vanished / definition changed) it received.
                        tool_args=args,
                        tool_result=_pin_refusal,
                    )
                    _emit_tool_span(server, tool, _pin_ms, "error", iteration=iteration, args=args)
                    mcp_summaries.append(f"[tool result] {server}__{tool} → refused: {_pin_detail}\n")
                    continue
                try:
                    # Bound the tool execution to the REMAINING wall-clock budget:
                    # a hung MCP server previously parked the loop for the full
                    # 600s per call (timeout_s=None on the MCP session).
                    async with asyncio.timeout(max(1.0, guard.deadline - time.monotonic())):
                        ok, content = await execute(server, tool, args)
                except TimeoutError:
                    ok, content = False, "error: tool execution exceeded the relay wall-clock budget"
                except asyncio.CancelledError:
                    raise  # the stream is being torn down — preserve the abort
                except Exception as exc:
                    # Audit fix: a non-timeout executor failure (a transient DB
                    # error inside the executor's rate/settle chain, an upstream
                    # protocol bug) previously propagated OUT of relay_stream —
                    # killing the whole SSE stream with no error chunk, no
                    # [DONE], no settle, destroying an otherwise healthy turn.
                    # Convert to the standard (False, text) tool-result shape so
                    # the model sees a tool error and can self-correct.
                    log.warning("relay: executor %s/%s failed: %s", server, tool, type(exc).__name__)
                    ok, content = False, f"error: tool execution failed ({type(exc).__name__})"
                ms = int((time.monotonic() - started) * 1000)
                _tool_text, _tool_stats = await _prepare_tool_content(
                    content, mode=compress_mode, key_id=key_id, server=server, tool=tool
                )
                relay_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id", ""),
                        "content": _tool_text,
                    }
                )
                if _tool_stats is not None:
                    if compress_stats_out is not None:
                        compress_stats_out.append(_tool_stats)
                    yield _pcai({"pcai": {"event": "compress", **_tool_stats}})
                yield _pcai(
                    {
                        "pcai": {
                            "event": "tool_call",
                            "id": tc.get("id", ""),
                            "server": server,
                            "tool": tool,
                            "ok": ok,
                            "ms": ms,
                            "args": _screened_event_args(args, server=server, tool=tool),
                            "result": _screened_result_preview(content, server=server, tool=tool),
                        }
                    }
                )
                yield _reasoning_trace(server, tool, args, "ok" if ok else "error", ms=ms, content=content)
                _tool_status = _tool_trace_status(ok, content)
                await _trace_step(
                    iteration,
                    "tool",
                    server=server,
                    tool=tool,
                    ms=ms,
                    status=_tool_status,
                    tool_args=args,
                    tool_result=content,
                )
                _emit_tool_span(server, tool, ms, _tool_status, iteration=iteration, args=args)
                mcp_summaries.append(
                    f"[tool result] {server}__{tool} → {'ok' if ok else 'error'} ({ms}ms)\n"
                    f"{_screened_result_preview(content, server=server, tool=tool)}\n"
                )

            if client_calls:  # rewrite_by_idx implies client_calls (mixed batch)
                # Handback: client calls as-is + twin-rewritten cloud calls, in
                # the model's original batch order. The client executes them all
                # and replays proper role=tool results — protocol-true history.
                handback_calls: list[tuple[dict, str]] = []
                for i, tc in enumerate(tool_calls):
                    # A call already answered in-loop this iteration (a refused
                    # no-op run_code or a loop-guarded client call) is NOT handed
                    # back: the client would execute it and return a second
                    # role=tool result for an id the pending tail already answered.
                    if str(tc.get("id", "")) in answered_ids:
                        continue
                    if i in rewrite_by_idx:
                        handback_calls.append((tc, rewrite_by_idx[i]))
                    elif _is_client_call(tc):
                        handback_calls.append((tc, tc.get("function", {}).get("name", "")))
                # Handback rows: same discipline as the pure-client path — the
                # CLIENT-facing name is what the client executes (a twin-rewritten
                # cloud call hands back under the client's own name).
                for _tc, final_name in handback_calls:
                    # Payload half (A4, 2026-11-23): raw argument JSON of the call as
                    # the model emitted it (the twin rewrite changes the NAME the
                    # client executes, never the arguments). NO tool_result: the
                    # client executes after this turn — same rule as the pure-client
                    # handback above.
                    await _trace_step(
                        iteration,
                        "tool",
                        server="client",
                        tool=str(final_name),
                        status="handed_back",
                        tool_args=_tc.get("function", {}).get("arguments"),
                    )
                    # Same as the pure-client terminal: the whole batch is handed
                    # back, so all of it needs a span.
                    _emit_tool_span(
                        "client",
                        str(final_name),
                        None,
                        "handed_back",
                        iteration=iteration,
                        args=_tc.get("function", {}).get("arguments"),
                        reason="client_tool",
                    )
                # NO content-delta echo of the executed MCP results on the
                # handback path: OpenAI-spec clients (DSH) render delta.content
                # VERBATIM into the visible answer, so "[tool result]
                # mm-rag__search_memory → ok … {347k of raw JSON}" landed in main
                # chat (2026-09-24 live report). The information is already
                # delivered everywhere it matters: full results ride relay_msgs
                # role=tool rows (the model), the tool_call pcai events carry
                # {args, result preview} (the console chips), _trace_step rows
                # (the trace card). Only the single consolidated iteration event
                # survives, gated by stream_pcai_events like every other site.
                if mcp_summaries:
                    yield _pcai(
                        {"pcai": {"event": "iteration", "iteration": iteration, "text": "\n".join(mcp_summaries)}}
                    )
                handback_event_mixed: dict[str, Any] = {
                    "pcai": {
                        "event": "handback",
                        "tools": [name for _, name in handback_calls],
                        "iteration": iteration,
                        "thread": (_thread_key(relay_msgs, key_id) if key_id is not None else None),
                    }
                }
                if continuation:
                    handback_event_mixed["pcai"]["continuation"] = True
                if handback_out is not None:
                    # Mixed-batch handback terminal: same rule as the pure-client one
                    # above — the client runs the batch, a later request ends the turn.
                    handback_out.append(True)
                yield _pcai(handback_event_mixed)
                # NOTE: no reasoning delta here either — see the pure-client
                # handback above (DSH re-appends reasoning blocks per cycle, and
                # this line was the text it multiplied into UI storms).
                for idx, (tc, final_name) in enumerate(handback_calls):
                    yield _tc_delta(tc, idx, final_name)
                yield sse_event(
                    {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                )
                # OpenAI-standard final usage chunk (audit 2026-10-26, F-7): the
                # relay forces include_usage=True at the routes layer precisely so
                # OpenAI-compatible clients (DSH's context meter) see per-call
                # consumption — but BOTH handback terminals used to close with
                # finish_reason + [DONE] and no usage chunk at all. DSH is a
                # handback client, so every DSH turn hit it: measured over 140 real
                # sessions, 21,693 of 21,696 relayed tool-call steps reported
                # totalTokens=0 while direct glm53-flash reported usage on all 449.
                if include_usage and last_usage:
                    yield sse_event(
                        {
                            "id": request_id,
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [],
                            "usage": last_usage,
                        }
                    )
                await _flush_conversation_state(iteration + 1)
                if iterations_out is not None:
                    iterations_out[:] = [iteration + 1]
                yield b"data: [DONE]\n\n"
                return

            iteration += 1
            if iterations_out is not None:
                # Published after EVERY completed call, not at the end: the caller
                # may close this generator at any point (client disconnect), and a
                # finally-style publish would never run then.
                iterations_out[:] = [iteration]

    finally:
        # P2-12 (audit 2026-12-21): flush the turn's accumulated agent-trace
        # rows in ONE DB round trip on EVERY exit (plain finish, handback,
        # guard/budget abort, model error, wrap-up, exception, or client
        # disconnect). Shielded so a delivered cancellation still writes the
        # rows the turn already produced; best-effort (traces.record_many
        # swallows a DB fault) so a trace problem can never fail the turn.
        with anyio.CancelScope(shield=True):
            await _flush_trace_rows()
