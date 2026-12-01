"""Chart -> service env contract tests.

The chart and the two services are written by different hands. The only thing
binding them is the set of environment variable NAMES, and a rename on either
side fails silently: the gate would deny everyone, the MCP server would ignore a
chart knob. These tests render the chart, take the env the pod would actually
get, and assert the service parses it into the intended settings.

Run: python3 -m pytest tests/test_service_env_contract.py -q
"""

from __future__ import annotations

import importlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
HELM = shutil.which("helm")
GATE_SRC = ROOT / "gate" / "src"
MCP_SRC = ROOT / "mcp" / "src"

pytestmark = pytest.mark.skipif(
    HELM is None or not (GATE_SRC / "filer_gate").is_dir() or not (MCP_SRC / "seaweedfs_mcp").is_dir(),
    reason="helm or the services are not present",
)

SECRET_PLACEHOLDERS = {"accessKey": "AKIATEST", "secretKey": "secret-test", "api-keys": "k" * 40}


def _render_env(container_suffix: str, *extra: str) -> dict[str, str]:
    """Render the chart and return the env of the named container.

    Secret references are replaced by stand-ins, because what is under test is
    the variable NAME the chart publishes, not the Secret contents.
    """
    proc = subprocess.run(
        [HELM, "template", "t", str(ROOT / "helm"), *extra],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        if not doc["metadata"]["name"].endswith(container_suffix):
            continue
        container = doc["spec"]["template"]["spec"]["containers"][0]
        env: dict[str, str] = {}
        for item in container["env"]:
            if "value" in item:
                env[item["name"]] = item["value"]
            else:
                ref = item["valueFrom"]["secretKeyRef"]
                env[item["name"]] = SECRET_PLACEHOLDERS.get(ref["key"], "placeholder")
        return env
    raise AssertionError(f"no Deployment ending in {container_suffix!r} was rendered")


OIDC_FLAGS = (
    "--set", "filerGate.auth.mode=oidc",
    "--set", "filerGate.auth.oidc.issuer=https://keycloak.example/realms/UA",
    "--set", "filerGate.auth.oidc.adminGroups={seaweedfs-admins,platform-ops}",
    "--set", "ezua.authorizationPolicy.enabled=false",
)


def _gate_settings(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.syspath_prepend(str(GATE_SRC))
    module = importlib.import_module("filer_gate.config")
    importlib.reload(module)
    return module.Settings.from_env()


def test_gate_parses_the_charts_oidc_env(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _render_env("-filer-gate", *OIDC_FLAGS)
    settings = _gate_settings(monkeypatch, env)
    assert settings.auth_mode == "oidc"
    assert settings.oidc_admin_groups == ("seaweedfs-admins", "platform-ops")
    assert settings.oidc_groups_claim == "groups"
    assert settings.upstream_url.startswith("http://t-seaweedfs-filer-client.default.svc.cluster.local:8888")


def test_every_oidc_env_the_chart_sets_is_one_the_modules_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The vendored modules own these names; a chart-side rename is silent otherwise."""
    env = _render_env("-filer-gate", *OIDC_FLAGS)
    monkeypatch.syspath_prepend(str(GATE_SRC))
    import importlib

    # The prefix is read at IMPORT time, so set it before (re)loading the modules.
    monkeypatch.setenv("PCAI_OIDC_ENV_PREFIX", env["PCAI_OIDC_ENV_PREFIX"])
    identity = importlib.reload(importlib.import_module("filer_gate.oidc_identity"))
    sso = importlib.reload(importlib.import_module("filer_gate.oidc_sso"))

    # the names the modules will look up, derived by asking the modules themselves
    module_envs = {
        "OIDC_SSO_COOKIE_MAX_AGE": sso._env_name("OIDC_SSO_COOKIE_MAX_AGE"),
        "OIDC_SSO_CLIENT_ID": sso._env_name("OIDC_SSO_CLIENT_ID"),
        "OIDC_SSO_COOKIE_NAME": sso._env_name("OIDC_SSO_COOKIE_NAME"),
        "OIDC_ISSUER": identity._env_name("OIDC_ISSUER"),
        "OIDC_AUDIENCE": identity._env_name("OIDC_AUDIENCE"),
    }
    for label, resolved in module_envs.items():
        assert resolved in env, f"chart does not set {resolved} (module reads {label})"


def test_gate_parses_key_mode_and_branding(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _render_env("-filer-gate")
    settings = _gate_settings(monkeypatch, env)
    assert settings.auth_mode == "key"
    assert settings.admin_key_file == "/etc/filer-gate/admin-key"
    assert settings.branding_enabled is True
    assert settings.branding_title == "HPE Private Cloud AI"


def test_gate_reads_prefixed_group_env_as_a_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """An operator may set the fleet-style FILERGATE_OIDC_* names instead."""
    env = _render_env("-filer-gate", *OIDC_FLAGS)
    env.pop("GATE_OIDC_ADMIN_GROUPS")
    env["FILERGATE_OIDC_ADMIN_GROUPS"] = "ops-only"
    settings = _gate_settings(monkeypatch, env)
    assert settings.oidc_admin_groups == ("ops-only",)


def test_mcp_parses_the_charts_env() -> None:
    env = _render_env(
        "-mcp",
        "--set", "mcp.presignEndpoint=public",
        "--set", "mcp.maxReadBytes=32768",
        "--set", "mcp.allowWrite=true",
        "--set", "mcp.allowedBuckets={team-a,team-b}",
    )
    sys.path.insert(0, str(MCP_SRC))
    try:
        module = importlib.import_module("seaweedfs_mcp.s3store")
        config = module.S3Config.from_env(env)
    finally:
        sys.path.remove(str(MCP_SRC))
    assert config.endpoint == "http://t-seaweedfs-s3.default.svc.cluster.local:8333"
    assert config.public_endpoint == "https://seaweedfs-s3.\u0024{DOMAIN_NAME}"
    assert config.presign_endpoint == "public"
    assert config.max_read_bytes == 32768
    assert config.allow_write is True
    assert config.allowed_buckets == ("team-a", "team-b")




POLICY_FLAGS = (
    "--set", "identityPolicy.enabled=true",
    "--set", "identityPolicy.admins={swfs-admins}",
    "--set", "mcp.groupKeys.existingSecret=mcp-team-keys",
    *OIDC_FLAGS,
)


def test_gate_parses_the_identity_policy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The policy file path the chart publishes is the one the gate opens."""
    env = _render_env("-filer-gate", *POLICY_FLAGS)
    settings = _gate_settings(monkeypatch, env)
    assert settings.identity_policy_file == "/etc/seaweedfs-identity/policy.json"
    assert settings.identity_policy_enabled is True


def test_mcp_reads_the_identity_documents_the_chart_mounts() -> None:
    """Both document paths are asserted through the constants the server reads."""
    env = _render_env("-mcp", *POLICY_FLAGS)
    # mcp_auth lives at the package root (a hardlinked fleet file), the package under src/
    sys.path.insert(0, str(MCP_SRC))
    sys.path.insert(0, str(ROOT / "mcp"))
    try:
        server = importlib.import_module("seaweedfs_mcp.server")
    finally:
        sys.path.remove(str(ROOT / "mcp"))
        sys.path.remove(str(MCP_SRC))
    assert env[server.IDENTITY_POLICY_ENV] == "/etc/seaweedfs-identity/policy.json"
    assert env[server.GROUP_KEYS_ENV] == "/etc/mcp-group-keys/keys"


def test_mcp_defaults_are_read_only_and_cluster_signed() -> None:
    env = _render_env("-mcp")
    sys.path.insert(0, str(MCP_SRC))
    try:
        module = importlib.import_module("seaweedfs_mcp.s3store")
        config = module.S3Config.from_env(env)
    finally:
        sys.path.remove(str(MCP_SRC))
    assert config.allow_write is False
    assert config.presign_endpoint == "cluster"
    assert config.max_read_bytes == 65536
