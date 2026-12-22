"""Docs carry ONE current version: the chart version (2026-12-21, audit P2-16).

The tree drifted five ways before the 2026-12-21 wave (README 4.7.4, ROADMAP
4.7.4, DEPLOYMENT "matches chart 4.2.1", headers "Verified against the 4.2.1
working tree", LITELLM-COMPARISON "repo is at 4.9.2" vs chart/pyproject 4.10.3).
These asserts pin the agreement so bump_version.sh drift trips a test instead
of release notes:

1. Chart.yaml version is parsed (the source of truth alongside pyproject).
2. README / ROADMAP / DEPLOYMENT / headers / LITELLM-COMPARISON each carry it.
3. The current-version stamp LINES carry no stale 4.7.4 / 4.2.1 / 4.9.2 claim.
4. DEPLOYMENT names every retention/cache knob (audit P1-5/P2-21).
5. headers.md does not claim /v1/responses never relays (audit P2-21).

Historical "deployed v4.9.2" narrative mentions elsewhere in the docs are
intentionally NOT asserted against — they are dated history, not current-version
claims.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
CHART_YAML = REPO_ROOT / "helm" / "Chart.yaml"
README = REPO_ROOT / "README.md"
ROADMAP = REPO_ROOT / "documentation" / "ROADMAP.md"
DEPLOYMENT = REPO_ROOT / "documentation" / "DEPLOYMENT.md"
HEADERS = REPO_ROOT / "documentation" / "headers.md"
LLM_COMPARISON = REPO_ROOT / "documentation" / "LITELLM-COMPARISON.md"
RETENTION_DOC = REPO_ROOT / "documentation" / "FEATURES.md"

STALE = ("4.7.4", "4.2.1", "4.9.2")


def _chart_version() -> str:
    return str(yaml.safe_load(CHART_YAML.read_text())["version"])


def _stamp_line(path: Path, marker: str) -> str:
    for line in path.read_text().splitlines():
        if marker in line:
            return line
    raise AssertionError(f"{path.name}: no line containing {marker!r}")


def test_chart_version_is_semver_like() -> None:
    parts = _chart_version().split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts)


def test_readme_names_current_release() -> None:
    version = _chart_version()
    text = README.read_text()
    assert version in text
    assert f"pcai-llm-gateway-{version}.tar.gz" in text
    assert "4.7.4" not in text


def test_roadmap_names_current_release() -> None:
    version = _chart_version()
    text = ROADMAP.read_text()
    assert f"Current release:** {version}" in text or version in text
    for stale in STALE:
        assert stale not in text


def test_deployment_stamp_matches_chart_version() -> None:
    version = _chart_version()
    line = _stamp_line(DEPLOYMENT, "this document matches chart")
    assert version in line
    for stale in STALE:
        assert stale not in line


def test_headers_stamp_matches_chart_version() -> None:
    version = _chart_version()
    line = _stamp_line(HEADERS, "Verified against the")
    assert version in line
    for stale in STALE:
        assert stale not in line


def test_litellm_comparison_stamp_matches_chart_version() -> None:
    version = _chart_version()
    line = _stamp_line(LLM_COMPARISON, "this repo is at")
    assert version in line
    for stale in STALE:
        assert stale not in line


def test_deployment_names_every_retention_and_cache_knob() -> None:
    text = DEPLOYMENT.read_text()
    for knob in (
        "PCAI_LLM_RETENTION_TRACE_DAYS",
        "PCAI_LLM_RETENTION_CONVERSATION_DAYS",
        "PCAI_LLM_RETENTION_CANONICAL_DAYS",
        "PCAI_LLM_RETENTION_CANONICAL_UNDISTILLED_DAYS",
        "PCAI_LLM_RETENTION_AGENT_EVAL_DAYS",
        "PCAI_LLM_RETENTION_STICKINESS_DAYS",
        "PCAI_LLM_EMBEDDING_CACHE_TTL_S",
        "PCAI_LLM_EFFECTIVE_PROMPT_RETAIN_S",
        "PCAI_LLM_METRICS_PUBLIC",
    ):
        assert knob in text, knob


def test_features_documents_retention_contract() -> None:
    text = RETENTION_DOC.read_text()
    assert "Housekeeping and retention" in text
    assert "usage_ledger" in text
    assert "admin_audit" in text
    assert "mcp_call_audit" in text


def test_headers_does_not_claim_responses_never_relays() -> None:
    text = HEADERS.read_text()
    assert "(`/v1/embeddings`, `/v1/responses`, audio, rerank) never" not in text
    # the corrected claim: /v1/responses has its own server-side tool relay
    assert "/v1/responses" in text and "server-side tool relay" in text
