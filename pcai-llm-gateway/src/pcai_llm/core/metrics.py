"""Prometheus metrics for the gateway (wave: observability essentials).

WHY this module exists: /metrics previously mounted prometheus_client's
DEFAULT registry, which exported only Python process metrics — every
gateway-relevant fact (requests, budget rejections, breaker state, relay
depth) was invisible to Prometheus. The usage LEDGER holds the same facts
but is queryable only through Postgres/admin; a scrape-time Counter is the
surface alerting rules need (5xx ratio, breaker-open, budget-exhaustion
rate).

Design rules (all learned the hard way in this fleet):

1. SINGLE IMPORT POINT. Every other module imports its metrics from HERE —
   never `from prometheus_client import ...` directly at a call site — so
   the optional-dependency guard exists in exactly one place.
2. NO-OP SHIMS on ImportError. prometheus_client is an OPTIONAL dependency
   (the app mounts /metrics import-guarded — app.py's additive-metrics
   convention); the shims below have the same names and method signatures
   as the real objects, so call sites stay UNCONDITIONAL and a missing
   dependency degrades to "metrics are no-ops", never to request failures.
3. NO PER-KEY LABELS. Keys are unbounded and tenant-churned; a per-key
   label would grow the registry without bound and leak tenant names into
   a surface that is exposed on the same port as the data plane. Per-key
   questions belong to the ledger (which is access-controlled), not to
   Prometheus. `model` is bounded by the endpoint registry, `endpoint`
   by fleet size, `server` by the MCP registry — all acceptable.
4. LEDGER-VOCABULARY STATUS. The `status` label reuses usage_ledger.status
   verbatim (ok|error|cache_hit|budget_exceeded|rate_limited) so a metric
   and its ledger row can never disagree about what happened — the
   counter is bumped INSIDE settle() (core.budgets), the single choke
   point every outcome already flows through, rather than at ~25
   scattered call sites that would drift.

Nothing here reads config: /metrics itself stays gated by
PCAI_LLM_METRICS_ENABLED in app.py; this module only defines the series.
"""

from __future__ import annotations

import logging
import math
from typing import Any

log = logging.getLogger(__name__)

try:  # optional dependency — see design rule 2
    from prometheus_client import Counter, Gauge, Histogram

    _REAL = True
except ImportError:  # pragma: no cover - exercised via tests' sys.modules shim
    _REAL = False
    Counter = Gauge = Histogram = None  # type: ignore[assignment,misc]

# LLM-shaped latency buckets: generation runs 1s..minutes; the default
# prometheus buckets (.005..10) would put every real LLM call in the top
# bucket and make the histogram useless.
_LLM_BUCKETS = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0)

# Pre-task playbook injection OUTCOMES (core.playbook's read half, wired at the
# relay's with_system_prefix seam). A closed enum, never a task signature, model
# name or key id: design rule 3 exists precisely so an injection counter cannot
# become a cardinality bomb or leak tenant text onto the /metrics port.
#
# The STRINGS are owned by core.playbook, which classifies each outcome: that
# module is stdlib-only and importable without pcai_llm, so it cannot import
# this one. The tuple is repeated here so the vocabulary lives beside the
# counter it labels, exactly as CASCADE_PICK_REASONS does for its series; a
# test pins the two vocabularies equal, so this copy cannot drift silently.
PLAYBOOK_INJECTION_OUTCOMES = (
    "injected",  # the rendered block reached the system prefix
    "empty_recall",  # the store answered, nothing was renderable
    "no_match",  # require-match refused the store's whole-store fallback (store healthy)
    "timeout",  # the recall exceeded playbook_inject_timeout_ms
    "error",  # transport/parse fault, or a misconfigured bound
    "no_client",  # no usable memory server (recall is None)
    "no_task",  # no usable task signature (nothing to recall for)
    "already_present",  # the turn already carried a block; never injected twice
    "frozen",  # the conversation's prefix is frozen: reused, not re-recalled
)


# Playbook SCORING OUTCOMES (core.playbook_score, the evidence loop, 2026-12-12).
# Closed enum for the same reason as the injection vocabulary above: one tick per
# scored id, and the label must never be able to hold a task signature, memory id
# or key id (design rule 3 - a cardinality bomb AND a tenant-text leak).
#
# WHY A SECOND COUNTER: injection being ON says nothing about whether the store
# ever LEARNS. Before this, record_playbook_outcome had zero call sites, so every
# playbook stayed 0/0 (unproven) and ranking degenerated to newest-first. This
# counter is the only way to tell "the loop is scoring" from "the flag is on and
# nothing is written" - the same shape as the injection counter above, one step
# further down the pipeline:
#   success/fail   the store ACCEPTED one outcome (the counter incremented)
#   duplicate      in-process dedupe suppressed it (already scored for this thread)
#   skipped        the turn's verdicts carried no usable signal (not clean, not a
#                  known failure) - nothing to infer, so nothing was scored
#   no_client      the memory server is not registered: scoring has nothing to call
#   error          the MCP call failed, or answered with no text (transport/MCP)
# The strings are owned by core.playbook_score.SCORE_OUTCOMES; a test pins the two
# tuples equal so this copy cannot drift.
PLAYBOOK_SCORE_OUTCOMES = (
    "success",  # one injected playbook scored SUCCESS (the turn finished cleanly)
    "fail",  # one injected playbook scored FAIL (the turn did not finish cleanly)
    "skipped",  # the verdicts were neither clean nor a known failure - no evidence
    "duplicate",  # already scored for this (thread|request, memory id) recently
    "no_client",  # no usable memory server: nothing to score through
    "error",  # the MCP scoring call failed (fail open: the turn is unaffected)
)


class _NoopMetric:
    """Stand-in with the real metric's method surface; records nothing."""

    def labels(self, *_a: Any, **_k: Any) -> _NoopMetric:
        return self

    def inc(self, _amount: float = 1.0) -> None:
        return None

    def dec(self, _amount: float = 1.0) -> None:
        return None

    def set(self, _value: float) -> None:
        return None

    def observe(self, _value: float) -> None:
        return None


def _pool_stat(method: str) -> Any:
    """A SCRAPE-TIME reader for one asyncpg Pool stat. NEVER raises.

    Why a function and not a background updater: the pool handle is created
    at boot and replaced on reconnect, so a value captured at import time
    would go stale (or point at a closed pool). Reading `db.pool` inside the
    callback also keeps this module importable without db/ — the import is
    lazy precisely because core.metrics is imported BY modules that db/
    imports, so a module-level import would cycle.

    A missing pool (unit tests, pre-boot scrape, closed pool) reports 0.0
    rather than raising: a metrics scrape must never fail a request path or
    the scrape itself.
    """

    def _read() -> float:
        try:
            from ..db import db as _db

            pool = getattr(_db, "pool", None)
            if pool is None:
                return 0.0
            return float(getattr(pool, method)())
        except Exception:
            return 0.0

    return _read


if _REAL:
    REQUESTS = Counter(
        "gateway_requests_total",
        "Request outcomes, vocabulary identical to usage_ledger.status.",
        ["model", "status", "kind"],
    )
    LATENCY = Histogram(
        "gateway_request_latency_seconds",
        "End-to-end request latency per model and kind.",
        ["model", "kind"],
        buckets=_LLM_BUCKETS,
    )
    TTFT = Histogram(
        "gateway_ttft_seconds",
        "Time to first streamed response chunk.",
        ["model"],
        buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0),
    )
    # Plain-stream pre-work split of gateway_ttft_seconds (2026-12-20): the
    # benchmark could not separate gateway pre-upstream cost from upstream
    # queueing (u=64 gaps of 3-5 s between handler entry and the upstream call
    # had no server-side series). Observed ONCE per plain-stream request, just
    # before the FIRST upstream send: request start -> first send = admission,
    # routing, DB pre-work (rate/budget/stickiness/canonical), breaker pick.
    # gateway_ttft_seconds minus this is the upstream's own time to first byte.
    PLAIN_PRE_UPSTREAM = Histogram(
        "gateway_plain_pre_upstream_seconds",
        "Plain-stream proxy: request start -> first upstream model call start (the gateway-added pre-stream cost; gateway_ttft_seconds minus this is the upstream's own time to first byte). One sample per plain-stream request that reaches an upstream send.",
        ["model"],
        buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
    )
    BUDGET_REJECTIONS = Counter(
        "gateway_budget_rejections_total",
        # HONEST SCOPE (audit C7, 2026-10-29): this counts GATE EVALUATIONS that
        # returned a refusal, not refused REQUESTS. check_budgets is called once
        # per cascade candidate (cascade.py x2, routes_proxy x2, toolrelay x2,
        # routes_distill x1), so one cascading request can contribute several.
        # It was documented as "calls refused". Counting requests instead needs
        # the refusing family plumbed through GateResult to each terminal raise
        # site — a follow-up, not a silent re-meaning of an existing series.
        "Budget-gate candidate refusals (one per refusing candidate; a cascading request may contribute several).",
        ["kind"],  # tokens | usd (which budget family refused)
    )
    RATE_LIMITED = Counter(
        "gateway_rate_limited_total",
        "Calls refused by a rate/backpressure gate.",
        ["scope"],  # rpm | tpm | concurrency
    )
    BREAKER_OPEN = Gauge(
        "gateway_breaker_open",
        "1 while an endpoint is in cooldown (breaker tripped).",
        ["endpoint"],
    )
    BREAKER_TRIPS = Counter(
        "gateway_breaker_trips_total",
        "Times an endpoint's breaker tripped into cooldown.",
        ["endpoint"],
    )
    RELAY_ITERATIONS = Histogram(
        "gateway_relay_iterations",
        "Model iterations consumed per relay turn (completed streams; "
        "aborted streams surface via requests/latency instead).",
        ["model"],
        buckets=(1, 2, 3, 5, 8, 12, 16, 24, 32),
    )
    MCP_ACL_DENIED = Counter(
        "gateway_mcp_acl_denied_total",
        "MCP calls denied by the default-deny ACL or server tool policy.",
        ["server"],
    )
    # Argument-level policy stage (P0-1, 2026-10-26 hardening plan): the ACL
    # gate answers "may this key use this tool?"; it never sees the ARGUMENTS.
    # This counter makes the new argument stage visible separately from the
    # ACL wall, so "the model tried to reach the metadata service" is a
    # distinguishable series from "the model was not granted the tool".
    # reason vocabulary (bounded, NOT the caller's text):
    #   url-destination | cluster-host | scheme | ip-literal | too-deep
    MCP_POLICY_BLOCKED = Counter(
        "gateway_mcp_policy_blocked_total",
        "MCP calls refused by the argument-level policy stage (destination "
        "deny-list) before the upstream server was contacted.",
        ["server", "tool", "reason"],
    )
    # Structural telemetry for the "retrieved content is data" rule (P2-3):
    # a call whose arguments carry a payload-shaped blob is FLAGGED here, not
    # refused (blocking payloads needs an egress proxy; see the plan's
    # stated limit). signal vocabulary: base64-blob | long-query | long-path
    MCP_ARG_TELEMETRY = Counter(
        "gateway_mcp_arg_telemetry_total",
        "MCP calls whose arguments looked payload-shaped (exfiltration "
        "telemetry for the argument stage; never a refusal).",
        ["server", "tool", "signal"],
    )
    # P2-1 (attribution): MCP counters carried only {tool, outcome} with no
    # caller/model dimension, so the plan's "<1 in 100,000 calls" event was
    # visible as a rate and unattributable. Design rule 3 still forbids a
    # per-KEY label (keys are unbounded, tenant-churned, and the /metrics port
    # is public); the two BOUNDED dimensions that answer "who" are used
    # instead:
    #   model  - bounded by the endpoint registry; "" normalises to
    #            "unattributed" (the relay path settles with model="*" today -
    #            see the P1-1 note in routes_proxy).
    #   server - bounded ONLY BY THE CALLER'S DISCIPLINE, not by anything
    #            this counter does: each call site must pass a
    #            registry-resolved server name (or the fixed "unknown"
    #            bucket), never a caller-supplied string — an unverified
    #            argument here is an unbounded label cardinality bomb
    #            (audit P1-5, 2026-11-10; the old "bounded by the MCP
    #            registry" comment described the registry, not the call
    #            sites).
    # Per-KEY attribution stays in usage_ledger / mcp_call_audit, which are
    # access-controlled and now hash-chained.
    MCP_CALLS = Counter(
        "gateway_mcp_calls_total",
        "MCP tool calls by server, terminal outcome and serving model "
        "(attribution for the exfiltration class; per-key detail lives in "
        "the chained mcp_call_audit trail, never in a metric label).",
        ["server", "outcome", "model"],
    )
    BUDGET_WARNING = Counter(
        "gateway_budget_warning_total",
        "Responses emitted with an X-Budget-Warning threshold header.",
        ["threshold"],  # 80 | 95
    )
    ADMIN_AUTH_FAILURES = Counter(
        "gateway_admin_auth_failures_total",
        "Failed /admin/* authentications (brute-force telemetry the audit "
        "trail can't answer — it records only successful mutations).",
        ["reason"],  # invalid-key | missing-key | group-denied
    )
    UPSTREAM_AUTH_DEGRADED = Gauge(
        "gateway_upstream_auth_degraded",
        "1 while an upstream credential is unresolved (undecryptable panel "
        "token or missing by-ref Secret env) — calls go out UNAUTHENTICATED "
        "and succeed invisibly on upstreams that don't require auth.",
        ["server"],
    )
    CASCADE_HEAD_PICKS = Counter(
        "gateway_cascade_head_picks_total",
        "Cascade head picks for the auto-demand-aware entry "
        "(load-aware cascade). reason: sticky = a conversation-start "
        "pick was reused from the sticky record, load = off-peak "
        "per-model state chose the head, default = feature off/inert "
        "and the profile order head stands, unhealthy = the named "
        "model was EXCLUDED from the ranking because its pool has no "
        "available endpoint (an additional tick beside the pick's own "
        "reason, so the exclusion rate is alertable).",
        ["picked", "reason"],  # picked = registered model name; reason: sticky | load | default | unhealthy
    )
    TPM_CACHE_REFUND = Counter(
        "gateway_tpm_cache_refund_tokens_total",
        "Prompt-cache tokens refunded from TPM rate windows at settle "
        "(rate_limit_exclude_cached_tokens). Window-rollover discards are "
        "reported separately so refunds + discards reconcile against the "
        "ledger cached_tokens column.",
        ["outcome"],  # refunded | discarded
    )
    # URL-guard resolver saturation (cross-validation 2026-11-10): the SSRF
    # destination check resolves model-supplied hostnames through a bounded
    # pool of per-call daemon threads (core.url_guard); exhaustion is a
    # DISTINCT fail-closed outcome (ResolverSaturated) that a log line alone
    # does not put on a dashboard. NO labels on purpose: saturation is a
    # POD-level condition, not a per-server/tool/key one.
    URL_GUARD_RESOLVER_SATURATED = Counter(
        "gateway_url_guard_resolver_saturated_total",
        "Destination checks refused fail-closed because the bounded DNS "
        "resolver pool was saturated (core.url_guard.ResolverSaturated).",
    )
    # --- session-memory distiller (2026-10-14) -----------------------------
    # Added after a TOTAL feed outage that nothing could detect: the sweep
    # raised on every pass, the exception was swallowed at log.debug, /health
    # stayed 200 and no metric existed -- so the only way to notice was a human
    # seeing the memory count stop growing. These three series make the feed
    # observable:
    #   DUE_ROWS      - rows the sweep selected but has not yet written; a
    #                   sustained non-zero value IS the outage signature (the
    #                   backlog was stuck > 0 the whole time while nothing was
    #                   written). Normal steady state hovers near 0.
    #   LAST_WRITE_TS - Unix time of the last SUCCESSFUL memory write; a stale
    #                   value means the pipeline stopped end to end.
    #   WRITES        - completed writes by path/outcome, so a rising
    #                   outcome=failed rate is visible before the store stalls.
    DISTILL_DUE_ROWS = Gauge(
        "gateway_distill_due_rows",
        "Conversations/canonical rows currently due for distillation "
        "(selected but not yet written). Sustained > 0 = the feed is stalled.",
        ["path"],  # conversations | canonical
    )
    DISTILL_LAST_WRITE_TS = Gauge(
        "gateway_distill_last_write_timestamp_seconds",
        "Unix timestamp of the last SUCCESSFUL memory write by the distiller. "
        "Stale = the automatic memory feed has stopped.",
    )
    DISTILL_WRITES = Counter(
        "gateway_distill_writes_total",
        "Distiller memory writes by path and outcome.",
        ["path", "outcome"],  # outcome: ok | failed | skipped
    )
    # Skip-reason visibility (2026-12-20): WRITES{outcome=skipped} says a row
    # was skipped but not WHY. On 2026-12-19: 88 skipped/24h against 14 ok —
    # the skipped bucket hides the difference between "row was deliberately
    # claimed" (short/unchanged/suppressed markers) and "row is starving on a
    # broken gate/model/memory path" (gate_not_attached, model_unavailable,
    # memory_unavailable, raw_fallback_disabled, floored, ...). Bounded
    # vocabulary, no per-key labels (design rule 3). WRITES itself is
    # unchanged: dashboards/alerts depend on its labels.
    DISTILL_SKIPS = Counter(
        "gateway_distill_skips_total",
        "Distiller row skips by path and reason (one tick per row whose engine "
        "returned False). Complements gateway_distill_writes_total{outcome=skipped} "
        "without changing it.",
        ["path", "reason"],  # path: conversations | canonical; reason: see observe_distill_skip
    )
    # --- decision-model routing (2026-10-26) -------------------------------
    # Added because NOTHING could answer "how often does the router call the
    # decision model, and how often does that change the served model?" -- so
    # every threshold (confidence floor, switch margin, call cadence) was
    # tuned blind. These three series close that gap:
    #   DECISION_CALLS  - one tick per decision attempt, by outcome. A high
    #                     outcome=abstained rate means the floor is mis-set;
    #                     outcome=error means the endpoint is unhealthy.
    #   DECISION_LATENCY- the wall time the seam adds to a routed request
    #                     (measured ~300ms on a small state, bounded by the
    #                     configured timeout). This is the user-facing cost.
    #   ROUTE_SWITCHES  - how often the router CHANGES the served model, split
    #                     by whether hysteresis held it. switched is the number
    #                     that decides whether a re-prefill budget is at risk.
    DECISION_CALLS = Counter(
        "gateway_decision_calls_total",
        "Decision-model routing attempts by outcome. outcome: served (the "
        "model's choice was adopted), held (the choice was rejected by the "
        "switch hysteresis margin), abstained (below the confidence floor or "
        "malformed), error (transport/timeout), skipped (fewer than two "
        "candidates, so no call was made).",
        ["outcome"],
    )
    DECISION_LATENCY = Histogram(
        "gateway_decision_latency_ms",
        "Wall time of one decision-model call, in milliseconds.",
        buckets=(50, 100, 200, 300, 500, 750, 1000, 1500, 2500, 5000),
    )
    ROUTE_SWITCHES = Counter(
        "gateway_route_switches_total",
        "Routing outcomes that move a conversation between models. outcome: "
        "switched (the incumbent changed), held (a challenger was blocked by "
        "the switch hysteresis margin), same (the pick equalled the "
        "incumbent), cold (no incumbent yet), shadow_would (shadow mode: a "
        "switch WOULD have happened but nothing was served, so nothing was "
        "re-prefilled).",
        ["outcome"],
    )

    # --- Postgres pool occupancy (2026-11-02) ------------------------------
    # Without these the pool is sized BLIND: the operator has to reason that
    # maxReplicas x dbPoolMax must fit the server's max_connections, with no
    # measurement of the demand side. Reported per process — the aggregate is
    # sum() across pods, which is exactly the number that must stay under the
    # server limit.
    #
    # size = connections currently open; idle = open but unused; max = the
    # configured ceiling (settings.db_pool_max). Sustained size == max with
    # idle near 0 is the signal that the pool is the constraint; size well
    # under max means raising it would buy nothing.
    DB_POOL_SIZE = Gauge(
        "gateway_db_pool_size",
        "Connections currently open in this process's Postgres pool.",
    )
    DB_POOL_IDLE = Gauge(
        "gateway_db_pool_idle",
        "Idle connections held by this process's Postgres pool.",
    )
    DB_POOL_MAX = Gauge(
        "gateway_db_pool_max",
        "Configured ceiling (dbPoolMax) for this process's Postgres pool.",
    )
    RESPONSE_CACHE = Counter(
        "gateway_response_cache_total",
        "Exact-match response-cache events. mode=shadow counts WOULD-BE hits "
        "(nothing is served); mode=active counts served hits and misses. A "
        "shadow hit rate is the only honest way to decide whether enabling "
        "the cache is worth it on this workload.",
        ["mode", "result"],  # shadow|active x hit|miss
    )
    TOOL_COMPRESS = Counter(
        "gateway_tool_compress_total",
        "Deterministic tool-result compression outcomes in the relay. "
        "compressed = the model saw the rewrite; not_stored = a candidate was "
        "built but the original could not be retained (over the store ceiling, "
        "no key, or a failed write), so the original passed through; shadow = "
        "measured, nothing rewritten. A zero rate on a mode=on fleet means the "
        "detectors are not matching the traffic — the failure this counter was "
        "added to make visible.",
        ["mode", "kind", "outcome"],
    )
    TOOL_COMPRESS_CHARS_SAVED = Counter(
        "gateway_tool_compress_chars_saved_total",
        "Characters removed by tool-result compression (before-after, marker "
        "included), counted ONCE per rewritten result. The context saving is "
        "larger than this number: a rewritten result is re-prefilled on every "
        "later iteration of its turn.",
        ["mode"],
    )
    # --- pre-task playbook injection (2026-11-24) --------------------------
    # Injection was only provable through effective_prompts: a timeout, an empty
    # store and a missing memory server all produced the SAME observable outcome
    # (no block in the prompt), so "injection is enabled and yielding nothing"
    # had to be diagnosed from log lines (the 2026-11-23 register records exactly
    # that: playbookInject.timeoutMs was too low in production and the only
    # evidence was a WARNING per turn). This series makes the outcome countable.
    # ONE tick per relay turn whose playbook_inject_enabled flag is on, so the
    # outcomes partition those turns and outcome=timeout vs empty_recall becomes
    # a ratio an operator can alert on (raise the timeout) instead of a log grep.
    PLAYBOOK_INJECTIONS = Counter(
        "gateway_playbook_injections_total",
        "Pre-task playbook injection outcomes, one per relay turn with the "
        "feature enabled. outcome: injected (the block reached the system "
        "prefix) | empty_recall (the store answered nothing renderable) | "
        "no_match (require-match refused the store's whole-store fallback; the "
        "store is healthy, the task is new to it) | "
        "timeout (recall exceeded playbook_inject_timeout_ms) | error "
        "(transport/parse fault or a misconfigured bound) | no_client (no "
        "usable memory server) | no_task (no usable task signature) | "
        "already_present (the turn already carried a block; never injected "
        "twice). The enum is PLAYBOOK_INJECTION_OUTCOMES; the label never "
        "carries a task signature, model or key.",
        ["outcome"],
    )
    # --- pre-task playbook SCORING: the evidence loop (2026-12-12) ---------
    # Injection has a counter (above); the thing the counter made visible was
    # that injection happened and the store never LEARNED: record_playbook_outcome
    # had zero call sites, so all 130 playbooks were 0/0 and ranking fell back to
    # newest-first. WHAT EACH SERIES COUNTS (read this before doing arithmetic on
    # the dashboard):
    #   success + fail  = one tick per ID whose write the store ACCEPTED, so their
    #                     sum IS the number of counter increments this gateway made.
    #   duplicate       = one tick per ID suppressed by the in-process dedupe (no
    #                     write; per ID, not per turn).
    #   error           = one tick per ID whose write FAILED (falsy text, binder or
    #                     MCP fault) - the store did NOT increment, so it must not
    #                     be counted as evidence.
    #   skipped         = ONE PER TURN, not per id: the verdicts carried no usable
    #                     signal, so no id was attempted.
    #   no_client       = ONE PER TURN: the memory server is not registered.
    # Hence "how many counters moved" is success+fail alone (never total-duplicate),
    # and the per-turn labels must not be divided into per-id figures. A long
    # all-zero series with playbookScore.enabled=true is the exact silent death
    # this counter exists to catch.
    PLAYBOOK_SCORES = Counter(
        "gateway_playbook_scores_total",
        "Playbook evidence-loop outcomes, one per injected id handled at turn "
        "completion. outcome: success | fail (the store accepted the outcome and "
        "incremented its counter) | skipped (the turn's deterministic verdicts "
        "carried no usable signal) | duplicate (already scored for this thread in "
        "the dedupe TTL) | no_client (no usable memory server) | error (the MCP "
        "scoring call failed; fail open). The enum is PLAYBOOK_SCORE_OUTCOMES; the "
        "label never carries a task signature, memory id, model or key.",
        ["outcome"],
    )
    # --- relay latency + prefix-cache observability (2026-12-17) ------------
    # WHY: gateway_ttft_seconds is only observed on the plain-stream proxy path
    # (_relay_sse); the RELAY path (DSH's mode) had NO TTFT metric at all, and
    # gateway_request_latency_seconds only measures one model call's stream
    # wall-time. So "the gateway is slow" vs "the model is slow" vs "the prefix
    # cache was missed" could not be separated from metrics: the 2026-12-15/17
    # cache collapse had to be diagnosed from session logs. These series close
    # that gap for the relay path:
    #   RELAY_TTFT          user-visible first-token latency (request start ->
    #                       first reasoning/content delta; includes gateway
    #                       pre-work + upstream TTFT)
    #   RELAY_PRE_UPSTREAM  gateway-added pre-stream cost (request start ->
    #                       first upstream call start: admission, routing,
    #                       playbook recall, catalog, frozen-prefix load)
    #   RELAY_TURN          whole relay turn wall time, one per turn
    #   RELAY_PROMPT_TOKENS prompt tokens of the turn (sum over iterations)
    #   RELAY_CACHE_REUSE   cached_tokens / prompt_tokens of the turn: 1.0 =
    #                       every prompt token served from the upstream prefix
    #                       cache; a low ratio on a large prompt IS the
    #                       re-prefill/cache wall, alertable below ~0.8
    #   PREFIX_FREEZE       frozen-prefix outcomes: created | hit | error
    #   PLAYBOOK_RECALL     pre-task recall wall time by outcome (the recall
    #                       sits on the first-token path of a first turn)
    # Labels are model (bounded by the endpoint registry) and the closed
    # outcome vocabularies - never a key, prefix hash or task text.
    RELAY_TTFT = Histogram(
        "gateway_relay_ttft_seconds",
        "Relay-mode time to the first streamed model token (reasoning or content delta) reaching the client, measured from request start (so it includes the gateway pre-work). The plain-stream gateway_ttft_seconds is not emitted on the relay path.",
        ["model"],
        buckets=(0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0),
    )
    RELAY_PRE_UPSTREAM = Histogram(
        "gateway_relay_pre_upstream_seconds",
        "Relay-mode time from request start until the first upstream model call starts: the gateway-added pre-stream cost (admission + decision routing + playbook recall + catalog + frozen-prefix load).",
        ["model"],
        buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 30.0),
    )
    RELAY_TURN = Histogram(
        "gateway_relay_turn_seconds",
        "Whole relay turn wall time (request start -> stream closed), one sample per relay turn.",
        ["model"],
        buckets=(0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0, 300.0, 600.0),
    )
    RELAY_PROMPT_TOKENS = Histogram(
        "gateway_relay_prompt_tokens",
        "Prompt tokens per relay turn (summed over the turn's model iterations, from upstream usage). This is what a prefix-cache miss has to re-prefill.",
        ["model"],
        buckets=(1000, 4000, 16000, 64000, 128000, 256000, 512000, 768000, 1000000),
    )
    RELAY_CACHE_REUSE = Histogram(
        "gateway_relay_cache_reuse_ratio",
        "Upstream prompt-cache reuse per relay turn: cached_tokens / prompt_tokens summed over the turn's model calls. 1.0 = the whole prompt was served from the prefix cache; a low ratio on a large prompt is a re-prefill (the prefix was rewritten or evicted).",
        ["model"],
        buckets=(0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.99, 1.0),
    )
    PREFIX_FREEZE = Counter(
        "gateway_prefix_freeze_total",
        "Frozen relay prompt-prefix outcomes, one per relay turn. outcome: created (first turn rendered and persisted the prefix) | hit (the stored frozen prefix was reused byte-for-byte; a lost first-turn race counts here) | error (DB fault: failed open on a per-request render). The prefix bytes are never labelled or logged - only their sha256 in the relay access log.",
        ["outcome"],
    )
    TRACE_SPANS_DROPPED = Counter(
        "gateway_trace_spans_dropped_total",
        "OTel spans dropped before export, labelled by reason: pending_full (the in-flight export queue reached its hard cap of 2048 — the collector is slow or down) | no_loop (a span closed outside a running event loop). A non-zero pending_full rate means spans are being lost to backpressure rather than exported.",
        ["reason"],
    )
    PLAYBOOK_RECALL = Histogram(
        "gateway_playbook_recall_seconds",
        "Pre-task playbook recall wall time per attempted recall, labelled by the same closed outcome vocabulary as gateway_playbook_injections_total. Runs before the first model call on a conversation's first (unfrozen) turn.",
        ["outcome"],
        buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0),
    )
    # set_function, not a periodic set(): prometheus_client calls these at
    # scrape time, so the reading is always current and the steady-state cost
    # is one attribute read per scrape rather than a background task.
    DB_POOL_SIZE.set_function(_pool_stat("get_size"))
    DB_POOL_IDLE.set_function(_pool_stat("get_idle_size"))
    DB_POOL_MAX.set_function(_pool_stat("get_max_size"))

else:
    # Deliberate conditional re-definition (import guard) — the mypy-sanctioned
    # pattern; the shims share the real metrics' method surface by construction.
    REQUESTS: Any = _NoopMetric()  # type: ignore[no-redef]
    DB_POOL_SIZE: Any = _NoopMetric()  # type: ignore[no-redef]
    DB_POOL_IDLE: Any = _NoopMetric()  # type: ignore[no-redef]
    DB_POOL_MAX: Any = _NoopMetric()  # type: ignore[no-redef]
    RESPONSE_CACHE: Any = _NoopMetric()  # type: ignore[no-redef]
    TOOL_COMPRESS: Any = _NoopMetric()  # type: ignore[no-redef]
    TOOL_COMPRESS_CHARS_SAVED: Any = _NoopMetric()  # type: ignore[no-redef]
    PLAYBOOK_INJECTIONS: Any = _NoopMetric()  # type: ignore[no-redef]
    PLAYBOOK_SCORES: Any = _NoopMetric()  # type: ignore[no-redef]
    LATENCY: Any = _NoopMetric()  # type: ignore[no-redef]
    TTFT: Any = _NoopMetric()  # type: ignore[no-redef]
    PLAIN_PRE_UPSTREAM: Any = _NoopMetric()  # type: ignore[no-redef]
    BUDGET_REJECTIONS: Any = _NoopMetric()  # type: ignore[no-redef]
    RATE_LIMITED: Any = _NoopMetric()  # type: ignore[no-redef]
    BREAKER_OPEN: Any = _NoopMetric()  # type: ignore[no-redef]
    BREAKER_TRIPS: Any = _NoopMetric()  # type: ignore[no-redef]
    RELAY_ITERATIONS: Any = _NoopMetric()  # type: ignore[no-redef]
    MCP_ACL_DENIED: Any = _NoopMetric()  # type: ignore[no-redef]
    MCP_POLICY_BLOCKED: Any = _NoopMetric()  # type: ignore[no-redef]
    MCP_ARG_TELEMETRY: Any = _NoopMetric()  # type: ignore[no-redef]
    MCP_CALLS: Any = _NoopMetric()  # type: ignore[no-redef]
    BUDGET_WARNING: Any = _NoopMetric()  # type: ignore[no-redef]
    ADMIN_AUTH_FAILURES: Any = _NoopMetric()  # type: ignore[no-redef]
    UPSTREAM_AUTH_DEGRADED: Any = _NoopMetric()  # type: ignore[no-redef]
    CASCADE_HEAD_PICKS: Any = _NoopMetric()  # type: ignore[no-redef]
    TPM_CACHE_REFUND: Any = _NoopMetric()  # type: ignore[no-redef]
    URL_GUARD_RESOLVER_SATURATED: Any = _NoopMetric()  # type: ignore[no-redef]
    DISTILL_DUE_ROWS: Any = _NoopMetric()  # type: ignore[no-redef]
    DISTILL_LAST_WRITE_TS: Any = _NoopMetric()  # type: ignore[no-redef]
    DISTILL_WRITES: Any = _NoopMetric()  # type: ignore[no-redef]
    DISTILL_SKIPS: Any = _NoopMetric()  # type: ignore[no-redef]
    DECISION_CALLS: Any = _NoopMetric()  # type: ignore[no-redef]
    DECISION_LATENCY: Any = _NoopMetric()  # type: ignore[no-redef]
    ROUTE_SWITCHES: Any = _NoopMetric()  # type: ignore[no-redef]
    RELAY_TTFT: Any = _NoopMetric()  # type: ignore[no-redef]
    RELAY_PRE_UPSTREAM: Any = _NoopMetric()  # type: ignore[no-redef]
    RELAY_TURN: Any = _NoopMetric()  # type: ignore[no-redef]
    RELAY_PROMPT_TOKENS: Any = _NoopMetric()  # type: ignore[no-redef]
    RELAY_CACHE_REUSE: Any = _NoopMetric()  # type: ignore[no-redef]
    PREFIX_FREEZE: Any = _NoopMetric()  # type: ignore[no-redef]
    TRACE_SPANS_DROPPED: Any = _NoopMetric()  # type: ignore[no-redef]
    PLAYBOOK_RECALL: Any = _NoopMetric()  # type: ignore[no-redef]


def observe_relay_iterations(model: str, iterations: int) -> None:
    """One completed relay turn's iteration depth (labeled by served model
    so a tenant-heavy relay model is visible without per-key labels)."""
    RELAY_ITERATIONS.labels(model=model).observe(iterations)


def observe_acl_denial(server: str) -> None:
    """One default-deny ACL / server-tool-policy refusal (the two gates
    are morally one deny wall; the ledger distinguishes them in the row's
    error text — the metric keeps cardinality at one label)."""
    MCP_ACL_DENIED.labels(server=server).inc()


def observe_mcp_policy_block(server: str, tool: str, reason: str) -> None:
    """One argument-stage refusal (P0-1). Labels stay bounded: server and
    tool come from the registry + the grant the caller already holds, and
    reason is a fixed vocabulary chosen by the policy stage itself — the
    caller's URL/host text NEVER becomes a label (design rule 3)."""
    MCP_POLICY_BLOCKED.labels(server=server, tool=tool, reason=reason).inc()


def observe_mcp_arg_telemetry(server: str, tool: str, signal: str) -> None:
    """One payload-shaped-argument observation (P2-3 structural rule).
    Telemetry only — the call proceeds."""
    MCP_ARG_TELEMETRY.labels(server=server, tool=tool, signal=signal).inc()


def observe_mcp_call(server: str, outcome: str, model: str = "") -> None:
    """One MCP tool call's terminal outcome, attributed to the SERVING MODEL.

    outcome vocabulary: ok | error | denied | policy_blocked (bounded).
    model "" becomes "unattributed" — an empty label value is legal but a
    named bucket is what makes the unattributed share alertable, which is the
    point of P2-1: you cannot act on a rare event you cannot attribute.
    """
    MCP_CALLS.labels(server=server, outcome=outcome, model=model or "unattributed").inc()


def observe_tool_compress(*, mode: str, kind: str, outcome: str, saved: int) -> None:
    """One deterministic tool-result compression decision.

    outcome vocabulary: compressed | not_stored | shadow (bounded). Saved
    chars are counted only for a rewrite the model actually received — a
    shadow measurement is reported on the wire and in the log, never added to
    a counter whose name promises a real saving.
    """
    TOOL_COMPRESS.labels(mode=mode, kind=kind, outcome=outcome).inc()
    if outcome == "compressed":
        TOOL_COMPRESS_CHARS_SAVED.labels(mode=mode).inc(max(0, saved))


def observe_playbook_injection(outcome: str) -> None:
    """One pre-task playbook injection outcome (core.playbook's read half).

    Called ONCE per relay turn whose feature flag is on, from inside the recall
    (which classifies the outcome) and from the seam's fail-open catch. The
    caller passes a value from PLAYBOOK_INJECTION_OUTCOMES; this helper records
    an unknown value verbatim rather than raising — a metrics call must never
    fail a turn (the no-op-safe posture every helper here shares), and the
    tests pin the vocabulary instead.
    """
    PLAYBOOK_INJECTIONS.labels(outcome=outcome).inc()


def observe_playbook_score(outcome: str) -> None:
    """One playbook evidence-loop outcome (core.playbook_score, the write half).

    Called once per id the loop handles at turn completion, from
    core.playbook_score (which classifies the outcome and never raises). The
    caller passes a value from PLAYBOOK_SCORE_OUTCOMES; this helper records an
    unknown value verbatim rather than raising - a metrics call must never fail a
    turn (the same no-op-safe posture every helper here shares), and the tests
    pin the vocabulary instead.
    """
    PLAYBOOK_SCORES.labels(outcome=outcome).inc()


def observe_url_guard_resolver_saturated() -> None:
    """One destination check refused because the bounded resolver pool was
    exhausted (core.url_guard.ResolverSaturated — the fail-CLOSED outcome,
    distinct from the fail-open gaierror). Global condition: no labels."""
    URL_GUARD_RESOLVER_SATURATED.inc()


def observe_tpm_cache_refund(tokens: int, discarded: bool) -> None:
    """One settle-time TPM refund: refunded when the admission-time window
    row was still live (tokens subtracted), discarded when the minute
    window had rolled over between admission and settle (nothing to adjust -
    the refund is dropped rather than credited to a window the request never
    belonged to). Summing refunded+discarded reconciles against the ledger
    cached_tokens column."""
    TPM_CACHE_REFUND.labels(outcome="discarded" if discarded else "refunded").inc(max(0, tokens))


def observe_decision_call(outcome: str, latency_ms: int | None = None) -> None:
    """One decision-model routing attempt.

    outcome: served | abstained | error | skipped. latency_ms is recorded only
    when a call was actually made (skipped makes none, and a 0 in the latency
    histogram would drag the mean down with non-events).
    """
    DECISION_CALLS.labels(outcome=outcome).inc()
    if latency_ms is not None and latency_ms >= 0:
        DECISION_LATENCY.observe(latency_ms)


def observe_route_switch(outcome: str) -> None:
    """One routing outcome relative to the conversation's incumbent.

    outcome: switched | held | same | cold. `switched` is the series that
    decides whether the re-prefill budget is at risk; `held` counts the
    switches the hysteresis margin blocked (the knob's own effectiveness).
    """
    ROUTE_SWITCHES.labels(outcome=outcome).inc()


def observe_distill_due(path: str, rows: int) -> None:
    """Rows currently due for distill on one path (conversations|canonical).

    Sustained non-zero is the outage signature: during the 2026-10-14 stall
    the due set was non-empty every pass while nothing was ever written.
    """
    DISTILL_DUE_ROWS.labels(path=path).set(max(0, rows))


def observe_distill_write(path: str, outcome: str) -> None:
    """One distiller write attempt outcome (ok|failed|skipped).

    On success this also stamps DISTILL_LAST_WRITE_TS, so a single alert can
    watch "time since the feed last wrote anything" instead of guessing at
    throughput thresholds.
    """
    DISTILL_WRITES.labels(path=path, outcome=outcome).inc()
    if outcome == "ok":
        import time as _time

        DISTILL_LAST_WRITE_TS.set(_time.time())


def observe_distill_skip(path: str, reason: str) -> None:
    """One distiller row skipped without a write, by reason.

    Complements `gateway_distill_writes_total{outcome="skipped"}` (left
    untouched: dashboards/alerts depend on its labels). `path` is
    conversations|canonical; `reason` is a bounded token:
      * marked-skip class (a marker was written, so the row leaves the due
        window): short, unchanged, suppressed;
      * deferred/gate class (nothing was written; the row stays due or backs
        off): gate_not_attached, transcript_too_short, key_gone,
        conversation_gone, budget_exhausted, model_unavailable,
        memory_unavailable, raw_fallback_disabled, floored;
      * residual: write_failed (the memory write failed; row stays due), other.
    Unknown reasons pass through as given so a new branch cannot silently lose
    its telemetry.
    """
    DISTILL_SKIPS.labels(path=path, reason=reason).inc()


def derive_kind(endpoint: str) -> str:
    """Map a settle() endpoint argument onto the metric `kind` label.

    Mirrors how the ledger uses the endpoint column: "embeddings" is the
    embeddings cache path, "mcp:*" / "mcp " prefixes are federation/relay
    tool calls, everything else is a chat-model call (chat settles pass
    the pool endpoint URL, so default to chat rather than guessing).
    """
    if endpoint == "embeddings":
        return "embeddings"
    if endpoint.startswith(("mcp:", "mcp ")):
        return "mcp"
    return "chat"


def observe_settle(
    model: str,
    endpoint: str,
    status: str,
    latency_ms: int,
    kind: str = "",
) -> None:
    """One request outcome — called from settle() so metric and ledger
    agree by construction (design rule 4). `kind` overrides the derived
    label for callers whose endpoint column doesn't start with mcp:.
    """
    k = kind or derive_kind(endpoint)
    REQUESTS.labels(model=model, status=status, kind=k).inc()
    LATENCY.labels(model=model, kind=k).observe(latency_ms / 1000.0)


def observe_ttft(model: str, seconds: float) -> None:
    """Time to first streamed chunk (elapsed seconds, computed by the
    caller from its own started-clock — monotonic vs wall differences
    stay in the caller)."""
    TTFT.labels(model=model).observe(seconds)


def observe_plain_pre_upstream(model: str, seconds: float) -> None:
    """Plain-stream proxy: request start -> first upstream call start (see
    PLAIN_PRE_UPSTREAM). Negative/NaN inputs are dropped (a clock fault must
    never poison the histogram)."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return
    if math.isnan(value) or value < 0.0:
        return
    PLAIN_PRE_UPSTREAM.labels(model=model).observe(value)


def observe_relay_ttft(model: str, seconds: float) -> None:
    """Relay mode: request start -> first streamed model token (see
    RELAY_TTFT). Negative/NaN inputs are dropped (a clock fault must never
    poison the histogram)."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return
    if math.isnan(value) or value < 0.0:  # NaN or negative: ignore
        return
    RELAY_TTFT.labels(model=model).observe(value)


def observe_relay_pre_upstream(model: str, seconds: float) -> None:
    """Relay mode: request start -> first upstream call start (gateway-added
    pre-stream cost; see RELAY_PRE_UPSTREAM)."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return
    if math.isnan(value) or value < 0.0:
        return
    RELAY_PRE_UPSTREAM.labels(model=model).observe(value)


def observe_relay_turn(model: str, seconds: float) -> None:
    """Relay mode: whole turn wall time, one sample per turn."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return
    if math.isnan(value) or value < 0.0:
        return
    RELAY_TURN.labels(model=model).observe(value)


def observe_relay_cache(model: str, prompt_tokens: int, cached_tokens: int) -> None:
    """Relay mode: prompt size + upstream prefix-cache reuse for one turn.

    Both histograms are observed from the same sums so a dashboard can read
    'how big was the prompt' next to 'how much of it was cached'. A turn with
    no prompt tokens observes nothing (nothing to reuse). Cached is clamped
    into [0, prompt] so a malformed upstream usage cannot yield a ratio > 1.
    """
    try:
        prompt = max(0, int(prompt_tokens or 0))
        cached = max(0, int(cached_tokens or 0))
    except (TypeError, ValueError):
        return
    if prompt <= 0:
        return
    cached = min(cached, prompt)
    RELAY_PROMPT_TOKENS.labels(model=model).observe(prompt)
    RELAY_CACHE_REUSE.labels(model=model).observe(cached / prompt)


def observe_prefix_freeze(outcome: str) -> None:
    """One frozen-prefix outcome (created | hit | error)."""
    PREFIX_FREEZE.labels(outcome=outcome).inc()


def observe_trace_span_dropped(reason: str) -> None:
    """One OTel span dropped before export (reason: pending_full | no_loop)."""
    TRACE_SPANS_DROPPED.labels(reason=reason).inc()


def observe_playbook_recall(outcome: str, seconds: float) -> None:
    """Pre-task playbook recall duration, labeled by its outcome."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return
    if math.isnan(value) or value < 0.0:
        return
    PLAYBOOK_RECALL.labels(outcome=outcome).observe(value)


def breaker_trip(endpoint: str) -> None:
    BREAKER_TRIPS.labels(endpoint=endpoint).inc()
    BREAKER_OPEN.labels(endpoint=endpoint).set(1)


def breaker_recover(endpoint: str) -> None:
    BREAKER_OPEN.labels(endpoint=endpoint).set(0)


def budget_warning(threshold: int) -> None:
    BUDGET_WARNING.labels(threshold=str(threshold)).inc()


def admin_auth_failure(reason: str) -> None:
    """One failed /admin/* authentication (reason: invalid-key | missing-key
    | group-denied) — the durable brute-force signal the audit trail
    cannot provide (it records only successful mutations)."""
    ADMIN_AUTH_FAILURES.labels(reason=reason).inc()


def upstream_auth_degraded(server: str, degraded: bool) -> None:
    """Set/clear the per-server degraded-credential gauge (callers decide
    the server label; 1 = calling unauthenticated)."""
    UPSTREAM_AUTH_DEGRADED.labels(server=server).set(1 if degraded else 0)


# reason vocabulary for cascade_head_pick (kept beside the counter so the
# contract lives in exactly one place — the cascade implementation imports
# this to validate/derive its reason):
#   sticky    — conversation-start pick reused from the sticky record
#   load      — off-peak per-model state chose the head (fresh pick)
#   default   — feature off/inert; the profile-order head stands unchanged
#   unhealthy — the named model was EXCLUDED from the load ranking because
#               its pool has no available endpoint. Recorded as an
#               ADDITIONAL tick beside the pick's own reason (one tick per
#               exclusion event, not a replacement), so the exclusion rate
#               is alertable without a second counter.
CASCADE_PICK_REASONS = ("sticky", "load", "default", "unhealthy")


def cascade_head_pick(picked: str, reason: str) -> None:
    """One cascade head decision (load-aware cascade; design brief rule 6).

    picked = the head model name (bounded by the endpoint registry —
    acceptable label cardinality per design rule 3). `reason` should come
    from CASCADE_PICK_REASONS; an unknown value is recorded verbatim rather
    than raising — a metrics call can never fail an admission (the same
    no-op-safe posture as every helper here; the tests pin the vocabulary).
    """
    CASCADE_HEAD_PICKS.labels(picked=picked, reason=reason).inc()
