"""Per-model-TYPE default prices (cost_defaults_enabled, 2026-12-03).

The gap: a model gets registered, nobody remembers the model_costs row, and it
ledgers cost NULL forever — invisible to every USD budget. cost_fallback_per_m
is ONE flat token rate; a fleet mixes chat/embedding/reranker/voice pools whose
honest rates differ by an order of magnitude. This wave adds a per-TYPE default
table (shipped rates in code, operator overrides in model_cost_defaults) behind
an opt-in switch.

What these tests pin:

  * OFF BY DEFAULT — an unpriced model keeps its NULL until an operator opts in
    (the repo's rule for every billing-behaviour knob).
  * PRECEDENCE — exact model_costs row, then the type default, then
    cost_fallback_per_m, then NULL.
  * UNITS — a 'second'-priced default never rides the per-1M-TOKEN arithmetic,
    and compute_units accepts a default only when the unit MATCHES.
  * stored_unit() reports the DEFAULT's unit, so the settle path's
    token-estimate branch keeps billing a defaulted model instead of NULLing it
    (the blind spot this feature exists to close).
  * LAYERING — the DB table holds OVERRIDES only: a deleted override returns
    the type to the SHIPPED rate, never to "unpriced".
  * FAIL-SAFE — an unreadable override table keeps the last known table and is
    never cached as "shipped rates" (the routing_config P2-17 lesson).
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_admin
from pcai_llm.config import settings
from pcai_llm.core import costs as costs_mod

ADMIN_H = {"Authorization": "Bearer admin-secret"}

# A registry stub: one model per type the default table prices, plus a name
# with NO pool (a decommissioned/ghost model) to pin the "no type, no default"
# branch.
TYPES: dict[str, set[str]] = {
    "gpt-chat": {"chat"},
    "embed-x": {"embedding"},
    "rerank-x": {"reranker"},
    "vox": {"voice"},
    "ghost": set(),
}


class _Settings:
    """Stand-in for Settings: only the two cost knobs this module reads."""

    def __init__(self, enabled: bool = False, fallback: float = 0.0) -> None:
        self.cost_defaults_enabled = enabled
        self.cost_fallback_per_m = fallback


class DefaultsDB:
    """Answers the two SELECTs costs.py issues; records every execute()."""

    def __init__(
        self,
        price_rows: list[dict[str, Any]] | None = None,
        default_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self.price_rows = price_rows or []
        self.default_rows = default_rows or []
        self.executed: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM model_cost_defaults" in sql:
            return self.default_rows
        if "FROM model_costs" in sql:
            return self.price_rows
        return []

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        if sql.strip().upper().startswith("DELETE"):
            return "DELETE 1"
        return "INSERT 0 1"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> DefaultsDB:
    """Cold caches, a type-aware registry, the shipped table, feature OFF."""
    monkeypatch.setattr(costs_mod, "_cache", {})
    monkeypatch.setattr(costs_mod, "_loaded_at", float("-inf"))
    monkeypatch.setattr(costs_mod, "_defaults_cache", {})
    monkeypatch.setattr(costs_mod, "_defaults_loaded_at", float("-inf"))
    monkeypatch.setattr(costs_mod, "_defaults_verified", False)
    monkeypatch.setattr(costs_mod, "settings", _Settings(False))
    monkeypatch.setattr(costs_mod, "types_lookup", lambda name: TYPES.get(name, set()))
    fake = DefaultsDB()
    monkeypatch.setattr(costs_mod, "db", fake)
    return fake


D = costs_mod.Decimal


async def _defaults_boom(sql: str, *args: Any) -> list[dict[str, Any]]:
    """Fail ONLY the override-table read, so the price-row read still works —
    the two tables are independent faults in production too."""
    if "FROM model_cost_defaults" in sql:
        raise RuntimeError("db down")
    return []


# ---------------------------------------------------------------------------
# the shipped table
# ---------------------------------------------------------------------------


def test_shipped_rates_cover_every_registry_type() -> None:
    """Every model_type a route bills has a shipped default, with the unit its
    route actually bills: tokens for chat/embedding/reranker/decision, seconds
    for voice. A missing entry would silently leave that type unpriced."""
    for model_type in costs_mod.EXPECTED_UNIT_BY_TYPE:
        assert model_type in costs_mod.DEFAULT_RATES_BY_TYPE, model_type
    assert costs_mod.DEFAULT_RATES_BY_TYPE["voice"]["unit"] == "second"
    for model_type in ("chat", "embedding", "reranker", "decision"):
        assert costs_mod.DEFAULT_RATES_BY_TYPE[model_type]["unit"] == "token"
    # A zero input rate would be a silent free ride — the exact failure the
    # feature exists to prevent.
    for model_type in ("chat", "embedding", "reranker", "decision"):
        assert costs_mod.DEFAULT_RATES_BY_TYPE[model_type]["input_per_m"] > 0


def test_shipped_rates_are_returned_as_a_copy() -> None:
    got = costs_mod.shipped_rates()
    got["chat"]["input_per_m"] = 999.0
    assert costs_mod.DEFAULT_RATES_BY_TYPE["chat"]["input_per_m"] != 999.0


# ---------------------------------------------------------------------------
# the switch: OFF means the historical NULL
# ---------------------------------------------------------------------------


async def test_off_keeps_an_unpriced_model_null(env: DefaultsDB) -> None:
    assert costs_mod.defaults_enabled() is False
    assert await costs_mod.compute("gpt-chat", 1_000_000, 0, 0) is None
    assert await costs_mod.stored_unit("gpt-chat") is None


# ---------------------------------------------------------------------------
# ON: the type default prices the row
# ---------------------------------------------------------------------------


async def test_on_prices_chat_at_the_type_default(env: DefaultsDB) -> None:
    costs_mod.settings.cost_defaults_enabled = True
    assert await costs_mod.compute("gpt-chat", 1_000_000, 0, 0) == D("0.150000")


async def test_on_prices_each_token_tier_separately(env: DefaultsDB) -> None:
    """The whole point of a per-type table over one flat rate: input, output
    and cached are priced at their own rate, and a cached token is billed at
    the CACHED rate only (uncached = prompt - cached)."""
    costs_mod.settings.cost_defaults_enabled = True
    assert await costs_mod.compute("gpt-chat", 0, 1_000_000, 0) == D("1.000000")
    assert await costs_mod.compute("gpt-chat", 0, 0, 1_000_000) == D("0.030000")
    assert await costs_mod.compute("gpt-chat", 1_000_000, 0, 1_000_000) == D("0.030000")


async def test_embedder_and_reranker_price_their_prompt_tokens(env: DefaultsDB) -> None:
    """Embeddings/rerank bill prompt tokens only (vLLM reports total_tokens and
    the route settles it as prompt). Their defaults therefore price input and
    leave output at zero — no fabricated completion charge."""
    costs_mod.settings.cost_defaults_enabled = True
    assert await costs_mod.compute("embed-x", 1_000_000, 0, 0) == D("0.020000")
    assert await costs_mod.compute("rerank-x", 1_000_000, 0, 0) == D("0.100000")
    assert await costs_mod.compute("embed-x", 0, 1_000_000, 0) == D("0.000000")


async def test_a_price_row_wins_over_the_default(env: DefaultsDB, monkeypatch: pytest.MonkeyPatch) -> None:
    costs_mod.settings.cost_defaults_enabled = True
    monkeypatch.setattr(
        costs_mod,
        "_cache",
        {"gpt-chat": {"input_per_m": 9.0, "output_per_m": 0.0, "cached_per_m": 0.0, "unit": "token"}},
    )
    monkeypatch.setattr(costs_mod, "_loaded_at", time.monotonic())
    assert await costs_mod.compute("gpt-chat", 1_000_000, 0, 0) == D("9.000000")


async def test_unknown_type_falls_through_to_the_flat_fallback(env: DefaultsDB) -> None:
    """A name with no pool has no type, so no type default can apply — the
    pre-existing flat knob is still the last resort before NULL."""
    costs_mod.settings.cost_defaults_enabled = True
    costs_mod.settings.cost_fallback_per_m = 2.0
    assert await costs_mod.compute("ghost", 1_000_000, 0, 0) == D("2.000000")


async def test_a_second_priced_default_never_rides_token_arithmetic(env: DefaultsDB) -> None:
    """voice is priced per SECOND: applying it to a token count would be a
    fabricated conversion, so the token path skips it (NULL here, because the
    flat fallback is off)."""
    costs_mod.settings.cost_defaults_enabled = True
    assert await costs_mod.compute("vox", 1_000_000, 0, 0) is None


# ---------------------------------------------------------------------------
# unit-aware path
# ---------------------------------------------------------------------------


async def test_unit_defaults_price_a_matching_unit(env: DefaultsDB) -> None:
    costs_mod.settings.cost_defaults_enabled = True
    assert await costs_mod.compute_units("vox", 1_000_000, "second") == D("20.000000")


async def test_unit_defaults_refuse_a_mismatched_unit(env: DefaultsDB) -> None:
    costs_mod.settings.cost_defaults_enabled = True
    assert await costs_mod.compute_units("gpt-chat", 1_000_000, "second") is None
    assert await costs_mod.compute_units("vox", 1_000_000, "token") is None


async def test_stored_unit_reports_the_default_unit(env: DefaultsDB) -> None:
    """The settle path gates its legacy token arithmetic on stored_unit(): a
    defaulted model must report the DEFAULT's unit or a token_estimate row
    takes the unit path and ledgers NULL (the blind spot this closes)."""
    costs_mod.settings.cost_defaults_enabled = True
    assert await costs_mod.stored_unit("gpt-chat") == "token"
    assert await costs_mod.stored_unit("vox") == "second"
    assert await costs_mod.stored_unit("ghost") is None


# ---------------------------------------------------------------------------
# layering: shipped rates in code, overrides in the table
# ---------------------------------------------------------------------------


async def test_operator_overrides_overlay_the_shipped_rates(env: DefaultsDB) -> None:
    env.default_rows = [
        {"model_type": "chat", "input_per_m": 0.5, "output_per_m": 2.0, "cached_per_m": 0.01, "unit": "token"}
    ]
    rows = {r["model_type"]: r for r in await costs_mod.default_rates()}
    assert rows["chat"]["input_per_m"] == 0.5
    assert rows["chat"]["source"] == "override"
    # ...and every type WITHOUT a row still reports the shipped rate: deleting
    # an override returns a type to the shipped number, never to "unpriced".
    assert rows["embedding"]["source"] == "shipped"
    assert rows["embedding"]["input_per_m"] == costs_mod.DEFAULT_RATES_BY_TYPE["embedding"]["input_per_m"]


async def test_set_and_delete_an_override(env: DefaultsDB) -> None:
    await costs_mod.set_default_rate("embedding", 0.05, 0.0, 0.0)
    sql, args = env.executed[-1]
    assert "INSERT INTO model_cost_defaults" in sql
    assert args[0] == "embedding" and args[1] == 0.05
    # the admin write must take effect on the NEXT request, not after the TTL
    assert costs_mod._defaults_loaded_at == float("-inf")
    assert await costs_mod.delete_default_rate("embedding") is True


async def test_unknown_model_type_or_unit_is_refused(env: DefaultsDB) -> None:
    with pytest.raises(ValueError):
        await costs_mod.set_default_rate("nonsense", 1.0, 0.0, 0.0)
    with pytest.raises(ValueError):
        await costs_mod.set_default_rate("chat", 1.0, 0.0, 0.0, unit="furlong")


async def test_unreadable_override_table_keeps_the_last_known_table(
    env: DefaultsDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A DB fault must not silently revert an operator's override to the
    shipped rate for a TTL — the billing equivalent of the routing_config
    P2-17 defect."""
    costs_mod.settings.cost_defaults_enabled = True
    env.default_rows = [
        {"model_type": "chat", "input_per_m": 0.5, "output_per_m": 2.0, "cached_per_m": 0.01, "unit": "token"}
    ]
    assert (await costs_mod.default_for("gpt-chat"))["input_per_m"] == 0.5

    monkeypatch.setattr(env, "fetch", _defaults_boom)
    monkeypatch.setattr(costs_mod, "_defaults_loaded_at", float("-inf"))
    assert (await costs_mod.default_for("gpt-chat"))["input_per_m"] == 0.5


async def test_cold_fault_does_not_cache_the_shipped_only_table(
    env: DefaultsDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cold cache + a DB fault = the shipped table is returned but NOT cached,
    so the operator's overrides are re-read as soon as the DB answers again."""
    costs_mod.settings.cost_defaults_enabled = True

    monkeypatch.setattr(env, "fetch", _defaults_boom)
    # BILLING refuses: the shipped rate may not be this operator's configured
    # rate, and billing a guess is worse than billing none.
    assert await costs_mod.default_for("gpt-chat") is None
    assert await costs_mod.compute("gpt-chat", 1_000_000, 0, 0) is None
    # ...but nothing is cached, so the overrides are re-read on the next request.
    assert costs_mod._defaults_cache == {}
    # The DISPLAY still renders the shipped table (that is what is known).
    rows = {r["model_type"]: r for r in await costs_mod.default_rates()}
    assert rows["chat"]["source"] == "shipped"


# ---------------------------------------------------------------------------
# reporting: which models are covered
# ---------------------------------------------------------------------------


async def test_covered_by_default_names_only_unpriced_models(env: DefaultsDB) -> None:
    costs_mod.settings.cost_defaults_enabled = True
    covered = await costs_mod.covered_by_default(["gpt-chat", "embed-x", "ghost"])
    assert [c["model"] for c in covered] == ["embed-x", "gpt-chat"]
    assert {c["model"]: c["model_type"] for c in covered} == {"embed-x": "embedding", "gpt-chat": "chat"}
    # OFF reports nothing: nothing is covered, and the unpriced list is the truth
    costs_mod.settings.cost_defaults_enabled = False
    assert await costs_mod.covered_by_default(["gpt-chat"]) == []


async def test_warn_unpriced_splits_covered_from_unpriced(env: DefaultsDB, caplog: pytest.LogCaptureFixture) -> None:
    """The boot line must not call a DEFAULTED model "unpriced" (the operator
    would hunt a gap that is covered) nor hide a genuinely NULL one."""
    costs_mod.settings.cost_defaults_enabled = True
    with caplog.at_level("WARNING", logger="pcai_llm.core.costs"):
        missing = await costs_mod.warn_unpriced(["gpt-chat", "ghost"])
    assert missing == ["ghost", "gpt-chat"]
    text = caplog.text
    assert "DEFAULT rate" in text and "gpt-chat=chat" in text
    assert "UNPRICED" in text and "ghost" in text


# ---------------------------------------------------------------------------
# admin routes
# ---------------------------------------------------------------------------


def _client(monkeypatch: pytest.MonkeyPatch, db: DefaultsDB) -> TestClient:
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret")
    monkeypatch.setattr(routes_admin, "db", db)
    monkeypatch.setattr(costs_mod, "db", db)
    monkeypatch.setattr(costs_mod, "_defaults_cache", {})
    monkeypatch.setattr(costs_mod, "_defaults_loaded_at", float("-inf"))
    monkeypatch.setattr(costs_mod, "_defaults_verified", False)

    async def _noop_audit(request: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(routes_admin, "_audit", _noop_audit)
    app = FastAPI()
    app.include_router(routes_admin.router)
    return TestClient(app, raise_server_exceptions=False)


def test_get_defaults_reports_table_switch_and_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = DefaultsDB()
    tc = _client(monkeypatch, fake)
    r = tc.get("/admin/costs/defaults", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is False
    types = [row["model_type"] for row in body["defaults"]]
    assert types == ["chat", "embedding", "reranker", "decision", "voice"]
    assert all(row["source"] == "shipped" for row in body["defaults"])
    assert body["covered"] == []  # the knob is off


def test_post_and_delete_a_default_override(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = DefaultsDB()
    tc = _client(monkeypatch, fake)
    r = tc.post(
        "/admin/costs/defaults",
        json={"model_type": "chat", "input_per_m": 0.2, "output_per_m": 1.5, "cached_per_m": 0.02},
        headers=ADMIN_H,
    )
    assert r.status_code == 200, r.text
    assert r.json()["model_type"] == "chat"
    assert any("INSERT INTO model_cost_defaults" in sql for sql, _ in fake.executed)

    d = tc.delete("/admin/costs/defaults/chat", headers=ADMIN_H)
    assert d.status_code == 200 and d.json()["deleted"] is True
    assert tc.delete("/admin/costs/defaults/nonsense", headers=ADMIN_H).status_code == 404


def test_post_rejects_an_out_of_vocabulary_type_and_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    tc = _client(monkeypatch, DefaultsDB())
    bad_type = tc.post("/admin/costs/defaults", json={"model_type": "gpu", "input_per_m": 1.0}, headers=ADMIN_H)
    assert bad_type.status_code == 422
    bad_unit = tc.post(
        "/admin/costs/defaults", json={"model_type": "chat", "input_per_m": 1.0, "unit": "furlong"}, headers=ADMIN_H
    )
    assert bad_unit.status_code == 422
    # NaN must never reach a NUMERIC column (it poisons every SUM it prices)
    nan = tc.post("/admin/costs/defaults", json={"model_type": "chat", "input_per_m": "NaN"}, headers=ADMIN_H)
    assert nan.status_code == 422
