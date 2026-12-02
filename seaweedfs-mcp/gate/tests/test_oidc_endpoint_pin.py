"""The token endpoint is called by THIS PROCESS, so it must not be the public
origin a ``--hostname=<external host>`` Keycloak advertises.

2026-12-01 incident: discovery was fetched from the in-cluster headless Service,
which advertised the PUBLIC issuer for every endpoint (Keycloak hostname v2).
The code exchange then dialed the ingress host from inside the pod, hung for the
whole urllib timeout, and every sign-in landed on ``/?sso=error``:

    WARNING filer_gate.oidc_sso OIDC SSO code exchange failed
    (URLError: <urlopen error timed out>)

The module contract (see the design notes at the top of oidc_sso.py) is that the
external issuer URL is CLAIM-COMPARED only and never fetched, so the platform-CA
TLS gap cannot break sign-in.  These tests pin that contract: the endpoint the
server calls follows the discovery ORIGIN, the one the browser follows does not.
"""

from __future__ import annotations

import pytest

from filer_gate import oidc_sso

PRIVATE_PROVIDER = "http://keycloak-headless.keycloak.svc.cluster.local:8080/realms/UA/.well-known/openid-configuration"
PRIVATE_TOKEN = "http://keycloak-headless.keycloak.svc.cluster.local:8080/realms/UA/protocol/openid-connect/token"
PUBLIC_PROVIDER = "https://keycloak.example.com/realms/UA/.well-known/openid-configuration"
PUBLIC_AUTHZ = "https://keycloak.example.com/realms/UA/protocol/openid-connect/auth"
PUBLIC_TOKEN = "https://keycloak.example.com/realms/UA/protocol/openid-connect/token"

DISCOVERY = {"authorization_endpoint": PUBLIC_AUTHZ, "token_endpoint": PUBLIC_TOKEN}


@pytest.fixture(autouse=True)
def _clean_discovery_caches():
    """Every test starts cold: the discovery cache is per URL and per process."""
    for cache in (oidc_sso._discovery_cache, oidc_sso._discovery_negative, oidc_sso._pinned_warned):
        cache.clear()
    yield
    for cache in (oidc_sso._discovery_cache, oidc_sso._discovery_negative, oidc_sso._pinned_warned):
        cache.clear()


def test_a_private_provider_origin_pins_the_endpoint_the_server_calls():
    """Keycloak advertises https://keycloak.<domain>/... even over the in-cluster URL."""
    assert oidc_sso._pin_to_provider_origin(PUBLIC_TOKEN, PRIVATE_PROVIDER) == PRIVATE_TOKEN


def test_the_path_of_the_discovered_endpoint_is_preserved():
    pinned = oidc_sso._pin_to_provider_origin(PUBLIC_TOKEN, PRIVATE_PROVIDER)
    assert pinned.endswith("/realms/UA/protocol/openid-connect/token")


def test_a_public_provider_origin_is_never_rewritten(monkeypatch):
    """An external IdP's advertised origin is the only way in; leave it alone."""
    monkeypatch.setattr(oidc_sso, "_is_private_target", lambda host: False)
    assert oidc_sso._pin_to_provider_origin(PUBLIC_TOKEN, PUBLIC_PROVIDER) == PUBLIC_TOKEN


def test_an_endpoint_already_on_the_provider_origin_is_untouched():
    assert oidc_sso._pin_to_provider_origin(PRIVATE_TOKEN, PRIVATE_PROVIDER) == PRIVATE_TOKEN


def test_an_empty_endpoint_stays_empty():
    assert oidc_sso._pin_to_provider_origin("", PRIVATE_PROVIDER) == ""


def test_provider_config_pins_the_token_endpoint_but_not_the_authorization_one(monkeypatch):
    """The browser needs the public origin; the pod must never dial it."""
    monkeypatch.setenv("OIDC_SSO_PROVIDER_URL", PRIVATE_PROVIDER)
    monkeypatch.delenv("OIDC_SSO_AUTHORIZATION_ENDPOINT", raising=False)
    monkeypatch.delenv("OIDC_SSO_TOKEN_ENDPOINT", raising=False)
    monkeypatch.setattr(oidc_sso, "_fetch_discovery", lambda url, timeout: dict(DISCOVERY))
    authz, token = oidc_sso.provider_config()
    assert authz == PUBLIC_AUTHZ
    assert token == PRIVATE_TOKEN


def test_the_pin_survives_the_discovery_cache(monkeypatch):
    """A cached document must be pinned too, not just the freshly fetched one."""
    monkeypatch.setenv("OIDC_SSO_PROVIDER_URL", PRIVATE_PROVIDER)
    monkeypatch.delenv("OIDC_SSO_AUTHORIZATION_ENDPOINT", raising=False)
    monkeypatch.delenv("OIDC_SSO_TOKEN_ENDPOINT", raising=False)
    monkeypatch.setattr(oidc_sso, "_fetch_discovery", lambda url, timeout: dict(DISCOVERY))
    assert oidc_sso.provider_config()[1] == PRIVATE_TOKEN
    assert oidc_sso.provider_config()[1] == PRIVATE_TOKEN  # second call = cache hit


def test_an_explicit_token_endpoint_override_always_wins(monkeypatch):
    monkeypatch.setenv("OIDC_SSO_PROVIDER_URL", PRIVATE_PROVIDER)
    monkeypatch.setenv("OIDC_SSO_TOKEN_ENDPOINT", "http://pinned.test/token")
    monkeypatch.delenv("OIDC_SSO_AUTHORIZATION_ENDPOINT", raising=False)
    monkeypatch.setattr(oidc_sso, "_fetch_discovery", lambda url, timeout: dict(DISCOVERY))
    assert oidc_sso.provider_config()[1] == "http://pinned.test/token"


def test_both_explicit_endpoints_skip_discovery_entirely(monkeypatch):
    monkeypatch.setenv("OIDC_SSO_PROVIDER_URL", PRIVATE_PROVIDER)
    monkeypatch.setenv("OIDC_SSO_AUTHORIZATION_ENDPOINT", "http://pinned.test/auth")
    monkeypatch.setenv("OIDC_SSO_TOKEN_ENDPOINT", "http://pinned.test/token")

    def boom(url, timeout):
        raise AssertionError("discovery must not be fetched when both endpoints are set")

    monkeypatch.setattr(oidc_sso, "_fetch_discovery", boom)
    assert oidc_sso.provider_config() == ("http://pinned.test/auth", "http://pinned.test/token")
