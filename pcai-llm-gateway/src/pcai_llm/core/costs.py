"""Per-model USD pricing (admin-configured), applied at settle time.

Prices are USD per 1M tokens (the industry convention) for input / output /
cached. The cost of a request is computed AND STORED on its ledger row at
request time — repricing later must not silently rewrite history. Cache:
in-memory, refreshed on boot and on every admin write (the table is tiny).

P10 units: a model_costs row may name a non-token unit (second, char, ...)
and the matching rows then price over billable_units via compute_units at
input_per_m as the per-1M-UNIT rate. See UNITS below for which units current
routes actually emit — the vocabulary is wider than the route surface.
"""

from __future__ import annotations

import asyncio
import decimal
import logging
import math
import time
from collections.abc import Callable, Iterable
from decimal import Decimal
from typing import Any

from ..config import settings
from ..db import db

log = logging.getLogger(__name__)

# `Any` (not float) for the unit column — P10 widened the row shape; the
# token rates stay float/numeric at the call sites that price with them.
_cache: dict[str, dict[str, Any]] = {}
# NEGATIVE INFINITY, not 0.0: time.monotonic() is uptime-based, so on a host
# whose uptime is below the TTL the comparison "monotonic() - 0.0 > 60" is
# FALSE at startup and the cache never loads -- every request then bills as
# UNPRICED until the host crosses 60s of uptime.
_loaded_at = float("-inf")
_TTL = 60.0


# One refresh at a time. Without it, every concurrent routing decision that
# lands during a 60s TTL expiry fires its own full-table SELECT -- a thundering
# herd on the pool that the routing path (bounded at 2500ms) cannot afford.
_load_lock = asyncio.Lock()


async def _load() -> dict[str, dict[str, Any]]:
    global _cache, _loaded_at
    if time.monotonic() - _loaded_at > _TTL:
        async with _load_lock:
            # Re-check under the lock: the winner has already refreshed.
            if time.monotonic() - _loaded_at > _TTL:
                # `unit` (P10) rides along for compute_units/unit_mismatches;
                # compute() ignores it, so the token path stays byte-identical.
                rows = await db.fetch(
                    "SELECT model_name, input_per_m, output_per_m, cached_per_m, unit FROM model_costs"
                )
                _cache = {r["model_name"]: dict(r) for r in rows}
                _loaded_at = time.monotonic()
    return _cache


async def invalidate() -> None:
    # BOTH tables: an admin write to either surface must take effect on the
    # next request, not after the TTL (a price edit and a default-rate edit are
    # the same operator action from the console's point of view).
    global _loaded_at, _defaults_loaded_at
    _loaded_at = float("-inf")
    _defaults_loaded_at = float("-inf")


# --- unpriced-model fallback rate (cost_fallback_per_m) --------------------
# An unpriced model used to be FREE against every USD budget, forever: compute()
# returns None, the ledger stores cost_usd NULL, and the budget SUM ignores
# NULL — so a tenant holding only a USD budget could burn unbounded GPU time on
# any newly registered model (audit 2026-11-10 §7). The knob is OFF by default
# (0.0 = keep the honest "unknown price" NULL); an operator turns it on to make
# the USD gate bound spend on models nobody has priced yet. ONE rate applied to
# every token the row billed — cached included: the fallback has no cached
# tier, and assuming a cache discount it cannot know would under-price exactly
# the traffic a spend gate exists to bound.
# Read through getattr so this module keeps working on a deployment whose
# Settings predates the field (default 0.0 = feature off).
_FALLBACK_KNOB = "cost_fallback_per_m"


def fallback_rate() -> Decimal | None:
    """The configured fallback USD/1M rate, or None when the knob is off/junk.

    None (not 0.0) is the "no fallback" signal: a non-finite or negative knob
    must never price a row, and a 0.0 rate would be indistinguishable from the
    legacy "unpriced" NULL in the ledger.
    """
    try:
        rate = Decimal(str(getattr(settings, _FALLBACK_KNOB, 0.0) or 0.0))
    except (decimal.InvalidOperation, ValueError, TypeError):
        return None
    if not rate.is_finite() or rate <= 0:
        return None
    return rate


def _fallback_cost(prompt: int, completion: int) -> Decimal | None:
    """Price a row at the fallback rate; None when the knob is off."""
    rate = fallback_rate()
    if rate is None:
        return None
    try:
        tokens = max(0, int(prompt)) + max(0, int(completion))
        cost = Decimal(str(tokens)) / 1_000_000 * rate
        out = cost.quantize(Decimal("0.000001"))
        return out if out.is_finite() else None
    except (decimal.InvalidOperation, ValueError, TypeError):
        return None


# --- per-model-type default rates (settings.cost_defaults_enabled) ----------
# The gap this closes: a model gets registered, nobody remembers the price row,
# and it ledgers NULL forever - invisible to every USD budget. cost_fallback_per_m
# is ONE flat rate for every unpriced model, but a fleet mixes chat, embedding,
# reranker and voice pools whose honest rates differ by an order of magnitude:
# a single rate is a large over-bill on an embedder or a rounding error on a
# chat model. So the fallback is per model TYPE, and it prices the three token
# tiers separately instead of one blended rate.
#
# LAYERING (the routing_config idiom, not a second source of truth): the shipped
# rates live in CODE (DEFAULT_RATES_BY_TYPE), the model_cost_defaults table
# holds only OPERATOR OVERRIDES, and the effective table is code-over-row. Three
# consequences, each of which a seed-row design gets wrong: the console always
# has a complete table to show; deleting an override falls back to the shipped
# rate (never to "unpriced"); and a fresh database needs no INSERT at boot, so
# an operator who deletes a default does not find it resurrected on restart.
#
# OFF BY DEFAULT (settings.cost_defaults_enabled = false). This is a BILLING
# behaviour change - it starts consuming USD budgets for models that consumed
# none, which can 429 a tenant after an upgrade - so the repo's opt-in rule
# applies (offpeak, routing, decision_mode, cost_fallback_per_m all ship off).
# With the knob off, compute()/compute_units() fall through to the legacy
# unpriced/fallback paths byte-identically.
#
# PRECEDENCE (most specific first): an exact model_costs row, then this type
# default, then cost_fallback_per_m (a flat token rate, the pre-existing knob),
# then NULL (honestly unpriced).
_COST_DEFAULTS_KNOB = "cost_defaults_enabled"
_DEFAULTS_TTL = 60.0
_defaults_cache: dict[str, dict[str, Any]] = {}
_defaults_loaded_at = float("-inf")
# True only once the OVERRIDE table has been read successfully. Billing is
# gated on it: with the table unreadable the shipped rates might not be what
# this operator configured, and billing a GUESSED rate is worse than billing
# none (the same rule the unit-mismatch guard enforces). The admin display
# still renders the shipped table so the panel is not blank — it says
# source=shipped, which is exactly what is known.
_defaults_verified = False
# One refresh at a time, for the same thundering-herd reason as _load_lock: the
# settle path reads this table on every unpriced row.
_defaults_lock = asyncio.Lock()

# The SHIPPED rates. Deliberately the middle of what this fleet already pays
# rather than the cheapest row: a default that under-bills is the failure this
# feature exists to prevent, and a default that over-bills is visible in the
# console (the row says source=shipped) and one edit away. Chat: 0.15 in /
# 1.0 out / 0.03 cached - the median of the fleet's live chat rows. Embedding
# and reranker bill prompt tokens only (no completion), so their output rate is
# 0; a rerank hop reads a query plus every document, which is why it sits above
# an embedder. Decision models emit no tokens at all (output_tokens is always
# 0), so only input matters. Voice is the one non-token type: per SECOND of
# audio, matching the only unit a voice route actually bills.
DEFAULT_RATES_BY_TYPE: dict[str, dict[str, Any]] = {
    "chat": {"input_per_m": 0.15, "output_per_m": 1.0, "cached_per_m": 0.03, "unit": "token"},
    "embedding": {"input_per_m": 0.02, "output_per_m": 0.0, "cached_per_m": 0.0, "unit": "token"},
    "reranker": {"input_per_m": 0.10, "output_per_m": 0.0, "cached_per_m": 0.0, "unit": "token"},
    "decision": {"input_per_m": 0.05, "output_per_m": 0.0, "cached_per_m": 0.005, "unit": "token"},
    "voice": {"input_per_m": 20.0, "output_per_m": 0.0, "cached_per_m": 0.0, "unit": "second"},
}

# A MIXED pool (one virtual name backed by several model types) has no single
# honest type, so the default is taken from this fixed order rather than from
# set iteration (which would make the billed rate differ between processes).
# Chat first because a mixed pool that serves chat IS a chat pool for pricing.
_DEFAULT_TYPE_ORDER: tuple[str, ...] = ("chat", "embedding", "reranker", "decision", "voice")


def defaults_enabled() -> bool:
    """True when the operator turned per-type default pricing ON.

    Read through getattr so this module keeps working on a deployment whose
    Settings predates the field (absent = off = the historical behaviour).
    """
    try:
        return bool(getattr(settings, _COST_DEFAULTS_KNOB, False))
    except Exception:  # pragma: no cover - settings are static per process
        return False


def shipped_rates() -> dict[str, dict[str, Any]]:
    """A COPY of the shipped per-type rates (callers may mutate the result)."""
    return {t: dict(r) for t, r in DEFAULT_RATES_BY_TYPE.items()}


async def _load_defaults() -> dict[str, dict[str, Any]]:
    """The EFFECTIVE per-type table: shipped rates overlaid by operator overrides.

    Degrade-not-fail, and (the routing_config P2-17 lesson) a fault is never
    CACHED: a warm cache keeps the last known table, a cold one returns the
    shipped-only table WITHOUT pinning it for a TTL. Silently re-reading a
    failed override table as "shipped rates" for a minute is a billing change
    the operator did not make.
    """
    global _defaults_cache, _defaults_loaded_at
    if time.monotonic() - _defaults_loaded_at > _DEFAULTS_TTL:
        async with _defaults_lock:
            if time.monotonic() - _defaults_loaded_at > _DEFAULTS_TTL:
                global _defaults_verified
                effective = {t: {**r, "source": "shipped"} for t, r in DEFAULT_RATES_BY_TYPE.items()}
                try:
                    rows = await db.fetch(
                        "SELECT model_type, input_per_m, output_per_m, cached_per_m, unit FROM model_cost_defaults"
                    )
                except Exception as exc:
                    log.warning(
                        "costs: default-rate table unreadable (%s) - %s",
                        type(exc).__name__,
                        "keeping the last known table" if _defaults_cache else "shipped rates, not cached",
                    )
                    if _defaults_cache:
                        _defaults_loaded_at = time.monotonic()
                        return _defaults_cache
                    return effective
                for row in rows:
                    t = str(row.get("model_type") or "")
                    if t in effective:
                        effective[t] = {
                            "input_per_m": row.get("input_per_m"),
                            "output_per_m": row.get("output_per_m"),
                            "cached_per_m": row.get("cached_per_m"),
                            "unit": row.get("unit") or "token",
                            "source": "override",
                        }
                _defaults_cache = effective
                _defaults_loaded_at = time.monotonic()
                _defaults_verified = True
    return _defaults_cache


def _model_types(model: str) -> list[str]:
    """Registry model_types serving `model` ([] when unknown or unreadable)."""
    lookup = types_lookup
    if lookup is None:
        return []
    try:
        return [str(t) for t in lookup(model)]
    except Exception:
        return []


async def default_for(model: str) -> dict[str, Any] | None:
    """The effective default rate row for `model`'s type, or None.

    None covers every "no answer": the feature is off, the registry has no type
    for this name (a ghost or decommissioned model), or the type has no default.
    The caller decides whether that means the flat fallback rate or NULL.
    """
    if not defaults_enabled():
        return None
    types = set(_model_types(model))
    if not types:
        return None
    table = await _load_defaults()
    if not _defaults_verified:
        # The override table could not be read, so the shipped rates may not be
        # this operator's configuration. Refuse to price on a guess; the caller
        # falls through to the flat fallback / NULL, and the next request
        # retries the read (nothing is cached on the fault path).
        return None
    for t in _DEFAULT_TYPE_ORDER:
        if t in types and t in table:
            return table[t]
    return None


async def compute(model: str, prompt: int, completion: int, cached: int) -> Decimal | None:
    """USD cost for one request; None when the model is unpriced.

    Resolution order: the model's own model_costs row, then its MODEL TYPE's
    default rate when settings.cost_defaults_enabled is on (the "somebody
    registered this model and forgot the price" backstop), then the flat
    cost_fallback_per_m rate, then None (the historical unpriced behaviour).

    The type default is only accepted when its unit is 'token': a per-second or
    per-char default riding the token arithmetic is exactly the wrong-rate bill
    the unit guard exists to prevent, so it is skipped and the flat fallback
    (also a token rate) decides instead.
    """
    costs = (await _load()).get(model)
    if costs is None:
        default = await default_for(model)
        if default is not None and str(default.get("unit") or "token") == "token":
            costs = default
        else:
            return _fallback_cost(prompt, completion)
    uncached_prompt = max(0, prompt - cached)
    # Defense in depth (audit P1-1): a poisoned rate (NaN/Infinity leaked in
    # before the pydantic guard, or a row written by an older build) must never
    # 500 the settle path — the row prices as UNPRICED (None) instead.
    try:
        rates = (
            Decimal(str(costs["input_per_m"])),
            Decimal(str(costs["output_per_m"])),
            Decimal(str(costs["cached_per_m"])),
        )
        if any(not r.is_finite() for r in rates):
            log.warning("costs.compute: non-finite rate for %r — treating as unpriced", model)
            return None
        cost = (
            Decimal(str(uncached_prompt)) / 1_000_000 * rates[0]
            + Decimal(str(completion)) / 1_000_000 * rates[1]
            + Decimal(str(cached)) / 1_000_000 * rates[2]
        )
        out = cost.quantize(Decimal("0.000001"))
        return out if out.is_finite() else None
    except (decimal.InvalidOperation, ValueError):
        log.warning("costs.compute: unquantizable rate for %r — treating as unpriced", model)
        return None


async def stored_unit(model: str) -> str | None:
    """The unit model_costs STORES for `model` ('token' on a pre-P10 row), or
    None when the model is unpriced.

    The settle path (core.budgets) needs the STORED unit — not the route's
    estimate tag — to decide whether a tagged row may keep the legacy token
    arithmetic: that gate must read the operator's configuration, never the
    tag (cross-validation wave 2, 2026-11-10). Reads the same TTL cache the
    pricers use, so it adds no second source of truth and no extra query on a
    warm cache. None (unpriced) is NOT an error — the caller prices the row
    through its unit path and keeps the honest NULL.
    """
    costs = (await _load()).get(model)
    if costs is None:
        # A model covered by its type's DEFAULT rate bills through that row's
        # unit, so the settle path must see the same unit a stored row would
        # report - otherwise a token-estimate row on a defaulted model takes
        # the unit path and ledgers NULL (the blind spot this feature closes).
        default = await default_for(model)
        if default is None:
            return None
        return str(default.get("unit") or "token")
    return costs.get("unit") or "token"


async def set_cost(
    model_name: str,
    input_per_m: float,
    output_per_m: float,
    cached_per_m: float,
    unit: str = "token",
) -> None:
    await db.execute(
        "INSERT INTO model_costs (model_name, input_per_m, output_per_m, cached_per_m, unit) "
        "VALUES ($1, $2, $3, $4, $5) "
        "ON CONFLICT (model_name) DO UPDATE SET input_per_m = $2, output_per_m = $3, "
        "cached_per_m = $4, unit = $5, updated_at = now()",
        model_name,
        input_per_m,
        output_per_m,
        cached_per_m,
        unit,
    )
    await invalidate()


async def delete_cost(model_name: str) -> bool:
    """Remove a model's price row (a renamed/decommissioned model leaves the
    old name's price behind forever otherwise). Ledger history is untouched:
    costs were computed AND STORED per row at request time — deletion only
    affects future requests, which ledger NULL (unpriced)."""
    tag = await db.execute("DELETE FROM model_costs WHERE model_name = $1", model_name)
    await invalidate()
    return tag == "DELETE 1"


async def price_hints(models: list[str]) -> dict[str, str]:
    """Compact per-model price string for the routing decision state.

    The decision model is told to break ties by cost, but nothing populated
    candidates[].cost, so that instruction could never fire. The rates already
    exist (model_costs, the same table the settle path bills from), so the hint
    is derived from them rather than hand-maintained anywhere: one
    "in X / out Y USD per 1M tokens" line per PRICED model, omitted for
    unpriced ones (a model with no rate is unknown, not free).
    NEVER raises: a cost-table fault must cost a tie-break, never a request.
    """
    try:
        rates = await _load()
    except Exception as exc:
        log.warning("costs.price_hints: cost table unreadable (%s) - no hints", type(exc).__name__)
        return {}
    hints: dict[str, str] = {}
    for name in models:
        row = rates.get(name)
        if not isinstance(row, dict):
            continue
        try:
            inp, out = float(row["input_per_m"]), float(row["output_per_m"])
        except (TypeError, ValueError, KeyError):
            continue
        # Non-finite guard, mirroring compute() (audit 2026-11-10 P3): a NaN /
        # Infinity rate would hand the decision model "in nan / out 1 USD" and
        # poison the cost tie-break it is told to use.
        if not (math.isfinite(inp) and math.isfinite(out)):
            log.warning("costs.price_hints: non-finite rate for %r - hint omitted", name)
            continue
        hints[name] = f"in {inp:g} / out {out:g} USD per 1M tokens"
    return hints


async def unpriced(models: Iterable[str]) -> list[str]:
    """The models in `models` that have NO model_costs row, sorted.

    The USD-budget blind spot (audit 2026-11-10 §7): an unpriced model ledgers
    cost_usd NULL, and the budget SUM ignores NULL, so a tenant with only a USD
    budget can spend without bound on it. This is the WARNING half of the fix —
    the admin/startup surface names the gap instead of leaving it invisible;
    cost_fallback_per_m is the enforcing half.

    Fail-safe: an unreadable cost table returns [] (a fault must not invent a
    warning list), and duplicates are collapsed.
    """
    try:
        rates = await _load()
    except Exception as exc:
        log.warning("costs.unpriced: cost table unreadable (%s) - cannot report", type(exc).__name__)
        return []
    return sorted({str(m) for m in models if str(m) not in rates})


async def warn_unpriced(models: Iterable[str]) -> list[str]:
    """Log ONE WARNING naming the models with no model_costs row; return them.

    Wired at app startup (app.py lifespan, after the registry refresh) so the
    gap is named once per boot; the admin costs/routing read surface can call it
    too. One line per surface, never per request — the cost table is operator
    input, not per-request state.

    P10 EXTENSION (same warning, same surface — deliberately not a second
    guard): when `types_lookup` is installed (app.py hands the registry's
    model_type view over at boot; module-attribute injection, the same style
    tests use for `db`), a PRICED model whose model_costs.unit cannot match
    the unit its route bills is reported in the same breath as a
    misconfiguration — a wrong-rate conversion must be NAMED, never silently
    billed. The whole guard stays best-effort: a fault here must never block
    startup.
    """
    missing = await unpriced(models)
    if missing:
        # SPLIT the report: with cost_defaults_enabled on, a model with no row
        # is NOT necessarily invisible to the USD gates - it bills at its type
        # default. Calling those "UNPRICED" would be the same lie in the other
        # direction (the operator would go hunting for a gap that is covered).
        covered = {c["model"]: c["model_type"] for c in await covered_by_default(missing)}
        still_null = [m for m in missing if m not in covered]
        if covered:
            log.warning(
                "costs: %d model(s) have no model_costs row and bill at their model-type"
                " DEFAULT rate (cost_defaults_enabled): %s - set a price row to override",
                len(covered),
                ", ".join(f"{m}={covered[m]}" for m in sorted(covered)),
            )
        if still_null:
            log.warning(
                "costs: %d model(s) have no model_costs row and bill as UNPRICED"
                " (USD budgets cannot bound them; set a price or cost_fallback_per_m): %s",
                len(still_null),
                ", ".join(still_null),
            )
    if types_lookup is not None:
        try:
            mismatched = await unit_mismatches(models, types_lookup)
        except Exception:
            log.debug("costs: unit-mismatch check skipped", exc_info=True)
            mismatched = []
        for m in mismatched:
            log.warning(
                "costs: MISCONFIGURED unit — model %r is priced per %s but its routes "
                "(%s) bill per %s; set model_costs.unit='%s' or the rows ledger NULL",
                m["model"],
                m["unit"],
                m["model_type"],
                m["expected"],
                m["expected"],
            )
    return missing


# --- unit-aware pricing (P10) -----------------------------------------------
# model_costs gains a unit column ('token'|'char'|'second'|'image'|'request');
# every pre-existing row is 'token' and keeps billing through compute() exactly
# as before. The unit-aware routes (audio seconds, images, ...) settle through
# compute_units, which prices at input_per_m as the per-1M-UNIT rate and
# REFUSES a row whose stored unit does not match the unit the route bills:
# silently converting seconds through a token rate would be the exact
# 'bills at the wrong rate' defect the guard exists to name.
#
# VOCABULARY vs ROUTES (cross-validation wave 2): 'token' and 'second' are the
# only units a current route actually bills (chat/embeddings tokens; the audio
# paths). 'char', 'image' and 'request' are part of the vocabulary so an
# operator can pre-price for them, but NO route emits a matching unit_kind
# today — a model priced per one of those ledgers every real row cost NULL
# (the mismatch guard fires, never a wrong-rate conversion) until a route
# grows that unit. That is the honest state, and the boot WARNING names it.
UNITS: tuple[str, ...] = ("token", "char", "second", "image", "request")

# The unit(s) each registry model_type is EXPECTED to bill (P10). Voice is the
# only type whose honest unit is not (only) the token: a duration is a
# measurement, a char-derived token count is a proxy (see routes_proxy's audio
# paths). A voice pool may legitimately bill EITHER way depending on what the
# operator priced — measured seconds when a duration is available, or the TTS
# char proxy when the operator priced chars — so both are accepted here and a
# 'char'-priced voice model is NOT a misconfiguration. Unknown model types are
# never reported (extensible without touching this map).
EXPECTED_UNIT_BY_TYPE: dict[str, tuple[str, ...]] = {
    "chat": ("token",),
    "embedding": ("token",),
    "reranker": ("token",),
    "decision": ("token",),
    "voice": ("second", "char"),
}

# (model, billed unit) pairs already warned about this cache generation. A
# misconfigured unit is an OPERATOR fault, not per-request state: warn once per
# (model, unit) per cache refresh, not once per request — the same one-line-
# per-surface discipline as warn_unpriced.
_mismatch_warned: set[tuple[str, str]] = set()

# Optional registry view for the boot guard (P10): name -> the model_types
# serving it. app.py installs it once at startup so warn_unpriced's SAME
# warning surface can also name unit misconfigurations; None (the default) =
# the guard covers only the unpriced half. Module-attribute injection — the
# same style every test in this tree uses for `db`.
types_lookup: Callable[[str], Iterable[str]] | None = None


def _warn_unit_mismatch(model: str, billed: str, stored: str) -> None:
    key = (model, billed)
    if key in _mismatch_warned:
        return
    _mismatch_warned.add(key)
    log.warning(
        "costs: model %r is priced per %s but its route bills per %s — the row is NOT "
        "billed (cost NULL) until the unit matches (set model_costs.unit='%s'); "
        "misconfiguration, not a missing rate",
        model,
        stored,
        billed,
        billed,
    )


async def compute_units(model: str, units: float, unit: str) -> Decimal | None:
    """USD cost for a unit-aware row: units of 'unit', priced at input_per_m
    as the per-1M-UNIT rate. None when the model is UNPRICED or when the stored
    model_costs.unit does not match the billed unit — a mismatch returns None
    (ledger cost NULL) AND logs a WARNING (once per model/unit per cache
    generation) rather than silently converting through the wrong rate.

    No FALLBACK-rate path: cost_fallback_per_m is a per-1M-TOKEN rate; applying
    it to seconds or images would fabricate a conversion the operator never
    configured. A per-TYPE default IS allowed here because it is denominated in
    its own unit and must match the billed one - that is a configured rate for
    this unit, not a conversion. Anything else stays honestly NULL.
    """
    costs = (await _load()).get(model)
    if costs is None:
        costs = await default_for(model)
    if costs is None:
        return None
    stored = costs.get("unit") or "token"
    if stored != unit:
        _warn_unit_mismatch(model, unit, stored)
        return None
    try:
        rate = Decimal(str(costs["input_per_m"]))
        if not rate.is_finite():
            log.warning("costs.compute_units: non-finite rate for %r — treating as unpriced", model)
            return None
        qty = Decimal(str(max(0.0, float(units))))
        out = (qty / 1_000_000 * rate).quantize(Decimal("0.000001"))
        return out if out.is_finite() else None
    except (decimal.InvalidOperation, ValueError, TypeError):
        log.warning("costs.compute_units: unquantizable rate for %r — treating as unpriced", model)
        return None


async def unit_mismatches(
    models: Iterable[str],
    types_of: Callable[[str], Iterable[str]],
) -> list[dict[str, str]]:
    """Priced models whose model_costs.unit cannot match what their route bills.

    types_of(name) yields the registry model_types serving 'name' (the caller
    owns the registry — core.costs stays import-light). A MIXED pool may bill
    more than one unit (per-endpoint routes); the stored unit must match at
    least one of them. Unknown model types are skipped, not guessed. Fail-safe:
    an unreadable cost table returns [] — a fault must not invent a report.
    """
    try:
        rates = await _load()
    except Exception as exc:
        log.warning("costs.unit_mismatches: cost table unreadable (%s) - cannot report", type(exc).__name__)
        return []
    out: list[dict[str, str]] = []
    for name in sorted({str(m) for m in models}):
        row = rates.get(name)
        if not isinstance(row, dict):
            continue  # unpriced — the unpriced report owns that gap
        stored = row.get("unit") or "token"
        known_types = sorted({t for t in types_of(name) if t in EXPECTED_UNIT_BY_TYPE})
        expected_units = {u for t in known_types for u in EXPECTED_UNIT_BY_TYPE[t]}
        if expected_units and stored not in expected_units:
            out.append(
                {
                    "model": name,
                    "unit": stored,
                    "expected": "/".join(sorted(expected_units)),
                    "model_type": ",".join(known_types),
                }
            )
    return out


async def list_costs() -> list[dict]:
    return [
        dict(r)
        for r in await db.fetch(
            "SELECT model_name, input_per_m, output_per_m, cached_per_m, unit, updated_at "
            "FROM model_costs ORDER BY model_name"
        )
    ]


# --- per-type default rates: read/write surface -----------------------------


async def default_rates() -> list[dict[str, Any]]:
    """The EFFECTIVE per-type table, one row per type, for the admin console.

    Every row carries source='shipped' or 'override' so the panel can tell an
    operator's edit from the shipped rate: deleting an override returns the row
    to 'shipped', which is a different statement from "no default at all".
    """
    table = await _load_defaults()
    out: list[dict[str, Any]] = []
    for t in _DEFAULT_TYPE_ORDER:
        row = table.get(t)
        if row is None:  # pragma: no cover - DEFAULT_RATES_BY_TYPE covers every type
            continue
        out.append(
            {
                "model_type": t,
                "input_per_m": row.get("input_per_m"),
                "output_per_m": row.get("output_per_m"),
                "cached_per_m": row.get("cached_per_m"),
                "unit": row.get("unit") or "token",
                "source": row.get("source") or "shipped",
            }
        )
    return out


async def set_default_rate(
    model_type: str,
    input_per_m: float,
    output_per_m: float,
    cached_per_m: float,
    unit: str = "token",
) -> None:
    """Upsert one model TYPE's default rate (an OPERATOR OVERRIDE).

    Unknown types are refused here as well as in the routes layer: the table is
    keyed by the type vocabulary, and a row for a type no route bills would sit
    in the console forever pretending to cover something.
    """
    if model_type not in DEFAULT_RATES_BY_TYPE:
        raise ValueError(f"unknown model_type {model_type!r}")
    if unit not in UNITS:
        raise ValueError(f"unknown unit {unit!r}")
    await db.execute(
        "INSERT INTO model_cost_defaults (model_type, input_per_m, output_per_m, cached_per_m, unit) "
        "VALUES ($1, $2, $3, $4, $5) "
        "ON CONFLICT (model_type) DO UPDATE SET input_per_m = $2, output_per_m = $3, "
        "cached_per_m = $4, unit = $5, updated_at = now()",
        model_type,
        input_per_m,
        output_per_m,
        cached_per_m,
        unit,
    )
    await invalidate()


async def delete_default_rate(model_type: str) -> bool:
    """Remove one type's OVERRIDE (the shipped rate applies again).

    Deliberately not "delete the default": the shipped rate is code, and an
    operator clearing an override means "go back to the shipped number", never
    "leave this type unpriced" - which is the state this whole feature exists to
    abolish.
    """
    tag = await db.execute("DELETE FROM model_cost_defaults WHERE model_type = $1", model_type)
    await invalidate()
    return tag == "DELETE 1"


async def covered_by_default(models: Iterable[str]) -> list[dict[str, str]]:
    """The models in `models` with NO price row that a type default covers.

    The companion report to unpriced(): with the feature ON these models DO
    consume USD budget, so the console must stop calling them unpriced and the
    startup warning must say which rate they bill at. Fail-safe like every other
    report here - an unreadable table returns [] rather than inventing rows.
    """
    if not defaults_enabled():
        return []
    try:
        rates = await _load()
    except Exception as exc:
        log.warning("costs.covered_by_default: cost table unreadable (%s) - cannot report", type(exc).__name__)
        return []
    out: list[dict[str, str]] = []
    for name in sorted({str(m) for m in models}):
        if name in rates:
            continue
        row = await default_for(name)
        if row is None:
            continue
        types = [t for t in _DEFAULT_TYPE_ORDER if t in set(_model_types(name))]
        out.append(
            {
                "model": name,
                "model_type": types[0] if types else "",
                "unit": str(row.get("unit") or "token"),
            }
        )
    return out
