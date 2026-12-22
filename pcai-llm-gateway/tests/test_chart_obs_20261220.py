"""2026-12-20 DB/perf round 2 — chart wiring + PG PVC PrometheusRule tests.

Pins the chart-observability slice of the round:

1. ENV WIRING — `helm template` renders every new `PCAI_LLM_*` env with the
   tracked chart default, each MOVES when its `settings.*` values path is set,
   and an explicit `0` renders "0" (the `hasKey` contract: `| default` treats 0
   as empty and would silently fall back to the image default). The removed
   `adminAuditDays` knob must NOT render: admin_audit / mcp_call_audit are
   hash-chained and never age-pruned.
2. ENV -> SETTINGS — the exact strings helm emits parse into the pydantic
   Settings fields the app reads (tail window / message cap / payload cap /
   canonical undistilled age-out / agent_eval age-out / embedding TTL).
3. VALUES PARITY — tracked `helm/values.yaml` carries the documented defaults;
   the active G2 site file (when present) renders its aggressive posture.
4. PROMETHEUSRULE — the two embedded-Postgres PVC capacity alerts render with
   the right selectors, thresholds, durations and severities, and the release
   namespace is templated into the selector, metadata and annotations.

2026-12-21 AUDIT (z7-chart-hygiene wave) UPDATES — the chart defaults moved
from keep-forever to BOUNDED-BY-DEFAULT (agreed with Z6): traceDays 30,
conversationDays 90, canonicalDays 30, canonicalUndistilledDays 14,
agentEvalDays 30, embedding ttlS 604800. The three day knobs switched to
hasKey guards so an explicit 0 (keep forever) still renders. New env pairs
are pinned below; PCAI_LLM_METRICS_PUBLIC is NOT here (the default render has
metrics off — its wiring lives in tests/test_audit_2026_12_21_chart.py).
The g2 site file aligns to the fleet day/cache windows on 2026-12-21
(conversationDays 90, canonicalUndistilledDays 14, embedding ttlS 604800;
effectivePromptRetainDays stays 2 d) — its posture assertions pin that.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
HELM_CHART = REPO_ROOT / "helm"
VALUES_YAML = HELM_CHART / "values.yaml"
G2_YAML = HELM_CHART / "local" / "values.g2.yaml"
EXAMPLE_VALUES = HELM_CHART / "values-examples" / "values.g2.yaml"
DEPLOYMENT_TEMPLATE = HELM_CHART / "templates" / "deployment.yaml"

# The embedded StatefulSet volumeClaimTemplate is named pgdata, so its PVCs are
# pgdata-<statefulset>-<ordinal> (e.g. pgdata-pcai-llm-gateway-pg-0).
PVC_SELECTOR = 'persistentvolumeclaim=~"pgdata-.*"'

helm_skip = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm binary not on PATH (chart-render tests need it)",
)
# helm/local/ is GITIGNORED (a local site document, not part of the chart), so
# the G2 assertions skip — rather than fail — where that file is absent.
g2_skip = pytest.mark.skipif(
    not G2_YAML.is_file(),
    reason="helm/local/values.g2.yaml is a gitignored local site file",
)

# (env name, values path, chart default, G2 value, probe) — the probe is set
# through the SAME values path and must come back out of the rendered env.
KNOBS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "PCAI_LLM_EFFECTIVE_PROMPT_TAIL_MESSAGES",
        "settings.retention.effectivePromptTailMessages",
        "40",
        "12",
        "8",
    ),
    (
        "PCAI_LLM_EFFECTIVE_PROMPT_MESSAGE_CAP",
        "settings.retention.effectivePromptMessageCap",
        "2000",
        "1000",
        "750",
    ),
    (
        "PCAI_LLM_EFFECTIVE_PROMPT_TOTAL_CAP",
        "settings.retention.effectivePromptTotalCap",
        "65536",
        "16384",
        "8192",
    ),
    (
        "PCAI_LLM_RETENTION_CANONICAL_UNDISTILLED_DAYS",
        "settings.retention.canonicalUndistilledDays",
        "14",
        "14",
        "21",
    ),
    (
        "PCAI_LLM_RETENTION_AGENT_EVAL_DAYS",
        "settings.retention.agentEvalDays",
        "30",
        "30",
        "9",
    ),
    (
        "PCAI_LLM_EMBEDDING_CACHE_TTL_S",
        "settings.cache.embedding.ttlS",
        "604800",
        "604800",
        "3600",
    ),
    # 2026-12-21 audit defaults coordination: the three day windows moved from
    # 0 (keep forever) to bounded values; hasKey guards render them ALWAYS, and
    # an explicit 0 remains a working opt-out (see ZERO_KNOBS below). G2 local
    # carries 30 / 90 / 30 (aligned to the fleet defaults on 2026-12-21).
    (
        "PCAI_LLM_RETENTION_TRACE_DAYS",
        "settings.retention.traceDays",
        "30",
        "30",
        "45",
    ),
    (
        "PCAI_LLM_RETENTION_CONVERSATION_DAYS",
        "settings.retention.conversationDays",
        "90",
        "90",
        "45",
    ),
    (
        "PCAI_LLM_RETENTION_CANONICAL_DAYS",
        "settings.retention.canonicalDays",
        "30",
        "30",
        "45",
    ),
    # AUDIT-2026-12-21 P2-20: the chart never rendered the staleness floor the
    # code carries (config.py playbook_stale_after_days = 90) — now hasKey-wired.
    (
        "PCAI_LLM_PLAYBOOK_STALE_AFTER_DAYS",
        "settings.memory.playbookStaleAfterDays",
        "90",
        "90",
        "45",
    ),
)

# 0 is a documented kill-switch for these; hasKey must render "0", never drop the env.
ZERO_KNOBS: tuple[tuple[str, str], ...] = (
    ("PCAI_LLM_RETENTION_CANONICAL_UNDISTILLED_DAYS", "settings.retention.canonicalUndistilledDays"),
    ("PCAI_LLM_RETENTION_AGENT_EVAL_DAYS", "settings.retention.agentEvalDays"),
    ("PCAI_LLM_EFFECTIVE_PROMPT_TAIL_MESSAGES", "settings.retention.effectivePromptTailMessages"),
    ("PCAI_LLM_EFFECTIVE_PROMPT_TOTAL_CAP", "settings.retention.effectivePromptTotalCap"),
    ("PCAI_LLM_EMBEDDING_CACHE_TTL_S", "settings.cache.embedding.ttlS"),
    # 2026-12-21: the three day windows switched from truthiness to hasKey so the
    # new nonzero code default can be opted out of with an explicit 0.
    ("PCAI_LLM_RETENTION_TRACE_DAYS", "settings.retention.traceDays"),
    ("PCAI_LLM_RETENTION_CONVERSATION_DAYS", "settings.retention.conversationDays"),
    ("PCAI_LLM_RETENTION_CANONICAL_DAYS", "settings.retention.canonicalDays"),
    ("PCAI_LLM_PLAYBOOK_STALE_AFTER_DAYS", "settings.memory.playbookStaleAfterDays"),
)

PG_PVC_ALERTS: tuple[tuple[str, str, str, str], ...] = (
    ("GatewayPostgresPVCAlmostFull", "15m", "warning", r">\s*0\.80"),
    ("GatewayPostgresPVCFull", "5m", "critical", r">\s*0\.90"),
)


def _render(*extra: str) -> str:
    """`helm template` the chart with optional extra args; assert rc=0."""
    cmd = ["helm", "template", "pcai-llm-gateway", str(HELM_CHART), *extra]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"helm template failed: {r.stderr}"
    return r.stdout


def _docs(rendered: str) -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all(rendered) if isinstance(d, dict)]


def _env(rendered: str) -> dict[str, str]:
    """Container env as {name: value}; valueFrom entries are skipped."""
    for doc in _docs(rendered):
        if doc.get("kind") == "Deployment":
            env = doc["spec"]["template"]["spec"]["containers"][0]["env"]
            return {e["name"]: str(e["value"]) for e in env if "value" in e}
    pytest.fail("the render carries no Deployment")


def _prometheus_rule_doc(rendered: str) -> dict[str, Any]:
    rules = [d for d in _docs(rendered) if d.get("kind") == "PrometheusRule"]
    assert len(rules) == 1, f"expected exactly one PrometheusRule, got {len(rules)}"
    return rules[0]


def _prometheus_rules(rendered: str) -> dict[str, dict[str, Any]]:
    group = _prometheus_rule_doc(rendered)["spec"]["groups"][0]
    return {r["alert"]: r for r in group["rules"]}


# ---------------------------------------------------------------------------
# 1. chart wiring
# ---------------------------------------------------------------------------


@helm_skip
class TestChartWiring:
    def test_default_render_carries_every_new_env(self) -> None:
        env = _env(_render())
        for name, path, default, _g2, _probe in KNOBS:
            assert name in env, f"{name} is not rendered from {path}"
            assert env[name] == default, f"{name} rendered {env[name]!r}, expected {default!r}"

    def test_admin_audit_is_not_a_chart_knob(self) -> None:
        """admin_audit is hash-chained and NOT age-pruned: no env, no values key."""
        env = _env(_render())
        assert "PCAI_LLM_RETENTION_ADMIN_AUDIT_DAYS" not in env
        template = DEPLOYMENT_TEMPLATE.read_text()
        assert "ADMIN_AUDIT" not in template
        assert "adminAuditDays" not in template
        settings = yaml.safe_load(VALUES_YAML.read_text())["settings"]
        assert "adminAuditDays" not in settings["retention"]

    @pytest.mark.parametrize(("name", "path", "_default", "_g2", "probe"), KNOBS)
    def test_every_values_path_is_wired(self, name: str, path: str, _default: str, _g2: str, probe: str) -> None:
        """--set the documented values path and the env must follow."""
        env = _env(_render("--set", f"{path}={probe}"))
        assert env[name] == probe, f"{name} did not follow --set {path}={probe} (got {env[name]!r})"

    @pytest.mark.parametrize(("name", "path"), ZERO_KNOBS)
    def test_zero_kill_switches_render_zero(self, name: str, path: str) -> None:
        """An explicit 0 must render "0", not vanish (hasKey, never `| default`)."""
        env = _env(_render("--set", f"{path}=0"))
        assert name in env, f"{name} dropped when {path}=0; hasKey must keep the env"
        assert env[name] == "0", f"{name} rendered {env[name]!r} for {path}=0"

    @g2_skip
    def test_g2_local_values_render_aggressive_bounds(self) -> None:
        """The active G2 values file must reach the pod through the chart."""
        env = _env(_render("-f", str(G2_YAML)))
        for name, path, _default, g2, _probe in KNOBS:
            assert env[name] == g2, f"{name} ({path}) rendered {env[name]!r}, expected {g2!r}"
        # 2026-12-21: G2 aligned to the fleet day windows (30/90/30); only the
        # effective-prompt preview stays tighter than the 7-day chart default (2 d).
        assert env["PCAI_LLM_EFFECTIVE_PROMPT_RETAIN_S"] == "172800"
        assert env["PCAI_LLM_RETENTION_TRACE_DAYS"] == "30"
        assert env["PCAI_LLM_RETENTION_CONVERSATION_DAYS"] == "90"
        assert env["PCAI_LLM_RETENTION_CANONICAL_DAYS"] == "30"


@helm_skip
def test_values_guard_accepts_new_keys_in_their_sections(tmp_path: Path) -> None:
    """values-guard is a legacy-flat denylist: the new keys must render clean."""
    override = tmp_path / "site.yaml"
    override.write_text(
        "settings:\n"
        "  retention:\n"
        "    effectivePromptTailMessages: 12\n"
        "    effectivePromptMessageCap: 1000\n"
        "    effectivePromptTotalCap: 16384\n"
        "    canonicalUndistilledDays: 0\n"
        "    agentEvalDays: 30\n"
        "  cache:\n"
        "    embedding:\n"
        "      ttlS: 86400\n",
        encoding="utf-8",
    )
    env = _env(_render("-f", str(override)))
    assert env["PCAI_LLM_EFFECTIVE_PROMPT_TAIL_MESSAGES"] == "12"
    assert env["PCAI_LLM_EFFECTIVE_PROMPT_MESSAGE_CAP"] == "1000"
    assert env["PCAI_LLM_EFFECTIVE_PROMPT_TOTAL_CAP"] == "16384"
    assert env["PCAI_LLM_RETENTION_CANONICAL_UNDISTILLED_DAYS"] == "0"
    assert env["PCAI_LLM_RETENTION_AGENT_EVAL_DAYS"] == "30"
    assert env["PCAI_LLM_EMBEDDING_CACHE_TTL_S"] == "86400"


# ---------------------------------------------------------------------------
# 2. rendered env -> Settings (the app reads these exact strings)
# ---------------------------------------------------------------------------


@helm_skip
class TestRenderedEnvParsesIntoSettings:
    def _settings(self, env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Any:
        from pcai_llm.config import Settings

        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return Settings(database_url="postgresql://t:t@localhost/t")

    def test_chart_defaults_parse(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = self._settings(_env(_render()), monkeypatch)
        assert s.effective_prompt_tail_messages == 40
        assert s.effective_prompt_message_cap == 2000
        assert s.effective_prompt_total_cap == 65536
        # 2026-12-21 bounded-by-default chart defaults (were 7 / 0 / 0).
        assert s.retention_canonical_undistilled_days == 14
        assert s.retention_agent_eval_days == 30
        assert s.embedding_cache_ttl_s == 604800
        assert s.retention_trace_days == 30
        assert s.retention_conversation_days == 90
        assert s.retention_canonical_days == 30
        assert s.playbook_stale_after_days == 90

    @g2_skip
    def test_g2_posture_parses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = self._settings(_env(_render("-f", str(G2_YAML))), monkeypatch)
        assert s.effective_prompt_tail_messages == 12
        assert s.effective_prompt_message_cap == 1000
        assert s.effective_prompt_total_cap == 16384
        assert s.retention_canonical_undistilled_days == 14
        assert s.retention_agent_eval_days == 30
        assert s.embedding_cache_ttl_s == 604800
        # g2 local does not override the staleness floor -> chart default 90.
        assert s.playbook_stale_after_days == 90


# ---------------------------------------------------------------------------
# 3. values parity (tracked chart defaults)
# ---------------------------------------------------------------------------


class TestValuesParity:
    def test_tracked_values_carry_documented_defaults(self) -> None:
        data = yaml.safe_load(VALUES_YAML.read_text())
        settings = data["settings"]
        retention = settings["retention"]
        assert retention["effectivePromptTailMessages"] == 40
        assert retention["effectivePromptMessageCap"] == 2000
        assert retention["effectivePromptTotalCap"] == 65536
        # 2026-12-21 AUDIT defaults coordination (agreed with Z6): bounded by
        # default; 0 stays a working opt-out (hasKey guards in deployment.yaml).
        assert retention["traceDays"] == 30
        assert retention["conversationDays"] == 90
        assert retention["canonicalDays"] == 30
        assert retention["canonicalUndistilledDays"] == 14
        assert retention["agentEvalDays"] == 30
        assert "adminAuditDays" not in retention
        assert settings["cache"]["embedding"]["ttlS"] == 604800
        # AUDIT-2026-12-21 P2-20: the playbook staleness floor the code carries
        # (config.py playbook_stale_after_days = 90) is now a chart key.
        assert settings["memory"]["playbookStaleAfterDays"] == 90
        # AUDIT-2026-12-21: metrics.public gates the /metrics mount (Z3/Z6).
        assert data["metrics"]["public"] is True
        assert data["metrics"]["labels"] == {}
        # HELM-2 acknowledgement key (netpol + empty probeCidrs fail otherwise).
        assert data["networkPolicy"]["allowNoProbeRule"] is False
        # AUDIT P3: embedded-PG StatefulSet grace period key.
        assert data["database"]["embedded"]["terminationGracePeriodSeconds"] == 120


# ---------------------------------------------------------------------------
# 4. PrometheusRule: embedded-Postgres PVC capacity alerts (rendered)
# ---------------------------------------------------------------------------


@helm_skip
class TestPostgresPvcAlerts:
    def _render_rules(self, *extra: str) -> dict[str, dict[str, Any]]:
        return _prometheus_rules(_render("-f", str(EXAMPLE_VALUES), *extra))

    def test_existing_rules_are_kept(self) -> None:
        """Adding the PVC pair must not replace or drop the existing ruleset."""
        rules = self._render_rules()
        for alert in (
            "GatewayHighErrorRatio",
            "GatewayBreakerOpen",
            "GatewayBudgetRejectionsSpike",
            "GatewayMemoryFeedStalled",
            "GatewayMemoryFeedBacklogStuck",
            "GatewayMemoryFeedWriteFailures",
        ):
            assert alert in rules, f"existing rule {alert} missing from the rendered default ruleset"

    def test_pvc_alert_pair_thresholds_durations_and_severities(self) -> None:
        rules = self._render_rules()
        for alert, duration, severity, threshold in PG_PVC_ALERTS:
            assert alert in rules, f"{alert} missing from the rendered default ruleset"
            rule = rules[alert]
            assert rule["for"] == duration
            assert rule["labels"]["severity"] == severity
            assert re.search(threshold, rule["expr"]), f"{alert} must compare the ratio with {threshold}"
            assert PVC_SELECTOR in rule["expr"], f"{alert} must select the embedded-PG pgdata-* PVCs"
            assert "kubelet_volume_stats_used_bytes" in rule["expr"]
            assert "kubelet_volume_stats_capacity_bytes" in rule["expr"]
            assert rule["annotations"]["summary"]
            assert rule["annotations"]["description"]

    def test_release_namespace_is_templated(self) -> None:
        rendered = _render("-f", str(EXAMPLE_VALUES), "--namespace", "obs-ns")
        doc = _prometheus_rule_doc(rendered)
        assert doc["metadata"]["namespace"] == "obs-ns"
        rules = _prometheus_rules(rendered)
        for alert, _duration, _severity, _threshold in PG_PVC_ALERTS:
            rule = rules[alert]
            assert 'namespace="obs-ns"' in rule["expr"], f"{alert} must scope to the release namespace"
            assert "obs-ns" in rule["annotations"]["description"]
            assert "{{ $labels.persistentvolumeclaim }}" in rule["annotations"]["summary"], (
                "the $labels placeholder must reach Prometheus intact (raw-string passthrough)"
            )
