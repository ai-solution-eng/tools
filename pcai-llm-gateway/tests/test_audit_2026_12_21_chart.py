"""AUDIT-2026-12-21 — z7-chart-hygiene wave: pins for the chart remediation.

Zone z7 (helm/** + .dockerignore): P2-15 (sync-conflict hygiene), P2-17
(HELM-1/2/3 netpol render guards + the sanitized hosted-trial examples), the
defaults coordination (bounded-by-default retention, PCAI_LLM_METRICS_PUBLIC),
and the chart P3s — PDB zero handling, .dockerignore globs, VirtualService
label source, ingress+ezua mutual exclusion, the ServiceMonitor labels hook,
the unknown-top-level-key guard, VS-timeout coherence, the embedded-PG grace
period and the NOTES retention posture line.

Rendered via subprocess helm (the pattern the other chart tests use): the
render tests SKIP with a clear message when the binary is absent. The static
checks (values layout, .helmignore, .dockerignore, examples) run without it.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
HELM_CHART = REPO_ROOT / "helm"
VALUES_YAML = HELM_CHART / "values.yaml"
HOSTED_YAML = HELM_CHART / "values-examples" / "values.hosted-trial.yaml"
HOSTED_SSO_YAML = HELM_CHART / "values-examples" / "values.hosted-trial-sso-prometheus.yaml"

helm_skip = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm binary not on PATH (chart-render tests need it)",
)


def _render(*extra: str) -> subprocess.CompletedProcess[str]:
    cmd = ["helm", "template", "t", str(HELM_CHART), *extra]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def _render_ok(*extra: str) -> str:
    r = _render(*extra)
    assert r.returncode == 0, f"helm template failed: {r.stderr}"
    return r.stdout


def _render_fail(*extra: str) -> str:
    r = _render(*extra)
    assert r.returncode != 0, "expected the render to FAIL (a silent no-op is the bug class here)"
    return r.stderr



def _render_notes(*extra: str) -> str:
    """NOTES section of helm install --dry-run=client (helm template omits it)."""
    cmd = ["helm", "install", "--dry-run=client", "t", str(HELM_CHART), *extra]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"helm install --dry-run=client failed: {r.stderr}"
    m = re.search(r"^NOTES:\n(.*)$", r.stdout, re.MULTILINE | re.DOTALL)
    assert m, "NOTES section missing from the dry-run output"
    return m.group(1)


def _docs(rendered: str) -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all(rendered) if isinstance(d, dict)]


def _deployment_env(rendered: str) -> dict[str, str]:
    for doc in _docs(rendered):
        if doc.get("kind") == "Deployment":
            env = doc["spec"]["template"]["spec"]["containers"][0]["env"]
            return {e["name"]: str(e["value"]) for e in env if "value" in e}
    pytest.fail("the render carries no Deployment")


def _netpols(rendered: str) -> list[dict[str, Any]]:
    return [d for d in _docs(rendered) if d.get("kind") == "NetworkPolicy"]


# Shared --set fragments (each tuple element is ONE argv token).
NETPOL_ON = ("--set", "networkPolicy.enabled=true")
# app=null REMOVES the chart's known-empty default — Helm map-merges site labels
# INTO values.yaml, so without it the rendered selector still requires app=ezaf-gateway.
GW_LABELS = ("--set", "networkPolicy.ingressGatewayLabels.app=null", "--set", "networkPolicy.ingressGatewayLabels.istio=ingressgateway")
NODE_CIDR = ("--set", "networkPolicy.probeCidrs[0]=192.0.2.11/32")
EZUA_ON = ("--set", "ezua.enabled=true", "--set", "ezua.virtualService.endpoint=gw.example.internal")
EMBEDDED_PG = ("--set", "database.embedded.enabled=true", "--set", "database.embedded.auth.existingSecret=pg-auth")



# ---------------------------------------------------------------------------
# P2-15 — sync-conflict hygiene
# ---------------------------------------------------------------------------


class TestSyncConflictHygiene:
    """AUDIT-2026-12-21 P2-15: the shipped pcai-llm-gateway-4.10.3.tar.gz
    carried two untracked sync-conflict snapshots of Chart.yaml/values.yaml
    (stale 4.10.0). The PCAI_LLM copies are DELETED; the hardlinked twins under
    pcai-solutions/tools/pcai-llm-gateway/helm/ are user-owned and deliberately
    NOT asserted here. .helmignore must now filter the class by pattern so the
    next package cannot repeat it — and the next release must re-package via
    helm-p (the existing tarball stays polluted until then; user action)."""

    def test_helmignore_filters_strays(self) -> None:
        text = (HELM_CHART / ".helmignore").read_text()
        assert "*.sync-conflict-*" in text
        assert "*.bak*" in text

    def test_no_sync_conflict_debris_left_in_chart_tree(self) -> None:
        # Scoped to the PACKAGED surface: helm/local/ is gitignored AND excluded
        # by .helmignore (local/), so the user-owned live backups there
        # (values.g2.yaml.bak-*) can never ship and are deliberately not flagged.
        packaged = [p for p in HELM_CHART.rglob("*") if "local" not in p.relative_to(HELM_CHART).parts]
        strays = sorted(p.name for p in packaged if p.is_file() and ".sync-conflict-" in p.name)
        baks = sorted(p.name for p in packaged if p.is_file() and ".bak" in p.name)
        assert strays == [], f"sync-conflict debris back in the chart tree: {strays}"
        assert baks == [], f"backup debris back in the chart tree: {baks}"


# ---------------------------------------------------------------------------
# P2-17 — HELM-1/2/3 netpol render guards
# ---------------------------------------------------------------------------


@helm_skip
class TestNetpolRenderGuards:
    """HELM-1/2/3 (AUDIT-2026-12-21 P2-17): the three silent netpol failures
    must now fail the render — or demand an explicit acknowledgement.

    HELM-1: the default ingressGatewayLabels {app: ezaf-gateway} match NO pod
        on G2 (verified 2026-11-02), so netpol-on-defaults blackholed the
        public path. Fail on the known-empty default while ezua is on and the
        baseline rules are active (a non-empty networkPolicy.ingress REPLACES
        the baseline — the labels are then moot and the guard stands down).
    HELM-2: enabled + EMPTY probeCidrs rendered no kubelet-probe rule (the
        pod never became Ready). Fail unless allowNoProbeRule acknowledges it.
    HELM-3: 0.0.0.0/0 (or ::/0) in probeCidrs is world-accessible on the app
        port EVEN WITH probeExceptCidrs (excepts only carve out the pod
        CIDR(s) listed). Fail; use real node CIDRs or replace the baseline."""


    def test_helm1_known_empty_gateway_labels_fail(self) -> None:
        err = _render_fail(*NETPOL_ON, *EZUA_ON)
        assert "known-empty key" in err
        assert "istio=ingressgateway" in err, "the failure must name the real G2 label"

    def test_helm1_real_labels_render(self) -> None:
        nets = _netpols(_render_ok(*NETPOL_ON, *NODE_CIDR, *GW_LABELS))
        assert len(nets) == 1, "embedded PG off -> exactly one NetworkPolicy"
        rule_i = nets[0]["spec"]["ingress"][0]
        assert rule_i["from"][0]["podSelector"] == {"matchLabels": {"istio": "ingressgateway"}}

    def test_helm1_baseline_replacement_stands_down(self) -> None:
        # Non-empty networkPolicy.ingress REPLACES the baseline: rule (i) never
        # renders, the label set is moot — the guard must not fire (this is the
        # g2-example posture).
        site = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        site.writelines(
            [
                "networkPolicy:\n",
                "  enabled: true\n",
                "  allowNoProbeRule: true\n",
                "  ingress:\n",
                "    - from:\n",
                "        - podSelector: {}\n",
                "      ports:\n",
                "        - port: 9200\n",
                "          protocol: TCP\n",
            ]
        )
        site.close()
        try:
            _render_ok("-f", site.name, *EZUA_ON)
        finally:
            Path(site.name).unlink(missing_ok=True)

    def test_helm1_merge_trap_fails(self) -> None:
        """The map-merge trap: adding the real label WITHOUT removing the
        known-empty default leaves {app: ezaf-gateway, istio: ingressgateway} —
        an AND-match no G2 pod carries. The guard must fail on the key in ANY
        combination, not only on the exact default map."""
        err = _render_fail(*NETPOL_ON, *NODE_CIDR, *EZUA_ON, "--set", "networkPolicy.ingressGatewayLabels.istio=ingressgateway")
        assert "known-empty key" in err
        assert "app: null" in err, "the failure must document the null-removal fix"

    def test_helm1_guard_covers_plain_ingress_too(self) -> None:
        # CV2 P3-4: any public path (ezua VirtualService OR a plain Ingress) is
        # served by ingress-controller pods that do not carry app=ezaf-gateway.
        # No public path at all -> the label set is moot (renders).
        _render_ok(*NETPOL_ON, *NODE_CIDR)
        err = _render_fail(*NETPOL_ON, "--set", "ingress.enabled=true", *NODE_CIDR)
        assert "known-empty key" in err, "the plain-Ingress public path must hit the HELM-1 guard too"

    def test_helm1_empty_or_null_labels_fail(self) -> None:
        # CV3 P3-3: nulling the known-empty key ALONE must not pass — an empty
        # matchLabels would match EVERY pod in the gateway namespace (or render null).
        err = _render_fail(*NETPOL_ON, *NODE_CIDR, *EZUA_ON, "--set", "networkPolicy.ingressGatewayLabels.app=null")
        assert "EMPTY" in err or "known-empty" in err
        err2 = _render_fail(*NETPOL_ON, *NODE_CIDR, *EZUA_ON, "--set", "networkPolicy.ingressGatewayLabels=null")
        assert "EMPTY" in err2 or "known-empty" in err2

    def test_helm2_empty_probe_cidrs_fail(self) -> None:
        err = _render_fail(*NETPOL_ON, *GW_LABELS)
        assert "renders no kubelet-probe allowance" in err
        assert "allowNoProbeRule" in err, "the acknowledgement key must be named"

    def test_helm2_ack_renders_without_probe_rule(self) -> None:
        nets = _netpols(_render_ok(*NETPOL_ON, *GW_LABELS, "--set", "networkPolicy.allowNoProbeRule=true"))
        assert len(nets) == 1
        cidrs = [
            f["ipBlock"]["cidr"]
            for r in nets[0]["spec"]["ingress"]
            for f in r.get("from") or []
            if "ipBlock" in f
        ]
        assert cidrs == [], "the ack renders the policy WITHOUT an ipBlock probe rule"


    def test_helm3_world_cidr_fails_even_with_excepts(self) -> None:
        err = _render_fail(
            *NETPOL_ON,
            *GW_LABELS,
            "--set", "networkPolicy.probeCidrs[0]=0.0.0.0/0",
            "--set", "networkPolicy.probeExceptCidrs[0]=10.0.0.0/8",
        )
        assert "world-accessible" in err

    def test_helm3_ipv6_world_cidr_fails(self) -> None:
        err = _render_fail(*NETPOL_ON, *GW_LABELS, "--set", "networkPolicy.probeCidrs[0]=::/0")
        assert "world-accessible" in err

    def test_hosted_trial_examples_are_sanitized(self) -> None:
        """HELM-3/HELM-1 on the examples: both hosted-trial files shipped
        probeCidrs [0.0.0.0/0] + except 10/8 (world-accessible 9200 under a
        default-deny header) and the known-empty gateway labels. Now: /32
        placeholders + the real gateway label set."""
        for path in (HOSTED_YAML, HOSTED_SSO_YAML):
            data = yaml.safe_load(path.read_text())
            np = data["networkPolicy"]
            assert np["enabled"] is True, f"{path.name}: netpol must stay on"
            cidrs = np["probeCidrs"]
            assert cidrs, f"{path.name}: probeCidrs must be non-empty (HELM-2 fails otherwise)"
            assert "0.0.0.0/0" not in cidrs and "::/0" not in cidrs, f"{path.name}: world CIDR back"
            assert all(str(c).endswith("/32") for c in cidrs), f"{path.name}: node CIDRs must be /32s"
            assert np["probeExceptCidrs"], f"{path.name}: the pod-CIDR carve-out must stay"
            labels = np["ingressGatewayLabels"]
            assert labels.get("app") is None, f"{path.name}: the known-empty default must be explicitly removed (app: null — Helm map-merges it in otherwise)"
            assert labels.get("istio") == "ingressgateway", f"{path.name}: the real G2 gateway-pod label must be set"


# ---------------------------------------------------------------------------
# Defaults coordination — metrics.public gate + NOTES retention posture
# ---------------------------------------------------------------------------


@helm_skip
class TestMetricsPublicGate:
    """AUDIT-2026-12-21: metrics.public (config metrics_public, Z6) — the app
    mounts /metrics only when metrics_enabled AND metrics_public. The env is
    rendered when metrics.enabled (chart-off = app-off as always)."""

    def test_absent_by_default(self) -> None:
        # metrics.enabled=false: no /metrics surface at all -> no env.
        assert "PCAI_LLM_METRICS_PUBLIC" not in _deployment_env(_render_ok())

    def test_renders_true_when_metrics_on(self) -> None:
        env = _deployment_env(_render_ok("--set", "metrics.enabled=true"))
        assert env["PCAI_LLM_METRICS_PUBLIC"] == "true"

    def test_false_reaches_the_pod(self) -> None:
        env = _deployment_env(_render_ok("--set", "metrics.enabled=true", "--set", "metrics.public=false"))
        assert env["PCAI_LLM_METRICS_PUBLIC"] == "false"

    def test_enabled_env_still_always_rendered(self) -> None:
        # chart-off = app-off: the ENABLED env renders even when metrics off.
        assert _deployment_env(_render_ok())["PCAI_LLM_METRICS_ENABLED"] == "false"



@helm_skip
class TestNotesRetentionWarning:
    """AUDIT-2026-12-21 P3(h): the bounded-by-default posture is visible at
    install time — one warning block naming the effective windows, present
    only while at least one window is non-zero."""

    def test_warning_present_on_bounded_defaults(self) -> None:
        notes = _render_notes()
        assert "BOUNDED-BY-DEFAULT RETENTION" in notes
        assert "traceDays=30" in notes
        assert "0 = keep forever" in notes

    def test_warning_tracks_every_active_prune(self) -> None:
        # CV2 P3-5: zeroing every chart day-window + the embedding TTL still
        # leaves model_stickiness pruning at its code default (14 d, env-only),
        # so the warning must stay up and name it; the embedding TTL is named too.
        notes = _render_notes(
            "--set", "settings.retention.traceDays=0",
            "--set", "settings.retention.conversationDays=0",
            "--set", "settings.retention.canonicalDays=0",
            "--set", "settings.retention.canonicalUndistilledDays=0",
            "--set", "settings.retention.agentEvalDays=0",
            "--set", "settings.retention.effectivePromptRetainDays=0",
            "--set", "settings.cache.embedding.ttlS=0",
        )
        assert "BOUNDED-BY-DEFAULT RETENTION" in notes, "stickiness (code default 14 d) still prunes"
        assert "model_stickiness" in notes
        assert "embeddingCacheTtlS=0" in notes
        assert "traceDays=30" not in notes, "zeroed windows must not be listed as active"

    def test_warning_names_stickiness_and_embedding_on_defaults(self) -> None:
        notes = _render_notes()
        assert "embeddingCacheTtlS=604800" in notes
        assert "model_stickiness" in notes


# ---------------------------------------------------------------------------
# P3(a) — PDB zero handling
# ---------------------------------------------------------------------------


@helm_skip
class TestPdbZeroHandling:
    """AUDIT-2026-12-21 P3(a): maxUnavailable used the sprig default idiom,
    rewriting an explicit 0 ("freeze evictions") to 1. hasKey for BOTH branches
    now; an explicit minAvailable: 0 stays honored; negative values fail."""

    def _pdb(self, rendered: str) -> dict[str, Any]:
        pdbs = [d for d in _docs(rendered) if d.get("kind") == "PodDisruptionBudget"]
        assert len(pdbs) == 1
        return pdbs[0]

    def test_max_unavailable_zero_honored(self) -> None:
        pdb = self._pdb(
            _render_ok("--set", "podDisruptionBudget.enabled=true", "--set", "deployment.replicaCount=2", "--set", "podDisruptionBudget.maxUnavailable=0")
        )
        assert pdb["spec"]["maxUnavailable"] == 0
        assert "minAvailable" not in pdb["spec"]

    def test_min_available_zero_honored(self) -> None:
        pdb = self._pdb(
            _render_ok("--set", "podDisruptionBudget.enabled=true", "--set", "deployment.replicaCount=2", "--set", "podDisruptionBudget.minAvailable=0")
        )
        assert pdb["spec"]["minAvailable"] == 0

    def test_default_max_unavailable_one(self) -> None:
        pdb = self._pdb(
            _render_ok("--set", "podDisruptionBudget.enabled=true", "--set", "deployment.replicaCount=2")
        )
        assert pdb["spec"]["maxUnavailable"] == 1

    def test_null_min_available_falls_through_to_max_unavailable(self) -> None:
        # CV2 P3-6: 'minAvailable: null' (the switch-to-maxUnavailable idiom)
        # must be treated as ABSENT — not rendered as an empty minAvailable:
        # that silently dropped maxUnavailable (and its negative check).
        site = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        site.write("podDisruptionBudget:\n  minAvailable: null\n  maxUnavailable: 0\n")
        site.close()
        try:
            pdb = self._pdb(
                _render_ok("-f", site.name, "--set", "podDisruptionBudget.enabled=true", "--set", "deployment.replicaCount=2")
            )
            assert "minAvailable" not in pdb["spec"]
            assert pdb["spec"]["maxUnavailable"] == 0
            err = _render_fail(
                "-f", site.name, "--set", "podDisruptionBudget.enabled=true", "--set", "deployment.replicaCount=2",
                "--set", "podDisruptionBudget.maxUnavailable=-1",
            )
            assert "is negative" in err, "a null minAvailable must not bypass the negative maxUnavailable check"
        finally:
            Path(site.name).unlink(missing_ok=True)


    def test_negative_min_available_fails(self) -> None:
        err = _render_fail("--set", "podDisruptionBudget.enabled=true", "--set", "deployment.replicaCount=2", "--set", "podDisruptionBudget.minAvailable=-1")
        assert "is negative" in err

    def test_negative_max_unavailable_fails(self) -> None:
        err = _render_fail("--set", "podDisruptionBudget.enabled=true", "--set", "deployment.replicaCount=2", "--set", "podDisruptionBudget.maxUnavailable=-1")
        assert "is negative" in err

    """AUDIT-2026-12-21 P3(d): ingress.enabled AND ezua.enabled both true
    rendered NOTHING (the Ingress is ezua-gated off) — a silent no-op. Fail."""


# ---------------------------------------------------------------------------
# P3(d) — ingress + ezua mutual exclusion
# ---------------------------------------------------------------------------


@helm_skip
class TestIngressEzuaMutualExclusion:
    def test_both_enabled_fails(self) -> None:
        err = _render_fail(
            "--set", "ingress.enabled=true",
            "--set", "ingress.host=gw.example.internal",
            *EZUA_ON,
        )
        assert "exactly ONE path" in err

    def test_ingress_alone_renders(self) -> None:
        docs = _docs(_render_ok("--set", "ingress.enabled=true", "--set", "ingress.host=gw.example.internal"))
        ingresses = [d for d in docs if d.get("kind") == "Ingress"]
        assert len(ingresses) == 1
        assert ingresses[0]["spec"]["rules"][0]["host"] == "gw.example.internal"

    def test_ezua_alone_renders_no_ingress(self) -> None:
        docs = _docs(_render_ok(*EZUA_ON))
        assert not [d for d in docs if d.get("kind") == "Ingress"]
        assert [d for d in docs if d.get("kind") == "VirtualService"]



# ---------------------------------------------------------------------------
# P3(c)/(e) — VirtualService label source + ServiceMonitor labels hook
# ---------------------------------------------------------------------------


@helm_skip
class TestVirtualServiceLabelSource:
    """AUDIT-2026-12-21 P3(c): hpe-ezua/app must come from .Chart.Name like
    every sibling template — a divergent deployment.appName must not let the
    VS escape the Kyverno vendor-label stamp."""

    def test_vs_label_follows_chart_name_not_app_name(self) -> None:
        docs = _render_ok(
            *EZUA_ON,
            "--set", "deployment.appName=custom-app",
        )
        vs = next(d for d in _docs(docs) if d.get("kind") == "VirtualService")
        labels = vs["metadata"]["labels"]
        assert labels["app"] == "custom-app"
        assert labels["hpe-ezua/app"] == "pcai-llm-gateway", "hpe-ezua/app must be .Chart.Name"



@helm_skip
class TestServiceMonitorLabelsHook:
    """AUDIT-2026-12-21 P3(e): metrics.labels — a site with a restrictive
    serviceMonitorSelector can adopt the ServiceMonitor without forking the
    chart (mirrors metrics.prometheusRule.labels)."""

    def test_default_labels(self) -> None:
        docs = _docs(_render_ok("--set", "metrics.enabled=true"))
        sm = next(d for d in docs if d.get("kind") == "ServiceMonitor")
        assert sm["metadata"]["labels"] == {"app": "pcai-llm-gateway"}

    def test_extra_labels_merge(self) -> None:
        docs = _docs(
            _render_ok("--set", "metrics.enabled=true", "--set", "metrics.labels.release=kube-prometheus-stack")
        )
        sm = next(d for d in docs if d.get("kind") == "ServiceMonitor")
        assert sm["metadata"]["labels"]["release"] == "kube-prometheus-stack"
        assert sm["metadata"]["labels"]["app"] == "pcai-llm-gateway"



# ---------------------------------------------------------------------------
# P3(f) — values-guard: top-level typos + VS-timeout coherence
# ---------------------------------------------------------------------------


@helm_skip
class TestValuesGuardTopLevelKeys:
    """AUDIT-2026-12-21 P3(f): a misspelled TOP-LEVEL key (hpa: for
    autoscaling:, pdb: for podDisruptionBudget, promRules: for the metrics
    rules) is silently ignored by Helm's merge — the same discard class the
    settings-scoped guard exists for. Fail instead. Plus the documented
    ezua.virtualService.timeout >= settings.upstream.timeoutS coupling."""

    @pytest.mark.parametrize("typo", ["hpa", "pdb", "promRules", "netpol", "ingrese"])
    def test_unknown_top_level_key_fails(self, typo: str) -> None:
        err = _render_fail("--set", f"{typo}.enabled=true")
        assert "unknown TOP-LEVEL key" in err
        assert typo in err, "the failure must name the offending key"

    def test_known_keys_render_clean(self) -> None:
        # The chart's own values (and every example) carry only known keys.
        _render_ok()


    def test_vs_timeout_below_upstream_fails(self) -> None:
        err = _render_fail(
            *EZUA_ON,
            "--set", "ezua.virtualService.timeout=60s",
            "--set", "settings.upstream.timeoutS=900",
        )
        assert "SHORTER than settings.upstream.timeoutS" in err

    def test_vs_timeout_at_or_above_renders(self) -> None:
        _render_ok(
            *EZUA_ON,
            "--set", "ezua.virtualService.timeout=900s",
            "--set", "settings.upstream.timeoutS=900",
        )

    def test_vs_timeout_minute_suffix_parsed(self) -> None:
        # 16m = 960s >= 900s -> coherent; 10m = 600s < 900s -> fail.
        _render_ok(
            *EZUA_ON,
            "--set", "ezua.virtualService.timeout=16m",
            "--set", "settings.upstream.timeoutS=900",
        )
        err = _render_fail(
            *EZUA_ON,
            "--set", "ezua.virtualService.timeout=10m",
            "--set", "settings.upstream.timeoutS=900",
        )
        assert "SHORTER" in err


    def test_vs_timeout_bare_seconds_parsed(self) -> None:
        # Bare number = seconds (Istio accepts both spellings).
        _render_ok(*EZUA_ON, "--set", "ezua.virtualService.timeout=1200", "--set", "settings.upstream.timeoutS=900")
        err = _render_fail(*EZUA_ON, "--set", "ezua.virtualService.timeout=600", "--set", "settings.upstream.timeoutS=900")
        assert "SHORTER" in err

    def test_guard_is_ezua_gated(self) -> None:
        # ezua off -> no VirtualService renders -> no coherence requirement.
        _render_ok("--set", "ezua.virtualService.timeout=10s", "--set", "settings.upstream.timeoutS=900")


# ---------------------------------------------------------------------------
# P3(g) — embedded-PG terminationGracePeriodSeconds
# ---------------------------------------------------------------------------


@helm_skip
class TestEmbeddedPgGrace:
    """AUDIT-2026-12-21 P3(g): the embedded PG StatefulSet had the Kubernetes
    default 30s grace — SIGTERM mid-checkpoint -> SIGKILL -> crash-recovery
    window (WAL-safe but gateway-unavailable). Values-keyed, default 120."""

    def _sts(self, rendered: str) -> dict[str, Any]:
        sts = [d for d in _docs(rendered) if d.get("kind") == "StatefulSet"]
        assert len(sts) == 1
        return sts[0]


    def test_grace_renders_by_default(self) -> None:
        sts = self._sts(_render_ok(*EMBEDDED_PG))
        assert sts["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 120

    def test_grace_values_keyed(self) -> None:
        sts = self._sts(
            _render_ok(*EMBEDDED_PG, "--set", "database.embedded.terminationGracePeriodSeconds=300")
        )
        assert sts["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 300

    def test_grace_zero_is_honored(self) -> None:
        # CV2 P3-7: 0 is a legal k8s grace (immediate SIGKILL) and must render,
        # not be dropped by with-truthiness.
        sts = self._sts(
            _render_ok(*EMBEDDED_PG, "--set", "database.embedded.terminationGracePeriodSeconds=0")
        )
        assert sts["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 0

    def test_grace_omitted_for_k8s_default(self) -> None:
        # A site file that nulls the key must not render "null" into the pod
        # spec — the field disappears and Kubernetes applies its 30s default.
        site = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        site.write("database:\n  embedded:\n    terminationGracePeriodSeconds: null\n")
        site.close()
        try:
            sts = self._sts(_render_ok("-f", site.name, *EMBEDDED_PG))
            assert "terminationGracePeriodSeconds" not in sts["spec"]["template"]["spec"]
        finally:
            Path(site.name).unlink(missing_ok=True)

    def test_no_statefulset_when_embedded_off(self) -> None:
        docs = _docs(_render_ok())
        assert not [d for d in docs if d.get("kind") == "StatefulSet"]



# ---------------------------------------------------------------------------
# P3(b) — .dockerignore globs
# ---------------------------------------------------------------------------


class TestDockerignoreGlobs:
    """AUDIT-2026-12-21 P3(b): exact names leaked .venv31410 (222MB),
    .scratch-perfsec (21MB) and .memory-rca into every build context (240MB+
    measured) — any future COPY . would bake them into the image."""

    def test_dockerignore_covers_the_growing_dirs(self) -> None:
        text = (REPO_ROOT / ".dockerignore").read_text()
        assert ".venv*/" in text, "glob over .venv/ + .venv312/ (covers .venv31410)"
        assert ".scratch*/" in text, "glob over .scratch/ (covers .scratch-perfsec etc.)"
        assert ".memory-rca/" in text

    def test_old_exact_venv_names_are_superseded(self) -> None:
        text = (REPO_ROOT / ".dockerignore").read_text()
        assert ".venv312/\n" not in text, "the exact .venv312/ rule is superseded by .venv*/"
        assert ".venv/\n" not in text, "the exact .venv/ rule is superseded by .venv*/"



# ---------------------------------------------------------------------------
# Defaults coordination — hasKey guards on the retention day windows
# ---------------------------------------------------------------------------


class TestRetentionHaskeyGuards:
    """AUDIT-2026-12-21 defaults coordination: the three retention day windows
    moved from truthiness to hasKey so an explicit 0 (keep forever) still
    renders against the new nonzero chart default."""

    def test_day_windows_use_haskey_not_truthiness(self) -> None:
        tpl = (HELM_CHART / "templates" / "deployment.yaml").read_text()
        for knob, env in (
            ("traceDays", "PCAI_LLM_RETENTION_TRACE_DAYS"),
            ("conversationDays", "PCAI_LLM_RETENTION_CONVERSATION_DAYS"),
            ("canonicalDays", "PCAI_LLM_RETENTION_CANONICAL_DAYS"),
        ):
            assert f'hasKey (.Values.settings.retention | default dict) "{knob}"' in tpl, (
                f"{env}: {knob} must be hasKey-guarded, not truthiness"
            )
            bad = "{{" + "- if .Values.settings.retention." + knob + " " + "}}"
            assert bad not in tpl, f"{env}: the old truthiness guard for {knob} is back"

    def test_values_yaml_carries_the_bounded_defaults(self) -> None:
        ret = yaml.safe_load(VALUES_YAML.read_text())["settings"]["retention"]
        assert ret["traceDays"] == 30
        assert ret["conversationDays"] == 90
        assert ret["canonicalDays"] == 30
        assert ret["canonicalUndistilledDays"] == 14
        assert ret["agentEvalDays"] == 30
        assert ret["effectivePromptRetainDays"] == 7, "the prompt-retain bound stays as-is"

