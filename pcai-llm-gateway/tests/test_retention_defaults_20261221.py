"""Retention defaults are bounded by default (2026-12-21, audit P1-5/P2-21).

Pins the agreed bounded-by-default fleet posture:

1. Settings() ships the agreed six defaults (not the pre-2026-12-21
   keep-forever zeros).
2. helm/values.yaml renders the same six as chart defaults (Z7 lands the
   values.yaml side in the same wave; if this parity fails, Z7 has not
   landed yet or landed different values).
3. The env names map: PCAI_LLM_EMBEDDING_CACHE_TTL_S parses into
   embedding_cache_ttl_s (env_prefix PCAI_LLM_).

UNCHANGED knobs are pinned too, so a future edit cannot silently move them:
effective_prompt_retain_s (7 d), retention_stickiness_days (14),
judge_verdict_retention_days (90), tool_approval_retention_days (30).
Never pruned by these knobs: usage_ledger, admin_audit, mcp_call_audit,
audit_chain_anchor.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
VALUES_YAML = REPO_ROOT / "helm" / "values.yaml"

RETENTION_DAY_KNOBS = {
    "retention_trace_days": 30,
    "retention_conversation_days": 90,
    "retention_canonical_days": 30,
    "retention_canonical_undistilled_days": 14,
    "retention_agent_eval_days": 30,
}


def test_settings_retention_defaults_are_bounded() -> None:
    from pcai_llm.config import Settings

    s = Settings()
    for field, expected in RETENTION_DAY_KNOBS.items():
        assert getattr(s, field) == expected, field
    assert s.embedding_cache_ttl_s == 604800


def test_settings_unchanged_retention_knobs() -> None:
    from pcai_llm.config import Settings

    s = Settings()
    assert s.effective_prompt_retain_s == 7 * 24 * 3600.0
    assert s.retention_stickiness_days == 14
    assert s.judge_verdict_retention_days == 90
    assert s.tool_approval_retention_days == 30


def test_metrics_public_defaults_false_and_maps_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from pcai_llm.config import Settings

    assert Settings().metrics_public is False
    monkeypatch.setenv("PCAI_LLM_METRICS_PUBLIC", "true")
    assert Settings().metrics_public is True


def test_embedding_cache_ttl_env_name_maps(monkeypatch: pytest.MonkeyPatch) -> None:
    from pcai_llm.config import Settings

    monkeypatch.setenv("PCAI_LLM_EMBEDDING_CACHE_TTL_S", "86400")
    assert Settings().embedding_cache_ttl_s == 86400


def test_zero_means_keep_forever_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from pcai_llm.config import Settings

    monkeypatch.setenv("PCAI_LLM_RETENTION_TRACE_DAYS", "0")
    assert Settings().retention_trace_days == 0


def test_chart_values_match_bounded_defaults() -> None:
    settings = yaml.safe_load(VALUES_YAML.read_text())["settings"]
    retention = settings["retention"]
    assert retention["traceDays"] == 30
    assert retention["conversationDays"] == 90
    assert retention["canonicalDays"] == 30
    assert retention["canonicalUndistilledDays"] == 14
    assert retention["agentEvalDays"] == 30
    assert settings["cache"]["embedding"]["ttlS"] == 604800
