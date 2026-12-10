"""Per-endpoint API tokens (app/endpoint_tokens.py).

Why these exist
---------------
The mint is four objects (ServiceAccount, its token, an EzPolicy, an
EzPolicyBinding) and the revoke is three deletes.  A half-done mint leaves an
orphan nobody lists; a half-done revoke leaves an authorization object still in
force.  Both are pinned here, against a fake client, so the object shapes and the
ordering are contracts rather than hopes about the cluster.

No cluster and no network.
"""

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest

from model_manager.app import endpoint_tokens as et

NOW = 1_796_391_203.0  # 2026-12-04T13:33:23Z, the sample SA's creation time
NOW_MS = 1_796_391_203_000
SUFFIX = "a1b2"  # a deterministic stand-in for the per-mint random suffix
DEPLOYMENT = "glm-53-flash"
NAMESPACE = "project-user-isabelle-steinhauser"
RESOURCE = "glm-53-flash-predictor-project-user-isabelle-steinhauser"
SA = f"isvc-ep-1796391203000-{SUFFIX}"
POLICY = f"sa-{SA}"
BINDING = f"sa-{SA}-sa-ui-{SA}"


class FakeK8s:
    """The slice of K8sClient the token service uses, with a call log."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.service_accounts: dict[str, dict] = {}
        self.policies: dict[str, dict] = {}
        self.bindings: dict[str, dict] = {}
        self.fail_on: set[str] = set()

    def _maybe_fail(self, name: str) -> None:
        if name in self.fail_on:
            raise RuntimeError(f"{name} refused by the test")

    async def create_service_account(self, namespace, body):
        self._maybe_fail("create_service_account")
        name = body["metadata"]["name"]
        self.calls.append(("create_service_account", namespace, name))
        self.service_accounts[name] = {
            "name": name,
            "labels": dict(body["metadata"].get("labels") or {}),
            "created": "2026-12-04T13:33:23+00:00",
        }
        return self.service_accounts[name]

    async def get_service_account(self, namespace, name):
        self.calls.append(("get_service_account", namespace, name))
        return self.service_accounts.get(name)

    async def list_service_accounts(self, namespace, label_selector=""):
        self.calls.append(("list_service_accounts", namespace, label_selector))
        wanted = {}
        for part in (label_selector or "").split(","):
            if not part.strip():
                continue
            key, _, value = part.partition("=")
            wanted[key.strip()] = value.strip()
        return [
            sa
            for sa in self.service_accounts.values()
            if all((sa.get("labels") or {}).get(k) == v for k, v in wanted.items())
        ]

    async def delete_service_account(self, namespace, name):
        self._maybe_fail("delete_service_account")
        self.calls.append(("delete_service_account", namespace, name))
        self.service_accounts.pop(name, None)

    async def mint_service_account_token(self, namespace, name, expiration_seconds):
        self._maybe_fail("mint_service_account_token")
        self.calls.append(("mint_service_account_token", namespace, name, expiration_seconds))
        return {"token": f"token-for-{name}", "expiration": ""}

    async def create_custom_object(self, group, version, namespace, plural, body):
        self._maybe_fail(f"create_{plural}")
        name = body["metadata"]["name"]
        self.calls.append(("create_custom_object", plural, name))
        store = self.policies if plural == et.POLICY_PLURAL else self.bindings
        store[name] = body
        return body

    async def delete_custom_object(self, group, version, namespace, plural, name):
        self.calls.append(("delete_custom_object", plural, name))
        store = self.policies if plural == et.POLICY_PLURAL else self.bindings
        store.pop(name, None)


class NameConflict(RuntimeError):
    """A 409 AlreadyExists, shaped like the kubernetes client's ApiException."""

    status = 409


class CollidingK8s(FakeK8s):
    """Rejects the first create with a name conflict; succeeds afterwards."""

    def __init__(self):
        super().__init__()
        self.conflicts = 1

    async def create_service_account(self, namespace, body):
        name = body["metadata"]["name"]
        if self.conflicts:
            self.conflicts -= 1
            self.calls.append(("create_service_account", namespace, name))
            raise NameConflict(f'serviceaccounts "{name}" already exists')
        return await super().create_service_account(namespace, body)


def _service(k8s=None, **over):
    config = replace(et.EndpointTokenConfig(enabled=True), **over)
    return et.EndpointTokenService(k8s or FakeK8s(), config, clock=lambda: NOW)


# ---------------------------------------------------------------------------
# Names and labels
# ---------------------------------------------------------------------------


def test_resource_name_is_the_predictor_service_the_platform_uses():
    # The same string appears in the SA label, the ezrn and the OPA decision, so
    # it has to be derived one way.
    assert et.resource_name(DEPLOYMENT, NAMESPACE) == RESOURCE


def test_names_follow_the_platform_convention():
    assert et.service_account_name(NOW_MS, SUFFIX) == SA
    assert et.policy_name(SA) == POLICY
    assert et.binding_name(SA, "ui") == BINDING


def test_the_service_account_name_budget_keeps_the_label_key_legal_and_under_63():
    # 13-digit epoch-ms -> the fixed part is 8 + 13 + 1 = 22 characters.  The
    # SA name limit is 60, because the policy name f"sa-{sa}" is also a
    # label-key name segment (63 max), so the random suffix is 38 characters
    # and the name lands on 60 - inside the ServiceAccount's own 63 limit.
    fixed = len(et.SA_NAME_PREFIX) + len(str(NOW_MS)) + 1
    name = et.new_service_account_name(NOW_MS)
    suffix = name.rsplit("-", 1)[1]
    assert name.startswith(f"{et.SA_NAME_PREFIX}{NOW_MS}-")
    assert len(suffix) == et.SA_NAME_LIMIT - fixed
    assert set(suffix) <= set(et._RANDOM_ALPHABET)
    assert len(name) == et.SA_NAME_LIMIT
    assert len(name) <= et.SA_NAME_MAX == 63
    assert len(et.policy_name(name)) <= et.LABEL_KEY_NAME_MAX
    assert len(et.binding_name(name, et.DEFAULT_SA_NAMESPACE)) <= et.CRD_NAME_MAX


def test_the_random_suffix_is_base36_and_the_length_asked_for():
    suffix = et.random_name_suffix(4)
    assert len(suffix) == 4
    assert set(suffix) <= set(et._RANDOM_ALPHABET)


def test_two_mints_in_the_same_millisecond_get_different_names(monkeypatch):
    # The clock is fixed, so only the random tail can tell the credentials
    # apart - exactly the property the clock-only name did not have.
    suffixes = iter(["aaaa", "bbbb"])
    monkeypatch.setattr(et, "random_name_suffix", lambda _length: next(suffixes))
    k8s = FakeK8s()
    service = et.EndpointTokenService(k8s, et.EndpointTokenConfig(enabled=True), clock=lambda: NOW)
    first = asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    second = asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    assert first["service_account"] == f"{et.SA_NAME_PREFIX}{NOW_MS}-aaaa"
    assert second["service_account"] == f"{et.SA_NAME_PREFIX}{NOW_MS}-bbbb"
    assert len(k8s.service_accounts) == 2


def test_a_name_clash_is_retried_with_a_fresh_suffix(monkeypatch):
    # A retry must never reuse a name that already belongs to another token:
    # the second attempt carries a new suffix and builds all four objects.
    suffixes = iter(["aaaa", "bbbb"])
    monkeypatch.setattr(et, "random_name_suffix", lambda _length: next(suffixes))
    k8s = CollidingK8s()
    service = et.EndpointTokenService(k8s, et.EndpointTokenConfig(enabled=True), clock=lambda: NOW)
    minted = asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    created = [call[2] for call in k8s.calls if call[0] == "create_service_account"]
    assert created == [f"{et.SA_NAME_PREFIX}{NOW_MS}-aaaa", f"{et.SA_NAME_PREFIX}{NOW_MS}-bbbb"]
    assert minted["service_account"].endswith("-bbbb")
    assert minted["service_account"] in k8s.service_accounts


def test_a_long_service_account_namespace_still_mints():
    # The 63-character limit is the ServiceAccount name, not the binding: an
    # EzPolicyBinding name is a DNS subdomain (253), so a realistic long
    # namespace lengthens the binding and the mint succeeds.
    long_namespace = "project-user-andrew-bydlon"
    k8s = FakeK8s()
    service = et.EndpointTokenService(
        k8s, et.EndpointTokenConfig(enabled=True, service_account_namespace=long_namespace), clock=lambda: NOW
    )
    minted = asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    assert len(minted["service_account"]) <= et.SA_NAME_MAX
    assert minted["binding"] == et.binding_name(minted["service_account"], long_namespace)
    assert len(minted["binding"]) > et.SA_NAME_MAX
    assert len(minted["binding"]) <= et.CRD_NAME_MAX
    assert minted["service_account"] in k8s.service_accounts
    assert minted["binding"] in k8s.bindings


def test_only_a_crd_name_over_253_characters_is_refused():
    # Guard at the CRD DNS-subdomain limit only; unreachable for any real
    # namespace, but a clear error beats an opaque API-server rejection.
    k8s = FakeK8s()
    service = et.EndpointTokenService(
        k8s, et.EndpointTokenConfig(enabled=True, service_account_namespace="x" * 200), clock=lambda: NOW
    )
    with pytest.raises(et.EndpointTokenError, match="253-character"):
        asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    assert k8s.calls == []


def test_service_account_carries_the_four_labels_the_platform_filters_on():
    expires = et.expiry_ms(NOW_MS, 30)
    body = et.build_service_account(SA, RESOURCE, expires, POLICY)
    labels = body["metadata"]["labels"]
    assert labels[et.SA_LABEL_RESOURCE] == RESOURCE
    assert labels[et.SA_LABEL_EXPIRY] == str(expires)
    assert labels[et.SA_LABEL_AUTHZ] == "true"
    # The key encodes the policy name: it is the linkage marker the platform
    # uses, and without it the SA is an orphan nobody can find.
    assert labels[f"{et.POLICY_LABEL_PREFIX}{POLICY}"] == ""


def test_ez_policy_allows_read_and_write_on_exactly_one_ezrn():
    body = et.build_ez_policy(POLICY, RESOURCE)
    rule = body["spec"]["policies"][0]
    assert rule["operations"] == ["READ", "WRITE"]
    assert rule["permission"] == "allow"
    assert rule["resource"] == f"ezrn::solution-accelerator:{RESOURCE}:/"
    assert body["metadata"]["name"] == POLICY


def test_ez_policy_binding_names_the_policy_and_the_service_account():
    body = et.build_ez_policy_binding(BINDING, POLICY, SA, "ui")
    assert body["spec"]["policyRef"] == {
        "apiGroup": et.POLICY_GROUP,
        "kind": "EzPolicy",
        "name": POLICY,
    }
    assert body["spec"]["subjects"] == [{"kind": "ServiceAccount", "name": SA, "namespace": "ui"}]


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_config_defaults_are_off_and_match_the_platform():
    cfg = et.EndpointTokenConfig.from_env({})
    assert cfg.enabled is False  # minting credentials is opt-in
    assert cfg.service_account_namespace == "ui"
    assert cfg.policy_namespace == "ezuser-system"
    assert (cfg.default_days, cfg.max_days) == (30, 365)


def test_config_reads_the_chart_env():
    cfg = et.EndpointTokenConfig.from_env(
        {
            "ENDPOINT_TOKENS_ENABLED": "true",
            "ENDPOINT_TOKENS_SA_NAMESPACE": "tokens",
            "ENDPOINT_TOKENS_POLICY_NAMESPACE": "authz",
            "ENDPOINT_TOKENS_DEFAULT_DAYS": "7",
            "ENDPOINT_TOKENS_MAX_DAYS": "90",
        }
    )
    assert cfg.enabled is True
    assert cfg.service_account_namespace == "tokens"
    assert cfg.policy_namespace == "authz"
    assert (cfg.default_days, cfg.max_days) == (7, 90)


def test_a_default_longer_than_the_max_is_clamped():
    cfg = et.EndpointTokenConfig.from_env({"ENDPOINT_TOKENS_DEFAULT_DAYS": "365", "ENDPOINT_TOKENS_MAX_DAYS": "30"})
    assert cfg.default_days == 30


@pytest.mark.parametrize("days", [None, 0, -5, "x"])
def test_a_nonsense_lifetime_falls_back_to_the_default(days):
    assert _service().clamp_days(days) == 30


def test_a_lifetime_above_the_max_is_clamped():
    assert _service().clamp_days(9999) == 365


# ---------------------------------------------------------------------------
# Mint
# ---------------------------------------------------------------------------


def test_mint_creates_the_four_objects_in_order():
    k8s = FakeK8s()
    minted = asyncio.run(_service(k8s).mint(DEPLOYMENT, NAMESPACE))
    assert [call[0] for call in k8s.calls] == [
        "create_service_account",
        "mint_service_account_token",
        "create_custom_object",
        "create_custom_object",
    ]
    sa_name = minted["service_account"]
    assert sa_name.startswith(f"{et.SA_NAME_PREFIX}{NOW_MS}-")
    assert minted["token"] == f"token-for-{sa_name}"
    assert minted["policy"] == et.policy_name(sa_name)
    assert minted["binding"] == et.binding_name(sa_name, "ui")
    assert minted["resource"] == RESOURCE
    assert minted["days"] == 30
    assert minted["expires_at_ms"] == et.expiry_ms(NOW_MS, 30)
    assert minted["expires_at"].startswith("2027-01-03")


def test_mint_asks_for_a_token_that_expires_with_the_label():
    k8s = FakeK8s()
    minted = asyncio.run(_service(k8s).mint(DEPLOYMENT, NAMESPACE, 7))
    mint_call = next(call for call in k8s.calls if call[0] == "mint_service_account_token")
    assert mint_call[2] == minted["service_account"]
    assert mint_call[3] == 7 * 86_400
    labels = k8s.service_accounts[minted["service_account"]]["labels"]
    assert labels[et.SA_LABEL_EXPIRY] == str(minted["expires_at_ms"])


def test_mint_rolls_back_when_the_binding_cannot_be_created():
    # A ServiceAccount with no binding is an orphan; a policy with no binding is
    # a dangling reference.  Neither may survive a failed mint.
    k8s = FakeK8s()
    k8s.fail_on = {f"create_{et.BINDING_PLURAL}"}
    with pytest.raises(et.EndpointTokenError) as excinfo:
        asyncio.run(_service(k8s).mint(DEPLOYMENT, NAMESPACE))
    sa_name = next(call[2] for call in k8s.calls if call[0] == "create_service_account")
    assert "serviceaccount" in excinfo.value.partial
    assert sa_name not in k8s.service_accounts
    assert et.policy_name(sa_name) not in k8s.policies
    # Nothing survived, so the error says nothing about leftovers.
    assert "LEFT BEHIND" not in str(excinfo.value)


def test_mint_names_a_service_account_it_could_not_roll_back(caplog):
    # The leftover is a ServiceAccount whose token may still be valid: a
    # credential nobody lists.  Swallowing that is how a live unit ended up
    # with an orphan after a failed mint, so the error has to name it.
    caplog.set_level(logging.WARNING)
    k8s = FakeK8s()
    k8s.fail_on = {"mint_service_account_token", "delete_service_account"}
    with pytest.raises(et.EndpointTokenError) as excinfo:
        asyncio.run(_service(k8s).mint(DEPLOYMENT, NAMESPACE))
    sa_name = next(call[2] for call in k8s.calls if call[0] == "create_service_account")
    assert "LEFT BEHIND" in str(excinfo.value)
    assert sa_name in str(excinfo.value)
    # ...and the pod log carries it too, for whoever reads it later.
    assert sa_name in caplog.text


def test_mint_requires_a_deployment_and_namespace():
    with pytest.raises(et.EndpointTokenError):
        asyncio.run(_service().mint("", NAMESPACE))


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


def test_list_filters_by_the_resource_label(monkeypatch):
    # Both mints run at the same instant; the names still differ, so one
    # endpoint's token can never overwrite another's ServiceAccount.
    suffixes = iter(["aaaa", "bbbb"])
    monkeypatch.setattr(et, "random_name_suffix", lambda _length: next(suffixes))
    k8s = FakeK8s()
    service = _service(k8s)
    minted = asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    # A token for a different endpoint must not appear.
    asyncio.run(service.mint("other-model", "project-user-x"))
    tokens = asyncio.run(service.list_for(DEPLOYMENT, NAMESPACE))
    assert [token["service_account"] for token in tokens] == [minted["service_account"]]
    assert tokens[0]["resource"] == RESOURCE
    assert tokens[0]["expires_at_ms"] == et.expiry_ms(NOW_MS, 30)


def test_list_ignores_a_service_account_without_the_label():
    # isvc-ep-manual exists on a real unit with no labels; it must stay invisible.
    k8s = FakeK8s()
    k8s.service_accounts["isvc-ep-manual"] = {"name": "isvc-ep-manual", "labels": {}, "created": ""}
    assert asyncio.run(_service(k8s).list_for(DEPLOYMENT, NAMESPACE)) == []


# ---------------------------------------------------------------------------
# Revoke
# ---------------------------------------------------------------------------


def test_revoke_deletes_binding_then_policy_then_service_account():
    k8s = FakeK8s()
    service = _service(k8s)
    minted = asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    k8s.calls.clear()
    result = asyncio.run(service.revoke(minted["service_account"]))
    assert [call[0] for call in k8s.calls] == [
        "get_service_account",
        "delete_custom_object",
        "delete_custom_object",
        "delete_service_account",
    ]
    assert [call[1] for call in k8s.calls if call[0] == "delete_custom_object"] == [
        et.BINDING_PLURAL,
        et.POLICY_PLURAL,
    ]
    assert result["deleted"] == [minted["binding"], minted["policy"], minted["service_account"]]
    assert k8s.policies == {} and k8s.bindings == {} and k8s.service_accounts == {}


def test_revoke_refuses_a_name_that_is_not_an_endpoint_token():
    k8s = FakeK8s()
    k8s.service_accounts["default"] = {"name": "default", "labels": {}, "created": ""}
    with pytest.raises(et.EndpointTokenError, match="not an endpoint-token"):
        asyncio.run(_service(k8s).revoke("default"))
    assert k8s.calls == []  # refused before touching the cluster


def test_revoke_refuses_a_service_account_without_the_managed_label():
    k8s = FakeK8s()
    k8s.service_accounts["isvc-ep-manual"] = {"name": "isvc-ep-manual", "labels": {}, "created": ""}
    with pytest.raises(et.EndpointTokenError, match="not a managed endpoint token"):
        asyncio.run(_service(k8s).revoke("isvc-ep-manual"))
    assert k8s.service_accounts["isvc-ep-manual"] is not None


def test_revoke_of_a_missing_token_is_an_error_not_a_silent_ok():
    with pytest.raises(et.EndpointTokenError, match="no such endpoint token"):
        asyncio.run(_service().revoke(SA))


def test_revoke_tolerates_an_already_deleted_policy():
    # The UI deletes all three; a policy that is already gone must not stop the
    # ServiceAccount deletion, or the credential would stay live.
    k8s = FakeK8s()
    service = _service(k8s)
    minted = asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    k8s.policies.clear()
    k8s.bindings.clear()
    result = asyncio.run(service.revoke(minted["service_account"]))
    assert minted["service_account"] in result["deleted"]
    assert minted["service_account"] not in k8s.service_accounts


# ---------------------------------------------------------------------------
# Prune
# ---------------------------------------------------------------------------


def test_prune_dry_run_names_the_expired_without_deleting():
    k8s = FakeK8s()
    service = _service(k8s)
    minted = asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    later = NOW + 31 * 86_400
    result = asyncio.run(service.prune_expired(dry_run=True, now_ms=int(later * 1000)))
    assert [entry["service_account"] for entry in result["expired"]] == [minted["service_account"]]
    assert result["deleted"] == []
    assert minted["service_account"] in k8s.service_accounts


def test_prune_keeps_tokens_that_have_not_expired():
    k8s = FakeK8s()
    service = _service(k8s)
    minted = asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    result = asyncio.run(service.prune_expired(dry_run=False, now_ms=NOW_MS + 1_000))
    assert result["expired"] == []
    assert minted["service_account"] in k8s.service_accounts


def test_prune_deletes_what_it_reported():
    k8s = FakeK8s()
    service = _service(k8s)
    minted = asyncio.run(service.mint(DEPLOYMENT, NAMESPACE))
    later = NOW + 31 * 86_400
    result = asyncio.run(service.prune_expired(dry_run=False, now_ms=int(later * 1000)))
    assert result["deleted"] == [minted["service_account"]]
    assert k8s.service_accounts == {} and k8s.policies == {} and k8s.bindings == {}


# ---------------------------------------------------------------------------
# K8sClient glue
# ---------------------------------------------------------------------------
#
# These call the REAL client method against a fake CoreV1Api. The TokenRequest
# body is a dict on purpose: the generated model for that API group is
# AuthenticationV1TokenRequest in current kubernetes clients and V1TokenRequest
# in older ones, and binding to either name fails at runtime only -- which is
# exactly what a `client.V1TokenRequest` call did on a live unit.


class FakeCore:
    def __init__(self, response):
        self.response = response
        self.calls: list[dict] = []

    def create_namespaced_service_account_token(self, name, namespace, body):
        self.calls.append({"name": name, "namespace": namespace, "body": body})
        return self.response


class TokenResponse:
    def __init__(self, token, expiration):
        self.status = SimpleNamespace(token=token, expiration_timestamp=expiration)


def _client_with(response):
    from model_manager.app.k8s import K8sClient

    client = K8sClient(template_cm="", template_cm_ns="")
    core = FakeCore(response)
    client._core = core  # bypass start(): these tests never touch a cluster
    return client, core


def test_mint_token_sends_a_dict_body_and_reads_the_object_response():
    client, core = _client_with(TokenResponse("tok", None))
    result = asyncio.run(client.mint_service_account_token("ui", "isvc-ep-1", 86_400))
    assert result["token"] == "tok"
    body = core.calls[0]["body"]
    assert body["apiVersion"] == "authentication.k8s.io/v1"
    assert body["kind"] == "TokenRequest"
    assert body["spec"] == {"audiences": ["api"], "expirationSeconds": 86_400}


def test_mint_token_reads_a_dict_response_too():
    # The generated client returns a model when it knows the type and a dict
    # when it does not; both must work.
    client, _ = _client_with({"status": {"token": "tok2", "expirationTimestamp": "2027-01-03T13:33:23Z"}})
    result = asyncio.run(client.mint_service_account_token("ui", "isvc-ep-1", 60))
    assert result == {"token": "tok2", "expiration": "2027-01-03T13:33:23Z"}


def test_mint_token_refuses_an_empty_token():
    # An empty token would mint "successfully" and then 401 at the endpoint,
    # which says nothing about why.
    client, _ = _client_with(TokenResponse("", None))
    with pytest.raises(RuntimeError, match="returned no token"):
        asyncio.run(client.mint_service_account_token("ui", "isvc-ep-1", 60))


def test_prune_treats_a_missing_expiry_label_as_expired():
    # A ServiceAccount the platform minted before the label existed still has to
    # be reclaimable, or the leak is permanent.
    k8s = FakeK8s()
    k8s.service_accounts["isvc-ep-old"] = {
        "name": "isvc-ep-old",
        "labels": {et.SA_LABEL_AUTHZ: "true"},
        "created": "",
    }
    result = asyncio.run(_service(k8s).prune_expired(dry_run=True, now_ms=NOW_MS))
    assert [entry["service_account"] for entry in result["expired"]] == ["isvc-ep-old"]
