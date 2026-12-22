"""Workload profile units: shapes, gap draws, prompt construction, SLO checks."""

from __future__ import annotations

import math
import random
from types import SimpleNamespace

import pytest

from model_benchmarker import workload_profiles as wp


def test_profile_table_matches_use_case_shapes():
    assert wp.get_profile("chat").isl_tokens == 1024
    assert wp.get_profile("chat").osl_tokens == 256
    assert wp.get_profile("rag").isl_tokens == 8192
    assert wp.get_profile("rag").osl_tokens == 256
    assert wp.get_profile("coding").isl_tokens == 512
    assert wp.get_profile("coding").osl_tokens == 2048
    agentic = wp.get_profile("agentic")
    assert (agentic.isl_tokens, agentic.osl_tokens) == (32768, 512)
    assert (agentic.turns, agentic.shared_prefix_tokens, agentic.cache) == (10, 30720, "on")
    assert agentic.gap is not None and agentic.gap.where == "after_response"
    assert wp.get_profile("batch").slo == ()
    assert wp.get_profile("probe").osl_tokens == 1


def test_aliases_resolve_to_canonical_profile():
    assert wp.get_profile("reasoning").name == "coding"
    assert wp.get_profile("coding-agent").name == "agentic"
    assert wp.get_profile("tool-loop").name == "agentic"
    assert "reasoning" not in wp.PROFILES
    with pytest.raises(KeyError):
        wp.get_profile("nope")


def test_resolve_overrides_and_cache_arms():
    p = wp.resolve_profile("agentic", isl=8192, osl=256, turns=3, gap_median_ms=500, gap_sigma=0)
    assert (p.isl_tokens, p.osl_tokens, p.turns) == (8192, 256, 3)
    # shared/fresh ratio preserved when ISL is scaled for a smoke run
    assert p.shared_prefix_tokens == 7680
    assert p.cache == "on" and p.gap is not None
    assert p.gap.median_ms == 500 and p.gap.sigma == 0
    # cache off drops the shared prefix (the cold arm is all fresh tokens)
    off = wp.resolve_profile("agentic", isl=8192, osl=256, cache="off")
    assert off.cache == "off" and off.shared_prefix_tokens == 0
    # explicit shared prefix without --cache infers cache on
    on = wp.resolve_profile("chat", shared_prefix_tokens=256)
    assert on.cache == "on" and on.shared_prefix_tokens == 256
    # shared >= ISL is refused
    with pytest.raises(ValueError, match="smaller than ISL"):
        wp.resolve_profile("chat", isl=100, shared_prefix_tokens=100)
    with pytest.raises(ValueError, match="requires --cache on"):
        wp.resolve_profile("chat", shared_prefix_tokens=64, cache="off")


def test_gap_draw_is_seeded_lognormal_clamped_and_can_be_fixed():
    g = wp.GapSpec(median_ms=1500, sigma=0.9, min_ms=200, max_ms=30000, where="after_response")
    a = [g.draw_s(random.Random(7)) for _ in range(200)]
    b = [g.draw_s(random.Random(7)) for _ in range(200)]
    assert a == b  # seeded => reproducible
    assert all(0.2 <= x <= 30.0 for x in a)
    assert 0.9 < math.exp(sum(math.log(x) for x in a) / len(a)) < 6.0
    fixed = wp.GapSpec(median_ms=250, sigma=0, min_ms=0, max_ms=30000)
    assert fixed.draw_s(random.Random(1)) == 0.25
    assert wp.GapSpec(median_ms=0).draw_s(random.Random(1)) == 0.0
    with pytest.raises(ValueError):
        wp.GapSpec(median_ms=10, where="everywhere").validate()


def test_prompt_builder_hits_target_and_shared_prefix_is_identical():
    p = wp.resolve_profile("agentic", isl=512, osl=16, shared_prefix_tokens=448, cache="on", chars_per_token=5.0)
    a = wp.build_profile_messages(p, 0, random.Random(1))[0]["content"]
    b = wp.build_profile_messages(p, 4, random.Random(2))[0]["content"]
    assert len(a) == len(b) == 512 * 5
    shared_chars = 448 * 5
    assert a[:shared_chars] == b[:shared_chars]
    assert a[shared_chars:] != b[shared_chars:]  # per-request nonce/intro
    assert a.startswith("[shared-prefix]\n")
    assert "Task:" in a[shared_chars:]
    assert "Tool result (turn 5)" in b[shared_chars:]
    # cache-off: every request starts with a different nonce
    off = wp.resolve_profile("agentic", isl=512, osl=16, cache="off", chars_per_token=5.0)
    c = wp.build_profile_messages(off, 0, random.Random(1))[0]["content"]
    d = wp.build_profile_messages(off, 0, random.Random(2))[0]["content"]
    assert len(c) == len(d) == 512 * 5
    assert c[:28] != d[:28]
    # cache-on with zero shared prefix behaves like cold; still exact length
    no_shared = wp.resolve_profile("agentic", isl=512, osl=16, shared_prefix_tokens=0, chars_per_token=5.0)
    e = wp.build_profile_messages(no_shared, 0, random.Random(1))[0]["content"]
    assert len(e) == 512 * 5 and e.startswith("[instance ")


def _row(**kw):
    base = {
        "ctx": 32768,
        "users": 64,
        "task": "agentic",
        "failed": 0,
        "ttft": {"P50": 100.0, "P95": 200.0, "P99": 300.0, "P100": 400.0},
        "ttft_post": None,
        "tps": {"P50": 50.0, "P95": 60.0, "P99": 70.0, "P100": 80.0},
        "itl": None,
        "tpot": {"P50": 10.0, "P95": 20.0, "P99": 30.0, "P100": 40.0},
        "e2e": {"P50": 1000.0, "P95": 4000.0, "P99": 5000.0, "P100": 6000.0},
    }
    base.update(kw)
    return SimpleNamespace(**base)


def test_evaluate_slo_pass_fail_and_failures_never_pass():
    p = wp.get_profile("agentic")
    ok, failures = wp.evaluate_slo([_row()], p)
    assert ok and failures == []
    # E2E p95 above 5 s fails
    bad = _row(e2e={"P50": 1000.0, "P95": 6000.0, "P99": 7000.0, "P100": 8000.0})
    ok, failures = wp.evaluate_slo([bad], p)
    assert not ok and any("e2e_p95" in f for f in failures)
    # aggregate percentile is computed over successes only, so a failed
    # request must fail the gate even when the successful rows are perfect
    ok, failures = wp.evaluate_slo([_row(failed=2)], p)
    assert not ok and any("failed" in f for f in failures)
    # unmeasurable SLO metric is a failure, not a pass
    ok, failures = wp.evaluate_slo([_row(e2e=None)], p)
    assert not ok and any("unmeasurable" in f for f in failures)


def test_chat_and_rag_slo_metrics():
    chat = wp.get_profile("chat")
    row = _row(
        task="chat",
        ttft={"P50": 500.0, "P95": 900.0, "P99": 1200.0, "P100": 1500.0},
        tpot={"P50": 30.0, "P95": 50.0, "P99": 55.0, "P100": 60.0},
    )
    ok, failures = wp.evaluate_slo([row], chat)
    assert ok, failures
    slow = _row(task="chat", tpot={"P50": 30.0, "P95": 50.0, "P99": 75.0, "P100": 80.0})
    ok, failures = wp.evaluate_slo([slow], chat)
    assert not ok and any("tpot_p99" in f for f in failures)
    rag = wp.get_profile("rag")
    rag_row = _row(task="rag", ttft={"P50": 400.0, "P95": 900.0, "P99": 1500.0, "P100": 2500.0})
    ok, failures = wp.evaluate_slo([rag_row], rag)
    assert ok, failures


def test_shape_summary_contains_the_identity_fields():
    s = wp.shape_summary(wp.get_profile("agentic"))
    assert "profile=agentic" in s and "isl=32768" in s and "osl=512" in s
    assert "turns=10" in s and "shared_prefix=30720" in s and "cache=on" in s
    assert "lognormal(median=1500ms" in s and "e2e_p95<=5000ms" in s
