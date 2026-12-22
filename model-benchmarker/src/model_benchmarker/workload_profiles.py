"""Named workload profiles for ``benchmark_chat`` — PCAI use-case shapes.

The shape table mirrors the team's tokenomics measurement note (the five
use cases: chat, RAG, reasoning/code generation, agentic tool loop, batch)
plus a 1-token probe profile for ingress smoke tests.  A profile replaces
the natural-prompt ``--tasks``/``--context_length`` machinery with a
target shape: a fixed input token budget (ISL), a fixed output cap (OSL),
optional shared-prefix reuse, and a per-user/per-turn client-side tool gap
("think time") for the agentic / RAG profiles.

Deliberate limits, stated in the artifact header as well:

* ISL is a *nominal* target.  This package ships no model tokenizer (the
  deployed image has no ``tokenizers``/``transformers``); the prompt builder
  sizes filler at ``chars_per_token`` (default 5.4, calibrated from the
  existing filler measured against the served DeepSeek/Qwen tokenizers).
  The server-reported ``prompt_tokens`` is still captured per request and
  drives ``prefill tok/s (agg)`` exactly as in every other run.  Pass
  ``--chars_per_token`` to calibrate for your model if needed.
* OSL is enforced by the engine request: ``max_tokens`` = OSL, plus
  ``ignore_eos`` + ``min_tokens`` in ``extra_body`` (disable with
  ``--no-force-output`` or change the field with ``--min_tokens_field``).
* The tool gap is a synthetic client-side sleep, outside the request clocks:
  it shapes load and prefix-cache retention; it does not execute a real tool
  or an MCP/RAG call.  "Tool result" content is synthetic filler sized to
  the profile's fresh-token budget.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, replace
from typing import Any

# Shared with benchmark_chat.render_prompt (kept as one constant so profile
# and natural-prompt filler can never drift apart).
FILLER_BLOCK = (
    "This is auxiliary context text included solely to extend the input "
    "length for benchmarking purposes; it is not part of the task and "
    "should be ignored. The sentence is repeated many times until the "
    "target context size is reached. "
)

DEFAULT_CHARS_PER_TOKEN = 5.4
DEFAULT_GAP_SIGMA = 0.9
DEFAULT_GAP_MIN_MS = 100.0
DEFAULT_GAP_MAX_MS = 30000.0


@dataclass(frozen=True)
class GapSpec:
    """Client-side wait between turns for one user.

    ``median_ms == 0`` disables the gap.  ``sigma == 0`` makes it a fixed
    wait; otherwise delays are lognormal with the given median and sigma,
    clamped to ``[min_ms, max_ms]`` and drawn per user per turn.  The wait is
    never counted in TTFT/ITL/TPOT/E2E (those are server-side request clocks).
    """

    median_ms: float = 0.0
    sigma: float = DEFAULT_GAP_SIGMA
    min_ms: float = DEFAULT_GAP_MIN_MS
    max_ms: float = DEFAULT_GAP_MAX_MS
    where: str = "after_response"  # after_response | before_request

    def enabled(self) -> bool:
        return self.median_ms > 0

    def validate(self) -> None:
        if self.where not in ("after_response", "before_request"):
            raise ValueError(f"gap where must be after_response or before_request, got {self.where!r}")
        if self.median_ms < 0 or self.sigma < 0:
            raise ValueError("gap median_ms and sigma must be >= 0")
        if self.max_ms <= 0 or self.min_ms < 0 or self.min_ms > self.max_ms:
            raise ValueError("gap clamp must satisfy 0 <= min_ms <= max_ms and max_ms > 0")

    def draw_s(self, rng: random.Random) -> float:
        if not self.enabled():
            return 0.0
        if self.sigma <= 0:
            ms = float(self.median_ms)
        else:
            # lognormvariate(mu, sigma) = exp(N(mu, sigma)); median = exp(mu).
            ms = rng.lognormvariate(math.log(self.median_ms), self.sigma)
        ms = min(max(ms, self.min_ms), self.max_ms)
        return ms / 1000.0

    def describe(self) -> str:
        if not self.enabled():
            return "none"
        dist = (
            f"fixed {self.median_ms:g}ms"
            if self.sigma <= 0
            else (f"lognormal(median={self.median_ms:g}ms, sigma={self.sigma:g})")
        )
        return f"{self.where} {dist}, clamp [{self.min_ms:g}, {self.max_ms:g}]ms"


@dataclass(frozen=True)
class SloRule:
    """One SLO check, upper-bounded in milliseconds.

    Metric keys are ``<family>_<percentile>`` over the per-row group:
    ``ttft_p95``, ``ttft_p99``, ``tpot_p99``, ``e2e_p95``, ``e2e_p99``.
    These are the aggregate percentile bounds from the use-case table, not
    the per-request goodput fraction (which is the separate --goodput knob).
    """

    metric: str
    limit_ms: float

    def describe(self) -> str:
        return f"{self.metric}<={self.limit_ms:g}ms"


@dataclass(frozen=True)
class Profile:
    """One named workload shape.  Immutable; CLI overrides resolve to a new
    instance via :func:`resolve_profile`.  ``name`` is also the result-table
    task and atom key.  ``slo`` is measured by --slo-gate; the default
    tool gap is part of the profile (agentic: after response; RAG: retrieval
    before the request)."""

    name: str
    description: str
    isl_tokens: int
    osl_tokens: int
    turns: int = 1
    shared_prefix_tokens: int = 0
    cache: str = "off"  # on | off
    gap: GapSpec | None = None
    start_jitter_ms: float = 0.0
    force_output: bool = True
    slo: tuple[SloRule, ...] = ()
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN


# The five use-case shapes + the ingress 1-token probe.  Shapes/SLOs match
# "Tokenomics as a Measured Quantity" (Table 1):
#   RAG 8192/256, chat 1024/256, reasoning/code 512/2048, agentic 32768/512,
#   batch 2048/512; the agentic shared prefix is 30,720 tokens (P=on).
PROFILES: dict[str, Profile] = {
    "chat": Profile(
        name="chat",
        description="Conversational chat: TPOT-bound streaming, TPOT p99 <= 60 ms, TTFT p95 <= 1 s",
        isl_tokens=1024,
        osl_tokens=256,
        slo=(SloRule("ttft_p95", 1000.0), SloRule("tpot_p99", 60.0)),
    ),
    "rag": Profile(
        name="rag",
        description="RAG / document QA: prefill-bound, TTFT p95 <= 1 s / p99 <= 2 s, TPOT p99 <= 60 ms",
        isl_tokens=8192,
        osl_tokens=256,
        turns=1,
        # A RAG request waits on retrieval before the LLM call.  This is a
        # client-side gap (pre-request), excluded from server TTFT.
        gap=GapSpec(median_ms=300.0, sigma=0.7, min_ms=50.0, max_ms=5000.0, where="before_request"),
        slo=(SloRule("ttft_p95", 1000.0), SloRule("ttft_p99", 2000.0), SloRule("tpot_p99", 60.0)),
    ),
    "coding": Profile(
        name="coding",
        description="Reasoning / code generation: decode-bound, E2E p95 <= 60 s, TTFT p95 <= 2 s",
        isl_tokens=512,
        osl_tokens=2048,
        slo=(SloRule("e2e_p95", 60000.0), SloRule("ttft_p95", 2000.0)),
    ),
    "agentic": Profile(
        name="agentic",
        description="Agentic tool loop: 32k context with a 30,720-token shared prefix, per-turn E2E p95 <= 5 s, TPOT unconstrained",
        isl_tokens=32768,
        osl_tokens=512,
        turns=10,
        shared_prefix_tokens=30720,
        cache="on",
        # Tool use happens between model calls: after the response, before
        # the next turn.  Seeded per user/call, outside the request clocks.
        gap=GapSpec(median_ms=1500.0, sigma=DEFAULT_GAP_SIGMA, min_ms=200.0, max_ms=30000.0, where="after_response"),
        slo=(SloRule("e2e_p95", 5000.0),),
    ),
    "batch": Profile(
        name="batch",
        description="Batch / offline: throughput only, no latency SLO",
        isl_tokens=2048,
        osl_tokens=512,
    ),
    "probe": Profile(
        name="probe",
        description="1-token ingress probe: 10-token prompt / 1-token output; compare req/s direct vs public URL (>=90% gate)",
        isl_tokens=10,
        osl_tokens=1,
        force_output=False,
    ),
}

# Convenience aliases.  Canonical profile names are what the table/atoms use.
ALIASES: dict[str, str] = {
    "reasoning": "coding",
    "code": "coding",
    "codegen": "coding",
    "coding-agent": "agentic",
    "tool-loop": "agentic",
    "ingress-probe": "probe",
}


def canonical_name(name: str) -> str:
    key = name.strip().lower()
    return ALIASES.get(key, key)


def get_profile(name: str) -> Profile:
    key = canonical_name(name)
    if key not in PROFILES:
        raise KeyError(f"unknown profile {name!r}; available: {', '.join(PROFILES)}")
    return PROFILES[key]


def resolve_profile(
    name: str,
    *,
    isl: int | None = None,
    osl: int | None = None,
    turns: int | None = None,
    shared_prefix_tokens: int | None = None,
    cache: str | None = None,
    gap_median_ms: float | None = None,
    gap_sigma: float | None = None,
    gap_min_ms: float | None = None,
    gap_max_ms: float | None = None,
    gap_where: str | None = None,
    start_jitter_ms: float | None = None,
    chars_per_token: float | None = None,
    force_output: bool | None = None,
) -> Profile:
    """Merge a profile with explicit CLI-ish overrides and validate the result."""
    base = get_profile(name)
    eff_isl = int(isl) if isl is not None else base.isl_tokens
    eff_osl = int(osl) if osl is not None else base.osl_tokens
    eff_turns = int(turns) if turns is not None else base.turns
    eff_cpt = float(chars_per_token) if chars_per_token is not None else base.chars_per_token
    eff_cache = (cache or base.cache).strip().lower()
    if eff_cache not in ("on", "off"):
        raise ValueError(f"--cache must be on or off, got {eff_cache!r}")
    # A shared prefix only exists in the cache-on arm.  If the operator sets
    # --shared_prefix_tokens without --cache, infer the intent.
    if shared_prefix_tokens is not None:
        eff_shared = int(shared_prefix_tokens)
        if cache is None:
            eff_cache = "on" if eff_shared > 0 else "off"
        if eff_shared > 0 and eff_cache != "on":
            raise ValueError("--shared_prefix_tokens requires --cache on")
    elif eff_cache == "off":
        # The cold arm has no shared prefix: the whole ISL is fresh content
        # (profile defaults are not silently applied to a cache-off run).
        eff_shared = 0
    elif isl is not None and base.shared_prefix_tokens > 0:
        # Keep the profile's shared/fresh ratio when ISL is scaled down for a
        # smoke run (32768 -> 8192 keeps 93.75% shared: 7680 + 512 fresh).
        eff_shared = round(base.shared_prefix_tokens * eff_isl / base.isl_tokens)
    else:
        eff_shared = base.shared_prefix_tokens
    if eff_shared < 0:
        raise ValueError("--shared_prefix_tokens must be >= 0")
    if eff_shared > 0 and eff_cache != "on":
        raise ValueError("--shared_prefix_tokens requires --cache on")
    if eff_cache == "on" and eff_shared == 0:
        raise ValueError("--cache on requires a non-zero shared prefix; pass --shared_prefix_tokens or use --cache off")
    if eff_shared >= eff_isl:
        raise ValueError(f"shared prefix ({eff_shared}) must be smaller than ISL ({eff_isl})")
    if eff_isl <= 0 or eff_osl <= 0:
        raise ValueError("ISL and OSL must be > 0")
    if eff_turns < 1:
        raise ValueError("turns (--requests_per_user) must be >= 1")
    if eff_cpt <= 0:
        raise ValueError("--chars_per_token must be > 0")

    base_gap = base.gap or GapSpec()
    # A profile with no default gap gets sensible lognormal defaults when the
    # operator turns one on explicitly.
    eff_median = float(gap_median_ms) if gap_median_ms is not None else base_gap.median_ms
    # When the operator overrides the median, keep the clamp sensible for the
    # new scale (a 20 ms smoke gap should not inherit a 200 ms lower clamp).
    default_min = base_gap.min_ms
    if gap_median_ms is not None and gap_median_ms > 0:
        default_min = min(base_gap.min_ms, eff_median)
    eff_gap = GapSpec(
        median_ms=eff_median,
        sigma=float(gap_sigma)
        if gap_sigma is not None
        else (base_gap.sigma if base_gap.enabled() or base_gap.sigma > 0 else DEFAULT_GAP_SIGMA),
        min_ms=float(gap_min_ms) if gap_min_ms is not None else default_min,
        max_ms=float(gap_max_ms) if gap_max_ms is not None else base_gap.max_ms,
        where=gap_where or base_gap.where,
    )
    eff_gap.validate()
    eff_jitter = float(start_jitter_ms) if start_jitter_ms is not None else base.start_jitter_ms
    if eff_jitter < 0:
        raise ValueError("--start_jitter_ms must be >= 0")
    return replace(
        base,
        name=canonical_name(name),
        isl_tokens=eff_isl,
        osl_tokens=eff_osl,
        turns=eff_turns,
        shared_prefix_tokens=eff_shared,
        cache=eff_cache,
        gap=eff_gap if eff_gap.enabled() else None,
        start_jitter_ms=eff_jitter,
        force_output=base.force_output if force_output is None else force_output,
        chars_per_token=eff_cpt,
    )


def shape_summary(profile: Profile) -> str:
    """One-line human-readable shape, stamped into the run header."""
    bits = [
        f"profile={profile.name}",
        f"isl={profile.isl_tokens}",
        f"osl={profile.osl_tokens}",
        f"turns={profile.turns}",
        f"shared_prefix={profile.shared_prefix_tokens}",
        f"cache={profile.cache}",
        f"gap={profile.gap.describe() if profile.gap else 'none'}",
        f"start_jitter={profile.start_jitter_ms:g}ms",
        f"chars_per_token={profile.chars_per_token:g}",
    ]
    slo = ", ".join(r.describe() for r in profile.slo)
    bits.append(f"slo={slo or 'none'}")
    return " ".join(bits)


def slo_summary(profile: Profile) -> str:
    return ", ".join(r.describe() for r in profile.slo) or "none"


def _filler(chars: int) -> str:
    if chars <= 0:
        return ""
    return (FILLER_BLOCK * (chars // len(FILLER_BLOCK) + 1))[:chars]


def _pad_to(text: str, chars: int) -> str:
    if chars <= 0:
        return ""
    if len(text) >= chars:
        return text[:chars]
    return text + _filler(chars - len(text))


def _turn_intro(profile: Profile, turn: int) -> str:
    if profile.name == "agentic":
        if turn == 0:
            return "Task: complete the coding task using the tool result below.\n"
        return f"Tool result (turn {turn + 1}): continue the task with the returned output.\n"
    if profile.name == "rag":
        return "Question: answer using the retrieved context below.\n"
    if profile.name == "coding":
        return "Task: write the requested code.\n"
    if profile.name == "chat":
        return "User: continue the conversation.\n"
    if profile.name == "batch":
        return "Request: process this batch item.\n"
    if profile.name == "probe":
        return "Probe: reply with one token.\n"
    return "Task: process this request.\n"


def build_profile_messages(profile: Profile, turn: int, rng: random.Random) -> list[dict]:
    """Build one shape-faithful user message for a profile turn.

    * Cache-on + shared prefix: the shared prefix is byte-identical across
      every request (users and turns); the fresh suffix carries the per-request
      nonce + task/tool text.  The server can reuse the prefix KV cache.
    * Cache-off: the per-request nonce is the first text, so no request shares
      a usable prefix; the whole ISL is fresh content.
    * The total content length targets ``isl_tokens * chars_per_token`` chars.
      The server-reported prompt_tokens remains the authoritative count.
    """
    target_chars = max(1, round(profile.isl_tokens * profile.chars_per_token))
    shared_tokens = profile.shared_prefix_tokens if profile.cache == "on" else 0
    shared_chars = round(shared_tokens * profile.chars_per_token)
    shared_chars = min(shared_chars, max(0, target_chars - 1))
    nonce = f"{rng.getrandbits(48):012x}"
    intro = _turn_intro(profile, turn)
    if shared_chars > 0:
        shared = _pad_to("[shared-prefix]\n", shared_chars)
        fresh_chars = target_chars - len(shared)
        fresh = _pad_to(f"[request {nonce}]\n" + intro, fresh_chars)
        content = shared + fresh
    else:
        lead = f"[instance {nonce}]\n"
        content = _pad_to(lead + intro, target_chars)
    return [{"role": "user", "content": content}]


def level_row_metric(row: Any, metric: str) -> float | None:
    """Extract a percentile metric from a LevelRow-like object.

    Supports ``ttft_p95``/``ttft_p99``, ``tpot_p99``, ``e2e_p95``/``e2e_p99``
    and the same for ``itl``.  Missing groups return None (treated as a gate
    failure: an unverifiable SLO is not a pass)."""
    if "_" not in metric:
        return None
    family, pct = metric.rsplit("_", 1)
    group = getattr(row, family, None)
    if not isinstance(group, dict):
        return None
    value = group.get(pct.upper())
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def evaluate_slo(rows: list[Any], profile: Profile) -> tuple[bool, list[str]]:
    """Check a run's rows against the profile SLOs (server-side metrics only).

    Returns ``(passed, failures)``.  Failed requests and unmeasurable SLO
    metrics are failures: an aggregate p95 is computed over successful requests
    only, so a level with errors must never make the gate pass.  Missing tests
    are checked by the caller (the atom completeness rule)."""
    failures: list[str] = []
    for row in rows:
        label = f"ctx={row.ctx} users={row.users} {row.task}"
        if getattr(row, "failed", 0):
            failures.append(f"{label}: {row.failed} failed request(s)")
        for rule in profile.slo:
            value = level_row_metric(row, rule.metric)
            if value is None:
                failures.append(f"{label}: {rule.metric} unmeasurable (expected <= {rule.limit_ms:g}ms)")
            elif value > rule.limit_ms:
                failures.append(f"{label}: {rule.metric}={value:.1f}ms > {rule.limit_ms:g}ms")
    return (not failures, failures)


def profile_names() -> list[str]:
    return list(PROFILES)
