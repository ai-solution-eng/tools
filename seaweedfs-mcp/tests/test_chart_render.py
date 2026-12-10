"""Chart render contract tests.

Every assertion here corresponds to a wiring decision that a silent template
regression would otherwise undo: which Service the UI route points at, where the
admin key comes from, whether the MCP server can reach its S3 credentials, where
the identity policy and the MCP group keys are mounted, and which
misconfigurations must fail the render instead of deploying.

Run: python3 -m pytest tests/test_chart_render.py -q
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

HELM = shutil.which("helm")
ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "helm"
DOMAIN_VAR = "\u0024{DOMAIN_NAME}"

pytestmark = pytest.mark.skipif(HELM is None, reason="helm is not installed")


def render(*extra: str) -> list[dict]:
    """Render the chart and return the non-empty documents."""
    proc = subprocess.run(
        [HELM, "template", "t", str(CHART), *extra],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, f"helm template failed:\n{proc.stderr}"
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def render_failure(*extra: str) -> str:
    """Render expecting failure; return stderr."""
    proc = subprocess.run(
        [HELM, "template", "t", str(CHART), *extra],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode != 0, "expected the render to fail, but it succeeded"
    return proc.stderr


def of_kind(docs: list[dict], kind: str) -> list[dict]:
    return [d for d in docs if d.get("kind") == kind]


def named(docs: list[dict], kind: str, name: str) -> dict:
    for doc in of_kind(docs, kind):
        if doc["metadata"]["name"] == name:
            return doc
    raise AssertionError(f"{kind}/{name} not rendered; got {[d['metadata']['name'] for d in of_kind(docs, kind)]}")


def env_map(c: dict) -> dict[str, dict]:
    return {e["name"]: e for e in c.get("env", [])}


def container(docs: list[dict], name: str) -> dict:
    for workload in of_kind(docs, "Deployment") + of_kind(docs, "StatefulSet"):
        for c in workload["spec"]["template"]["spec"]["containers"]:
            if c["name"] == name:
                return c
    raise AssertionError(f"no container named {name}")


# --------------------------------------------------------------------------- #
# Shape
# --------------------------------------------------------------------------- #
def test_default_render_shape() -> None:
    docs = render()
    assert len(of_kind(docs, "Deployment")) == 3, "s3, filer-gate, mcp"
    assert len(of_kind(docs, "StatefulSet")) == 3, "master, volume, filer"
    assert len(of_kind(docs, "VirtualService")) == 2, "UI host + S3 host"
    assert len(of_kind(docs, "PodDisruptionBudget")) == 2, "volume + s3 only"


def test_helm_lint_passes() -> None:
    proc = subprocess.run([HELM, "lint", str(CHART)], capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr


# --------------------------------------------------------------------------- #
# The gate sits between the browser and the filer
# --------------------------------------------------------------------------- #
def test_ui_route_targets_the_gate_not_the_filer() -> None:
    docs = render()
    vs = named(docs, "VirtualService", "t-seaweedfs-filer")
    dest = vs["spec"]["http"][0]["route"][0]["destination"]
    assert dest["host"] == "t-seaweedfs-filer-gate.default.svc.cluster.local"
    assert dest["port"]["number"] == 8080


def test_gate_disabled_restores_the_direct_filer_route() -> None:
    docs = render("--set", "filerGate.enabled=false")
    vs = named(docs, "VirtualService", "t-seaweedfs-filer")
    assert vs["spec"]["http"][0]["route"][0]["destination"]["host"] == "t-seaweedfs-filer.default.svc.cluster.local"


def test_ui_route_timeout_is_configurable_and_off_by_default() -> None:
    """Without this the UI route inherits Istio's 15s default and cuts big transfers."""
    vs = named(render(), "VirtualService", "t-seaweedfs-filer")
    assert "timeout" not in vs["spec"]["http"][0]
    vs = named(render("--set", "ezua.virtualService.timeout=3600s"), "VirtualService", "t-seaweedfs-filer")
    assert vs["spec"]["http"][0]["timeout"] == "3600s"


def test_key_entry_session_lifetime_is_wired() -> None:
    env = env_map(container(render(), "filer-gate"))
    assert env["GATE_KEY_COOKIE_MAX_AGE"]["value"] == "43200"
    env = env_map(container(render("--set", "filerGate.auth.sessionMaxAgeSeconds=3600"), "filer-gate"))
    assert env["GATE_KEY_COOKIE_MAX_AGE"]["value"] == "3600"


def test_gate_upstream_is_the_in_cluster_filer_client() -> None:
    env = env_map(container(render(), "filer-gate"))
    assert env["UPSTREAM_URL"]["value"] == "http://t-seaweedfs-filer-client.default.svc.cluster.local:8888"


def test_admin_key_is_read_from_a_mounted_file() -> None:
    """A file (not an env value) is what makes Secret rotation restart-free."""
    gate = container(render(), "filer-gate")
    assert env_map(gate)["GATE_ADMIN_KEY_FILE"]["value"] == "/etc/filer-gate/admin-key"
    mounts = {m["name"]: m for m in gate["volumeMounts"]}
    assert mounts["gate-secrets"]["mountPath"] == "/etc/filer-gate"
    assert mounts["gate-secrets"]["readOnly"] is True


def test_oidc_env_is_namespaced_to_the_fleet_prefix() -> None:
    env = env_map(container(render(), "filer-gate"))
    assert env["PCAI_OIDC_ENV_PREFIX"]["value"] == "FILERGATE"


def test_oidc_mode_wires_sso_and_admin_groups() -> None:
    docs = render(
        "--set",
        "filerGate.auth.mode=oidc",
        "--set",
        "filerGate.auth.oidc.issuer=https://keycloak.example/realms/UA",
        "--set",
        "filerGate.auth.oidc.adminGroups={seaweedfs-admins,platform-ops}",
        "--set",
        "ezua.authorizationPolicy.enabled=false",
    )
    env = env_map(container(docs, "filer-gate"))
    assert env["FILERGATE_OIDC_ENABLED"]["value"] == "true"
    assert env["GATE_OIDC_ADMIN_GROUPS"]["value"] == "seaweedfs-admins,platform-ops"
    assert env["GATE_OIDC_GROUPS_CLAIM"]["value"] == "groups"
    assert env["FILERGATE_OIDC_SSO_REDIRECT_URI"]["value"] == f"https://seaweedfs.{DOMAIN_VAR}/oauth/oidc/callback"
    secret_ref = env["FILERGATE_OIDC_SSO_CLIENT_SECRET"]
    assert "value" not in secret_ref, "the client secret must never be a literal"
    assert secret_ref["valueFrom"]["secretKeyRef"]["key"] == "clientSecret"


def test_oidc_client_secret_comes_from_the_operator_supplied_secret() -> None:
    """When the operator names an existing Secret the chart must reference it by name.

    The default render falls back to the chart-managed gate Secret (lookup() keeps
    the value stable across upgrades); an operator-supplied Secret takes over
    wholesale: the env ref names it, and the chart-managed Secret carries no
    clientSecret of its own.
    """
    docs = render(
        "--set",
        "filerGate.auth.mode=oidc",
        "--set",
        "filerGate.auth.oidc.issuer=https://keycloak.example/realms/UA",
        "--set",
        "filerGate.auth.oidc.adminGroups={seaweedfs-admins}",
        "--set",
        "filerGate.auth.oidc.sso.clientId=seaweedfs-gate",
        "--set",
        "filerGate.auth.oidc.sso.clientExistingSecret=corp-oidc-secret",
        "--set",
        "ezua.authorizationPolicy.enabled=false",
    )
    env = env_map(container(docs, "filer-gate"))
    secret_ref = env["FILERGATE_OIDC_SSO_CLIENT_SECRET"]
    assert "value" not in secret_ref, "the client secret must never be a literal"
    assert secret_ref["valueFrom"]["secretKeyRef"]["name"] == "corp-oidc-secret"
    gate_secret = named(docs, "Secret", "t-seaweedfs-filer-gate")
    assert "clientSecret" not in gate_secret["stringData"]


def test_key_mode_renders_no_oidc_variables() -> None:
    env = env_map(container(render(), "filer-gate"))
    assert env["GATE_AUTH_MODE"]["value"] == "key"
    assert "FILERGATE_OIDC_ISSUER" not in env


def test_branding_theme_is_wired() -> None:
    env = env_map(container(render(), "filer-gate"))
    assert env["GATE_BRANDING_THEME"]["value"] == "auto"
    for mode in ("off", "light", "dark"):
        env = env_map(container(render("--set", f"filerGate.branding.theme={mode}"), "filer-gate"))
        assert env["GATE_BRANDING_THEME"]["value"] == mode


def test_branding_can_be_switched_off() -> None:
    env = env_map(container(render("--set", "filerGate.branding.enabled=false"), "filer-gate"))
    assert env["GATE_BRANDING_ENABLED"]["value"] == "false"
    assert "GATE_BRANDING_TITLE" not in env


# --------------------------------------------------------------------------- #
# MCP server: credentials, key file, no inline bytes
# --------------------------------------------------------------------------- #
def test_mcp_gets_discrete_s3_credentials() -> None:
    """The s3-config Secret stores the keys inside JSON; secretKeyRef needs them flat."""
    docs = render()
    env = env_map(container(docs, "mcp"))
    for var, key in (("S3_ACCESS_KEY", "accessKey"), ("S3_SECRET_KEY", "secretKey")):
        ref = env[var]["valueFrom"]["secretKeyRef"]
        assert ref["name"] == "t-seaweedfs-s3-config"
        assert ref["key"] == key
    secret = named(docs, "Secret", "t-seaweedfs-s3-config")
    assert "accessKey" in secret["stringData"]
    assert "secretKey" in secret["stringData"]


def test_operator_identity_secret_suppresses_the_chart_managed_s3_secret() -> None:
    """With s3.existingConfigSecret the chart renders no Secret carrying the keys.

    The default render inlines accessKey/secretKey in a chart-managed Secret
    (kept stable across upgrades by lookup()); setting s3.existingConfigSecret
    means the operator owns the identity Secret, and the chart must not
    duplicate key material into release storage. That render also requires
    mcp.s3.existingSecret (the chart cannot read flat keys out of the JSON).
    """
    docs = render(
        "--set",
        "s3.existingConfigSecret=corp-identity",
        "--set",
        "mcp.s3.existingSecret=corp-mcp-s3",
    )
    assert not [d for d in of_kind(docs, "Secret") if d["metadata"]["name"] == "t-seaweedfs-s3-config"]


def test_mcp_api_key_is_both_env_and_file() -> None:
    mcp = container(render(), "mcp")
    env = env_map(mcp)
    assert "valueFrom" in env["MCP_API_KEYS"]
    assert env["MCP_API_KEYS_FILE"]["value"] == "/etc/mcp-keys/api-keys"
    mounts = {m["name"]: m["mountPath"] for m in mcp["volumeMounts"]}
    assert mounts["mcp-keys"] == "/etc/mcp-keys"


def test_mcp_readiness_proves_s3_but_liveness_does_not() -> None:
    mcp = container(render(), "mcp")
    assert mcp["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert mcp["livenessProbe"]["httpGet"]["path"] == "/healthz"


def test_mcp_public_endpoint_follows_the_s3_route() -> None:
    env = env_map(container(render(), "mcp"))
    assert env["S3_PUBLIC_ENDPOINT"]["value"] == f"https://seaweedfs-s3.{DOMAIN_VAR}"
    assert "S3_PUBLIC_ENDPOINT" not in env_map(container(render("--set", "ezua.s3VirtualService.enabled=false"), "mcp"))


def test_mcp_write_tools_are_off_by_default() -> None:
    assert env_map(container(render(), "mcp"))["MCP_ALLOW_WRITE"]["value"] == "0"
    assert env_map(container(render("--set", "mcp.allowWrite=true"), "mcp"))["MCP_ALLOW_WRITE"]["value"] == "1"


def test_mcp_public_route_is_off_by_default_and_opt_in() -> None:
    assert len(of_kind(render(), "VirtualService")) == 2
    docs = render("--set", "mcp.virtualService.enabled=true", "--set", "mcp.virtualService.endpoint=mcp.example.com")
    assert len(of_kind(docs, "VirtualService")) == 3


# --------------------------------------------------------------------------- #
# Identity policy: one document, mounted into both enforcement points
# --------------------------------------------------------------------------- #
IDENTITY_POLICY_CM = "t-seaweedfs-identity-policy"
POLICY_MOUNT = "/etc/seaweedfs-identity"

OIDC_POLICY_BASE = (
    "--set",
    "filerGate.auth.mode=oidc",
    "--set",
    "filerGate.auth.oidc.issuer=https://keycloak.example/realms/UA",
    "--set",
    "ezua.authorizationPolicy.enabled=false",
)
# A valid policy-mode release: oidc mode, a non-empty policy, and the operator's
# group -> key Secret. Individual tests override one of these.
#: Policy mode without the group-key Secret: for tests that supply their own.
POLICY_ONLY = (
    "--set",
    "identityPolicy.enabled=true",
    "--set",
    "identityPolicy.admins={swfs-admins}",
    *OIDC_POLICY_BASE,
)
POLICY_FLAGS = (
    "--set",
    "identityPolicy.enabled=true",
    "--set",
    "identityPolicy.admins={swfs-admins}",
    *OIDC_POLICY_BASE,
    "--set",
    "mcp.groupKeys.existingSecret=mcp-team-keys",
)


def policy_document(docs: list[dict]) -> dict:
    """The policy JSON as the services will parse it."""
    return json.loads(named(docs, "ConfigMap", IDENTITY_POLICY_CM)["data"]["policy.json"])


def deployment_spec(docs: list[dict], name: str) -> dict:
    return named(docs, "Deployment", name)["spec"]["template"]["spec"]


def test_identity_policy_is_absent_when_disabled() -> None:
    docs = render()
    assert not [d for d in of_kind(docs, "ConfigMap") if d["metadata"]["name"] == IDENTITY_POLICY_CM]
    for component, env_name in (("filer-gate", "GATE_IDENTITY_POLICY_FILE"), ("mcp", "MCP_IDENTITY_POLICY_FILE")):
        c = container(docs, component)
        assert env_name not in env_map(c)
        assert "identity-policy" not in {m["name"] for m in c["volumeMounts"]}


def test_identity_policy_configmap_renders_the_policy_json() -> None:
    docs = render(
        *POLICY_FLAGS,
        "--set",
        "identityPolicy.groups.swfs-team-a={team-a,shared/team-a*}",
        "--set",
        "identityPolicy.groups.swfs-team-b={team-b}",
        "--set",
        "identityPolicy.admins={swfs-admins,platform-ops}",
        "--set",
        "identityPolicy.readonly={swfs-readers}",
        "--set",
        "identityPolicy.deny={*-secrets,team-a/private*}",
        "--set",
        "identityPolicy.uiPaths={/seaweedfsstatic/,/favicon.ico}",
    )
    doc = policy_document(docs)
    assert doc["version"] == 1
    assert doc["groups"] == {"swfs-team-a": ["team-a", "shared/team-a*"], "swfs-team-b": ["team-b"]}
    assert doc["admins"] == ["swfs-admins", "platform-ops"]
    assert doc["readonly"] == ["swfs-readers"]
    assert doc["deny"] == ["*-secrets", "team-a/private*"]
    assert doc["uiPaths"] == ["/seaweedfsstatic/", "/favicon.ico"]


def test_identity_policy_is_mounted_read_only_into_both_services() -> None:
    docs = render(*POLICY_FLAGS)
    for deployment, component, env_name in (
        ("t-seaweedfs-filer-gate", "filer-gate", "GATE_IDENTITY_POLICY_FILE"),
        ("t-seaweedfs-mcp", "mcp", "MCP_IDENTITY_POLICY_FILE"),
    ):
        c = container(docs, component)
        assert env_map(c)[env_name]["value"] == f"{POLICY_MOUNT}/policy.json"
        mounts = {m["name"]: m for m in c["volumeMounts"]}
        assert mounts["identity-policy"]["mountPath"] == POLICY_MOUNT
        assert mounts["identity-policy"]["readOnly"] is True
        # the whole ConfigMap, not a subPath: a subPath mount never refreshes in place
        assert "subPath" not in mounts["identity-policy"]
        volumes = {v["name"]: v for v in deployment_spec(docs, deployment)["volumes"]}
        assert volumes["identity-policy"]["configMap"]["name"] == IDENTITY_POLICY_CM


def test_existing_config_map_replaces_the_generated_one() -> None:
    docs = render(*POLICY_FLAGS, "--set", "identityPolicy.existingConfigMap=corp-identity-policy")
    assert not [d for d in of_kind(docs, "ConfigMap") if d["metadata"]["name"] == IDENTITY_POLICY_CM]
    for deployment, component, env_name in (
        ("t-seaweedfs-filer-gate", "filer-gate", "GATE_IDENTITY_POLICY_FILE"),
        ("t-seaweedfs-mcp", "mcp", "MCP_IDENTITY_POLICY_FILE"),
    ):
        assert env_map(container(docs, component))[env_name]["value"] == f"{POLICY_MOUNT}/policy.json"
        volumes = {v["name"]: v for v in deployment_spec(docs, deployment)["volumes"]}
        assert volumes["identity-policy"]["configMap"]["name"] == "corp-identity-policy"


def test_identity_policy_key_is_configurable() -> None:
    docs = render(*POLICY_FLAGS, "--set", "identityPolicy.configMapKey=team-policy.json")
    assert list(named(docs, "ConfigMap", IDENTITY_POLICY_CM)["data"]) == ["team-policy.json"]
    env = env_map(container(docs, "filer-gate"))
    assert env["GATE_IDENTITY_POLICY_FILE"]["value"] == f"{POLICY_MOUNT}/team-policy.json"


def test_mcp_group_keys_are_mounted_only_when_configured() -> None:
    mcp = container(render(), "mcp")
    assert "MCP_GROUP_KEYS_FILE" not in env_map(mcp)
    assert "mcp-group-keys" not in {m["name"] for m in mcp["volumeMounts"]}

    # A group key is a standalone credential, so the chart requires a policy with it.
    docs = render("--set", "mcp.groupKeys.existingSecret=mcp-team-keys", *POLICY_ONLY)
    mcp = container(docs, "mcp")
    assert env_map(mcp)["MCP_GROUP_KEYS_FILE"]["value"] == "/etc/mcp-group-keys/keys"
    mounts = {m["name"]: m for m in mcp["volumeMounts"]}
    assert mounts["mcp-group-keys"]["mountPath"] == "/etc/mcp-group-keys"
    assert mounts["mcp-group-keys"]["readOnly"] is True
    volumes = {v["name"]: v for v in deployment_spec(docs, "t-seaweedfs-mcp")["volumes"]}
    assert volumes["mcp-group-keys"]["secret"]["secretName"] == "mcp-team-keys"
    # the operator owns the keys: the chart renders no Secret for them
    assert not [d for d in of_kind(docs, "Secret") if "group" in d["metadata"]["name"]]
    env = env_map(
        container(
            render(
                "--set",
                "mcp.groupKeys.existingSecret=mcp-team-keys",
                "--set",
                "mcp.groupKeys.existingSecretKey=team-keys",
                *POLICY_ONLY,
            ),
            "mcp",
        )
    )
    assert env["MCP_GROUP_KEYS_FILE"]["value"] == "/etc/mcp-group-keys/team-keys"


def test_identity_policy_replaces_admin_groups_as_the_admission_list() -> None:
    """In policy mode admission comes from the policy, so oidc mode no longer needs adminGroups."""
    docs = render(*POLICY_FLAGS)
    assert env_map(container(docs, "filer-gate"))["GATE_OIDC_ADMIN_GROUPS"]["value"] == ""
    assert policy_document(docs)["admins"] == ["swfs-admins"]
    # without the policy the old lockout guard still fires
    assert "adminGroups" in render_failure(*OIDC_POLICY_BASE)


def test_identity_policy_can_gate_the_ui_without_the_mcp_server() -> None:
    docs = render(
        "--set",
        "mcp.enabled=false",
        "--set",
        "identityPolicy.enabled=true",
        "--set",
        "identityPolicy.admins={swfs-admins}",
        *OIDC_POLICY_BASE,
    )
    env = env_map(container(docs, "filer-gate"))
    assert env["GATE_IDENTITY_POLICY_FILE"]["value"] == f"{POLICY_MOUNT}/policy.json"
    assert not [d for d in of_kind(docs, "Deployment") if d["metadata"]["name"].endswith("-mcp")]


def test_identity_policy_supports_an_agent_only_release() -> None:
    """No browser UI is a supported shape: the MCP server is the only enforcement point."""
    docs = render(
        "--set",
        "filerGate.enabled=false",
        "--set",
        "mcp.groupKeys.existingSecret=mcp-team-keys",
        "--set",
        "identityPolicy.enabled=true",
        "--set",
        "identityPolicy.groups.swfs-team-a={team-a}",
    )
    env = env_map(container(docs, "mcp"))
    assert env["MCP_IDENTITY_POLICY_FILE"]["value"] == f"{POLICY_MOUNT}/policy.json"
    assert policy_document(docs)["groups"] == {"swfs-team-a": ["team-a"]}


@pytest.mark.parametrize(
    ("args", "needle"),
    [
        # key mode carries no group claim, so the policy could never admit anyone
        (
            ("--set", "identityPolicy.enabled=true", "--set", "identityPolicy.admins={swfs-admins}"),
            "identityPolicy.enabled requires filerGate.auth.mode=oidc",
        ),
        # nothing is deployed to enforce it (an MCP-only release is allowed)
        (
            (
                "--set",
                "identityPolicy.enabled=true",
                "--set",
                "filerGate.enabled=false",
                "--set",
                "mcp.enabled=false",
                "--set",
                "identityPolicy.admins={swfs-admins}",
            ),
            "identityPolicy.enabled requires filerGate.enabled or mcp.enabled",
        ),
        # an empty generated document denies every caller (fail closed)
        (
            ("--set", "identityPolicy.enabled=true", *OIDC_POLICY_BASE),
            "at least one entry in identityPolicy.groups or identityPolicy.admins",
        ),
        # without a group -> key map, agents silently keep the global allowlist
        (
            ("--set", "identityPolicy.enabled=true", "--set", "identityPolicy.admins={swfs-admins}", *OIDC_POLICY_BASE),
            "requires mcp.groupKeys.existingSecret",
        ),
        # a key map with no MCP server to read it
        (
            ("--set", "mcp.enabled=false", "--set", "mcp.groupKeys.existingSecret=mcp-team-keys"),
            "mcp.groupKeys.existingSecret is set but mcp.enabled is false",
        ),
        # a group key is a standalone credential: with no policy it would get
        # the deployment-wide access instead of its team's grants
        (
            ("--set", "mcp.groupKeys.existingSecret=mcp-team-keys"),
            "mcp.groupKeys.existingSecret requires identityPolicy.enabled",
        ),
    ],
)
def test_identity_policy_misconfigurations_fail_closed(args: tuple[str, ...], needle: str) -> None:
    stderr = render_failure(*args)
    assert needle in stderr, f"expected {needle!r} in the failure message, got: {stderr[-400:]}"


# --------------------------------------------------------------------------- #
# S3 identities and IAM
# --------------------------------------------------------------------------- #
def test_extra_identities_render_valid_json() -> None:
    docs = render(
        "--set",
        "s3.identities[0].name=team-a",
        "--set",
        "s3.identities[0].accessKey=team-a-key",
        "--set",
        "s3.identities[0].actions={Read:team-a,Write:team-a}",
    )
    raw = named(docs, "Secret", "t-seaweedfs-s3-config")["stringData"]["seaweedfs_s3_config"]
    parsed = json.loads(raw)
    assert [i["name"] for i in parsed["identities"]] == ["admin", "team-a"]
    team = parsed["identities"][1]
    assert team["credentials"][0]["accessKey"] == "team-a-key"
    assert team["actions"] == ["Read:team-a", "Write:team-a"]


def test_iam_config_flag_only_when_enabled() -> None:
    assert not any(a.startswith("-iam.config") for a in container(render(), "s3")["args"])
    args = container(render("--set", "s3.iam.enabled=true", "--set", "s3.iam.existingSecret=iam-doc"), "s3")["args"]
    assert "-iam.config=/etc/sw-iam/iam.json" in args


def test_s3_metrics_flag_follows_metrics_enabled() -> None:
    assert "-metricsPort=9327" in container(render(), "s3")["args"]
    assert not any(
        a.startswith("-metricsPort") for a in container(render("--set", "metrics.enabled=false"), "s3")["args"]
    )


# --------------------------------------------------------------------------- #
# Misconfigurations must fail the render, not deploy
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("args", "needle"),
    [
        (("--set", "filerGate.auth.mode=proxy"), "filerGate.auth.mode"),
        (
            (
                "--set",
                "filerGate.auth.mode=oidc",
                "--set",
                "filerGate.auth.oidc.issuer=https://kc/realms/UA",
                "--set",
                "ezua.authorizationPolicy.enabled=false",
            ),
            "adminGroups",
        ),
        (
            (
                "--set",
                "filerGate.auth.mode=oidc",
                "--set",
                "filerGate.auth.oidc.issuer=https://kc/realms/UA",
                "--set",
                "filerGate.auth.oidc.adminGroups={a}",
            ),
            "authorizationPolicy.enabled",
        ),
        (("--set", "s3.iam.enabled=true"), "s3.iam.existingSecret"),
        (("--set", "s3.existingConfigSecret=some-secret"), "mcp.s3.existingSecret"),
        (("--set", "mcp.enabled=true", "--set", "s3.enabled=false"), "s3.enabled"),
        (("--set", "mcp.presignEndpoint=public", "--set", "ezua.s3VirtualService.enabled=false"), "presignEndpoint"),
    ],
)
def test_misconfiguration_fails_closed(args: tuple[str, ...], needle: str) -> None:
    stderr = render_failure(*args)
    assert needle in stderr, f"expected {needle!r} in the failure message, got: {stderr[-400:]}"


# --------------------------------------------------------------------------- #
# Paste-replacement, dead knobs, and artifact freshness
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "example",
    sorted(p.name for p in (ROOT / "helm" / "values-examples").glob("values*.yaml")),
)
def test_every_values_example_renders_as_a_paste_document(example: str, tmp_path: Path) -> None:
    """An example is pasted AS values.yaml, so it must render on its own.

    Not a formality: `values.oidc-identity.yaml` was added because the OIDC posture
    had no example, and writing it surfaced a nil pointer in `mcp.yaml` — a key
    the chart always carried but a hand-written document may omit. This renders
    every example through the same path PCAI uses, so that class of omission
    fails here instead of at the customer.
    """
    chart = tmp_path / "chart"
    shutil.copytree(CHART, chart)
    shutil.copy(CHART / "values-examples" / example, chart / "values.yaml")
    proc = subprocess.run(
        [HELM, "template", "t", str(chart)], capture_output=True, text=True, timeout=180
    )
    assert proc.returncode == 0, f"{example} does not render as a paste document:\n{proc.stderr[-700:]}"


def test_a_stale_pasted_values_file_fails_with_a_sentence(tmp_path: Path) -> None:
    """On PCAI the pasted values REPLACE values.yaml, so a site file written before
    a block existed silently drops it. That must fail with a message, not with a
    nil-pointer raised by whichever template dereferences first."""
    chart = tmp_path / "chart"
    shutil.copytree(CHART, chart)
    lines = (chart / "values.yaml").read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("filerGate:"))
    end = next(
        i for i, line in enumerate(lines[start + 1 :], start + 1) if line and not line.startswith((" ", "#", "-"))
    )
    stale = "\n".join(lines[:start] + lines[end:]) + "\n"
    assert "filerGate:" not in stale, "the test failed to strip the block"
    (chart / "values.yaml").write_text(stale)
    assert "filerGate:" not in (chart / "values.yaml").read_text(), "write did not take effect"
    proc = subprocess.run([HELM, "template", "t", str(chart)], capture_output=True, text=True, timeout=180)
    assert proc.returncode != 0, "a values file missing a whole block must not render"
    # A readable failure that NAMES the missing block — not a nil-pointer from
    # whichever template happened to dereference first (Helm keeps rendering
    # after a template-level `fail`, so only schema validation runs early enough).
    assert "filerGate" in proc.stderr, proc.stderr[-400:]
    assert "nil pointer" not in proc.stderr, proc.stderr[-400:]


def test_mcp_always_pins_its_in_cluster_host_names() -> None:
    """Without MCP_EXTRA_ALLOWED_HOSTS the SDK's DNS-rebinding guard 421s every
    service-DNS caller while the pod still reports Ready."""
    env = env_map(container(render(), "mcp"))
    allowed = env["MCP_EXTRA_ALLOWED_HOSTS"]["value"]
    assert "t-seaweedfs-mcp.default.svc.cluster.local:8080" in allowed
    assert "t-seaweedfs-mcp:8080" in allowed
    docs = render("--set", "mcp.virtualService.enabled=true", "--set", "mcp.virtualService.endpoint=mcp.example.com")
    env = env_map(container(docs, "mcp"))
    assert env["MCP_HOSTNAME"]["value"] == "mcp.example.com"
    assert "t-seaweedfs-mcp.default.svc.cluster.local:8080" in env["MCP_EXTRA_ALLOWED_HOSTS"]["value"]


def test_mcp_extra_allowed_hosts_accepts_operator_entries() -> None:
    env = env_map(container(render("--set", "mcp.extraAllowedHosts={mcp.internal,mcp.internal:8443}"), "mcp"))
    assert "mcp.internal:8443" in env["MCP_EXTRA_ALLOWED_HOSTS"]["value"]


@pytest.mark.parametrize(
    ("args", "needle"),
    [
        (("--set", "filer.enabled=false"), "filerGate.enabled=false as well"),
        (("--set", "filerGate.port=9090"), "filerGate.port"),
        (("--set", "mcp.port=9090"), "mcp.port"),
        (("--set", "ezua.s3VirtualService.allowList.enabled=true"), "non-empty cidrs"),
    ],
)
def test_dead_knobs_and_open_combinations_fail_the_render(args: tuple[str, ...], needle: str) -> None:
    stderr = render_failure(*args)
    assert needle in stderr, f"expected {needle!r}, got: {stderr[-300:]}"


def test_oidc_egress_knobs_render_a_policy() -> None:
    assert not any(d["metadata"]["name"].endswith("-allow-idp-egress") for d in of_kind(render(), "NetworkPolicy"))
    docs = render(
        "--set",
        "networkPolicy.enabled=true",
        "--set",
        "networkPolicy.allowEgressNamespaces={keycloak}",
        "--set",
        "networkPolicy.allowEgressCIDRs={10.0.0.0/8}",
    )
    policy = named(docs, "NetworkPolicy", "t-seaweedfs-allow-idp-egress")
    assert policy["spec"]["policyTypes"] == ["Egress"]
    ports = {p["port"] for p in policy["spec"]["egress"][0]["ports"]}
    assert ports == {443, 8080}


def test_packaged_artifact_matches_the_tree() -> None:
    """A stale tarball ships a chart nobody tested. Re-run `helm package`."""
    version = yaml.safe_load((CHART / "Chart.yaml").read_text())["version"]
    artifact = ROOT / f"seaweedfs-{version}.tar.gz"
    if not artifact.exists():
        pytest.skip(f"no packaged artifact for chart {version}")
    with tarfile.open(artifact) as archive:
        # helm package re-serialises Chart.yaml (key order), so compare its version
        # rather than its bytes; everything else must be byte-identical.
        packed_chart = yaml.safe_load(archive.extractfile("seaweedfs/Chart.yaml").read())
        assert packed_chart["version"] == version, f"{artifact.name} carries chart {packed_chart['version']}"
        for rel in (
            "values.yaml",
            "values.schema.json",
            "templates/filer-gate.yaml",
            "templates/mcp.yaml",
            "templates/identity-policy.yaml",
            "templates/virtualservice.yaml",
            "templates/validate.yaml",
            "templates/NOTES.txt",
        ):
            packed = archive.extractfile(f"seaweedfs/{rel}").read().decode()
            assert packed == (CHART / rel).read_text(), (
                f"{rel} inside {artifact.name} differs from the tree — re-run: helm package helm -d ."
            )
        # binary asset: compare bytes, never decode
        assert archive.extractfile("seaweedfs/icon.png").read() == (CHART / "icon.png").read_bytes(), (
            f"icon.png inside {artifact.name} differs from the tree — re-run: helm package helm -d ."
        )


# --------------------------------------------------------------------------- #
# Turning a component off must remove it cleanly and silence its own validations
# --------------------------------------------------------------------------- #
def test_mcp_can_be_disabled_cleanly() -> None:
    docs = render("--set", "mcp.enabled=false")
    assert len(docs) == 18, "gate + core components only"
    assert not [d for d in docs if d["metadata"]["name"].endswith("-mcp")], "no MCP object may remain"
    rendered = subprocess.run(
        [HELM, "template", "t", str(CHART), "--set", "mcp.enabled=false"],
        capture_output=True,
        text=True,
        timeout=180,
    ).stdout
    assert "MCP_API_KEYS" not in rendered
    assert "seaweedfs-mcp" not in rendered
    # the toggle must also drop the Secret requirement that MCP imposes
    render("--set", "mcp.enabled=false", "--set", "s3.existingConfigSecret=someone-elses-secret")


def test_filer_gate_can_be_disabled_cleanly() -> None:
    docs = render("--set", "filerGate.enabled=false")
    assert len(docs) == 18, "MCP + core components only"
    assert not [d for d in docs if d["metadata"]["name"].endswith("-filer-gate")]
    vs = named(docs, "VirtualService", "t-seaweedfs-filer")
    assert vs["spec"]["http"][0]["route"][0]["destination"]["host"] == "t-seaweedfs-filer.default.svc.cluster.local"


@pytest.mark.parametrize(
    "args",
    [
        # a disabled component's knobs are inert, so they must not fail the render
        ("--set", "mcp.enabled=false", "--set", "mcp.port=9090"),
        (
            "--set",
            "mcp.enabled=false",
            "--set",
            "mcp.presignEndpoint=public",
            "--set",
            "ezua.s3VirtualService.enabled=false",
        ),
        ("--set", "filerGate.enabled=false", "--set", "filerGate.port=9090"),
        ("--set", "filerGate.enabled=false", "--set", "filerGate.auth.mode=oidc"),
    ],
)
def test_disabled_component_validations_do_not_fire(args: tuple[str, ...]) -> None:
    docs = render(*args)
    assert docs, "the rest of the chart must still render"


# --------------------------------------------------------------------------- #
# Where the chart-side images are published (fleet registry) and how they pull
# --------------------------------------------------------------------------- #
def test_chart_side_images_default_to_the_fleet_registry() -> None:
    """Every other fleet chart ships to ghcr.io/ai-solution-eng/<package>:v<version>."""
    docs = render()
    for component, repo in (("filer-gate", "seaweedfs-filer-gate"), ("mcp", "seaweedfs-mcp")):
        image = container(docs, component)["image"]
        assert image.startswith(f"ghcr.io/ai-solution-eng/{repo}:v"), image
    version = yaml.safe_load((CHART / "Chart.yaml").read_text())["version"]
    assert container(docs, "mcp")["image"].endswith(f":v{version}")
    # the upstream image must be untouched by that convention
    assert container(docs, "filer")["image"] == "chrislusf/seaweedfs:4.55"


def test_registry_override_still_works_for_air_gapped_mirrors() -> None:
    docs = render(
        "--set",
        "filerGate.image.registry=172.28.1.64/ezmeral-common",
        "--set",
        "mcp.image.registry=172.28.1.64/ezmeral-common",
    )
    assert container(docs, "filer-gate")["image"].startswith("172.28.1.64/ezmeral-common/seaweedfs-filer-gate:")
    assert container(docs, "mcp")["image"].startswith("172.28.1.64/ezmeral-common/seaweedfs-mcp:")


def test_image_pull_secrets_reach_every_pod() -> None:
    docs = render(
        "--set",
        "imagePullSecrets[0].name=ghcr-pull",
        "--set",
        "backup.enabled=true",
        "--set",
        "backup.source.existingSecret=s3-keys",
        "--set",
        "backup.destination.configSecret=rclone",
        "--set",
        "backup.destination.remote=offsite:seaweedfs-backup",
    )
    workloads = of_kind(docs, "Deployment") + of_kind(docs, "StatefulSet") + of_kind(docs, "CronJob")
    assert workloads, "nothing rendered"
    for workload in workloads:
        if workload["kind"] == "CronJob":
            spec = workload["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        else:
            spec = workload["spec"]["template"]["spec"]
        assert spec.get("imagePullSecrets") == [{"name": "ghcr-pull"}], workload["metadata"]["name"]


def test_image_pull_secrets_must_be_objects() -> None:
    """A bare string renders a pod spec Kubernetes rejects — fail at render time."""
    stderr = render_failure("--set", "imagePullSecrets={ghcr-pull}")
    assert "imagePullSecrets entries must be objects" in stderr, stderr[-300:]
