"""Cost preference (cost_weight / X-PCAI-Cost-Weight, 2026-12-03).

The knob is one level — none | low | medium | high — with two consumers, so the
two routing engines cannot be told different preferences for one request:

  * the HEURISTICS scale the complexity score before the tier mapping
    (model_routing.COST_WEIGHT_SCALE), which re-ranks INSIDE the profile's
    floor..ceiling window and never overrides the operator's floor;
  * the DECISION MODEL receives request.cost_preference in its state.

What these tests pin:

  * 'none' is byte-identical to the pre-knob behaviour (every deployment that
    never sets it must be unaffected, including the ledger reason strings).
  * the scale is MONOTONE and bounded: it can move a request one or two tiers
    cheaper, never below the floor, never below zero, and never enough to pull a
    genuinely huge request off the ceiling.
  * the vocabulary is CLOSED at every layer (config default, admin validation,
    the scale map), and an unknown value degrades to 'none' rather than being
    guessed at.
  * the decision state omits the field at 'none' (so a model can tell "the
    operator asked for something" from "no preference was expressed").
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from pcai_llm.core import decision_routing as dr
from pcai_llm.core import model_routing as mr
from pcai_llm.core import routing_config as rc

LADDER = ["m-cheap", "m-mid", "m-strong", "m-top"]


def _pick(score: int, **kwargs: Any) -> str:
    return mr.pick_serving_model(LADDER, "m-top", "m-cheap", score, **kwargs).model


# ---------------------------------------------------------------------------
# vocabulary + scale
# ---------------------------------------------------------------------------


def test_the_vocabulary_is_closed_and_every_level_has_a_scale() -> None:
    assert mr.COST_WEIGHTS == ("none", "low", "medium", "high")
    assert set(mr.COST_WEIGHT_SCALE) == set(mr.COST_WEIGHTS)
    # 'none' must be exactly 1.0 — anything else silently changes the shipped
    # routing behaviour for deployments that never opted in.
    assert mr.COST_WEIGHT_SCALE["none"] == 1.0
    # strictly monotone: a higher preference must never serve a STRONGER model
    scales = [mr.COST_WEIGHT_SCALE[level] for level in mr.COST_WEIGHTS]
    assert scales == sorted(scales, reverse=True)


# ---------------------------------------------------------------------------
# the heuristics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("score", [0, 1, 1499, 1500, 2400, 3000, 5999, 6000, 7000, 200_000])
def test_none_is_byte_identical_to_the_pre_knob_behaviour(score: int) -> None:
    baseline = mr.pick_serving_model(LADDER, "m-top", "m-cheap", score)
    explicit = mr.pick_serving_model(LADDER, "m-top", "m-cheap", score, cost_weight="none")
    assert baseline == explicit
    # ...including the reason string, which rides the ledger.
    assert "+cost_" not in baseline.reason


def test_high_prefers_the_floor_for_a_mid_sized_request() -> None:
    # score 2400 sits between tier1 (1500) and tier2 (6000) -> the middle rung.
    assert _pick(2400) == "m-strong"
    assert _pick(2400, cost_weight="medium") == "m-cheap"  # 2400 * 0.6 = 1440 < tier1
    assert _pick(2400, cost_weight="high") == "m-cheap"


def test_low_pulls_a_ceiling_request_down_one_rung() -> None:
    # score 7000 is above tier2 -> the ceiling; 7000 * 0.85 = 5950 -> the middle.
    assert _pick(7000) == "m-top"
    assert _pick(7000, cost_weight="low") == "m-strong"
    assert _pick(7000, cost_weight="high") == "m-strong"


def test_a_trivial_request_is_already_at_the_floor() -> None:
    for level in mr.COST_WEIGHTS:
        assert _pick(10, cost_weight=level) == "m-cheap"


def test_a_huge_request_stays_at_the_ceiling_under_high() -> None:
    """Cost preference must never push a 200k-token request onto a small model:
    0.4x of 200k is still far above tier2."""
    for level in mr.COST_WEIGHTS:
        assert _pick(200_000, cost_weight=level) == "m-top"


def test_the_operator_floor_is_never_violated() -> None:
    """The window is the operator's policy: 'high' may not walk below it."""
    choice = mr.pick_serving_model(LADDER, "m-top", "m-mid", 2400, cost_weight="high")
    assert choice.model == "m-mid"
    assert choice.reason == "prompt_tokens<tier1+cost_high"


def test_the_reason_names_the_preference() -> None:
    """The ledger reason is the operator's only per-request evidence of WHICH
    cut fired; a cost-biased pick must explain itself."""
    assert mr.pick_serving_model(LADDER, "m-top", "m-cheap", 2400, cost_weight="high").reason.endswith("+cost_high")
    assert mr.pick_serving_model(LADDER, "m-top", "m-cheap", 7000, cost_weight="medium").reason.endswith("+cost_medium")


def test_an_unknown_level_reads_as_none() -> None:
    assert _pick(2400, cost_weight="HIGHEST") == _pick(2400)
    assert _pick(2400, cost_weight="") == _pick(2400)


def test_availability_still_has_the_last_word() -> None:
    """A cost-biased pick that cannot serve walks the window exactly as before:
    the preference reorders, it does not bypass the health/ACL predicate."""
    available = lambda name: name != "m-cheap"
    choice = mr.pick_serving_model(LADDER, "m-top", "m-cheap", 2400, available=available, cost_weight="high")
    assert choice.model == "m-mid"


# ---------------------------------------------------------------------------
# the decision state
# ---------------------------------------------------------------------------


def _state(**kwargs: Any) -> dict[str, Any]:
    body = {"model": "routing", "messages": [{"role": "user", "content": "hi"}]}
    return json.loads(dr.build_state(body, complexity=100, candidates=["a"], **kwargs))


def test_the_state_carries_the_preference_when_set() -> None:
    assert _state(cost_weight="high")["request"]["cost_preference"] == "high"


def test_the_state_omits_the_preference_at_none() -> None:
    """Omitted, not 'none': a model must be able to tell 'the operator asked
    for something' from 'no preference was expressed' — and the shipped state
    stays byte-identical for every deployment that never sets the knob."""
    assert "cost_preference" not in _state()["request"]
    assert "cost_preference" not in _state(cost_weight="none")["request"]


def test_the_state_normalises_case_and_whitespace() -> None:
    assert _state(cost_weight=" HIGH ")["request"]["cost_preference"] == "high"


def test_the_shipped_prompt_tells_the_model_what_to_do_with_it() -> None:
    prompt = dr.DEFAULT_INSTRUCTIONS
    assert "cost_preference" in prompt
    # the rule must be a PREFERENCE, not a licence to serve a model that cannot
    # do the work — the router's standing contract.
    assert "cannot do the work" in prompt


# ---------------------------------------------------------------------------
# the config layer
# ---------------------------------------------------------------------------


def test_the_config_ships_none() -> None:
    assert rc.DEFAULTS["cost_weight"] == "none"


async def test_decision_settings_clamps_an_unknown_level(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _cfg() -> dict[str, Any]:
        return {**rc.DEFAULTS, "cost_weight": "highest"}

    monkeypatch.setattr(rc, "_config", _cfg)
    assert (await rc.decision_settings())["cost_weight"] == "none"


async def test_decision_settings_passes_a_known_level_through(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _cfg() -> dict[str, Any]:
        return {**rc.DEFAULTS, "cost_weight": "medium"}

    monkeypatch.setattr(rc, "_config", _cfg)
    assert (await rc.decision_settings())["cost_weight"] == "medium"
