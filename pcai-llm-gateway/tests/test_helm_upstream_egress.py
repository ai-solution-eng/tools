"""Chart wiring for remote-endpoint egress (settings.upstream.externalProxy).

The default render must stay unchanged (no new env), externalProxy renders
PCAI_LLM_UPSTREAM_EXTERNAL_PROXY, and externalNoProxy renders its companion
only when set — an empty value must let the app apply its built-in
cluster/private no-proxy list, not render an empty env (which would proxy
the in-cluster fleet too).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
HELM_CHART = REPO_ROOT / "helm"

helm_skip = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm binary not on PATH (chart-render tests need it)",
)


def _render_docs(*extra: str) -> list[dict[str, Any]]:
    cmd = ["helm", "template", "pcai-llm-gateway", str(HELM_CHART), *extra]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"helm template failed: {r.stderr}"
    return [d for d in yaml.safe_load_all(r.stdout) if isinstance(d, dict)]


def _deployment_envs(docs: list[dict[str, Any]]) -> dict[str, str]:
    deps = [d for d in docs if d.get("kind") == "Deployment"]
    assert len(deps) == 1, f"expected exactly 1 Deployment, got {len(deps)}"
    env = deps[0]["spec"]["template"]["spec"]["containers"][0]["env"]
    return {e["name"]: e["value"] for e in env if "value" in e}


@helm_skip
def test_no_egress_env_by_default() -> None:
    envs = _deployment_envs(_render_docs())
    assert "PCAI_LLM_UPSTREAM_EXTERNAL_PROXY" not in envs
    assert "PCAI_LLM_UPSTREAM_EXTERNAL_NO_PROXY" not in envs


@helm_skip
def test_external_proxy_env_rendered() -> None:
    envs = _deployment_envs(_render_docs("--set", "settings.upstream.externalProxy=http://proxy.corp:8080"))
    assert envs["PCAI_LLM_UPSTREAM_EXTERNAL_PROXY"] == "http://proxy.corp:8080"
    # Empty externalNoProxy must NOT render: the app then uses its built-in
    # cluster/private list (rendering "" would proxy the in-cluster fleet).
    assert "PCAI_LLM_UPSTREAM_EXTERNAL_NO_PROXY" not in envs


@helm_skip
def test_no_host_aliases_by_default() -> None:
    deps = [d for d in _render_docs() if d.get("kind") == "Deployment"]
    assert len(deps) == 1
    assert "hostAliases" not in deps[0]["spec"]["template"]["spec"]


@helm_skip
def test_host_aliases_render() -> None:
    docs = _render_docs(
        "--set", "hostAliases[0].ip=203.0.113.10",
        "--set", "hostAliases[0].hostnames[0]=model.example.net",
    )
    deps = [d for d in docs if d.get("kind") == "Deployment"]
    assert deps[0]["spec"]["template"]["spec"]["hostAliases"] == [
        {"ip": "203.0.113.10", "hostnames": ["model.example.net"]}
    ]


@helm_skip
def test_external_no_proxy_env_rendered_when_set() -> None:
    envs = _deployment_envs(
        _render_docs(
            "--set",
            "settings.upstream.externalProxy=http://proxy.corp:8080",
            # --set-literal: the list contains commas, which --set parses as separators
            "--set-literal",
            "settings.upstream.externalNoProxy=.svc.cluster.local,10.0.0.0/8",
        )
    )
    assert envs["PCAI_LLM_UPSTREAM_EXTERNAL_NO_PROXY"] == ".svc.cluster.local,10.0.0.0/8"
