"""Per-model fallback chains (router extras, review §4a).

A virtual model can carry an ADMIN-CURATED fallback chain, independent of
the profile `model_order` cascade: when a request's model cannot serve —
every endpoint cooling/absent (`pool.pick()==None`) or an upstream
transport failure / 5xx after its breaker report — the chain is walked
instead of the request ending answerless.

The chain is not the ONLY runtime failover source: for ALIAS requests
(`auto`) the routes layer appends the profile ordering's tail — see
`routes_proxy._relay_fallback_tail` — as the FINAL segment of the walk, so
an alias whose admitted model cannot serve keeps cascading even when no
chain was curated. The per-model chain stays FIRST (an explicit per-model
sign-off outranks the ordering), and both segments share the one
`model_fallback_max` bound. `chain_for` itself stays a per-model read
(TTL-cached in-process, see the cache note below); the tail is composed by
the caller.

Design contract (mirrors cascade.py's discipline):
- PINNED requests keep their failover chain, too — a pin says "serve THIS
  model", and this module only engages when THAT model demonstrably cannot
  (no healthy endpoint / upstream 5xx). It never overrides a model that
  answered.
- The chain is a PREFERENCE list, never a policy bypass. Every candidate
  is re-gated at WALK time by the caller (registered + key-allowed +
  healthy chat pool + `check_budgets` headroom) — a candidate that is
  itself exhausted or forbidden is skipped, not served. `chain_for` is a
  DB read with an in-process TTL cache; the gates live in the routes layer
  where KeyRecord and the router snapshot are already in hand (same split
  as cascade.resolve_cascade vs routes_proxy._admit_with_failover).
- Bounded: the walk tries at most `settings.model_fallback_max` candidates
  (default 2) after the primary. 0 = chains are never walked (kill switch).
- Ledger authoritative: each ATTEMPT settles under its ACTUAL model — the
  same per-candidate rule the MCP failover applies (routes_mcp) and the
  relay's per-iteration settle applies. The response's X-PCAI-Fallback
  header reports the chain hop.
"""

from __future__ import annotations

import time

from ..config import settings
from ..db import db

# Per-model TTL cache: model name -> (monotonic expiry, chain).
# `_cache_db` remembers WHICH db handle produced each entry, compared by
# IDENTITY: tests (and any embedder) swap `model_fallbacks.db` for a fake, and
# a cache keyed on the model name alone would serve one handle's chain for
# another's read (cross-test leakage, or a stale fake after the real pool is
# restored). In production `db` is the process-wide Database singleton, so
# this is a constant-time hit. The cached list is UNCAPPED and deduped; the
# caller's `model_fallback_max` cap is applied at return time so a live max
# change takes effect immediately without waiting for the TTL.
_cache: dict[str, tuple[float, list[str]]] = {}
_cache_db: dict[str, object] = {}


def invalidate_cache(model_name: str | None = None) -> None:
    """Drop cached chain(s) for THIS process.

    `None` clears every model (use when a write can touch several chains);
    a model name clears just that entry. REPLICA BEHAVIOR: the cache is
    per-process, so the admin PUT that calls this only invalidates the
    gateway pod that served the write — other pods keep their cached chain
    until its TTL (`settings.model_fallback_cache_ttl_s`, default 30 s)
    expires. That is the documented convergence bound for the TTL choice.
    """
    if model_name is None:
        _cache.clear()
        _cache_db.clear()
    else:
        _cache.pop(model_name, None)
        _cache_db.pop(model_name, None)


async def chain_for(model_name: str) -> list[str]:
    """The model's fallback names, rank-ordered, deduped (best-effort read).

    Served from a per-model monotonic TTL cache when fresh (EMPTY chains are
    cached too — "no chain configured" is the common case and is exactly the
    read worth skipping). Every call returns a FRESH list copy: callers
    extend the chain (routes_proxy appends the ordering tail), so a shared
    cached list would corrupt later hits.

    A DB fault degrades to an EMPTY chain — the fallback feature must never
    turn a registry hiccup into a request failure (the primary's own error
    handling is already in flight when this runs). A fault is NEVER cached:
    the next request retries the read.
    """
    cap = max(0, settings.model_fallback_max)
    if cap <= 0:
        return []
    ttl = float(settings.model_fallback_cache_ttl_s)
    handle = db
    now = time.monotonic()
    if ttl > 0:
        entry = _cache.get(model_name)
        if entry is not None and entry[0] > now:
            # An entry written by chain_for carries its db handle; one seeded
            # directly (no _cache_db marker) is trusted as-is.
            cached_handle = _cache_db.get(model_name)
            if cached_handle is None or cached_handle is handle:
                return list(entry[1][:cap])
    try:
        rows = await handle.fetch(
            """
            SELECT fallback_model FROM model_fallbacks
            WHERE model_name = $1
            ORDER BY rank ASC, fallback_model ASC
            """,
            model_name,
        )
    except Exception:
        return []
    out: list[str] = []
    for r in rows:
        name = str(r["fallback_model"])
        if name and name != model_name and name not in out:
            out.append(name)
    if ttl > 0:
        _cache[model_name] = (time.monotonic() + ttl, out)
        _cache_db[model_name] = handle
    return list(out[:cap])
