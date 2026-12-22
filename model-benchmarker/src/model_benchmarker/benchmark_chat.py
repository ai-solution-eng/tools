#!/usr/bin/env python3
"""Benchmark time-to-first-token (TTFT) and tokens/s for PCAI chat models.

Runs one model under a range of concurrency levels, mixing long task types
(coding, creative writing, ...), and prints per-task P50 / P95 / P99 / P100
percentiles for both metrics.

Every request gets a unique random nonce prepended to its prompt so the
shared serving cluster cannot reuse prefix/response caches (RadixAttention
etc.) — consecutive requests share no tokens, so measurements reflect real
generation, not cache hits.

With --multiturn, each user instead runs a single growing conversation:
every request (turn) sends the full prior user+assistant history plus the
new task prompt, so the shared prefix *is* reused across a user's turns and
the server's prefix/KV cache (and HiCache tiers) can engage. This measures
TTFT/tokens/s under real chat-style context growth rather than pure cold
prefill.

--no-nonce replaces the per-request random nonce with a fixed shared marker,
so every request (and every user) shares an identical prompt prefix and the
server can reuse its prefix/KV cache across users — isolating the benefit of
cache sharing from cold-prefill cost.

--prewarm sends one shared-prefix request per (ctx, task) before each
concurrency sweep, so the prefix graph is populated ahead of the users
("prefill happens before the users"). Pairs with --no-nonce so the warm
prefix matches what the users send.

Usage:
  # Use a model registered in pcai_models (deepseek in particular):
  python benchmark_chat.py --model_class_name deepseek_v4_flash_280B \
      --remote --number_users 1,2,4,8 --tasks coding,creative

  # Use an arbitrary OpenAI-compatible endpoint:
  python benchmark_chat.py --url "https://<endpoint>" --api_key "<key>" \
      --remote --number_users 1,4,8 --tasks coding

  # A key-less endpoint (no --api_key; no Authorization header is sent):
  python benchmark_chat.py --url "http://localhost:8000" \
      --number_users 1,4,8 --tasks coding

  # A single custom task:
  python benchmark_chat.py --model_class_name deepseek_v4_flash_280B --remote \
      --tasks custom --prompt "Write about X" --max_tokens 1024

Note: without --remote the model targets its *local* in-cluster URL.
Pass --remote to hit the public serving URL.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import random
import re
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import numpy as np

try:
    from openai import Omit as _OMIT  # openai>=2.0
except ImportError:  # openai 1.x keeps the sentinel in _base_client
    from openai._base_client import Omit as _OMIT  # type: ignore[attr-defined]


def _add_package_to_path() -> None:
    """Put the directory containing the ``model_benchmarker`` package on
    ``sys.path`` so the script runs from anywhere in the repo or the
    hardlinker deployment (which mirrors the repo layout, e.g.
    ``<dest>/src/model_benchmarker/benchmark_chat.py``)."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = (
        os.path.join(script_dir, "src"),  # flat: <root>/benchmark_chat.py + <root>/src
        script_dir,  # script run from inside its own directory
        os.path.dirname(script_dir),  # nested: <root>/src/model_benchmarker/ -> <root>/src
    )
    for candidate in candidates:
        if os.path.isdir(os.path.join(candidate, "model_benchmarker")):
            sys.path.insert(0, candidate)
            return


_add_package_to_path()

from model_benchmarker import workload_profiles as wp  # noqa: E402

# The shared PCAI modules log model auto-discovery at WARNING during import;
# keep a clean CLI and let per-request failures surface in our own output.
logging.getLogger().setLevel(logging.ERROR)

DEFAULT_PROMPT = (
    "Write a concise structured essay about the history of computing, "
    "covering the 1950s to the present day, at least twelve paragraphs long."
)

# Fixed prefix used when --no-nonce is given: every request renders the same
# header so all users share an identical prompt prefix the server can cache.
_SHARED_NONCE = "my-shared-benchmark-prefix"

CODING_PROMPT = """[instance {nonce}]
Write a complete, production-grade Python implementation of a thread-safe,
persistent LRU cache with TTL expiry and an optional disk-backed store. The
code must:

1. Include a CacheEntry dataclass holding value, insert timestamp and expiry.
2. Implement get/set/delete/clear with O(1) amortized lookups using an
   OrderedDict or a doubly-linked list.
3. Add a ttl parameter (seconds) to set(); expired entries must be lazily
   purged on access and actively swept by a background thread.
4. Support a persist_to(path) / load(path) pair using a pickled (or JSON)
   snapshot that survives process restarts.
5. Be fully type-hinted, with detailed docstrings, an __all__ list and
   inline comments explaining every non-trivial block.
6. Provide a small unittest suite covering expiry, eviction order, thread
   safety under many writers/readers, and persistence round-trips.

Write the whole module top to bottom in one response, no placeholders and
no "rest omitted" — the full, runnable source.
"""

CREATIVE_PROMPT = """[instance {nonce}]
Write a long, original, literary short story of roughly 1,500-2,000 words
titled "The Lighthouse at the Edge of the Map". Requirements:

1. A lonely lighthouse keeper on an island that does not appear on any chart
   discovers a door in the cliff that opens once a generation.
2. Use vivid sensory detail and at least one extended metaphor running
   through the whole piece.
3. Show, don't tell, through concrete scenes, dialogue and inner monologue;
   no summary narration.
4. Build to a clear emotional turning point, and end with an ambiguous but
   satisfying final line.
5. Write in the third person, past tense, with a distinct narrative voice.

Give me the complete story — every paragraph, no outline, no summary, no
truncation."""


@dataclass
class Task:
    name: str
    prompt: str
    max_tokens: int
    temperature: float
    top_p: float = 1.0


# ---------------------------------------------------------------------------
# ITL (inter-token latency) collection — MB-A
# ---------------------------------------------------------------------------
#
# Raw per-gap lists would scale with generated tokens: 64 users x max_tokens
# 24576 is ~1.5M floats per level. Gaps are therefore collected into a FIXED
# log-spaced histogram (memory is O(buckets), not O(gaps)) plus a running max.

ITL_MIN_MS = 0.1  # log-histogram low edge (ms); sub-0.1ms gaps clip into bucket 0
ITL_MAX_MS = 60_000.0  # high edge (60 s) — stalls beyond it clip into the last bucket
ITL_BUCKETS = 96  # 64–128 buckets per the implementation review; edges are log-spaced

# Log-spaced bucket edges in ms (len = ITL_BUCKETS + 1). Edges are computed once
# at import so every histogram shares identical, comparable bucketing.
ITL_EDGES_MS: tuple[float, ...] = tuple(
    ITL_MIN_MS * (ITL_MAX_MS / ITL_MIN_MS) ** (i / ITL_BUCKETS) for i in range(ITL_BUCKETS + 1)
)

PCTS = ("P50", "P95", "P99", "P100")


class GapHistogram:
    """Fixed log-spaced histogram of inter-token gaps, in milliseconds.

    ``record(gap_s)`` takes seconds (the stream loop's clock unit) and clips
    into the first/last bucket outside [ITL_MIN_MS, ITL_MAX_MS]. ``merge``
    folds another histogram in (same edges — asserted) so per-level
    aggregation stays O(buckets). ``max_gap_ms`` carries the exact running
    maximum regardless of bucketing.
    """

    __slots__ = ("counts", "max_gap_ms", "n", "total_ms")

    def __init__(self) -> None:
        self.counts: list[int] = [0] * ITL_BUCKETS
        self.max_gap_ms: float = 0.0
        self.total_ms: float = 0.0
        self.n: int = 0

    def record(self, gap_s: float) -> None:
        if gap_s < 0:
            return
        gap_ms = gap_s * 1000.0
        self.n += 1
        self.total_ms += gap_ms
        self.max_gap_ms = max(self.max_gap_ms, gap_ms)
        if gap_ms <= ITL_EDGES_MS[0]:
            self.counts[0] += 1
            return
        if gap_ms >= ITL_EDGES_MS[-1]:
            self.counts[-1] += 1
            return
        # Log-bucket: position between the edges, linear-interpolated onto
        # the bucket grid in log space (edges are geometric).
        pos = math.log(gap_ms / ITL_EDGES_MS[0]) / math.log(ITL_EDGES_MS[-1] / ITL_EDGES_MS[0])
        idx = min(ITL_BUCKETS - 1, max(0, int(pos * ITL_BUCKETS)))
        self.counts[idx] += 1

    def merge(self, other: GapHistogram) -> None:
        if len(other.counts) != len(self.counts):
            raise ValueError("cannot merge GapHistograms with different bucketing")
        for i in range(ITL_BUCKETS):
            self.counts[i] += other.counts[i]
        self.max_gap_ms = max(self.max_gap_ms, other.max_gap_ms)
        self.total_ms += other.total_ms
        self.n += other.n

    def percentiles(self, pcts: tuple[str, ...] = PCTS) -> dict[str, float]:
        """Approximate percentiles (ms) by walking the bucket counts.

        Each bucket's gaps are represented by its midpoint in log space;
        clipping buckets (0 / last) use their edge values. Exactness is not
        the goal — the histogram exists to bound memory — but log-spaced
        edges keep the relative error per bucket uniform (<= ~8% at 96
        buckets across the 0.1ms–60s span).
        """
        if self.n == 0:
            return {}
        centers = [math.sqrt(ITL_EDGES_MS[i] * ITL_EDGES_MS[i + 1]) for i in range(ITL_BUCKETS - 1)] + [
            ITL_EDGES_MS[-1]
        ]
        centers[0] = ITL_EDGES_MS[0]  # clip bucket: everything at or under the low edge
        out: dict[str, float] = {}
        for p in pcts:
            q = {"P50": 0.50, "P95": 0.95, "P99": 0.99, "P100": 1.0}.get(p, 0.50)
            target = q * self.n
            cum = 0
            value = self.max_gap_ms
            for i, c in enumerate(self.counts):
                if c == 0:
                    continue
                cum += c
                if cum >= target:
                    value = centers[i]
                    break
            out[p] = float(value)
        return out

    def mean_ms(self) -> float:
        return self.total_ms / self.n if self.n else 0.0


@dataclass
class ITLSummary:
    """Per-request ITL summary folded into a RequestResult.

    ``hist`` is the raw histogram (for merging into level aggregates);
    the percentile dict / mean / max are precomputed views for the tables.
    ``tpot_ms`` is None when it cannot be computed (0/1 token or no first
    token); ``tpot_approximate`` marks burst-guard requests whose TPOT is
    really TTFT-or-total-time, not a token cadence.
    """

    hist: GapHistogram = field(default_factory=GapHistogram)
    tpot_ms: float | None = None
    tpot_approximate: bool = False
    last_gap_ms: float | None = None  # stream-end minus last text-bearing delta

    @property
    def max_stall_ms(self) -> float:
        return self.hist.max_gap_ms

    def percentile_summary(self) -> dict[str, float] | None:
        return self.hist.percentiles() if self.hist.n else None


def parse_goodput_spec(spec: str) -> list[tuple[str, str, float]]:
    """Parse a ``--goodput`` spec like ``"ttft<=2000,tpot<=50"``.

    Returns (metric, op, threshold_ms) triples; op is always ``<=`` (SLOs are
    upper bounds). Metric aliases: ``ttft`` (also ``ttft_ms``), ``tpot`` (also
    ``tpot_ms``), ``itl`` / ``itl_p99`` (P99 of the inter-token gaps).
    Raises SystemExit on a malformed term so a typo can never silently
    disable the goodput check.
    """
    aliases = {
        "ttft": "ttft",
        "ttft_ms": "ttft",
        "tpot": "tpot",
        "tpot_ms": "tpot",
        "itl": "itl_p99",
        "itl_p99": "itl_p99",
        "itl_p50": "itl_p50",
        "max_stall": "max_stall",
    }
    terms: list[tuple[str, str, float]] = []
    for raw in spec.split(","):
        term = raw.strip().lower()
        if not term:
            continue
        m = re.fullmatch(r"([a-z_0-9]+)\s*(<=)\s*([0-9]*\.?[0-9]+)", term)
        if not m or m.group(2) != "<=":
            raise SystemExit(
                f"--goodput: cannot parse term {raw.strip()!r}. "
                'Expected "<metric><=<ms>", e.g. "ttft<=2000,tpot<=50" '
                "(metrics: ttft, tpot, itl_p99, itl_p50, max_stall; thresholds in ms)."
            )
        metric = aliases.get(m.group(1))
        if metric is None:
            raise SystemExit(
                f"--goodput: unknown metric {m.group(1)!r}. "
                f"Available: {', '.join(sorted(set(aliases)))} (thresholds are milliseconds)."
            )
        terms.append((metric, "<=", float(m.group(3))))
    if not terms:
        raise SystemExit('--goodput: empty spec — expected e.g. "ttft<=2000,tpot<=50".')
    return terms


def _strip_instance_line(prompt: str) -> str:
    """Drop the leading '[instance {nonce}]' line so prompts can be nested."""
    head, sep, rest = prompt.partition("\n")
    return rest if sep and head.startswith("[instance") else prompt


# A single request that must complete BOTH a coding and a creative-writing
# task in one response (code + prose in one generation).
MIXED_PROMPT = (
    "[instance {nonce}]\n"
    "Complete BOTH of the following two tasks in a single response, in two "
    "clearly separated sections. Do not skip either part.\n\n"
    "========== PART A - CODING ==========\n"
    + _strip_instance_line(CODING_PROMPT)
    + "\n\n========== PART B - CREATIVE WRITING ==========\n"
    + _strip_instance_line(CREATIVE_PROMPT)
)


TASK_REGISTRY: dict[str, Task] = {
    "coding": Task(
        name="coding",
        prompt=CODING_PROMPT,
        max_tokens=8192,
        temperature=1.0,
        top_p=0.95,
    ),
    "creative": Task(
        name="creative",
        prompt=CREATIVE_PROMPT,
        max_tokens=16384,
        temperature=1.0,
    ),
    "mixed": Task(
        name="mixed",
        prompt=MIXED_PROMPT,
        max_tokens=24576,
        temperature=1.0,
    ),
}


@dataclass
class RequestResult:
    success: bool
    task: str = ""
    turn: int = 0
    ttft_s: float = 0.0
    tokens: int = 0
    tokens_per_s: float = 0.0
    error: str = ""
    response_text: str = ""
    # MB-A: per-request ITL/TPOT records (goodput's precondition).
    itl: ITLSummary | None = None
    # True when the burst guard rewrote gen_time to the full request time —
    # tokens_per_s (and TPOT derived from the same window) is then an
    # approximation, not a measured cadence.
    burst_guarded: bool = False
    # MB-PREFILL: server-reported prompt tokens (None when the endpoint sends
    # no usage block). This is the exact prefill input length; the nominal
    # --context_length is only a padding target and runs ~25% low.
    prompt_tokens: int | None = None
    # MB-CACHE: server-reported cached prompt tokens
    # (usage.prompt_tokens_details.cached_tokens; None when the endpoint sends
    # no usage block or omits the details — many engines never do).  A cached
    # count without the prompt total is unusable, so both ride the same usage
    # block and are either both present or both absent.
    cached_tokens: int | None = None
    # Wall-clock request duration (ttft + generation), used for profile E2E
    # SLOs; server-side clocks only — the client-side tool gap is excluded.
    total_time_s: float = 0.0
    # Engine finish reason when the stream exposed one ("stop"/"length"/...);
    # a profile that forces OSL expects "length" (or the equivalent), not EOS.
    finish_reason: str = ""
    # Profile-only client-side identity: the per-user wait taken before this
    # request (before_request profiles) and the configured user index.
    gap_s: float = 0.0
    gap_where: str = ""
    user_id: int = -1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--model_class_name",
        default="",
        help="Name of a model variable in model_benchmarker/utils/pcai_models.py "
        "(imported lazily, only when this flag is used; that module is excluded "
        "from the hardlink deployment, so --url and --api_key are required "
        "there). If omitted, --url is required and --api_key is optional "
        "(endpoints that don't require auth can omit it).",
    )
    parser.add_argument(
        "--model",
        default="",
        help="Model id sent in the request payload, overriding the "
        "endpoint's auto-discovered name. Needed for endpoints that serve "
        "multiple models (e.g. the PCAI LLM gateway), where discovery "
        "picks an arbitrary one.",
    )
    parser.add_argument("--url", default="", help="OpenAI-compatible base URL (root, no /v1).")
    parser.add_argument(
        "--api_key",
        default="",
        help="Bearer token for the endpoint. Optional: omit for endpoints "
        "that don't require auth (no Authorization header is then sent). "
        "Prefer --api_key_file or the PCAI_API_KEY env var so the secret "
        "stays out of shell history and the process list.",
    )
    parser.add_argument(
        "--api_key_file",
        default="",
        help="Read the bearer token from this file (first line, stripped). "
        "Ignored when --api_key is given; falls back to $PCAI_API_KEY.",
    )
    parser.add_argument(
        "--remote",
        action="store_true",
        help="Call .remote() on the model so the public serving URL is used.",
    )
    parser.add_argument(
        "--number_users",
        type=str,
        default="1",
        help="Comma-separated list of concurrency levels (e.g. 1,2,4,8).",
    )
    parser.add_argument(
        "--requests_per_user",
        type=int,
        default=None,
        help="Sequential requests each concurrent user performs, cycling through tasks "
        "(default: 1; with --profile it defaults to the profile's turn count and is the turn count).",
    )
    parser.add_argument(
        "--no-nonce",
        action="store_true",
        help="Replace the per-request random nonce with a fixed shared marker so "
        "every request shares an identical prompt prefix and the server can reuse "
        "its prefix/KV cache across users (isolates cache-sharing benefit from "
        "cold-prefill cost).",
    )
    parser.add_argument(
        "--prewarm",
        action="store_true",
        help="Send one shared-prefix request per (ctx, task) before each "
        "concurrency sweep so the prefix graph is populated ahead of the users. "
        "Pairs with --no-nonce so the warm prefix matches the users' requests.",
    )
    parser.add_argument(
        "--multiturn",
        action="store_true",
        help="Treat each user's requests as turns of ONE growing conversation "
        "instead of independent requests: every turn replays the full prior "
        "user+assistant history and appends a fresh task prompt, so the shared "
        "prefix is reused and the server's prefix/KV cache (and HiCache tiers) "
        "can engage. Turn order still cycles through --tasks.",
    )
    parser.add_argument(
        "--separate_tasks",
        action="store_true",
        help="Run each task type in its own (ctx, users) pass instead of mixing "
        "them: for every (ctx, users, task) triple, all users run "
        "--requests_per_user turns of just that task back-to-back. Gives every "
        "task a clean turn-1 (prefill) vs turns 2+ (prefix reuse) comparison "
        "without cross-task interference.",
    )
    parser.add_argument(
        "--arrival_mode",
        choices=("closed", "open", "poisson"),
        default="closed",
        help="Arrival process (MB-C). 'closed' (default) is the classic engine: N "
        "users each run requests_per_user sequential requests, a new request "
        "starts the moment the previous one finishes. 'open' (alias 'poisson') "
        "issues requests on a schedule (--request_rate arrivals/s) so "
        "server-side queueing shows up in TTFT by design; levels become time "
        "windows (--level_duration) and the closed-loop semantics of "
        "--requests_per_user do not apply. Open-loop runs are stamped "
        "arrival=open in the artifacts (filename token _ol) and are never "
        "comparable to closed-loop numbers.",
    )
    parser.add_argument(
        "--request_rate",
        type=float,
        default=None,
        help="Open-loop arrival rate in requests/second (requires "
        "--arrival_mode open). Level size = rate x --level_duration.",
    )
    parser.add_argument(
        "--burstiness",
        type=float,
        default=math.inf,
        help="Open-loop inter-arrival variability (vLLM convention): inf "
        "(default) = exponential inter-arrivals (Poisson process, cv=1); a "
        "finite value b draws Gamma(b², 1/(b²·rate)) — mean 1/rate, cv = 1/b "
        "— so b < 1 is more regular than Poisson, b > 1 is burstier (b=2 "
        "doubles the cv).",
    )
    parser.add_argument(
        "--level_duration",
        type=float,
        default=30.0,
        help="Open-loop level length in seconds (arrival window; requires "
        "--arrival_mode open). Arrivals are scheduled inside the window and "
        "the level ends when the last issued request completes, so the drain "
        "tail extends the measured window. Default 30s.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Seed the open-loop arrival schedule (and per-request task "
        "selection) for reproducible runs. Default: random.",
    )
    parser.add_argument(
        "--goodput",
        type=str,
        default="",
        help='Goodput SLOs (MB-D), e.g. --goodput "ttft<=2000,tpot<=50": a '
        "request has goodput when EVERY threshold holds (ms). The report adds "
        "a goodput fraction per (ctx, users, task) row plus a max "
        "goodput-satisfying load summary; failed requests are never goodput "
        "(counted in 'failed' separately, vLLM convention). Burst-guarded "
        "requests (approximate TPOT) are excluded from TPOT predicates and "
        "the artifact says so. Thresholds are stamped into the artifact "
        "header — a goodput number without its thresholds is meaningless.",
    )
    parser.add_argument(
        "--tasks",
        default="coding,creative",
        help="Comma-separated task types to mix (default: coding,creative). "
        "Available: " + ", ".join(sorted(TASK_REGISTRY)) + ", custom. "
        "'mixed' sends one request that must complete both the coding and "
        "creative tasks at once; 'custom' uses --prompt / --max_tokens / "
        "--temperature.",
    )
    parser.add_argument(
        "--max_tokens",
        type=int,
        default=None,
        help="Override max output tokens for every task (default: per-task).",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=None,
        help="Override sampling temperature for every task (default: per-task).",
    )
    parser.add_argument(
        "--top_p",
        type=float,
        default=None,
        help="Override top_p for every task (default: per-task; coding=0.95, else 1.0).",
    )
    parser.add_argument(
        "--context_length",
        type=str,
        default="0",
        help="Comma-separated list of prefill lengths to sweep: each level "
        "pads every prompt to approx that many input tokens (4 chars/token "
        "approximation). 0 disables padding (default). E.g. "
        "8192,32768,65536 for a prefill sweep.",
    )
    # ---- workload profiles (shapes / tool gaps / QA gate) -----------------
    parser.add_argument(
        "--profile",
        default=None,
        metavar="NAME",
        help="Named use-case workload profile (see --list-profiles): chat, rag, coding, "
        "agentic, batch, probe. A profile replaces --tasks/--context_length/--multiturn/"
        "--no-nonce/--max_tokens with a fixed shape (ISL/OSL, turns, shared prefix, cache "
        "state) and a per-user client-side tool gap. See documentation/profiles.md.",
    )
    parser.add_argument(
        "--list-profiles",
        action="store_true",
        help="List built-in workload profiles (shape, gap, SLO) and exit.",
    )
    parser.add_argument(
        "--isl",
        type=int,
        default=None,
        help="Profile override: target input length in tokens (nominal; see --chars_per_token).",
    )
    parser.add_argument(
        "--osl",
        type=int,
        default=None,
        help="Profile override: fixed output length in tokens (sent as max_tokens plus min_tokens/ignore_eos).",
    )
    parser.add_argument(
        "--shared_prefix_tokens",
        type=int,
        default=None,
        help="Profile override: leading tokens shared across all requests (implies --cache on when set without --cache).",
    )
    parser.add_argument(
        "--cache",
        choices=("on", "off"),
        default=None,
        help="Profile override: prefix-cache arm. Default is profile-specific (agentic on; others off).",
    )
    parser.add_argument(
        "--tool_gap_median_ms",
        type=float,
        default=None,
        help="Profile override: median client-side wait between turns in ms (0 disables). "
        "Default: profile-specific (agentic 1500, rag 300, others 0).",
    )
    parser.add_argument(
        "--tool_gap_sigma",
        type=float,
        default=None,
        help="Lognormal sigma for the tool gap (0 = fixed median). Default 0.9.",
    )
    parser.add_argument("--tool_gap_min_ms", type=float, default=None, help="Lower clamp for the drawn tool gap in ms.")
    parser.add_argument("--tool_gap_max_ms", type=float, default=None, help="Upper clamp for the drawn tool gap in ms.")
    parser.add_argument(
        "--tool_gap_where",
        choices=("after_response", "before_request"),
        default=None,
        help="Where the client-side gap sits: after a response (agentic/coding tool use) or "
        "before a request (RAG retrieval). Default: profile-specific.",
    )
    parser.add_argument(
        "--start_jitter_ms",
        type=float,
        default=None,
        help="Per-user start jitter in ms (uniform 0..N) before the first request; default 0. "
        "Useful for agentic session profiles so all users do not enter turn 1 together.",
    )
    parser.add_argument(
        "--chars_per_token",
        type=float,
        default=None,
        help="Profile ISL sizing factor (default 5.4, calibrated to the benchmark filler). "
        "ISL remains nominal; server-reported prompt_tokens is authoritative.",
    )
    parser.add_argument(
        "--no-force-output",
        action="store_true",
        help="Do not send ignore_eos/min_tokens for profile OSL enforcement (for endpoints that reject those fields).",
    )
    parser.add_argument(
        "--min_tokens_field",
        choices=("min_tokens", "min_new_tokens"),
        default="min_tokens",
        help="Request-body field used to force OSL (default min_tokens; some older SGLang builds want min_new_tokens).",
    )
    parser.add_argument(
        "--slo-gate",
        "--qa-gate",
        dest="slo_gate",
        action="store_true",
        help="After the run, evaluate the profile's SLO table (p95/p99) and exit non-zero on any "
        "SLO violation, failed request, or missing test. Requires --profile. The atom-derived "
        "Status: line is unchanged; the gate result is printed and stamped in the artifact.",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        metavar="FILE",
        help="QA regression baseline: a previous --profile artifact for the same profile. With "
        "--slo-gate, matched rows must not regress beyond --regression-pct on the profile SLO "
        "metrics or throughput (tokens/s P50). Missing baseline rows fail the gate.",
    )
    parser.add_argument(
        "--regression-pct",
        type=float,
        default=10.0,
        help="Allowed degradation versus --baseline in percent (default 10). A larger SLO metric "
        "(TTFT/TPOT/E2E) or a smaller tokens/s P50 than baseline by more than this fails the gate.",
    )
    parser.add_argument("--prompt", default=DEFAULT_PROMPT, help="Prompt used for the 'custom' task.")
    parser.add_argument(
        "--enable_thinking",
        action="store_true",
        help="Force Qwen3-style reasoning on via chat_template_kwargs.enable_thinking=True "
        "(it is on by default; useful if the server default was changed).",
    )
    parser.add_argument(
        "--disable_thinking",
        action="store_true",
        help="Force chat_template_kwargs.enable_thinking=False so the model emits content "
        "tokens directly (no reasoning_content deltas).",
    )
    parser.add_argument(
        "--thinking_budget",
        type=int,
        default=None,
        help="Cap reasoning tokens via chat_template_kwargs.thinking_token_budget. Must be "
        "smaller than the task's max_tokens or the model may spend the whole budget on "
        "reasoning and never emit content (TTFT then reads 0).",
    )
    parser.add_argument(
        "--thinking_level",
        choices=sorted(THINKING_BUDGET_LEVELS),
        default=None,
        help="Preset reasoning budget: off=0, low=1024, medium=4096, high=16384, x-high=32768. "
        "Overrides --thinking_budget. Default (no flag) leaves the server default.",
    )
    parser.add_argument(
        "--debug_stream",
        action="store_true",
        help="Print the first delta's field names/values and per-request content vs "
        "reasoning chunk counts so you can see what the endpoint actually streams "
        "(helps diagnose TTFT=0 when content arrives in a non-`content` field).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress the per-request progress lines (keep prewarm notices, "
        "level previews and the final table). Recommended when stdout is "
        "piped/redirected: per-request print() runs on the event loop and a "
        "blocked stdout stall can distort TTFT/tokens-s — and ITL/TPOT even "
        "more (every inter-token gap absorbs the stall). Pair --quiet with "
        "any ITL/TPOT-sensitive run.",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Write the summary table to this Markdown file (in addition to "
        "stdout). The file is rewritten after every completed sweep level and "
        "stamped with a Status: line, so a crashed or interrupted run still "
        "leaves the completed levels on disk. E.g. --output "
        "results/qwen_38_27b/H200x4.md.",
    )
    parser.add_argument(
        "--resume-from",
        default="",
        help="Resume a timed-out/interrupted/extended sweep: FILE is a "
        "--output artifact whose completed (ctx, users, task) tests are "
        "skipped, and its measurements are copied into this run's --output "
        "so the final file is the union. Refuses loudly on model/url/"
        "run-shape mismatch with FILE's header; --resume-force overrides "
        "and re-runs everything. What counts as done is the (ctx, users, "
        "task) atom set from atomize.py — NOT FILE's 'Status: complete' "
        "line, which only ever described the roster of the run that wrote "
        "it (adding a 128-user level to a completed 64-max sweep resumes "
        "just that level).",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Shorthand for --resume-from <the --output file>: continue that "
        "file in place (skip its completed tests, rewrite it as the union).",
    )
    parser.add_argument(
        "--resume-force",
        action="store_true",
        help="With --resume/--resume-from: ignore the previous artifact's "
        "completed levels and guardrail checks (model/url/run-shape) — "
        "re-run every level fresh.",
    )
    ns = parser.parse_args(argv)
    if ns.list_profiles:
        print("Built-in workload profiles (ISL/OSL in tokens; shapes follow the PCAI tokenomics note):")
        for name, prof in wp.PROFILES.items():
            gap = prof.gap.describe() if prof.gap else "none"
            print(
                f"  {name:<8s} ISL={prof.isl_tokens:>5} OSL={prof.osl_tokens:>4} turns={prof.turns:>2} "
                f"shared={prof.shared_prefix_tokens:>5} cache={prof.cache:<3} gap={gap}"
            )
            print(f"           SLO: {wp.slo_summary(prof)}")
            print(f"           {prof.description}")
        if wp.ALIASES:
            print("Aliases: " + ", ".join(f"{a}->{b}" for a, b in wp.ALIASES.items()))
        raise SystemExit(0)

    profile_only_set = [
        ("--isl", ns.isl is not None),
        ("--osl", ns.osl is not None),
        ("--shared_prefix_tokens", ns.shared_prefix_tokens is not None),
        ("--cache", ns.cache is not None),
        ("--tool_gap_median_ms", ns.tool_gap_median_ms is not None),
        ("--tool_gap_sigma", ns.tool_gap_sigma is not None),
        ("--tool_gap_min_ms", ns.tool_gap_min_ms is not None),
        ("--tool_gap_max_ms", ns.tool_gap_max_ms is not None),
        ("--tool_gap_where", ns.tool_gap_where is not None),
        ("--start_jitter_ms", ns.start_jitter_ms is not None),
        ("--chars_per_token", ns.chars_per_token is not None),
        ("--no-force-output", ns.no_force_output),
        ("--min_tokens_field", ns.min_tokens_field != "min_tokens"),
        ("--baseline", ns.baseline is not None),
        ("--regression-pct", ns.regression_pct != 10.0),
    ]
    if ns.profile:
        try:
            resolved = wp.resolve_profile(
                ns.profile,
                isl=ns.isl,
                osl=ns.osl,
                turns=ns.requests_per_user,
                shared_prefix_tokens=ns.shared_prefix_tokens,
                cache=ns.cache,
                gap_median_ms=ns.tool_gap_median_ms,
                gap_sigma=ns.tool_gap_sigma,
                gap_min_ms=ns.tool_gap_min_ms,
                gap_max_ms=ns.tool_gap_max_ms,
                gap_where=ns.tool_gap_where,
                start_jitter_ms=ns.start_jitter_ms,
                chars_per_token=ns.chars_per_token,
                force_output=False if ns.no_force_output else None,
            )
        except (KeyError, ValueError) as exc:
            raise SystemExit(f"--profile: {exc}") from None
        ns.resolved_profile = resolved
        if ns.requests_per_user is None:
            ns.requests_per_user = resolved.turns
        # The profile owns the conversation/cache shape; --multiturn/--no-nonce
        # are implied so the header/MODE lines, cache note and resume
        # fingerprint all describe what the profile actually sends.
        ns.multiturn = resolved.turns > 1
        ns.no_nonce = resolved.cache == "on"
        if ns.max_tokens is not None:
            raise SystemExit(
                "--max_tokens is not used with --profile; use --osl to override the profile output length."
            )
        if ns.baseline and not ns.slo_gate:
            raise SystemExit("--baseline requires --slo-gate (the regression check is part of the QA gate).")
        if ns.regression_pct < 0:
            raise SystemExit("--regression-pct must be >= 0.")
    else:
        ns.resolved_profile = None
        if ns.requests_per_user is None:
            ns.requests_per_user = 1
        bad = [flag for flag, used in profile_only_set if used]
        if bad:
            raise SystemExit(f"{', '.join(bad)} requires --profile <name>.")
        if ns.slo_gate:
            raise SystemExit("--slo-gate requires --profile <name> (the profile defines the SLO table).")
    return ns


def resolve_api_key(args: argparse.Namespace) -> str:
    """Resolve the bearer token for --url mode without putting secrets on the
    command line.  Priority: --api_key > --api_key_file > $PCAI_API_KEY."""
    if args.api_key:
        return args.api_key
    if args.api_key_file:
        try:
            key = Path(args.api_key_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SystemExit(f"--api_key_file: cannot read {args.api_key_file!r}: {exc}") from exc
        if key:
            return key
    return os.environ.get("PCAI_API_KEY", "")


# ---------------------------------------------------------------------------
# Resume (MB-E): skip (ctx, users, task) tests whose atoms already exist in
# the --output file. The atoms layer (atomize.py) is the source of truth for
# "which tests did this run complete" — the same decomposition that feeds
# /api/results/atoms and the results page.
# ---------------------------------------------------------------------------


def _resume_atoms(text: str) -> list[dict]:
    """report.md text -> deduped atoms via the shared atom layer. Local
    import: atomize imports results_to_html lazily too; keeps module import
    cheap and cycles impossible."""
    from model_benchmarker import atomize

    return atomize.latest_occurrences(atomize.atomize_chat_report(text, source="--output", meta={}))


# ---------------------------------------------------------------------------
# Completeness (MB-E): "done" is a set of (ctx, users, task) atoms
#
# Status: complete is a claim ABOUT ATOMS, so it is always derived from them,
# never from control flow. The same helpers decide two things:
#   * what the --output artifact's Status line may say, and
#   * whether a resume source already covers the tests THIS run would take.
# A file's "Status: complete" only ever described the roster of the run that
# wrote it: adding a level (64 -> 64,128 users) makes it incomplete for the
# new run without invalidating a single measurement.
# ---------------------------------------------------------------------------


def _parse_sweep_levels(args: argparse.Namespace) -> tuple[list[int], list[int]]:
    """--context_length / --number_users -> (ctx_levels, user_levels).

    The sole parser for both the sweep loop and the expected-atom set, so the
    completeness math can never disagree with what the loop actually runs.
    """
    try:
        user_levels = [int(x) for x in args.number_users.split(",") if x.strip()]
    except ValueError:
        raise SystemExit("--number_users must be a comma-separated list of ints (e.g. 1,2,4,8)") from None
    if not user_levels:
        raise SystemExit("--number_users must contain at least one integer")
    profile = getattr(args, "resolved_profile", None)
    if profile is not None:
        # A profile fixes the shape: one ISL level (the profile's target).
        return [profile.isl_tokens], user_levels
    try:
        ctx_levels = [int(x) for x in args.context_length.split(",") if x.strip()]
    except ValueError:
        raise SystemExit("--context_length must be a comma-separated list of ints (e.g. 8192,32768,65536)") from None
    if not ctx_levels or any(c < 0 for c in ctx_levels):
        raise SystemExit("--context_length must be a comma-separated list of non-negative ints")
    return ctx_levels, user_levels


def _expected_tests(args: argparse.Namespace) -> list[tuple[int, int, str]]:
    """Every (ctx, users, task) measurement these flags ASK FOR, in sweep
    order — the atom set a "complete" claim has to justify (one table row per
    entry, atomize.py's own unit)."""
    ctx_levels, user_levels = _parse_sweep_levels(args)
    return [(ctx, users, task.name) for ctx in ctx_levels for users in user_levels for task in resolve_tasks(args)]


def _rows_tests(rows: list[LevelRow]) -> set[tuple[int, int, str]]:
    """The atoms a result table actually carries."""
    return {(r.ctx, r.users, r.task) for r in rows}


def _tests_desc(tests: list[tuple[int, int, str]]) -> str:
    """Group tests as 'ctx=0 users=128 coding, creative; ...' in sweep order."""
    grouped: dict[tuple[int, int], list[str]] = {}
    for ctx, users, task in tests:
        grouped.setdefault((ctx, users), []).append(str(task))
    return "; ".join(f"ctx={c} users={u} {', '.join(ts)}" for (c, u), ts in grouped.items())


def _missing_tests(
    expected: list[tuple[int, int, str]], present: set[tuple[int, int, str]]
) -> list[tuple[int, int, str]]:
    """The expected tests the table does NOT carry, sweep order."""
    return [t for t in expected if t not in present]


def _missing_suffix(expected, present) -> str:
    """'; missing: <desc>' when atoms are absent, '' when the run is complete."""
    missing = _missing_tests(expected, present)
    return f"; missing: {_tests_desc(missing)}" if missing else ""


def _completion_status(expected, present) -> str:
    """The artifact's Status line. "complete" ONLY when every expected atom is
    present — otherwise the line names exactly what is missing.

    The count is the tests THIS RUN asks for ("requested"), not the table's row
    count: a resume-union artifact also carries the source's rows, which may
    include tests outside the current roster (e.g. resuming only ctx=0 from a
    two-context source). Saying "requested" keeps the line true in that shape.
    """
    missing = _missing_tests(expected, present)
    if not missing:
        return f"complete — all {len(expected)} requested tests completed"
    return (
        f"incomplete — {len(expected) - len(missing)}/{len(expected)} requested tests completed"
        f"; missing: {_tests_desc(missing)}"
    )


def _progress_status(expected, present) -> str:
    """Mid-sweep count. Never claims completeness (a level can still fail)."""
    return f"in progress — {len(expected) - len(_missing_tests(expected, present))}/{len(expected)} requested tests completed"


def _load_resume_state(path: str) -> dict[tuple, set[str]]:
    """Existing atoms from the --output file, keyed (ctx, users) -> tasks.

    Refuses (SystemExit) instead of guessing when the file cannot be trusted:
    unreadable, or empty after parsing (nothing to resume from; a fresh run is
    the honest behavior).

    Deliberately does NOT refuse a "Status: complete" file: that line is the
    writing run's claim about ITS OWN roster, not evidence that the tests now
    being requested are present. Whether there is anything left to resume is
    decided by _resume_check from the atom sets.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"--resume: cannot read {path!r}: {exc}") from None
    atoms = _resume_atoms(text)
    if not atoms:
        raise SystemExit(f"--resume: no completed test rows in {path!r} — run without --resume (nothing to skip).")
    state: dict[tuple, set[str]] = {}
    for a in atoms:
        t = a.get("test") or {}
        try:
            key = (int(t.get("ctx", 0)), int(t.get("users", 0)))
        except (TypeError, ValueError):
            continue
        state.setdefault(key, set()).add(str(t.get("task")))
    return state


def _resume_config_fingerprint(args: argparse.Namespace) -> str:
    """The run-shape flags that make resumed numbers comparable to the
    skipped ones (arrival mechanics + task mix + sampling overrides). Model
    identity is compared separately (it is the 'this model' part of the
    atom); url is compared as-is."""
    parts = [
        f"arrival={args.arrival_mode}",
        f"rpu={args.requests_per_user}",
        f"tasks={','.join(t.name for t in resolve_tasks(args))}",
        # request-semantics flags: a resumed run MUST match these or the
        # mixed numbers compare turn-1 prefill against cache-warm turns
        f"multiturn={args.multiturn}",
        f"no_nonce={args.no_nonce}",
        f"separate_tasks={args.separate_tasks}",
    ]
    if args.arrival_mode == "open":
        parts.append(f"rate={args.request_rate}")
        parts.append(f"level_duration={args.level_duration}")
    if args.max_tokens is not None:
        parts.append(f"max_tokens={args.max_tokens}")
    if args.temperature is not None:
        parts.append(f"temperature={args.temperature}")
    if args.top_p is not None:
        parts.append(f"top_p={args.top_p}")
    profile = getattr(args, "resolved_profile", None)
    if profile is not None:
        # Profile runs get shape/gap/cache/seed identity: two profiles (or the
        # same profile with a different gap/cache arm) are different
        # experiments and must never silently resume into one another.
        parts += [
            f"profile={profile.name}",
            f"isl={profile.isl_tokens}",
            f"osl={profile.osl_tokens}",
            f"shared_prefix={profile.shared_prefix_tokens}",
            f"cache={profile.cache}",
            f"gap={profile.gap.describe() if profile.gap else 'none'}",
            f"start_jitter={profile.start_jitter_ms:g}",
            f"chars_per_token={profile.chars_per_token:g}",
            f"force_output={profile.force_output}",
            f"seed={getattr(args, 'seed', None)}",
        ]
    return "|".join(parts)


def _resume_header_values(text: str) -> dict:
    """Pull model / url / config fingerprint out of a report header's bullets
    ('- Model: ...', '- URL: ...' style bullets written by write_results_file
    from run_header — the first bullet list in the file)."""
    out: dict[str, str] = {}
    for ln in text.splitlines():
        s = ln.strip()
        if not s.startswith("- "):
            continue
        for key, pattern in (
            ("model", r"^- Model: \S+ name='([^']*)'"),
            ("url", r"^- URL: (\S+)"),
            ("config", r"^- Resume fingerprint: (.+)$"),
        ):
            m = re.match(pattern, s)
            if m:
                out[key] = m.group(1)
        if s.startswith("- Status"):
            break
    return out


def _num_or_none(value: Any) -> float | None:
    """Numeric JSON value -> float; bools and everything else -> None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _resume_seed_rows(text: str) -> list[LevelRow]:
    """Existing atoms -> LevelRow list so the resumed run's --output file is
    the UNION of the old measurements and the new ones (every intermediate
    rewrite preserves the skipped levels; the final table shows the whole
    sweep). Percentile dicts rebuild positionally ([P50, P95, P99, P100]);
    aggregates the atoms do not carry (itl_mean, n_requests, goodput) default
    — the table cells the artifacts render are all preserved (MB-CACHE: the
    cache hit rate comes back as the atoms' cache_hit_pct; the raw token
    counts are not in the table, so they default to unmeasured (None/0) and a
    fully-seeded run cannot fire the zero-cache note)."""
    atoms = _resume_atoms(text)
    rows: list[LevelRow] = []
    for a in atoms:
        m = a.get("metrics") or {}
        test = a.get("test") or {}

        def pct(block: Any) -> dict[str, float] | None:
            if not isinstance(block, dict):
                return None
            out = {}
            for i, p in enumerate(("P50", "P95", "P99", "P100")):
                v = block.get(p.lower())
                if not isinstance(v, (int, float)) or isinstance(v, bool):
                    return None
                out[p] = float(v)
            return out

        ttft = pct(m.get("ttft_ms"))
        tps = pct(m.get("tokens_per_s"))
        if ttft is None or tps is None:
            continue
        cache_pct = m.get("cache_hit_pct")
        rows.append(
            LevelRow(
                ctx=int(test.get("ctx", 0)),
                users=int(test.get("users", 0)),
                task=str(test.get("task", "")),
                failed=int(m.get("failed") or 0),
                ttft=ttft,
                ttft_post=pct(m.get("ttft_post_ms")),
                tps=tps,
                itl=pct(m.get("itl_ms")),
                tpot=pct(m.get("tpot_ms")),
                e2e=pct(m.get("e2e_ms")),
                achieved_rate=_num_or_none(m.get("achieved_rate_rps")),
                arrival=str(a.get("arrival") or "closed"),
                # MB-CACHE: percent -> fraction; absent/legacy atoms stay None.
                cache_hit_rate=(cache_pct / 100.0)
                if isinstance(cache_pct, (int, float)) and not isinstance(cache_pct, bool)
                else None,
            )
        )
    return rows


def _resume_check(args: argparse.Namespace, src_path: str | None = None) -> dict[tuple, set[str]]:
    """Full resume gate on src_path (the artifact whose completed tests to
    skip; defaults to --output): load its atoms and refuse mismatches loudly.
    Returns the skip map for the sweep loop.

    "Is there anything left to do?" is answered by TEST COVERAGE against the
    atoms in the file, never by the file's own Status line: a
    "Status: complete" line is scoped to the roster of the run that wrote it
    (add a 128-user level to a completed 64-max sweep and the file is complete
    AND missing every 128-user atom). Missing tests are resumed, and the
    mismatch is reported loudly so a stale completion claim can never pass for
    a finished sweep. Only a source that already holds every requested test is
    a no-op.
    """
    src_path = src_path or args.output
    state = _load_resume_state(src_path)
    text = Path(src_path).read_text(encoding="utf-8")
    header = _resume_header_values(text)
    if header.get("model"):
        requested = args.model or "auto"
        if requested != "auto" and header["model"] != requested:
            raise SystemExit(
                f"--resume: model mismatch — {src_path!r} holds {header['model']!r}, "
                f"--model {args.model!r} requested. Use --resume-force to override."
            )
    url_now = (args.url or "").rstrip("/")
    if header.get("url") and header["url"].rstrip("/") != url_now:
        raise SystemExit(
            f"--resume: target mismatch — {src_path!r} benchmarked {header['url']!r}, "
            f"--url {args.url!r} requested. Use --resume-force to override."
        )
    if header.get("config") and header["config"] != _resume_config_fingerprint(args):
        raise SystemExit(
            f"--resume: run-shape mismatch — {src_path!r} was produced with "
            f"[{header['config']}], the requested run is [{_resume_config_fingerprint(args)}]. "
            "Use --resume-force to override."
        )
    if args.resume_force:
        return state
    expected = _expected_tests(args)
    have = {(ctx, users, task) for (ctx, users), tasks in state.items() for task in tasks}
    missing = _missing_tests(expected, have)
    if not missing:
        message = (
            f"--resume: {src_path!r} already holds all {len(expected)} tests this run would take "
            f"({_tests_desc(expected)}) — nothing to resume. "
            "Use --resume-force to re-run every level into a fresh file."
        )
        out_path = getattr(args, "output", "") or ""
        in_place = bool(out_path) and Path(out_path).expanduser().resolve() == Path(src_path).expanduser().resolve()
        if in_place:
            # continuing the file in place: every requested test is already in
            # it, so a rewrite could only re-emit rows that were just re-read
            # (and degrade the aggregates the atoms do not carry) — refuse.
            raise SystemExit(message)
        # a DIFFERENT --output (the webapp's --resume-from shape) still wants
        # the union artifact: let the sweep copy the source's rows across.
        print(f"RESUME: {message}")
        return state
    if re.search(r"^Status: complete", text, re.MULTILINE):
        print(
            f"WARNING: --resume: {src_path!r} says 'Status: complete', but it is missing "
            f"{len(missing)} of the {len(expected)} tests this run takes: {_tests_desc(missing)}. "
            "Measuring them now — that claim covered the writing run's roster, not this one."
        )
    else:
        print(f"RESUME: {len(missing)} of {len(expected)} tests still missing: {_tests_desc(missing)}")
    return state


def resolve_tasks(args: argparse.Namespace) -> list[Task]:
    profile = getattr(args, "resolved_profile", None)
    if profile is not None:
        # The profile is the task: one synthetic shape task; the prompt content
        # is built per turn by build_profile_messages (not render_prompt).
        return [
            Task(
                name=profile.name,
                prompt="",
                max_tokens=profile.osl_tokens,
                temperature=args.temperature if args.temperature is not None else 1.0,
                top_p=args.top_p if args.top_p is not None else 0.95,
            )
        ]
    names = [t.strip() for t in args.tasks.split(",") if t.strip()]
    if not names:
        raise SystemExit("--tasks must contain at least one task type")

    tasks: list[Task] = []
    for name in names:
        if name == "custom":
            tasks.append(
                Task(
                    name="custom",
                    prompt=args.prompt,
                    max_tokens=args.max_tokens or 512,
                    temperature=args.temperature if args.temperature is not None else 1.0,
                    top_p=args.top_p if args.top_p is not None else 1.0,
                )
            )
        elif name in TASK_REGISTRY:
            base = TASK_REGISTRY[name]
            tasks.append(
                Task(
                    name=base.name,
                    prompt=base.prompt,
                    max_tokens=args.max_tokens or base.max_tokens,
                    temperature=args.temperature if args.temperature is not None else base.temperature,
                    top_p=args.top_p if args.top_p is not None else base.top_p,
                )
            )
        else:
            raise SystemExit(f"Unknown task {name!r}. Available: {', '.join(sorted(TASK_REGISTRY))}, custom")
    return tasks


def build_model(args: argparse.Namespace):
    """Resolve the model instance from pcai_models or from url+api_key.

    ``pcai_models`` is imported lazily — and only when ``--model_class_name``
    is given — so the script stays runnable from the hardlinked copy of the
    repo, where ``pcai_models.py`` is excluded by ``hardlink_config.json``.
    """
    if args.model_class_name:
        try:
            from model_benchmarker.utils import pcai_models
        except ImportError as exc:
            raise SystemExit(
                f"--model_class_name={args.model_class_name!r} requires the "
                "model_benchmarker/utils/pcai_models.py module, which is not "
                f"available here ({exc}). It is excluded from the hardlink "
                "deployment; use --url and --api_key instead."
            ) from exc

        model = getattr(pcai_models, args.model_class_name, None)
        if model is None:
            available = ", ".join(pcai_models.__all__)
            raise SystemExit(f"Unknown --model_class_name={args.model_class_name!r}. Available: {available}")
    else:
        if not args.url:
            raise SystemExit("--url is required when --model_class_name is not given.")
        from model_benchmarker.utils.pcai_model_classes import ChatModel

        # api_key is optional: a key-less endpoint gets an empty key, and the
        # OpenAI client is built with credential enforcement relaxed so no
        # Authorization header is sent (see stream_once / _openai_client_kwargs).
        # Resolution order: --api_key > --api_key_file > $PCAI_API_KEY.
        #
        # --remote must be in effect BEFORE __post_init__ runs: construction
        # performs the model-name auto-discovery, and a local-mode probe of a
        # TLS-untrusted ingress (e.g. the PCAI LLM gateway) fails there and
        # negative-caches the URL for 60s. For non-.serving URLs the local and
        # remote base URLs are identical, so the later model.remote() could not
        # rescue the discovery -- the run would start with an empty model id.
        model = ChatModel(
            url_remote=args.url,
            api_key=resolve_api_key(args),
            model_usage="remote" if args.remote else "local",
        )

    if args.remote:
        model.remote()

    if args.model:
        # Explicit override wins (multi-model endpoints, e.g. the PCAI LLM
        # gateway, where auto-discovery picks an arbitrary model).
        model.model_name = args.model
    elif not model.model_name:
        model.model_name = model._discover_model_name() or ""
        if not model.model_name:
            print("Warning: could not auto-discover the model name; using an empty model id.")
    return model


THINKING_BUDGET_LEVELS: dict[str, int] = {
    "off": 0,
    "low": 1024,
    "medium": 4096,
    "high": 16384,
    "x-high": 32768,
}

FILLER_BLOCK = wp.FILLER_BLOCK


def build_chat_template_kwargs(args: argparse.Namespace) -> dict | None:
    """Resolve per-request reasoning overrides (Qwen3-style chat_template_kwargs).

    Returns None when no override is requested, so the server default stands.
    """
    kwargs: dict = {}
    if args.disable_thinking:
        kwargs["enable_thinking"] = False
    elif args.enable_thinking:
        kwargs["enable_thinking"] = True

    budget = args.thinking_level if args.thinking_level is not None else args.thinking_budget
    if budget is not None:
        if isinstance(budget, str):
            budget = THINKING_BUDGET_LEVELS[budget]
        kwargs["thinking_token_budget"] = int(budget)

    return {"chat_template_kwargs": kwargs} if kwargs else None


def build_extra_body(args: argparse.Namespace) -> dict | None:
    """Per-request body fields: thinking overrides plus profile OSL enforcement.

    Profiles send ignore_eos + min_tokens (or min_new_tokens) so the engine
    generates exactly the profile OSL rather than stopping at EOS.
    --no-force-output opts out for endpoints that reject those fields; the
    shape is then only a max_tokens cap.
    """
    extra_body = build_chat_template_kwargs(args)
    profile = getattr(args, "resolved_profile", None)
    if profile is not None and profile.force_output:
        merged = dict(extra_body or {})
        merged["ignore_eos"] = True
        merged[getattr(args, "min_tokens_field", "min_tokens")] = profile.osl_tokens
        return merged
    return extra_body


def render_prompt(task: Task, context_length: int = 0, no_nonce: bool = False) -> str:
    """Render the request prompt, optionally padded to ``context_length`` tokens.

    By default a unique random nonce is prepended so no two requests share any
    prefix tokens — this defeats server-side prefix/KV caching (vLLM
    RadixAttention, SGLang prefix cache, response caches keyed on exact input)
    across the whole benchmark run, so measurements reflect real generation,
    not cache hits.  When ``no_nonce`` is True, a fixed shared marker is used
    instead so *all* requests share an identical prefix (server cache reuse).
    When ``context_length > 0``, neutral filler text is inserted between the
    nonce header and the task body so the request is padded to ~``context_length``
    input tokens.
    """
    prompt = task.prompt
    nonce = _SHARED_NONCE if no_nonce else secrets.token_hex(6)
    if "{nonce}" in prompt:
        # str.replace, not str.format: custom prompts routinely contain literal
        # braces (dict/JSON examples) that would make .format() raise KeyError.
        prompt = prompt.replace("{nonce}", nonce)
    else:
        prompt = f"[{nonce}]\n{prompt}"

    if context_length > 0:
        target_chars = context_length * 4
        padding = target_chars - len(prompt)
        if padding > 0:
            filler = (FILLER_BLOCK * (padding // len(FILLER_BLOCK) + 1))[:padding]
            nl = prompt.find("\n")
            cut = nl + 1 if nl != -1 else 0
            prompt = prompt[:cut] + filler + "\n" + prompt[cut:]
    return prompt


def _extract_cached_tokens(details) -> int | None:
    """Server-reported cached prompt tokens from
    ``usage.prompt_tokens_details.cached_tokens``, extracted defensively.

    ``details`` may be absent (None), a client object with a
    ``cached_tokens`` attribute, or a raw dict, depending on the client
    version; the value itself may be absent or non-numeric.  Never raises —
    cache usage is informational and a benchmark must not crash because a
    server omits or mangles the field (its absence is silent by design on
    many engines, e.g. vLLM without ``--enable-cache-report``).
    """
    if details is None:
        return None
    raw = details.get("cached_tokens") if isinstance(details, dict) else getattr(details, "cached_tokens", None)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def _debug_first_delta(tag: str, delta, debug_stream: bool) -> None:
    """Debug print the first text-bearing delta (the chunk that set TTFT)."""
    if not debug_stream:
        return
    extra = getattr(delta, "model_extra", None) or getattr(delta, "__pydantic_extra__", None) or {}
    combined = {**delta.model_dump(), **extra}
    text_fields = {k: v for k, v in combined.items() if isinstance(v, str) and v}
    print(f"  [debug] first token via {tag}: keys={sorted(combined.keys())}")
    print(f"  [debug]   non-empty text fields: {text_fields}")


async def stream_once(
    model,
    task: Task,
    context_length: int = 0,
    extra_body: dict | None = None,
    debug_stream: bool = False,
    messages: list[dict] | None = None,
    no_nonce: bool = False,
) -> RequestResult:
    """One streamed completion: returns TTFT and generation tokens/s.

    ``first_token_at`` is set on the first chunk carrying *any* text delta
    (``content`` or ``reasoning_content``), since thinking models stream
    reasoning tokens before any answer content.

    ``messages`` optionally overrides the default single ``user`` message
    with a full conversation (used for multiturn requests); the assistant
    text streamed back is returned in ``response_text`` so it can be
    appended to the history for the next turn.  ``response_text`` carries
    only ``content`` deltas — reasoning tokens are counted but NOT replayed
    into the conversation history, matching what real chat clients resend.
    """
    t0 = time.perf_counter()
    first_token_at: float | None = None
    content_deltas = 0
    reasoning_deltas = 0
    usage_tokens: int | None = None
    # MB-PREFILL: the server's own prompt-token count. The padding target is
    # only approximate (4 chars/token measures ~5.3 on real tokenizers), so
    # any throughput derived from prompt length must use THIS value when the
    # endpoint reports it.
    usage_prompt_tokens: int | None = None
    # MB-CACHE: cached prompt tokens from usage.prompt_tokens_details (None
    # when the engine does not report it — the field is silently absent on
    # servers without cache reporting enabled).
    usage_cached_tokens: int | None = None
    content_parts: list[str] = []
    gaps = GapHistogram()  # MB-A: inter-token gaps of THIS request
    last_text_at: float | None = None  # timestamp of the last text-bearing delta
    finish_reason = ""
    try:
        if messages is None:
            messages = [{"role": "user", "content": render_prompt(task, context_length, no_nonce)}]
        kwargs: dict = {
            "model": model.model_name,
            "messages": messages,
            "max_tokens": task.max_tokens,
            "temperature": task.temperature,
            "top_p": task.top_p,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if extra_body:
            kwargs["extra_body"] = extra_body
        if not model.api_key:
            # Key-less endpoint: openai>=2 requires the Authorization header to
            # be *explicitly omitted* per request (its _validate_headers raises
            # otherwise); the Omit sentinel also guarantees no empty Bearer
            # header is sent. Harmless no-op on openai 1.x.
            kwargs["extra_headers"] = {"Authorization": _OMIT()}
        stream = await model.async_client.chat.completions.create(**kwargs)
        async for chunk in stream:
            now = time.perf_counter()
            if getattr(chunk, "usage", None) is not None:
                if chunk.usage.completion_tokens is not None:
                    usage_tokens = chunk.usage.completion_tokens
                # MB-PREFILL: prompt_tokens rides the same usage block; keep the
                # last non-null value (servers send it once, on the final chunk).
                if getattr(chunk.usage, "prompt_tokens", None) is not None:
                    usage_prompt_tokens = chunk.usage.prompt_tokens
                # MB-CACHE: the details sub-block may be absent, None, an object
                # or a dict depending on client version — _extract_cached_tokens
                # handles all of them without ever raising.
                usage_cached_tokens = _extract_cached_tokens(getattr(chunk.usage, "prompt_tokens_details", None))
            if chunk.choices:
                finish_reason = getattr(chunk.choices[0], "finish_reason", None) or finish_reason
                delta = chunk.choices[0].delta
                if delta is not None:
                    content = getattr(delta, "content", None)
                    reasoning = getattr(delta, "reasoning_content", None)
                    # A delta is text-bearing when ANY of its fields carries
                    # text — `elif reasoning:` below counts a dual-field delta
                    # once, so the gap recording must not live inside the
                    # branch order. Gaps run from the previous text-bearing
                    # delta to this one (the first delta starts the stream and
                    # records no gap).
                    extra = getattr(delta, "model_extra", None) or getattr(delta, "__pydantic_extra__", None) or {}
                    combined = {**delta.model_dump(), **extra}
                    has_extra_text = any(isinstance(v, str) and v for k, v in combined.items() if k != "role")
                    if content or reasoning or has_extra_text:
                        if first_token_at is None:
                            first_token_at = now
                            if content:
                                _debug_first_delta("content", delta, debug_stream)
                            elif reasoning:
                                _debug_first_delta("reasoning_content", delta, debug_stream)
                            else:
                                _debug_first_delta("model_extra", delta, debug_stream)
                        else:
                            if last_text_at is not None:
                                gaps.record(now - last_text_at)
                        last_text_at = now
                    if content:
                        content_deltas += 1
                        content_parts.append(content)
                    elif reasoning:
                        reasoning_deltas += 1
    except Exception as exc:
        return RequestResult(
            success=False,
            task=task.name,
            error=str(exc),
            total_time_s=time.perf_counter() - t0,
        )

    t_end = time.perf_counter()
    if first_token_at is None:
        first_token_at = t0

    tokens = usage_tokens if usage_tokens is not None else (content_deltas + reasoning_deltas)
    total_time = t_end - t0
    gen_time = t_end - first_token_at
    burst_guarded = bool(gen_time <= 0 or gen_time < 0.05 * total_time)
    if burst_guarded:
        # Whole response arrived in one burst (short generations): the
        # first token and stream end are ~simultaneous, so throughput is
        # meaningless — fall back to the full request time.
        gen_time = total_time
    tokens_per_s = tokens / gen_time if gen_time > 0 else 0.0

    # MB-A: TPOT = (t_end − first_token_at) / (tokens − 1), with the same
    # usage-token precedence as the tokens rule above. The ITL histogram is
    # recorded raw (never inherits the burst fallback); a burst-guarded
    # request's TPOT is flagged approximate instead.
    tpot_ms: float | None = None
    if tokens >= 2 and t_end > first_token_at:
        tpot_ms = (t_end - first_token_at) / (tokens - 1) * 1000.0
    itl = ITLSummary(
        hist=gaps,
        tpot_ms=tpot_ms,
        tpot_approximate=burst_guarded,
        last_gap_ms=(t_end - last_text_at) * 1000.0 if last_text_at is not None else None,
    )
    if debug_stream:
        print(
            f"  [debug] content_chunks={content_deltas} reasoning_chunks={reasoning_deltas} "
            f"usage_tokens={usage_tokens} first_token={(first_token_at - t0) * 1000:.0f}ms "
            f"gaps={gaps.n} max_stall={gaps.max_gap_ms:.1f}ms"
        )
    return RequestResult(
        success=True,
        task=task.name,
        ttft_s=first_token_at - t0,
        tokens=tokens,
        tokens_per_s=tokens_per_s,
        response_text="".join(content_parts),
        itl=itl,
        burst_guarded=burst_guarded,
        prompt_tokens=usage_prompt_tokens,
        cached_tokens=usage_cached_tokens,
        total_time_s=total_time,
        finish_reason=finish_reason,
    )


async def run_concurrency(
    model,
    tasks: list[Task],
    n_users: int,
    requests_per_user: int,
    context_length: int = 0,
    extra_body: dict | None = None,
    debug_stream: bool = False,
    multiturn: bool = False,
    no_nonce: bool = False,
    quiet: bool = False,
    profile: wp.Profile | None = None,
    seed: int | None = None,
) -> list[RequestResult]:
    """Closed-loop engine: ``n_users`` concurrent users, each running
    ``requests_per_user`` sequential requests — the default, --multiturn and
    --profile path. Open-loop runs use ``run_open_loop`` (MB-C) instead.

    With ``profile`` set, each turn's message is built by
    ``workload_profiles.build_profile_messages`` (fixed ISL/OSL shape, shared
    prefix and cache arm, synthetic tool-result content), and the profile's
    per-user/per-call tool gap is slept *outside* the request clocks and the
    concurrency semaphore: it is client think time, not server latency.
    ``seed`` drives the per-user gap/prompt RNG for reproducible profile runs.
    """
    sem = asyncio.Semaphore(n_users)
    gap_where = profile.gap.where if (profile is not None and profile.gap is not None) else ""
    gap_enabled = bool(profile is not None and profile.gap is not None and profile.gap.enabled())

    async def _user(uid: int) -> list[RequestResult]:
        results: list[RequestResult] = []
        # Non-profile: preserve the historical random.Random(uid) task order.
        # Profile: base the per-user prompt/gap stream on --seed (or uid when
        # absent); the gap uses a separate stream so task order cannot consume
        # delay draws.
        base_seed = uid if seed is None else seed * 1_000_003 + uid
        rng = random.Random(base_seed)
        gap_rng = random.Random(base_seed * 2 + 1)
        history: list[dict] = []
        if profile is not None and profile.start_jitter_ms > 0:
            # Stagger the first request so all users do not enter turn 1 in
            # lockstep; this is also outside the request clocks.
            await asyncio.sleep(gap_rng.uniform(0.0, profile.start_jitter_ms / 1000.0))
        for i in range(requests_per_user):
            # Each round (len(tasks) requests) uses a freshly shuffled
            # permutation, so every task appears exactly once per round but
            # the order is randomized per user.  Also keeps the concurrency
            # level an even mix of all tasks at any instant.
            if i % len(tasks) == 0:
                round_order = list(tasks)
                rng.shuffle(round_order)
            task = round_order[i % len(tasks)]
            gap_s = 0.0
            gap_applied_where = ""
            if gap_enabled and gap_where == "before_request":
                gap_s = profile.gap.draw_s(gap_rng)  # type: ignore[union-attr]
                if gap_s > 0:
                    await asyncio.sleep(gap_s)
                gap_applied_where = "before_request"
            if profile is not None:
                # One shape-faithful message per turn; the shared prefix is
                # identical across users/turns in the cache-on arm.
                messages: list[dict] | None = wp.build_profile_messages(profile, i, rng)
            elif multiturn:
                # Carry the whole conversation forward: all prior user +
                # assistant turns are replayed, and only the newest user
                # prompt gets a fresh nonce, so the shared prefix *is*
                # reused by the server's prefix/KV cache across turns.
                #
                # context_length padding is applied only to turn 1 (the
                # "prefill" turn); later turns append just the new task
                # prompt so the measured TTFT reflects reuse of that prefix.
                pad = context_length if i == 0 else 0
                messages = history + [{"role": "user", "content": render_prompt(task, pad, no_nonce)}]
            else:
                messages = None
            async with sem:
                res = await stream_once(
                    model,
                    task,
                    context_length,
                    extra_body,
                    debug_stream,
                    messages=messages,
                    no_nonce=no_nonce,
                )
            res.turn = i + 1
            res.user_id = uid
            res.gap_s = gap_s
            res.gap_where = gap_applied_where
            results.append(res)
            if profile is not None:
                # Tool use happens after the model's response; no gap after
                # the final turn (there is no next request to delay).
                if gap_enabled and gap_where == "after_response" and i < requests_per_user - 1:
                    gap = profile.gap.draw_s(gap_rng)  # type: ignore[union-attr]
                    if gap > 0:
                        await asyncio.sleep(gap)
            elif multiturn and messages is not None:
                if res.success:
                    history = messages + [{"role": "assistant", "content": res.response_text}]
                else:
                    # Keep the conversation going even if a turn failed so the
                    # user's remaining turns stay aligned with the round order.
                    history = messages
            if not quiet:
                # print() is a blocking write on the event-loop thread and this
                # lock serializes every user; a backpressured stdout (pipe, slow
                # SSH pane) would stall chunk processing for ALL in-flight
                # streams and distort TTFT/tokens-s. --quiet skips it entirely.
                async with _print_lock:
                    if res.success:
                        print(
                            f"  [N={n_users} user={uid} req={i + 1}/{requests_per_user}] "
                            f"task={task.name} -> TTFT={res.ttft_s * 1000:.0f}ms, "
                            f"{res.tokens} tok, {res.tokens_per_s:.1f} tok/s"
                        )
                    else:
                        print(
                            f"  [N={n_users} user={uid} req={i + 1}/{requests_per_user}] "
                            f"task={task.name} FAILED: {res.error}"
                        )
        return results

    grouped = await asyncio.gather(*(_user(i) for i in range(n_users)))
    return [r for g in grouped for r in g]


# ---------------------------------------------------------------------------
# Open-loop arrivals (MB-C)
# ---------------------------------------------------------------------------


def _interarrival_s(rng: random.Random, rate: float, burstiness: float) -> float:
    """One open-loop inter-arrival time (seconds) at ``rate`` req/s.

    vLLM-style burstiness convention: ``burstiness = inf`` is exponential
    (Poisson process, cv = 1); a finite positive b draws Gamma(k=b²,
    θ = 1/(b²·R)) — mean 1/R, cv = 1/b — so b < 1 is more regular than
    Poisson and b > 1 is burstier.
    """
    if rate <= 0:
        raise ValueError("request_rate must be > 0")
    if burstiness == math.inf:
        return rng.expovariate(rate)
    if burstiness <= 0:
        raise ValueError("burstiness must be > 0 (or inf)")
    b = float(burstiness)
    return rng.gammavariate(b * b, 1.0 / (b * b * rate))


def _arrival_schedule(
    rng: random.Random,
    rate: float,
    burstiness: float,
    window_s: float,
    max_requests: int = 100_000,
) -> list[float]:
    """Arrival offsets (seconds from window start) for one open-loop level.

    Draws inter-arrivals until the cumulative time exceeds ``window_s`` —
    arrivals scheduled inside the window are issued; the level then runs
    until every issued request completes (the drain tail is part of the
    measurement: open-loop TTFT includes server queueing by design).
    ``max_requests`` bounds the list so a pathological rate × duration
    product cannot exhaust memory.
    """
    offsets: list[float] = []
    t = 0.0
    while t <= window_s and len(offsets) < max_requests:
        offsets.append(t)
        t += _interarrival_s(rng, rate, burstiness)
    return offsets


async def run_open_loop(
    model,
    tasks: list[Task],
    *,
    rate: float,
    window_s: float,
    context_length: int = 0,
    extra_body: dict | None = None,
    debug_stream: bool = False,
    no_nonce: bool = False,
    quiet: bool = False,
    burstiness: float = math.inf,
    seed: int | None = None,
    n_users: int = 0,
    pool_max: int | None = None,
    call_timeout_s: float = 600.0,
) -> tuple[list[RequestResult], float, float]:
    """Open-loop arrival engine (MB-C): requests are issued on a schedule —
    Poisson at ``burstiness=inf``, gamma-shaped otherwise — NOT as soon as a
    user slot frees. Server-side queueing therefore shows up in TTFT, which
    is the point of the mode.

    The level's arrival window is ``window_s`` seconds; arrivals scheduled
    inside it are all issued, and the level ends when every issued request
    completes (the drain tail is measured too).

    Returns (results, achieved_rate, duration_s): achieved_rate is
    completions / wall-clock of the whole level (arrivals + drain), so it
    reads slightly below the configured rate when the drain tail is long —
    the artifact records both numbers.

    The in-flight cap is min(rate × timeout, pool_max) and is surfaced: when
    rate × timeout exceeds the pool, arrivals beyond the pool queue
    client-side and pollute the arrival process (the pool warning applies
    identically to open-loop). ``n_users`` only seeds deterministic per-
    request task selection — it is NOT a concurrency cap here (the closed-
    loop semaphore would corrupt the arrival process).
    """
    rng = random.Random(seed)
    timeout_cap = rate * call_timeout_s
    inflight_cap = min(timeout_cap, float(pool_max)) if pool_max else timeout_cap
    max_requests = max(1, int(rate * window_s * 4) + 64)
    offsets = _arrival_schedule(rng, rate, burstiness, window_s, max_requests)
    if not quiet:
        b_desc = "inf (Poisson)" if burstiness == math.inf else f"{burstiness:g}"
        print(
            f"  open-loop: {len(offsets)} arrivals over a {window_s:.1f}s window at "
            f"{rate:.2f} req/s (burstiness {b_desc}); in-flight cap ≈ {inflight_cap:.0f} "
            f"= min(rate×timeout, pool {pool_max if pool_max else 'n/a'})"
        )
        if pool_max and timeout_cap > pool_max:
            print(
                f"  WARNING: rate × timeout ({timeout_cap:.0f}) exceeds the connection pool "
                f"({pool_max}); arrivals beyond the pool cap queue client-side and pollute the "
                "arrival process — raise MODEL_POOL_MAX_CONNECTIONS or lower --request_rate."
            )
        if len(offsets) >= max_requests:
            print(
                f"  WARNING: arrival schedule truncated at {max_requests} arrivals — "
                "rate × --level_duration is very large; shorten the window or raise the rate."
            )

    task_cycle = list(tasks)
    n_seeded = max(1, n_users)

    async def _fire(idx: int) -> RequestResult:
        # Deterministic per-request task selection seeded by the arrival index
        # (same reproducibility convention as the closed-loop per-user seeds).
        req_rng = random.Random((seed if seed is not None else 0) * 1_000_003 + idx)
        task = task_cycle[req_rng.randrange(len(task_cycle))] if len(task_cycle) > 1 else task_cycle[0]
        res = await stream_once(
            model,
            task,
            context_length,
            extra_body,
            debug_stream,
            messages=None,
            no_nonce=no_nonce,
        )
        res.turn = 1
        if not quiet:
            async with _print_lock:
                uid = idx % n_seeded
                if res.success:
                    print(
                        f"  [open user={uid} arr={idx + 1}/{len(offsets)}] task={task.name} -> "
                        f"TTFT={res.ttft_s * 1000:.0f}ms, {res.tokens} tok, {res.tokens_per_s:.1f} tok/s"
                    )
                else:
                    print(f"  [open user={uid} arr={idx + 1}/{len(offsets)}] task={task.name} FAILED: {res.error}")
        return res

    async def _runner(offset: float, idx: int) -> RequestResult:
        delay = offset - (time.monotonic() - start)
        if delay > 0:
            await asyncio.sleep(delay)
        return await _fire(idx)

    t_start = time.monotonic()
    start = t_start
    results = await asyncio.gather(*(_runner(off, i) for i, off in enumerate(offsets)))
    duration = time.monotonic() - t_start
    achieved = len(results) / duration if duration > 0 else 0.0
    return list(results), achieved, duration


# ---------------------------------------------------------------------------
# Goodput (MB-D)
# ---------------------------------------------------------------------------


def compute_goodput(
    results: list[RequestResult],
    slo: list[tuple[str, str, float]],
) -> tuple[float | None, dict[str, float]]:
    """Fraction of successful requests meeting ALL SLO predicates (MB-D).

    SLO metrics (thresholds in ms, always upper bounds):
      ``ttft``      — per-request TTFT.
      ``tpot``      — per-request TPOT. Burst-guarded requests have
                      approximate TPOT (their gen_time was rewritten to the
                      full request time) and are EXCLUDED from the TPOT
                      predicate — neither a hit nor a miss — while still
                      counting for TTFT SLOs. The artifact stamps the burst
                      fraction per row so the reader knows the policy.
      ``itl_p99`` / ``itl_p50`` / ``max_stall`` — from the request's gap
                      histogram.

    Failed requests are NOT goodput (vLLM convention): they are counted in
    the row's ``failed`` column, never as goodput misses.

    Returns (joint_fraction_or_None, per_metric_fractions). The joint
    fraction is None when no successful request could be judged at all
    (e.g. a TPOT-only SLO where every success is burst-guarded).
    """
    successes = [r for r in results if r.success and r.itl is not None]
    if not successes or not slo:
        return None, {}

    def meets(r: RequestResult, metric: str, threshold_ms: float) -> bool | None:
        itl = r.itl
        assert itl is not None  # successes always carry an ITLSummary
        if metric == "ttft":
            return r.ttft_s * 1000.0 <= threshold_ms
        if metric == "tpot":
            if itl.tpot_ms is None or itl.tpot_approximate:
                return None  # unmeasurable/approximate → excluded, not a miss
            return itl.tpot_ms <= threshold_ms
        if metric == "max_stall":
            return itl.max_stall_ms <= threshold_ms
        # itl_p99 / itl_p50: histogram percentiles (P99 default alias 'itl')
        pcts = itl.percentile_summary()
        if not pcts:
            return None
        return pcts.get(metric, pcts["P99"]) <= threshold_ms

    per_metric: dict[str, float] = {}
    for metric, _op, threshold in slo:
        judged = [v for r in successes if (v := meets(r, metric, threshold)) is not None]
        if judged:
            per_metric[metric] = sum(1 for v in judged if v) / len(judged)

    joint_vals: list[bool] = []
    for r in successes:
        preds = [meets(r, m, t) for m, _o, t in slo]
        known = [p for p in preds if p is not None]
        if not known:
            continue  # excluded entirely (e.g. TPOT-only SLO, burst-guarded)
        joint_vals.append(all(known))
    joint = (sum(joint_vals) / len(joint_vals)) if joint_vals else None
    return joint, per_metric


def max_goodput_level(rows: list[LevelRow], min_goodput: float = 0.9) -> LevelRow | None:
    """The largest load level (max ctx, then max users) whose joint goodput
    meets ``min_goodput`` — the "max goodput-satisfying load" summary (MB-D).
    None when no level qualifies."""
    qualifying = [r for r in rows if r.goodput is not None and r.goodput >= min_goodput]
    if not qualifying:
        return None
    return max(qualifying, key=lambda r: (r.ctx, r.users))


def goodput_cell(row: LevelRow) -> str:
    """Compact goodput cell for stdout previews: joint fraction as percent,
    with per-metric fractions in parentheses when they differ."""
    if row.goodput is None:
        return "-"
    s = f"{row.goodput * 100:.0f}%"
    if row.goodput_each and len(row.goodput_each) > 1:
        s += " (" + "/".join(f"{v * 100:.0f}" for v in row.goodput_each.values()) + ")"
    return s


def print_goodput_table(rows: list[LevelRow], *, file: TextIO | None = None) -> None:
    """Goodput summary table (MB-D): one line per level row, joint fraction
    plus per-metric fractions and the burst-guarded share (whose TPOT is
    excluded from TPOT predicates). Rows without a computed goodput render
    '-'."""
    print("\nGoodput (fraction of successful requests meeting ALL SLOs):", file=file)
    header = f"{'ctx':>8} {'users':>6} {'task':>10} {'goodput':>9} {'reqs':>6} {'burst':>6}"
    print(header, file=file)
    print("-" * len(header), file=file)
    for row in rows:
        each = ""
        if row.goodput_each:
            each = "  " + ", ".join(f"{k}={v * 100:.0f}%" for k, v in row.goodput_each.items())
        print(
            f"{row.ctx:>8} {row.users:>6} {row.task:>10} "
            f"{goodput_cell(row):>9} {row.n_requests:>6} {row.burst_guarded_frac * 100:>5.0f}%{each}",
            file=file,
        )


def stats(values: list[float], inverted: bool = False) -> dict[str, float]:
    """Percentile summary. For tokens/s, ``inverted`` reports the "slow" tail:
    higher t/s is better, so P100 is the *slowest* measurement and P95/P99
    are the t/s values that 95%/99% of requests met or exceeded."""
    arr = np.asarray(values, dtype=float)
    qmap = {"P50": 50, "P95": 5, "P99": 1, "P100": 0} if inverted else {"P50": 50, "P95": 95, "P99": 99, "P100": 100}
    return {p: float(np.percentile(arr, qmap[p])) for p in PCTS}


def aggregate_prefill_tps(group: list[RequestResult], nominal_ctx: int = 0) -> float | None:
    """Aggregate prefill tokens/second for one concurrency level (MB-PREFILL).

    All ``n`` users fire at once, so the last first-token (max TTFT) marks when
    all ``n * S`` prompt tokens have been prefilled::

        aggregate_tps = n * S / max(TTFT_i)

    AGGREGATE, not per-user: n users each prefilling S tokens is n*S tokens of
    work in roughly the same window shape, so this stays flat as concurrency
    rises while a per-user rate divides by n.

    STABILITY: max TTFT is one sample - the single slowest request - so at high
    n a lone straggler (a retried connection, a descheduled stream) drags the
    whole level down.  prefill_is_stable flags that case; callers should render
    an unstable level as approximate rather than publishing a fake cliff.

    ``S`` prefers the server-reported ``prompt_tokens`` per request (exact) and
    falls back to ``nominal_ctx`` when the endpoint sends no usage block.  Using
    the nominal padding target alone overstates S: the padding rule assumes 4
    chars/token while real tokenizers average ~5.3, so ``--context_length 32768``
    yields roughly 24.6k actual tokens.

    Returns None when the level has no successful requests or no usable prompt
    length (e.g. an unpadded ctx=0 run with no usage block).  Note this measures
    AGGREGATE throughput: it does not fall as concurrency rises the way a
    per-user rate does, because more users each doing the same prefill is more
    total work in the same shape of window.
    """
    ok = [r for r in group if r.success]
    if not ok:
        return None
    # Turn-1 requests pay the full prefill; later turns reuse the prefix.
    turn1 = [r for r in ok if r.turn in (0, 1)] or ok
    sizes = [r.prompt_tokens for r in turn1 if r.prompt_tokens]
    s_tokens = sum(sizes) / len(sizes) if sizes else float(nominal_ctx)
    if s_tokens <= 0:
        return None
    max_ttft_s = max(r.ttft_s for r in turn1)
    if max_ttft_s <= 0:
        return None
    return len(turn1) * s_tokens / max_ttft_s


def prefill_is_stable(group: list[RequestResult], max_ratio: float = 2.0) -> bool:
    """Whether a level's prefill figure rests on a trustworthy max TTFT.

    ``aggregate_prefill_tps`` divides by the single slowest request.  When that
    request is a straggler rather than the normal tail, the ratio of max TTFT to
    median TTFT blows up and the aggregate understates throughput by a multiple.
    Measured on a real run: a healthy level holds P100/P50 near 1.9 at n=32,
    while a straggler-dominated n=64 level reached 10.4 - and its neighbours at
    the same n read 2.0 and 5.3, i.e. the spread is noise, not a hardware cliff.

    Returns True when the level looks clean, False when the caller should mark
    the value approximate.  Levels with fewer than two requests are always
    "stable" (there is no spread to measure).
    """
    ok = [r for r in group if r.success]
    turn1 = [r for r in ok if r.turn in (0, 1)] or ok
    if len(turn1) < 2:
        return True
    ttfts = sorted(r.ttft_s for r in turn1)
    median = ttfts[len(ttfts) // 2]
    if median <= 0:
        return True
    return (ttfts[-1] / median) <= max_ratio


def build_level_rows(
    ctx: int,
    users: int,
    task_name: str,
    group: list[RequestResult],
    group_fail: int,
    *,
    multiturn: bool,
    slo: list[tuple[str, str, float]] | None = None,
    arrival: str = "closed",
    request_rate: float | None = None,
    achieved_rate: float | None = None,
) -> list[LevelRow]:
    """Aggregate one task's successful requests into its summary LevelRow.

    This is the per-(ctx, users, task) aggregation core shared by
    ``_run_level``: TTFT (turn1 vs turns-2+ split under multiturn), inverted
    tokens/s, the MB-A ITL/TPOT aggregates from merged gap histograms, and —
    when ``slo`` is given — the MB-D goodput fractions over the same records.
    """
    ttfts = [r.ttft_s * 1000.0 for r in group]
    tpss = [r.tokens_per_s for r in group]
    if multiturn:
        # Split TTFT by turn depth: turn 1 pays the full prefill;
        # turns 2+ reuse the shared prefix, so their TTFT shows the
        # warm-path (prefix/KV cache) latency.
        turn1 = [r.ttft_s * 1000.0 for r in group if r.turn == 1]
        post = [r.ttft_s * 1000.0 for r in group if r.turn >= 2]
        ttft_post = stats(post) if post else None
        if turn1:
            ttfts = turn1
    else:
        ttft_post = None

    # MB-A: fold per-request gap histograms into level aggregates. The merged
    # histogram is memory O(buckets); TTFT/TPOT percentiles run over the
    # per-request values.
    merged = GapHistogram()
    tpots_ms: list[float] = []
    for r in group:
        if r.itl is not None:
            merged.merge(r.itl.hist)
            if r.itl.tpot_ms is not None and not r.itl.tpot_approximate:
                tpots_ms.append(r.itl.tpot_ms)
    itl_pcts = merged.percentiles() if merged.n else None
    burst_frac = sum(1 for r in group if r.burst_guarded) / len(group)
    # Profile E2E: full request wall-clock (TTFT + generation), excluding any
    # client-side tool gap (never inside stream_once). Only rows with a real
    # measured total contribute; old hand-built test fixtures leave it 0.
    e2e_ms = [r.total_time_s * 1000.0 for r in group if r.total_time_s > 0]

    # MB-CACHE: only requests whose usage block actually carried
    # ``cached_tokens`` can contribute to the rate.  A request that reported
    # prompt_tokens but NOT cached_tokens is UNMEASURABLE, not a miss: folding
    # the None away as 0 reported a hard 0.0% for engines that simply never
    # populate the field (SGLang, and vLLM without --enable-cache-report),
    # which reads as "prefix caching is off" while the server may be hitting
    # heavily.  The group keeps cached_tokens None when nothing reported, so
    # the rate renders as a dash — distinct from a measured 0.0.
    reporting = [r for r in group if r.cached_tokens is not None]
    prompt_tokens_total = sum(r.prompt_tokens for r in group if r.prompt_tokens)
    cached_tokens: int | None = None
    cache_hit_rate: float | None = None
    if reporting:
        # "or 0" keeps the sum a plain int for the type checker; reporting
        # holds no None, so it cannot mask a real count.
        cached_total = sum(r.cached_tokens or 0 for r in reporting)
        # Denominator is the reporting subset only: mixing in prompt tokens
        # from requests that reported nothing would understate the rate.
        prompt_tokens_reporting = sum(r.prompt_tokens for r in reporting if r.prompt_tokens)
        cached_tokens = cached_total
        if prompt_tokens_reporting > 0:
            cache_hit_rate = cached_total / prompt_tokens_reporting

    goodput: float | None = None
    goodput_each: dict[str, float] | None = None
    if slo:
        goodput, goodput_each = compute_goodput(group, slo)

    return [
        LevelRow(
            ctx=ctx,
            users=users,
            task=task_name,
            failed=group_fail,
            ttft=stats(ttfts),
            ttft_post=ttft_post,
            tps=stats(tpss, inverted=True),
            itl=itl_pcts,
            itl_mean_ms=merged.mean_ms() if merged.n else None,
            max_stall_ms=merged.max_gap_ms if merged.n else None,
            tpot=stats(tpots_ms) if tpots_ms else None,
            tpot_mean_ms=(sum(tpots_ms) / len(tpots_ms)) if tpots_ms else None,
            e2e=stats(e2e_ms) if e2e_ms else None,
            burst_guarded_frac=burst_frac,
            arrival=arrival,
            request_rate=request_rate,
            achieved_rate=achieved_rate,
            goodput=goodput,
            goodput_each=goodput_each,
            n_requests=len(group),
            prefill_tps=aggregate_prefill_tps(group, nominal_ctx=ctx),
            prefill_stable=prefill_is_stable(group),
            cached_tokens=cached_tokens,
            prompt_tokens_total=prompt_tokens_total,
            cache_hit_rate=cache_hit_rate,
        )
    ]


async def prewarm(
    model,
    tasks: list[Task],
    context_length: int,
    extra_body: dict | None,
    debug_stream: bool,
    profile: wp.Profile | None = None,
    seed: int | None = None,
) -> None:
    """Populate the server's prefix cache ahead of a concurrency sweep.

    Sends one warm-up request per task using the *fixed* shared prefix (no
    random nonce), so the prefix graph is resident before the users fire.
    Only helps when the subsequent requests share that exact prefix — i.e.
    when the run uses --no-nonce; for a profile with a shared prefix, the
    warm request is the profile's turn-0 shape (same shared prefix bytes).
    """
    print(f"Prewarming ctx={context_length} cache (one shared-prefix request per task)...")
    for task in tasks:
        if profile is not None:
            warm_rng = random.Random(0 if seed is None else seed)
            messages = wp.build_profile_messages(profile, 0, warm_rng)
        else:
            messages = [{"role": "user", "content": render_prompt(task, context_length, no_nonce=True)}]
        res = await stream_once(
            model,
            task,
            context_length,
            extra_body,
            debug_stream,
            messages=messages,
            no_nonce=True,
        )
        if res.success:
            print(f"  warm {task.name}: TTFT={res.ttft_s * 1000:.0f}ms, {res.tokens} tok")
        else:
            print(f"  warm {task.name} FAILED: {res.error}")


_print_lock = asyncio.Lock()
_CELL = 10


# ---------------------------------------------------------------------------
# Level rows — the parsed-back shape of one (ctx, users, task) row
# ---------------------------------------------------------------------------


@dataclass
class LevelRow:
    """One (ctx, users, task) summary row — table cells + the aggregates the
    artifacts and goodput computation are built from.

    ``ttft_post`` is None outside multiturn runs (or when no turns 2+ were
    measured); ``itl`` / ``tps`` are None only when a row is rendered as
    dashes (legacy compatibility) — in practice they are always set for
    successful groups.
    """

    ctx: int
    users: int
    task: str
    failed: int
    ttft: dict[str, float]
    ttft_post: dict[str, float] | None = None
    tps: dict[str, float] | None = None
    # MB-A aggregates (percentile dicts in ms; mean over requests):
    itl: dict[str, float] | None = None
    itl_mean_ms: float | None = None
    max_stall_ms: float | None = None
    tpot: dict[str, float] | None = None
    tpot_mean_ms: float | None = None
    # Wall-clock E2E (TTFT + generation), per successful request. Used by the
    # profile SLO gate for per-turn E2E bounds; rendered only for profile runs.
    e2e: dict[str, float] | None = None
    # share of the group's successful requests flagged by the burst guard —
    # their TPOT (and tokens/s) are approximations, excluded from goodput's
    # TPOT predicate
    burst_guarded_frac: float = 0.0
    # MB-B/MB-D level stamps (mirrored into every row so the parsed-back
    # artifact rows are self-describing):
    arrival: str = "closed"  # closed | open
    request_rate: float | None = None  # configured R (open-loop)
    achieved_rate: float | None = None  # measured req/s over the level window
    goodput: float | None = None  # fraction of successes meeting ALL SLOs
    goodput_each: dict[str, float] | None = None  # per-metric fraction
    n_requests: int = 0  # successes contributing to this row
    # MB-PREFILL: aggregate prefill tokens/second at this concurrency level
    # (n * S / max TTFT). None when no prompt length was measurable.
    prefill_tps: float | None = None
    # False when the level's max TTFT is straggler-dominated (P100/P50 above
    # the stability threshold), so prefill_tps understates the real rate.
    prefill_stable: bool = True
    # MB-CACHE: server-reported cache usage for the group.  ``cached_tokens``
    # is None when NO request in the group reported
    # ``usage.prompt_tokens_details.cached_tokens`` — the engine never filled
    # the field, so nothing was measured and the rate is None (a dash).  A
    # group whose field WAS reported but never hit carries 0 here, which is
    # the distinct CONFIG signal (prefix cache off, or the workload misses).
    # ``prompt_tokens_total`` stays the all-requests total; the rate's
    # denominator is only the requests that reported a cached count.
    cached_tokens: int | None = None
    prompt_tokens_total: int = 0
    cache_hit_rate: float | None = None

    def as_tuple(self) -> tuple[int, int, str, int, dict[str, float], dict[str, float] | None, dict[str, float] | None]:
        """Legacy 7-tuple view (print_table / format_table_markdown callers)."""
        return (self.ctx, self.users, self.task, self.failed, self.ttft, self.ttft_post, self.tps)


def _pct_header() -> str:
    return "".join(f"{p:>{_CELL}}" for p in PCTS)


def print_table(
    rows: list[LevelRow],
    *,
    file: TextIO | None = None,
    multiturn: bool = False,
    extended: bool = True,
    show_e2e: bool = False,
    show_rate: bool = False,
) -> None:
    """One row per (ctx, users, task): TTFT percentiles for turn 1 and for
    turns 2+ ('TTFT-post', the prefix-reuse turns) plus tokens/s percentiles,
    side by side under a single header, separated by vertical rules, with a
    dotted line whenever ctx or users changes.  A 'failed' column reports
    per-row request failures.  A None TTFT-post renders dashes (no turn 2+
    to aggregate, or not in multiturn mode).

    With ``extended`` (default) two more metric groups are appended: ITL
    P50/P95/P99/P100 (ms) and TPOT P50/P95/P99/P100 (ms), from the MB-A
    per-request gap histograms.  A trailing ``cache%`` column reports the
    group's cache hit rate (cached prompt tokens / prompt tokens), or ``-``
    when the engine reported no prompt tokens to divide by.
    """
    ttft_label = "TTFT turn1 (ms)" if multiturn else "TTFT (ms)"
    head_labels = [ttft_label]
    if multiturn:
        head_labels.append("TTFT-post (ms)")
    head_labels.append("tokens/s")
    if extended:
        head_labels += ["ITL (ms)", "TPOT (ms)"]
        if show_e2e:
            head_labels.append("E2E (ms)")
    # MB-CACHE: the cache column is a single number (not a percentile block),
    # appended after the last metric group so existing columns keep their
    # positions.
    rate_tail = f"    |    {'req/s':>8}" if show_rate else ""
    title_row = (
        f"{'':>8} {'':>6} {'':>10} {'':>6}    |    "
        + "    |    ".join(f"{lab:^{len(_pct_header())}}" for lab in head_labels)
        + f"    |    {'cache%':>8}"
        + rate_tail
    )
    pct_row = (
        f"{'ctx':>8} {'users':>6} {'task':>10} {'failed':>6}    |    "
        + "    |    ".join(_pct_header() for _ in head_labels)
        + f"    |    {'':>8}"
        + (f"    |    {'':>8}" if show_rate else "")
    )
    print(title_row, file=file)
    print(pct_row, file=file)
    sep = "-" * len(pct_row)
    print(sep, file=file)
    prev_key = None
    for row in rows:
        ctx, n_users, task, n_fail, ttft, ttft_post, tps = row.as_tuple()
        # Same group layout as the header: TTFT, [TTFT-post only in
        # multiturn], tokens/s, [ITL, TPOT when extended].
        blocks_src: list[dict[str, float] | None] = [ttft]
        if multiturn:
            blocks_src.append(ttft_post)
        blocks_src.append(tps)
        if extended:
            blocks_src += [row.itl, row.tpot]
            if show_e2e:
                blocks_src.append(row.e2e)
        key = (ctx, n_users)
        if prev_key is not None and key != prev_key:
            print(sep, file=file)
        prev_key = key
        blocks = []
        for s in blocks_src:
            if s is None:
                blocks.append("".join(f"{'-':>{_CELL}}" for _ in PCTS))
            else:
                blocks.append("".join(f"{s[p]:>{_CELL}.1f}" for p in PCTS))
        if row.cache_hit_rate is None:
            cache_cell = f"{'-':>8}"
        else:
            cache_cell = f"{row.cache_hit_rate * 100:.1f}%"
        rate_cell = ""
        if show_rate:
            rate_cell = "    |    " + (f"{row.achieved_rate:>8.2f}" if row.achieved_rate else f"{'-':>8}")
        line = (
            f"{ctx:>8} {n_users:>6} {task:>10} {n_fail:>6}    |    "
            + "    |    ".join(blocks)
            + f"    |    {cache_cell:>8}"
            + rate_cell
        )
        print(line, file=file)


def format_table_markdown(
    rows: list[LevelRow],
    *,
    multiturn: bool = False,
    extended: bool = True,
    show_e2e: bool = False,
    show_rate: bool = False,
) -> str:
    """The same data as print_table, as a GitHub-flavored Markdown table.

    This is what ``--output`` files contain (results_to_html.py parses the
    Markdown back).  COMPACT percentiles: one cell per metric group holding
    all four percentiles slash-joined (``706.8 / 706.8 / 706.8 / 706.8``),
    so the widest table is 10 columns and renders WITHOUT a horizontal
    scrollbar on GitHub (their renderer fixes table width to the page; a
    20+ column table clips the row header out of view).  A missing group
    renders as a single dash cell, which the parser reads back as None.
    ``extended`` adds the ITL and TPOT groups; results_to_html identifies
    groups by header name, so old wide files keep parsing and new compact
    files gain the columns.  The trailing ``cache hit %`` cell is the group's
    cache hit rate (cached prompt tokens / prompt tokens; MB-CACHE), a single
    number rather than a percentile block, ``-`` when unmeasurable.
    """
    ttft1 = "TTFT turn1" if multiturn else "TTFT"
    cols = ["ctx", "users", "task", "failed"]
    cols.append(f"{ttft1} P50/P95/P99/P100 (ms)")
    if multiturn:
        cols.append("TTFT-post P50/P95/P99/P100 (ms)")
    cols.append("tokens/s P50/P95/P99/P100")
    if extended:
        cols.append("ITL P50/P95/P99/P100 (ms)")
        cols.append("TPOT P50/P95/P99/P100 (ms)")
        if show_e2e:
            cols.append("E2E P50/P95/P99/P100 (ms)")
        # MB-PREFILL: single aggregate figure (n*S/max TTFT), not a percentile
        # group, so it reads as one cell rather than a slash-joined block.
        cols.append("prefill tok/s (agg)")
    cols.append("cache hit %")
    if show_rate:
        cols.append("req/s")
    out = [
        "| " + " | ".join(cols) + " |",
        "|" + "|".join([":---", ":---", ":---", ":---"] + ["---:"] * (len(cols) - 4)) + "|",
    ]
    for row in rows:
        _, _, _, _, ttft, ttft_post, tps = row.as_tuple()
        # Blocks must match the emitted header exactly: TTFT, [TTFT-post only
        # in multiturn], tokens/s, [ITL, TPOT when extended]. A None block
        # renders as one dash cell (parsed back as None).
        blocks: list[dict[str, float] | None] = [ttft]
        if multiturn:
            blocks.append(ttft_post)
        blocks.append(tps)
        if extended:
            blocks += [row.itl, row.tpot]
            if show_e2e:
                blocks.append(row.e2e)
        cells = [str(row.ctx), str(row.users), str(row.task), str(row.failed)]
        for block in blocks:
            if block is None:
                cells.append("-")
            else:
                cells.append(" / ".join(f"{block[p]:.1f}" for p in PCTS))
        if extended:
            # A straggler-dominated level renders as approximate: the number is
            # still the honest n*S/max-TTFT, but max TTFT was not representative.
            if not row.prefill_tps:
                cells.append("-")
            elif row.prefill_stable:
                cells.append(f"{row.prefill_tps:,.0f}")
            else:
                cells.append(f"~{row.prefill_tps:,.0f}")
        # MB-CACHE: None (no prompt tokens reported) renders as a dash; the
        # rate is a percent so 73.3 means 73.3% of prompt tokens came from
        # the server cache.
        if row.cache_hit_rate is None:
            cells.append("-")
        else:
            cells.append(f"{row.cache_hit_rate * 100:.1f}")
        if show_rate:
            cells.append(f"{row.achieved_rate:.2f}" if row.achieved_rate else "-")
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


def _cache_reuse_possible(args) -> bool:
    """True when this run's request construction ALLOWS prefix-cache reuse.

    The default sweep prepends a unique random nonce per request (see the
    module docstring), so nothing can be reused and a zero cache rate is the
    design, not a finding.  --no-nonce shares one fixed marker, and a
    multiturn sweep re-sends a growing conversation prefix, so both can
    legitimately produce hits.
    """
    profile = getattr(args, "resolved_profile", None)
    if profile is not None:
        return profile.cache == "on"
    return bool(getattr(args, "no_nonce", False) or getattr(args, "multiturn", False))


def _cache_note(rows: list[LevelRow], *, cache_possible: bool = True) -> str:
    """MB-CACHE: the one-line run-summary note for a run whose aggregate
    cache hit rate is EXACTLY 0.

    A measured zero (prompt tokens reported, none of them cached) is a CONFIG
    signal: the engine most likely does not have cache reporting enabled
    (vLLM needs ``--enable-cache-report``; the fleet enables it only on some
    catalog entries, and its absence is silent).  An UNMEASURABLE rate says
    nothing about the engine and must never borrow that wording: it has two
    shapes — no prompt tokens at all (silent, no note), and prompt tokens
    with NO cached-token count (a note, because a 0% column there would be a
    reporting artifact rather than a finding).

    ``cache_possible=False`` means the run was CONSTRUCTED so that no request
    can reuse a prefix — the default mode prepends a unique random nonce to
    every prompt precisely so no two requests share one.  A zero there is the
    design working, not a misconfigured engine, and saying otherwise sends
    operators chasing a flag that is already correct (cross-validation
    XV-DS-1: every default run against a reporting engine emitted the wrong
    note).  Those runs get the accurate note instead.
    """
    prompt_total = sum(r.prompt_tokens_total for r in rows)
    # Only rows whose engine actually reported a cached-token count can say
    # anything about caching.  A row that reported prompt tokens but no
    # cached_tokens is UNMEASURABLE: it must not borrow the "none were cached"
    # wording below, which asserts a measurement that never happened.
    reporting = [r for r in rows if r.cached_tokens is not None]
    if not reporting:
        # Nothing was measured.  Say so only when this run COULD have reused a
        # prefix — under the default per-request nonce the zero is the design,
        # and a missing measurement costs the operator nothing there.
        if prompt_total > 0 and cache_possible:
            return (
                "\nNOTE: cache hit rate is unmeasurable, not 0 — the engine reported "
                "prompt tokens but no cached-token count "
                "(usage.prompt_tokens_details.cached_tokens), so a 0% rate here would be "
                "a reporting artifact. Check the server's own cache metrics before "
                "concluding prefix caching is off."
            )
        return ""
    cached_total = sum(r.cached_tokens or 0 for r in reporting)
    if prompt_total > 0 and cached_total == 0:
        if not cache_possible:
            return (
                "\nNOTE: cache hit rate is 0 by construction — this run uses a unique "
                "per-request nonce, so no two requests share a prefix and prefix-cache "
                "reuse is impossible. Re-run with --no-nonce (optionally --warm) to "
                "measure cache reuse."
            )
        return (
            "\nNOTE: cache hit rate is exactly 0 across the run (prompt tokens were "
            "reported but none were cached) — the engine may not have cache reporting "
            "enabled (e.g. vLLM without --enable-cache-report)."
        )
    return ""


def write_results_file(
    path: str,
    rows: list[LevelRow],
    *,
    run_header: str,
    summary_head: str,
    summary_note: str,
    multiturn: bool = False,
    status: str,  # required: a completeness claim is never a default
    extended: bool = True,
    show_e2e: bool = False,
    show_rate: bool = False,
) -> None:
    """Atomically write the current results to ``path`` as a Markdown file.

    ``status`` is a REQUIRED keyword on purpose: this function cannot know
    whether the sweep is complete, so it must never pick that word itself (it
    used to default to "complete" — the exact shape of the bug the atom-derived
    Status line now prevents). Callers pass _completion_status /
    _progress_status, or an explicit failure/interrupt line, never a bare
    assertion that the run finished.

    Called after every completed sweep level and once more at the end (or when
    the run dies), so a benchmark that crashes, times out or is Ctrl-C'd
    mid-sweep still leaves every completed level on disk instead of only on
    stdout.  The layout matches the committed results/*.md files: H1 title,
    the run header as bullets, the per-mode explanation lines, a ``Status:``
    line, then the table as a GitHub-flavored Markdown table (parsed back by
    results_to_html.py, which globs ``*.md``).  The write goes through a
    ``.partial`` temp file + ``os.replace`` so a kill mid-write can never
    leave a truncated file behind; a leftover ``.partial`` file is ignored by
    results_to_html.py because its suffix never matches."""
    out_path = Path(path).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.name + ".partial")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(f"# {out_path.stem}\n\n")
        for ln in run_header.splitlines():
            if ln.strip():
                fh.write(f"- {ln.strip()}\n")
        fh.write("\n")
        for para in (summary_head, summary_note):
            for ln in para.splitlines():
                if ln.strip():
                    fh.write(ln.strip() + "\n\n")
        fh.write(f"Status: {status} (last updated {time.strftime('%Y-%m-%d %H:%M:%S')})\n\n")
        if rows:
            fh.write(
                format_table_markdown(
                    rows, multiturn=multiturn, extended=extended, show_e2e=show_e2e, show_rate=show_rate
                )
            )
        else:
            fh.write("(no levels completed yet)\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, out_path)


async def _run_level(
    model,
    tasks: list[Task],
    n_users: int,
    ctx: int,
    args: argparse.Namespace,
    rows: list[LevelRow],
    *,
    arrival: str = "closed",
    request_rate: float | None = None,
    achieved_rate: float | None = None,
    slo: list[tuple[str, str, float]] | None = None,
) -> bool:
    """Run one (ctx, users) level: concurrency of ``n_users``, each doing
    ``requests_per_user`` requests over the given ``tasks``, then append the
    per-task summary rows to ``rows``.

    ``arrival`` stamps every row with the level's arrival mode (MB-B:
    ``closed`` | ``open``); open-loop levels carry the configured
    ``request_rate`` and the measured ``achieved_rate``. When ``slo`` is
    given (MB-D), each row also carries its goodput fractions.

    Returns True when at least one (ctx, users, task) row was appended. A level
    where every request failed returns False and appends NOTHING: the caller
    must count that level's tests as still missing, never as completed — a
    silent skip here is exactly how a sweep ends up claiming
    "Status: complete" without the atoms to back it.
    """
    profile = getattr(args, "resolved_profile", None)
    mode_desc = (
        f"requests_per_user={args.requests_per_user}"
        if arrival == "closed"
        else f"rate={request_rate:.2f}/s duration={args.level_duration}s"
    )
    print(f"Running ctx={ctx} N={n_users} users ({mode_desc}, arrival={arrival})...")
    results: list[RequestResult]
    if arrival == "open":
        results, achieved_rate, _level_duration_s = await run_open_loop(
            model,
            tasks,
            rate=request_rate or 0.0,
            window_s=args.level_duration,
            context_length=ctx,
            extra_body=args.extra_body,
            debug_stream=args.debug_stream,
            no_nonce=args.no_nonce,
            quiet=args.quiet,
            burstiness=args.burstiness,
            seed=args.seed,
            n_users=n_users,
            call_timeout_s=600.0,
        )
    else:
        # Preserve the historical call shape for non-profile runs (tests
        # monkeypatch run_concurrency with that exact signature); profile runs
        # add the profile/seed kwargs.
        t_level = time.monotonic()
        if profile is not None:
            results = await run_concurrency(
                model,
                tasks,
                n_users,
                args.requests_per_user,
                ctx,
                args.extra_body,
                args.debug_stream,
                multiturn=args.multiturn,
                no_nonce=args.no_nonce,
                quiet=args.quiet,
                profile=profile,
                seed=args.seed,
            )
            elapsed = time.monotonic() - t_level
            if elapsed > 0:
                achieved_rate = len(results) / elapsed
        else:
            results = await run_concurrency(
                model,
                tasks,
                n_users,
                args.requests_per_user,
                ctx,
                args.extra_body,
                args.debug_stream,
                multiturn=args.multiturn,
                no_nonce=args.no_nonce,
                quiet=args.quiet,
            )
    successes = [r for r in results if r.success]
    failures = len(results) - len(successes)
    if not successes:
        print(f"  all {len(results)} requests failed — skipping level.")
        print(f"  first error: {results[0].error if results else 'n/a'}")
        return False
    level_rows: list[LevelRow] = []
    for task in tasks:
        group = [r for r in successes if r.task == task.name]
        if not group:
            continue
        group_fail = sum(1 for r in results if r.task == task.name and not r.success)
        level_rows.extend(
            build_level_rows(
                ctx,
                n_users,
                task.name,
                group,
                group_fail,
                multiturn=args.multiturn,
                slo=slo,
                arrival=arrival,
                request_rate=request_rate,
                achieved_rate=achieved_rate,
            )
        )
    if failures:
        print(f"  {failures}/{len(results)} requests failed (excluded from stats)")
    if level_rows:
        print(f"\n--- preview ctx={ctx} users={n_users} ---")
        print_table(level_rows, multiturn=args.multiturn, show_e2e=profile is not None, show_rate=profile is not None)
        if slo:
            for r in level_rows:
                print(f"  goodput[{r.task}] = {goodput_cell(r)}")
        print()
    rows.extend(level_rows)
    return bool(level_rows)


def validate_args(args: argparse.Namespace) -> None:
    """Cross-flag validation for the arrival/goodput flags. Runs in main()
    BEFORE any traffic is sent, so a contradiction exits immediately."""
    # 'poisson' is an accepted alias for the open-loop mode (Poisson arrivals
    # are open-loop at burstiness=inf); the canonical value is 'open'.
    if args.arrival_mode == "poisson":
        args.arrival_mode = "open"
    profile = getattr(args, "resolved_profile", None)
    if profile is not None:
        args.multiturn = profile.turns > 1
        args.no_nonce = profile.cache == "on"
        if args.arrival_mode == "open":
            raise SystemExit(
                "--profile is closed-loop only: a tool gap/turn needs one user's previous response "
                "(open-loop arrivals are independent one-shot requests). Use --arrival_mode closed."
            )
        if args.separate_tasks:
            # Harmless (one task per pass) but meaningless; keep it legal.
            pass
    if args.requests_per_user < 1:
        raise SystemExit("--requests_per_user must be >= 1")
    open_loop = args.arrival_mode == "open"
    if open_loop:
        if not args.request_rate or args.request_rate <= 0:
            raise SystemExit("--arrival_mode open requires a positive --request_rate (req/s).")
        if args.level_duration <= 0:
            raise SystemExit("--level_duration must be > 0 seconds.")
        if args.burstiness <= 0:
            raise SystemExit("--burstiness must be > 0 (or inf for Poisson).")
        if args.multiturn:
            # Contradiction guard: multiturn needs per-user sequential history
            # (a request's input depends on the previous one), which open-loop
            # arrivals contradict — force closed-loop.
            raise SystemExit(
                "--multiturn is closed-loop only: each user's turn needs the previous "
                "turn's reply, which scheduled (open-loop) arrivals contradict. "
                "Drop --multiturn or use --arrival_mode closed."
            )
    else:
        if args.request_rate is not None:
            raise SystemExit("--request_rate applies only with --arrival_mode open.")
        if args.burstiness is not math.inf:
            raise SystemExit("--burstiness applies only with --arrival_mode open.")


_PROFILE_HEADER_RE = re.compile(r"^- PROFILE:\s+profile=(\S+)", re.MULTILINE)


def load_baseline(path: str) -> tuple[str, list[LevelRow]]:
    """Load a previous profile artifact for --baseline regression gating.

    Refuses a non-profile artifact, an unreadable/empty file, and a profile
    that does not match the current run's profile (different shapes are not
    comparable).  A baseline row missing from the current run is ignored; a
    current row missing from the baseline fails the gate.
    """
    p = Path(path).expanduser()
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"--baseline: cannot read {path!r}: {exc}") from None
    m = _PROFILE_HEADER_RE.search(text)
    if not m:
        raise SystemExit(
            f"--baseline: {path!r} is not a profile artifact (no '- PROFILE: profile=...' header); "
            "record a baseline with the same --profile first."
        )
    rows = _resume_seed_rows(text)
    if not rows:
        raise SystemExit(f"--baseline: no measurement rows could be read from {path!r}.")
    return m.group(1), rows


def evaluate_regression(
    rows: list[LevelRow],
    baseline_rows: list[LevelRow],
    profile: wp.Profile,
    regression_pct: float,
) -> list[str]:
    """Compare matched (ctx, users, task) rows to a baseline.

    SLO metrics are upper bounds (a higher value is worse); tokens/s P50 is a
    lower bound (a lower value is worse).  Failures are monotonic: more failed
    requests than baseline fails.  Unmeasurable metrics on either side fail:
    a comparison that cannot be made is not a pass.
    """
    base_by = {(r.ctx, r.users, r.task): r for r in baseline_rows}
    reasons: list[str] = []
    limit_up = 1.0 + regression_pct / 100.0
    limit_down = 1.0 - regression_pct / 100.0
    for row in rows:
        key = (row.ctx, row.users, row.task)
        label = f"ctx={row.ctx} users={row.users} {row.task}"
        base = base_by.get(key)
        if base is None:
            reasons.append(f"{label}: no baseline row (record the baseline for this roster)")
            continue
        if row.failed > base.failed:
            reasons.append(f"{label}: failed requests {base.failed} -> {row.failed}")
        if profile.name == "probe":
            # The ingress probe's metric is achieved req/s (not tokens/s): the
            # direct arm recorded as --baseline makes --regression-pct 10 the
            # paper's "public URL >= 90% of direct req/s" gate.
            cur_rate = row.achieved_rate
            old_rate = base.achieved_rate
            if cur_rate is None or old_rate is None:
                reasons.append(f"{label}: req/s unmeasurable for regression check (current/baseline)")
            elif old_rate > 0 and cur_rate < old_rate * limit_down:
                reasons.append(
                    f"{label}: req/s regressed {old_rate:.2f} -> {cur_rate:.2f} "
                    f"({(cur_rate / old_rate - 1.0) * 100:.1f}%, > {regression_pct:g}%)"
                )
            continue
        for rule in profile.slo:
            cur = wp.level_row_metric(row, rule.metric)
            old = wp.level_row_metric(base, rule.metric)
            if cur is None or old is None:
                reasons.append(f"{label}: {rule.metric} unmeasurable for regression check (current/baseline)")
                continue
            if old > 0 and cur > old * limit_up:
                reasons.append(
                    f"{label}: {rule.metric} regressed {old:.1f}ms -> {cur:.1f}ms "
                    f"(+{(cur / old - 1.0) * 100:.1f}%, > {regression_pct:g}%)"
                )
        cur_tps = row.tps.get("P50") if isinstance(row.tps, dict) else None
        old_tps = base.tps.get("P50") if isinstance(base.tps, dict) else None
        if cur_tps is None or old_tps is None:
            reasons.append(f"{label}: tokens/s P50 unmeasurable for regression check (current/baseline)")
        elif old_tps > 0 and cur_tps < old_tps * limit_down:
            reasons.append(
                f"{label}: tokens/s P50 regressed {old_tps:.1f} -> {cur_tps:.1f} "
                f"({(cur_tps / old_tps - 1.0) * 100:.1f}%, > {regression_pct:g}%)"
            )
    return reasons


def evaluate_qa_gate(
    rows: list[LevelRow],
    expected: list[tuple[int, int, str]],
    profile: wp.Profile,
    *,
    baseline_rows: list[LevelRow] | None = None,
    regression_pct: float = 10.0,
) -> tuple[bool, list[str]]:
    """QA smoke gate: every expected test present, zero failed requests, every
    profile SLO percentile met, and — when a baseline is given — no matched
    row regressed beyond the tolerance.  The atom-derived Status line still
    reports completeness only; the gate is a separate verdict."""
    reasons: list[str] = []
    missing = _missing_tests(expected, _rows_tests(rows))
    if missing:
        reasons.append(f"missing tests: {_tests_desc(missing)}")
    _slo_ok, slo_failures = wp.evaluate_slo(rows, profile)
    reasons.extend(slo_failures)
    if baseline_rows is not None:
        reasons.extend(evaluate_regression(rows, baseline_rows, profile, regression_pct))
    return (not reasons, reasons)


async def main() -> None:
    args = parse_args()
    validate_args(args)
    profile = args.resolved_profile
    baseline_rows: list[LevelRow] | None = None
    baseline_name: str | None = None
    if args.baseline:
        baseline_name, baseline_rows = load_baseline(args.baseline)
        if profile is None or baseline_name != profile.name:
            raise SystemExit(
                f"--baseline: {args.baseline!r} is a {baseline_name!r} profile artifact; "
                f"the current run is {profile.name if profile else 'not a profile'!r}. "
                "Baselines are only comparable within the same profile."
            )
    open_loop = args.arrival_mode == "open"
    slo = parse_goodput_spec(args.goodput) if args.goodput else None
    ctx_levels, user_levels = _parse_sweep_levels(args)

    tasks = resolve_tasks(args)
    # The atom set this run's flags ask for: the ONLY thing a
    # "Status: complete" line may ever be derived from.
    expected = _expected_tests(args)
    total_tests = len(expected)
    model = build_model(args)
    # Warn when the requested concurrency exceeds the client connection pool:
    # excess requests queue INSIDE the measured TTFT window, so the top level
    # silently measures "pool_max concurrent streams + queueing" instead of N.
    try:
        from model_benchmarker.utils.pcai_model_classes import model_pool_max_connections

        pool_max = model_pool_max_connections()
        if not open_loop and max(user_levels) > pool_max:
            print(
                f"WARNING: max --number_users ({max(user_levels)}) exceeds the httpx2 "
                f"connection-pool limit ({pool_max}; MODEL_POOL_MAX_CONNECTIONS). Requests "
                "beyond the limit queue client-side and inflate measured TTFT — raise the "
                "env var to at least your max concurrency."
            )
        if open_loop:
            in_flight = min(args.request_rate * 600.0, float(pool_max))
            print(
                f"Open-loop: in-flight cap ≈ {in_flight:.0f} = min(request_rate × read-timeout, "
                f"pool {pool_max}). Arrivals beyond the cap queue client-side and pollute the "
                "arrival process — keep request_rate × timeout under the pool."
            )
    except ImportError:
        pass
    extra_body = build_extra_body(args)
    args.extra_body = extra_body
    # The run banner is built once: printed to stdout AND embedded in every
    # --output rewrite, so an interrupted run's file still records which
    # model/modes produced the numbers in it.
    task_desc = ", ".join(f"{t.name}(max_tokens={t.max_tokens})" for t in tasks)
    header_lines = [
        (
            f"Model: {model.__class__.__name__} name={model.model_name!r} "
            f"usage={model.model_usage} tasks=[{task_desc}] "
            + (
                f"request_rate={args.request_rate} req/s level_duration={args.level_duration}s "
                if open_loop
                else f"requests_per_user={args.requests_per_user} "
            )
            + f"context_lengths={ctx_levels}"
        )
    ]
    if profile is not None:
        # The shape, cache arm, tool-gap distribution and SLO table are the
        # experiment identity: stamp them before any numbers.
        header_lines.append(f"PROFILE: {wp.shape_summary(profile)}")
        header_lines.append(
            "PROFILE NOTE: ISL is a nominal padding target (chars/token="
            f"{profile.chars_per_token:g}); server-reported prompt_tokens remains authoritative. "
            "The tool gap is a synthetic client-side wait, outside TTFT/ITL/TPOT/E2E; "
            "synthetic tool-result text is filler, not a real tool/MCP/RAG call."
        )
    if args.baseline:
        header_lines.append(
            f"BASELINE: {args.baseline} (profile={baseline_name}; regression tolerance={args.regression_pct:g}%)"
        )
    # MB-B: the arrival mode is stamped as its own MODE line (the filename
    # carries the matching _ol token for open-loop runs; closed-loop files
    # stay unmarked for backward compatibility).
    if open_loop:
        b_desc = "inf" if args.burstiness == math.inf else f"{args.burstiness:g}"
        header_lines.append(
            f"MODE: arrival=open — requests issued on a schedule at {args.request_rate} req/s "
            f"(burstiness {b_desc}), levels are {args.level_duration}s arrival windows; "
            "TTFT includes server-side queueing by design. NOT comparable to closed-loop runs."
        )
    else:
        header_lines.append("MODE: arrival=closed")
    if args.multiturn and profile is not None:
        header_lines.append(
            f"MODE: multiturn — each user runs {args.requests_per_user} turns of the "
            f"{profile.name} profile shape (shared prefix reused across turns; client-side tool gap "
            "between turns; server prefix/KV cache engages)."
        )
    elif args.multiturn:
        header_lines.append(
            f"MODE: multiturn — each user runs {args.requests_per_user} turns of one "
            "conversation (shared prefix reused across turns; server prefix/KV cache engages)."
        )
    if args.no_nonce and profile is not None:
        header_lines.append(
            f"MODE: no-nonce — profile cache arm is ON: the leading {profile.shared_prefix_tokens} "
            "tokens are identical across users/turns (server prefix cache can reuse them); "
            "the fresh suffix stays per-request unique."
        )
    elif args.no_nonce:
        header_lines.append(
            "MODE: no-nonce — every request uses a fixed shared prefix (server prefix cache reuse enabled)."
        )
    if args.prewarm:
        header_lines.append(
            "MODE: prewarm — one shared-prefix warm-up request per (ctx, task) before each sweep "
            "(prefix graph populated ahead of the users)."
        )
    if extra_body:
        header_lines.append(f"extra_body: {extra_body}")
    if slo:
        # MB-D: stamp the SLO thresholds alongside the mode — a goodput
        # number without its thresholds is meaningless.
        header_lines.append(
            "GOODPUT SLOs: "
            + ", ".join(f"{m}<={t:g}ms" for m, _op, t in slo)
            + " — goodput = fraction of successful requests meeting ALL SLOs; failed "
            "requests are not goodput (counted separately); burst-guarded requests "
            "(approximate TPOT) are excluded from TPOT predicates, counted for TTFT."
        )
    header_lines.append(
        "tokens/s = completion_tokens / time-from-first-token-to-stream-end "
        "(TTFT excluded); completion_tokens from stream usage, else counted "
        "content chunks. ITL/TPOT (ms) come from per-request gap histograms; "
        "TPOT = (stream_end − first_token)/(tokens−1); burst-guarded requests "
        "(single-burst responses) are flagged, their TPOT is approximate."
    )
    if profile is not None or ((args.resume or args.resume_from) and not args.resume_force):
        # stamp the run-shape fingerprint + url into every rewrite of the
        # artifact so a LATER resume of THIS file re-validates the same way.
        # Profile artifacts always carry it: shape/gap/cache/seed differences
        # must never silently mix on resume.
        header_lines.append(f"URL: {args.url}")
        header_lines.append(f"Resume fingerprint: {_resume_config_fingerprint(args)}")
    header_lines.append("")
    for line in header_lines:
        print(line)
    run_header = "\n".join(header_lines) + "\n"

    rows: list[LevelRow] = []
    if profile is not None:
        summary_head = (
            f"\nPer-level latency / throughput (workload profile {profile.name}: "
            f"ISL={profile.isl_tokens} OSL={profile.osl_tokens} turns={profile.turns} "
            f"cache={profile.cache} gap={profile.gap.describe() if profile.gap else 'none'}):"
        )
    elif open_loop:
        summary_head = (
            f"\nPer-level latency / throughput (open-loop arrivals at {args.request_rate} req/s, "
            f"{args.level_duration}s windows; TTFT includes server queueing by design):"
        )
    elif args.multiturn:
        summary_head = "\nPer-level latency / throughput (multiturn: shared prefix reused across each user's turns):"
    elif args.no_nonce:
        summary_head = (
            "\nPer-level latency / throughput (no-nonce: all requests share one fixed prefix, "
            "server prefix cache can reuse):"
        )
    else:
        summary_head = "\nPer-level latency / throughput (unique-nonce requests, no cache reuse):"
    summary_note = "TTFT (ms): P50/P95/P99/P100 ascending;  tokens/s: higher is better so percentiles are inverted (P100 = slowest)."
    if args.multiturn:
        summary_note += (
            "\nTTFT turn1 = first request (full prefill);  TTFT-post = turns 2+ "
            "(shared prefix reused — shows prefix-cache benefit)."
        )
    summary_note += (
        "\nITL (ms) = inter-token gaps (log-spaced histogram); TPOT (ms) = per-request "
        "mean token interval = (stream_end − first_token)/(tokens−1); burst-guarded "
        "requests' TPOT is approximate and excluded from the TPOT percentiles."
    )
    if profile is not None:
        summary_note += (
            "\nE2E (ms) = full server-side request wall-clock (TTFT + generation), per request; "
            "the client-side tool gap is excluded and is not part of any per-request SLO."
        )

    def update_output(new_status: str) -> None:
        """Rewrite --output with every level completed so far (no-op without
        --output).  Runs after each level and once more in the finally block
        below, so a run that dies mid-sweep still leaves its partial table on
        disk.  A failed write warns instead of killing the sweep."""
        if not args.output:
            return
        try:
            write_results_file(
                args.output,
                rows,
                run_header=run_header,
                summary_head=summary_head,
                summary_note=summary_note,
                multiturn=args.multiturn,
                show_e2e=profile is not None,
                show_rate=profile is not None,
                status=new_status,
            )
        except OSError as exc:
            print(f"Warning: could not write intermediate table to {args.output}: {exc}")

    # MB-E resume: parse the source artifact's atoms BEFORE the sweep; tests
    # already present are skipped (unless --resume-force). Two entry forms:
    # --resume (source = the --output file, in-place continue) and
    # --resume-from FILE (source = FILE; the webapp emits ONLY this form).
    # The gate must accept BOTH — gate-checking args.resume alone made the
    # entire webapp resume flow dead code (found by adversarial review).
    resume_state: dict[tuple, set[str]] = {}
    resumed_skipped = 0
    resume_active = bool((args.resume or args.resume_from) and not args.resume_force)
    if resume_active and (args.output or args.resume_from):
        resume_src = args.resume_from or args.output
        resume_text = Path(resume_src).read_text(encoding="utf-8")
        resume_state = _resume_check(args, resume_src)
        rows = _resume_seed_rows(resume_text)  # the file's measurements join rows up front
        skipped_desc = ", ".join(f"ctx={c} N={u}: {sorted(ts)}" for (c, u), ts in sorted(resume_state.items()))
        print(f"RESUME: skipping completed tests from {resume_src}: {skipped_desc}")

    completed_passes = 0
    # status stays empty on the happy path: the finally block derives the
    # Status line from the atoms actually in `rows`, so a claim can never
    # outrun a measurement (a level whose requests all failed appends nothing).
    status = ""
    gate_failed = False
    gate_line = ""
    try:
        for ctx in ctx_levels:
            if args.prewarm:
                if profile is not None:
                    await prewarm(
                        model,
                        tasks,
                        ctx,
                        args.extra_body,
                        args.debug_stream,
                        profile=profile,
                        seed=args.seed,
                    )
                else:
                    await prewarm(model, tasks, ctx, args.extra_body, args.debug_stream)
                print()
            for n_users in user_levels:
                if args.separate_tasks:
                    # One dedicated (ctx, users, task) pass per task: all N users
                    # run their turns on just this task back-to-back, so each task
                    # gets a clean turn-1 (prefill) vs turns 2+ (prefix reuse) split.
                    for task in tasks:
                        done = resume_state.get((ctx, n_users), set())
                        if task.name in done:
                            resumed_skipped += 1
                            print(
                                f"RESUME: skip ctx={ctx} N={n_users} {task.name} "
                                "(already in --output; --resume-force to re-run)"
                            )
                            continue
                        produced = await _run_level(
                            model,
                            [task],
                            n_users,
                            ctx,
                            args,
                            rows,
                            arrival="open" if open_loop else "closed",
                            request_rate=args.request_rate if open_loop else None,
                            slo=slo,
                        )
                        completed_passes += 1
                        if not produced:
                            print(
                                f"  WARNING: ctx={ctx} N={n_users} {task.name} produced NO measurements — "
                                "it stays missing from the results file."
                            )
                        update_output(_progress_status(expected, _rows_tests(rows)))
                else:
                    done = resume_state.get((ctx, n_users), set())
                    skipped = [t.name for t in tasks if t.name in done]
                    live_tasks = [t for t in tasks if t.name not in done]
                    if skipped and not live_tasks:
                        resumed_skipped += 1
                        print(
                            f"RESUME: skip ctx={ctx} N={n_users} ({', '.join(skipped)} "
                            "already in --output; --resume-force to re-run)"
                        )
                        continue
                    if skipped:
                        print(
                            f"RESUME: ctx={ctx} N={n_users} re-running only "
                            f"{', '.join(t.name for t in live_tasks)} ({', '.join(skipped)} already done)"
                        )
                    if not live_tasks:
                        continue
                    produced = await _run_level(
                        model,
                        live_tasks,
                        n_users,
                        ctx,
                        args,
                        rows,
                        arrival="open" if open_loop else "closed",
                        request_rate=args.request_rate if open_loop else None,
                        slo=slo,
                    )
                    completed_passes += 1
                    if not produced:
                        print(
                            f"  WARNING: ctx={ctx} N={n_users} "
                            f"{', '.join(t.name for t in live_tasks)} produced NO measurements — "
                            "those tests stay missing from the results file."
                        )
                    update_output(_progress_status(expected, _rows_tests(rows)))

        if not rows:
            # Nothing was measured AND nothing could be re-read from the resume
            # source: an empty table would claim a sweep that never ran.
            if resumed_skipped and not args.resume_force:
                raise SystemExit(
                    f"RESUME: {resumed_skipped} test(s) came from the resume source but none of its rows "
                    "could be re-read (no percentile blocks) — refusing to write an empty report."
                )
            raise SystemExit("No successful requests; nothing to report.")

        # The verdict is derived from the atoms, never assumed: this is the line
        # that a later --resume reads to decide whether anything is left to do.
        present = _rows_tests(rows)
        status = _completion_status(expected, present)
        if resumed_skipped and not completed_passes:
            print(f"RESUME: nothing to run — the resume source already holds all {total_tests} requested tests.")
        if _missing_tests(expected, present):
            print(f"\nWARNING: {status}")
            print(
                "  Missing tests were not measured (those levels errored out, or the roster"
                " grew since the resume source was written). Re-run with --resume /"
                " --resume-from to measure ONLY the missing ones, or --resume-force for all."
            )

        print(summary_head)
        print(summary_note)
        print_table(rows, multiturn=args.multiturn, show_e2e=profile is not None, show_rate=profile is not None)
        # MB-CACHE: a measured zero hit rate is a config signal, not a perf
        # result — say so next to the table it belongs to.
        cache_note = _cache_note(rows, cache_possible=_cache_reuse_possible(args))
        if cache_note:
            print(cache_note)
        if slo:
            print_goodput_table(rows)
            best = max_goodput_level(rows, min_goodput=0.9)
            if best is not None and best.goodput is not None:
                print(
                    f"Max goodput-satisfying load (goodput ≥ 90%): ctx={best.ctx} users={best.users} "
                    f"task={best.task} (goodput {best.goodput * 100:.0f}%)"
                )
            else:
                print("Max goodput-satisfying load: no level reached goodput ≥ 90%.")
        if args.slo_gate and profile is not None:
            gate_ok, gate_reasons = evaluate_qa_gate(
                rows,
                expected,
                profile,
                baseline_rows=baseline_rows,
                regression_pct=args.regression_pct,
            )
            gate_line = "QA GATE: " + ("PASS" if gate_ok else "FAIL")
            if gate_reasons:
                gate_line += " — " + "; ".join(gate_reasons)
            print(gate_line)
            gate_failed = not gate_ok
    except KeyboardInterrupt:
        present = _rows_tests(rows)
        status = (
            f"INTERRUPTED (KeyboardInterrupt) after "
            f"{len(expected) - len(_missing_tests(expected, present))}/{total_tests} tests"
            f"{_missing_suffix(expected, present)}; table below is partial"
        )
        raise
    except SystemExit:
        status = "failed — no successful requests"
        raise
    except Exception as exc:
        present = _rows_tests(rows)
        status = (
            f"CRASHED ({type(exc).__name__}) after "
            f"{len(expected) - len(_missing_tests(expected, present))}/{total_tests} tests"
            f"{_missing_suffix(expected, present)}; table below is partial"
        )
        raise
    finally:
        if args.output:
            # MB-CACHE: stamp the zero-cache note into the FINAL artifact as
            # well (summary_note is what write_results_file embeds), so the
            # persistent record carries the config signal even when the run
            # died mid-sweep.
            note = _cache_note(rows, cache_possible=_cache_reuse_possible(args))
            if note and note not in summary_note:
                summary_note += note
            if gate_line and gate_line not in summary_note:
                summary_note += "\n" + gate_line
            final_status = status or _completion_status(expected, _rows_tests(rows))
            update_output(final_status)
            print(f"Table written to {args.output} (status: {final_status})")
    if gate_failed:
        # Exit non-zero AFTER the artifact is written and the gate verdict is
        # stamped; the Status: line stays an atom-completeness claim, not a
        # gate verdict.
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())


def cli_main() -> None:
    """Sync console-script entry point (``benchmark-chat`` in pyproject.toml).

    ``main()`` is async; setuptools entry points need a plain callable.
    """
    asyncio.run(main())
