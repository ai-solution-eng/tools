"""Playbook EVIDENCE LOOP: score the procedures a turn actually injected.

WHAT: one async step at relay turn completion. The memory ids of the playbooks
that reached THIS request's rendered block are scored through mm-rag's
record_playbook_outcome with success/fail derived from the DETERMINISTIC
agent_eval verdict already computed for the turn - NEVER from the model grading
itself.

WHY (2026-12-12): playbooks were written (130 in the store) and injected
(~2.6k blocks/24h) but record_playbook_outcome had ZERO call sites, so every
playbook stayed 0/0 (unproven) and ranking degenerated to newest-first - the
newest three outranked a procedure that had worked nine times. The counter is
the only ranking signal the store trusts, and nothing wrote it. This module is
the missing write half; core.playbook is the read half that renders the block.

WHY THE VERDICT AND NOT THE MODEL: a self-assessed "it worked" is the exact
value this evidence loop exists to avoid (the store's own playbook outcome is
already labelled INFERRED from trace signals for the same reason). agent_eval
is model-free: it reads the trace rows the turn already wrote. That is why the
call site is the turn-completion point in routes_proxy, after the trace rows
exist and before the request ends.

WHY A FAILING TURN IS EVIDENCE AGAINST A PROCEDURE: a playbook exists to make a
class of turn succeed. It was injected because it claimed to apply, and the turn
then did not finish cleanly (a denied tool, a tool error, a loop, a blown step
budget). Treating that as "no signal" would let a bad procedure keep its 0/0
ranking forever; the store is built to down-rank what fails. Only an
unrecognisable verdict set (neither clean nor a KNOWN failure) is skipped -
as is a clean verdict with no tool evidence (see below).

WHY A CLEAN TURN NEEDS TOOL EVIDENCE (2026-12-18): agent_eval's verdict is
computed from ONE REQUEST's trace rows, not from the whole logical turn. In the
DSH harness the client executes the tools (handed_back rows) and replays, so the
request that ENDS a turn is often a final-answer-only call with zero executed
tool calls. Its verdict is clean BY CONSTRUCTION, not because the procedure
helped; scoring it as success inflated the counters (7 d live: 2395 success /
226 fail, with 3 records taking 96.5% of 484 increments). So a clean verdict
counts as SUCCESS only when its detail JSON reports at least one tool call
(agent_eval's clean detail is {"steps": N, "tool_calls": M}); a tool-call-free
clean turn is NO USABLE SIGNAL and is skipped. Fail verdicts (tool_error /
not_granted / loop / step_budget) are unchanged - they name a real observed
failure. ROLLBACK: settings.playbook_score_require_tool_evidence=False restores
clean -> success exactly.

INVARIANTS (same discipline as core.playbook):
  - the MCP call is INJECTED (toolrelay binds it); this module owns no I/O and
    imports no HTTP client, so the decision logic is testable with a fake;
  - FAIL OPEN: score_injected never raises. A scoring fault is ONE log line
    (plus an error tick) and the turn is unaffected - memory being slow or
    broken must never fail or stall a response;
  - no DB writes beyond the store's own counter increment.

IDEMPOTENCE / DEDUPE, AND WHY IT IS ONLY APPROXIMATE: the store's counter
INCREMENTS; it is not idempotent. Two relay turns of one logical conversation
can both carry the same playbook (a handback continuation replays the prefix),
so a per-(thread, memory id) TTL window suppresses the repeat. The window lives
in THIS PROCESS's memory: a fleet with N replicas can score the same id up to N
times inside the TTL when consecutive requests land on different pods. That is
accepted and deliberately biased: over-suppression loses a little evidence,
inflation CORRUPTS the only ranking signal there is. A restart empties the
window (a few extra scores, never a lost one).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any

from ..config import settings
from . import metrics as _metrics
from . import playbook_evidence_store

log = logging.getLogger(__name__)

# One injected outcome write: (memory_id, outcome, note) -> the MCP tool result
# TEXT. Falsy text means the write did NOT land: the relay binder answers "" for
# every transport/MCP-error path, so this module needs no exception protocol
# beyond that (and still catches one if a future binder raises).
PlaybookScore = Callable[[str, str, str], Awaitable[str]]

# Binds the writer lazily, INSIDE the background task: the binder reads the
# memory-server registry row and the caller's credentials (I/O), and the whole
# point of scheduling is that none of that sits on the response path.
ClientFactory = Callable[[], Awaitable[PlaybookScore | None]]

# The mm-rag MCP tool that records an outcome. The gateway-side binder may
# override it from config; this is the default, exactly like core.playbook's
# RECALL_TOOL_DEFAULT on the read side.
SCORE_TOOL_DEFAULT = "record_playbook_outcome"

# --- scoring outcomes (the metric's bounded label vocabulary) --------------
# ONE value per id the loop handles, reported through core.metrics.
# observe_playbook_score. The strings must match
# core.metrics.PLAYBOOK_SCORE_OUTCOMES, which owns the tuple beside the counter;
# a test pins the two sets equal, so the copy cannot drift. Never a task
# signature, memory id or key id: the label is a closed enum (design rule 3).
SCORE_SUCCESS = "success"  # the turn finished cleanly: evidence FOR the procedure
SCORE_FAIL = "fail"  # the turn did not finish cleanly: evidence AGAINST it
SCORE_SKIPPED = "skipped"  # no usable verdict, or a clean verdict with no tool evidence
SCORE_DUPLICATE = "duplicate"  # suppressed by the per-thread dedupe window
SCORE_NO_CLIENT = "no_client"  # no usable memory server: nothing to score through
SCORE_ERROR = "error"  # the store write failed (fail open: the turn is unaffected)
SCORE_OUTCOMES = (
    SCORE_SUCCESS,
    SCORE_FAIL,
    SCORE_SKIPPED,
    SCORE_DUPLICATE,
    SCORE_NO_CLIENT,
    SCORE_ERROR,
)

# The agent_eval verdict vocabulary this module reads (core.agent_eval.VERDICTS).
# A turn can carry SEVERAL of the first four; `clean` is exclusive. Kept as a
# local frozenset (not an import) because the DECISION is this module's: the
# scorer's vocabulary may grow, and a new verdict must be a deliberate choice
# here rather than silently flipping to "no signal".
FAIL_VERDICTS = frozenset({"tool_error", "not_granted", "loop", "step_budget"})
CLEAN = "clean"

# Minimum tool calls a clean verdict's detail must report before the turn counts
# as SUCCESS evidence for a procedure (2026-12-18). See the module docstring:
# a clean verdict with zero executed tool calls is the typical final-answer-only
# terminal request and proves nothing about the injected procedure.
CLEAN_DETAIL_REQUIRED_TOOL_CALLS = 1

# Bound on the note stored beside the counter (the store truncates at 500 too).
NOTE_MAX_CHARS = 500

# --- dedupe window (see the module docstring: in-process, approximate) -----
# key = (thread id or request id, memory id) -> epoch second the entry EXPIRES.
_DEDUPE: dict[tuple[str, str], float] = {}
# Hard ceiling on entries, so a hot fleet with a long TTL cannot grow this dict
# without bound between prunes; the oldest (soonest-expiring) entries go first.
_DEDUPE_MAX = 4096

# --- background execution (2026-12-12) ------------------------------------
# WHY A TASK AND NOT AN AWAIT AT THE CALL SITE: scoring runs AFTER the last SSE
# chunk but BEFORE the relay generator returns - and the generator returning is
# what CLOSES the stream. Every id needs its own MCP session (a network hop
# bounded by playbook_score_timeout_ms), so awaiting up to playbook_score_max_ids
# of them stands between [DONE] and the connection closing: a memory server
# having a slow day would hold every relayed response open. The score cannot
# change the answer - it is evidence for a LATER turn - so it is scheduled and
# the stream closes. Same posture as core.traces, one step further: not even the
# write's LATENCY may reach the request.
# The reference set is load-bearing, not decoration: asyncio holds only a WEAK
# reference to a task, so an unreferenced one can be garbage-collected mid-flight
# and the score would vanish with no error anywhere.
_BG_TASKS: set[asyncio.Task[None]] = set()


def _field(value: Any, name: str, default: Any = None) -> Any:
    """Read one attribute or dict key off a verdict (both shapes are in the codebase).

    core.agent_eval hands out frozen dataclass Verdicts, but a caller replaying a
    stored verdict row or reading a JSON report has plain dicts. Tolerating both
    here (the same tolerance agent_eval._field shows for trace rows) keeps the
    decision logic reusable, and keeps a shape mismatch from silently scoring 0.
    """
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _verdict_name(verdict: Any) -> str:
    """The verdict string of one Verdict object or dict; "" when it has none."""
    name = _field(verdict, "verdict", "")
    return "" if name is None else str(name)


def _verdict_names(verdicts: Iterable[Any] | None) -> list[str]:
    """The DISTINCT verdict names, report order preserved (junk names dropped)."""
    names: list[str] = []
    for verdict in verdicts or []:
        name = _verdict_name(verdict)
        if name and name not in names:
            names.append(name)
    return names


def _require_tool_evidence() -> bool:
    """Whether a clean verdict must show tool evidence before it scores success.

    Default True (2026-12-18). ROLLBACK: settings.playbook_score_require_tool_
    evidence=False restores the old clean -> success rule exactly. A missing
    attribute reads True - the safe default - so a partial settings object
    cannot silently re-enable the inflation the gate exists to stop.
    """
    return bool(getattr(settings, "playbook_score_require_tool_evidence", True))


def _clean_tool_calls(verdict: Any) -> int | None:
    """The tool_calls count in a clean verdict's detail JSON; None when unusable.

    agent_eval writes detail as canonical JSON text ({"steps": N,
    "tool_calls": M}); a dict detail is tolerated for replay/report callers,
    like _field. Only a finite, non-bool number is trusted; a missing, blank or
    unparseable detail, or a non-numeric tool_calls, reads None (no evidence)
    rather than 0 or a guess.
    """
    detail = _field(verdict, "detail")
    if isinstance(detail, str):
        if not detail.strip():
            return None
        try:
            detail = json.loads(detail)
        except Exception:
            return None
    if not isinstance(detail, dict):
        return None
    value = detail.get("tool_calls")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if math.isnan(value) or math.isinf(value):
        return None  # NaN / inf: junk, not a count
    return int(value)


def _clean_has_tool_evidence(verdicts: Iterable[Any]) -> bool:
    """True when a clean verdict's detail reports >= CLEAN_DETAIL_REQUIRED_TOOL_CALLS."""
    for verdict in verdicts:
        if _verdict_name(verdict) != CLEAN:
            continue
        calls = _clean_tool_calls(verdict)
        if calls is not None and calls >= CLEAN_DETAIL_REQUIRED_TOOL_CALLS:
            return True
    return False


def outcome_for_verdicts(
    verdicts: Iterable[Any] | None,
    *,
    require_tool_evidence: bool | None = None,
) -> str | None:
    """success | fail | None (None = no usable signal, skip) for one turn's verdicts.

    THE RULE: any FAIL_VERDICTS member -> fail (a turn that did not finish
    cleanly is evidence against the procedure that was supposed to help it);
    EXACTLY {"clean"} -> success ONLY when the clean verdict's detail reports at
    least one executed tool call (CLEAN_DETAIL_REQUIRED_TOOL_CALLS). A clean
    verdict with tool_calls == 0 - the typical final-answer-only terminal
    request - is no usable signal -> None (skipped), because it is clean by
    construction and proves nothing about the procedure. require_tool_evidence
    defaults to settings.playbook_score_require_tool_evidence; False restores
    the old clean -> success rule exactly. anything else (empty, unknown names,
    or a mix of clean with something unrecognised) -> None, because inferring an
    outcome from a verdict vocabulary this module does not understand would
    invent evidence. Multi-verdict turns are normal (loop + tool_error), and
    fail wins: the procedure was injected to prevent exactly that failure.
    NEVER raises.
    """
    try:
        # Materialise ONCE: the verdict parameter is an Iterable, and a caller
        # that hands in a generator would otherwise be consumed by the name
        # scan and read as empty by the tool-evidence check below.
        items = list(verdicts) if verdicts is not None else []
        names = set(_verdict_names(items))
    except Exception:  # pragma: no cover - defensive: a scorer fault is a log line
        return None
    if names & FAIL_VERDICTS:
        return SCORE_FAIL
    if names == {CLEAN}:
        if require_tool_evidence is None:
            require_tool_evidence = _require_tool_evidence()
        if not require_tool_evidence or _clean_has_tool_evidence(items):
            return SCORE_SUCCESS
        return None
    return None


def _now() -> float:
    """Epoch seconds; a seam so the dedupe TTL is testable without sleeping."""
    return time.time()


def _dedupe_ttl_s() -> float:
    """The configured dedupe window in seconds; 0 (or garbage) DISABLES dedupe.

    ROLLBACK: settings.playbook_score_dedupe_ttl_s. 0 restores the pre-2026-12-12
    "score every time" posture (accepted only for a single-replica site: the
    store counter increments, so re-scoring inflates the evidence).
    """
    try:
        ttl = float(getattr(settings, "playbook_score_dedupe_ttl_s", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    return ttl if ttl > 0 else 0.0


def _max_ids() -> int:
    """How many ids one turn may score; a non-positive knob scores NONE.

    ROLLBACK: settings.playbook_score_max_ids=0 makes the call site inert without
    flipping the enabled flag (useful while diagnosing, since the recall half
    keeps running). FAILURE: a mis-set 0 must never read as "unbounded" - the
    knob is a cap, and a cap of zero means "no writes".
    """
    try:
        cap = int(getattr(settings, "playbook_score_max_ids", 0) or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, cap)


def _scope(thread_id: str, request_id: str) -> str:
    """The dedupe scope: the stable conversation thread, else the request id.

    THREAD FIRST because it is what makes the window useful: consecutive
    requests of one harness session share a thread (core.canonical.thread_key),
    so a handback continuation cannot re-score the same procedure. The request id
    is the fallback for a request with no fingerprint, where dedupe degenerates
    to per-request (still correct, just narrower).
    """
    return " ".join(str(thread_id or "").split()) or " ".join(str(request_id or "").split())


def _unique_ids(memory_ids: Sequence[str] | None) -> list[str]:
    """The non-empty ids, whitespace-collapsed, deduped in first-seen order."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in memory_ids or []:
        memory_id = " ".join(str(raw or "").split())
        if memory_id and memory_id not in seen:
            seen.add(memory_id)
            out.append(memory_id)
    return out


def _prune(now: float) -> None:
    """Drop expired entries, then enforce _DEDUPE_MAX by evicting the oldest.

    Called on every WRITE, so the dict cannot grow unbounded between writes;
    expired entries are gone before the ceiling is applied, so a burst after an
    idle window keeps the live entries instead of evicting them.
    """
    expired = [key for key, expires in _DEDUPE.items() if expires <= now]
    for key in expired:
        del _DEDUPE[key]
    if len(_DEDUPE) > _DEDUPE_MAX:
        victims = sorted(_DEDUPE, key=lambda key: _DEDUPE[key])[: len(_DEDUPE) - _DEDUPE_MAX]
        for key in victims:
            del _DEDUPE[key]


def _suppressed(key: tuple[str, str], now: float) -> bool:
    """True when this (scope, memory id) was scored inside the dedupe window."""
    expires = _DEDUPE.get(key)
    return expires is not None and expires > now


def _forget(key: tuple[str, str]) -> None:
    """Release a dedupe claim whose write did NOT land.

    A claim is taken BEFORE the network hop (see score_injected), so every
    non-success path must hand it back: a transient store fault must not suppress
    the next legitimate score for the whole TTL window."""
    _DEDUPE.pop(key, None)


def _remember(key: tuple[str, str], now: float) -> None:
    """Mark this (scope, memory id) as scored until now + TTL (0 TTL = never)."""
    ttl = _dedupe_ttl_s()
    if ttl <= 0:
        return
    _DEDUPE[key] = now + ttl
    _prune(now)


def _note(verdicts: Iterable[Any] | None, request_id: str) -> str:
    """The evidence note stored beside the counter: WHICH verdicts, WHICH turn.

    The store keeps it as last_note (500-char cap), so this is the one line that
    later explains why a procedure was marked good or bad. Sorted verdict names
    make two runs over one turn write byte-identical notes.
    """
    names = sorted(_verdict_names(verdicts))
    note = "auto: agent_eval " + "/".join(names) + " (request=" + str(request_id or "") + ")"
    return note[:NOTE_MAX_CHARS]


async def score_injected(
    memory_ids: Sequence[str] | None,
    verdicts: Sequence[Any] | None,
    *,
    score: PlaybookScore | None,
    request_id: str,
    thread_id: str = "",
    key_id: Any = None,
) -> None:
    """Score the playbooks injected into one turn; NEVER raises (FAIL OPEN).

    memory_ids are the ids of the records that actually RENDERED into this
    request's block (core.playbook.extract_playbook_ids), verdicts are the
    deterministic agent_eval findings for the same turn, and score is the
    injected MCP writer. Per id, in order:
      - suppressed by the dedupe window -> observe "duplicate", skip the call;
      - the call raises or answers no text -> observe "error", ONE warning, and
        the NEXT id is still attempted (one bad id must not lose the others);
      - the store accepted it -> observe "success"/"fail" (the turn's outcome).
    A no-client binding observes "no_client"; a verdict set with no usable
    signal (including a clean verdict with no tool evidence) observes "skipped"
    and writes nothing. Zero ids is not an outcome (there was nothing to score)
    and reports nothing.

    The cap (playbook_score_max_ids) is applied AFTER the within-turn dedupe, so
    a duplicated id cannot consume a slot that a distinct one needs. A cap of 0
    is the operator's inert rollback: it returns BEFORE any outcome is computed
    or reported, so NO metric ticks at all (not even "skipped").
    """
    try:
        if score is None:
            # The loop is enabled but the memory server is not registered: the
            # one outcome an operator must see, because the fix is a registry row.
            _metrics.observe_playbook_score(SCORE_NO_CLIENT)
            return
        ids = _unique_ids(memory_ids)
        if not ids:
            return
        cap = _max_ids()
        if cap <= 0:
            # 0 is the operator's "score nothing" rollback, not a fault: no id is
            # eligible and there is no outcome to report (a deliberate no-op must
            # not pollute the counter an operator reads during the rollback).
            # Checked BEFORE the verdict/outcome report (review 2026-12-18): a
            # tool-call-free clean verdict must not tick SCORE_SKIPPED while the
            # call site is documented as inert.
            return
        outcome = outcome_for_verdicts(verdicts)
        if outcome is None:
            _metrics.observe_playbook_score(SCORE_SKIPPED)
            return
        note = _note(verdicts, request_id)
        scope = _scope(thread_id, request_id)
        now = _now()
        for memory_id in ids[:cap]:
            key = (scope, memory_id)
            if _suppressed(key, now):
                _metrics.observe_playbook_score(SCORE_DUPLICATE)
                continue
            # CLAIM BEFORE THE AWAIT (review 2026-12-12): the write is a network
            # hop, so a second request of the SAME thread can run this check while
            # the first is suspended in score() - both would pass it and the store
            # counter (which INCREMENTS, it is not idempotent) would move twice.
            # Taking the claim first makes the second a "duplicate"; every
            # non-success path hands it back (see _forget) so a transient fault
            # does not silence the next real score.
            _remember(key, now)
            try:
                text = await score(memory_id, outcome, note)
            except Exception:
                _forget(key)
                _metrics.observe_playbook_score(SCORE_ERROR)
                log.warning(
                    "playbook scoring failed for memory_id=%s (request=%s) - continuing",
                    memory_id,
                    request_id or "-",
                    exc_info=True,
                )
                continue
            if not text:
                # The binder answers "" for every transport/MCP-error path, so a
                # falsy answer is a failed write, not an empty success.
                _forget(key)
                _metrics.observe_playbook_score(SCORE_ERROR)
                log.warning(
                    "playbook scoring returned no confirmation for memory_id=%s (request=%s) - continuing",
                    memory_id,
                    request_id or "-",
                )
                continue
            # The claim was taken before the hop; refresh it so the window starts
            # when the write actually LANDED (a slow write must not shorten it).
            _remember(key, _now())
            _metrics.observe_playbook_score(outcome)
            if key_id is not None and thread_id and bool(getattr(settings, "playbook_tail_updates_enabled", True)):
                # Fresh evidence for a FROZEN recalled block (2026-12-18): the
                # block keeps its first-turn counters (re-rendering it would
                # bust the upstream prefix cache); queue the landed outcome for
                # the conversation's NEXT turn, which delivers it as a TAIL
                # note after the conversation. Advisory + fail-open: the store
                # counter remains the source of truth.
                await playbook_evidence_store.record(key_id, thread_id, memory_id, outcome)
    except Exception:  # pragma: no cover - the ONE guarantee: never raise
        log.warning("playbook scoring failed open (request=%s)", request_id or "-", exc_info=True)


async def _run_scoring(
    memory_ids: Sequence[str] | None,
    verdicts: Sequence[Any] | None,
    *,
    client_factory: ClientFactory,
    request_id: str,
    thread_id: str,
    key_id: Any = None,
) -> None:
    """Bind the writer, then score - the background half of schedule_injected.

    The bind is INSIDE the task on purpose: resolving the memory server is a
    registry read plus credential assembly, and none of it belongs on the
    response path either. A binder fault is the task's fault, not the turn's.
    """
    try:
        score = await client_factory()
        await score_injected(
            memory_ids,
            verdicts,
            score=score,
            request_id=request_id,
            thread_id=thread_id,
            key_id=key_id,
        )
    except Exception:  # pragma: no cover - score_injected never raises; the binder might
        log.warning("playbook scoring task failed open (request=%s)", request_id or "-", exc_info=True)


def schedule_injected(
    memory_ids: Sequence[str] | None,
    verdicts: Sequence[Any] | None,
    *,
    client_factory: ClientFactory,
    request_id: str,
    thread_id: str = "",
    key_id: Any = None,
) -> bool:
    """Score one turn's playbooks in the BACKGROUND; True when a task started.

    The relay call site must NOT await this: the score is evidence for a later
    turn, and the request must close as soon as the answer is written (see the
    _BG_TASKS section comment). False means there was no running loop (a sync
    caller or a unit test), in which case nothing was scheduled and nothing was
    scored - never an exception, because the turn's correctness does not depend
    on this call.
    """
    try:
        # Ask for the loop BEFORE building the coroutine: create_task() raising
        # RuntimeError would leave an un-awaited coroutine behind (a
        # "never awaited" RuntimeWarning, and noise in every sync test).
        asyncio.get_running_loop()
    except RuntimeError:
        log.warning("playbook scoring not scheduled (no running loop, request=%s)", request_id or "-")
        return False
    try:
        task = asyncio.create_task(
            _run_scoring(
                memory_ids,
                verdicts,
                client_factory=client_factory,
                request_id=request_id,
                thread_id=thread_id,
                key_id=key_id,
            )
        )
    except RuntimeError:
        # The loop can close between the check above and create_task (shutdown
        # racing a last turn). Same answer as "no loop": the score is skipped, the
        # turn is untouched - this function never raises.
        log.warning("playbook scoring not scheduled (loop closing, request=%s)", request_id or "-")
        return False
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return True


async def drain_background() -> None:
    """Await every in-flight scoring task (tests; the app lifespan calls it at shutdown).

    Scoring schedules nothing further, so this terminates: each pass gathers the
    current set (the done-callback discards entries as they finish) until none is
    left. Exceptions are already absorbed inside the tasks.
    """
    while _BG_TASKS:
        await asyncio.gather(*list(_BG_TASKS), return_exceptions=True)
