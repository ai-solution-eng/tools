"""Tests for the 2026-12 AEGIS hardening of the VENDORED OIDC modules
(gate/src/filer_gate/oidc_identity.py + oidc_sso.py).

The URL guard (scheme + host allowlist + no-redirect), the ``_sibling`` import
allowlist and the ``cookie_secure`` opt-out are fleet-module behaviour the gate depends
on but does not own, so they are pinned here: a module promotion that drops
the guard must fail this suite rather than silently re-open the SSRF surface.

Coverage:
  * the fail-closed URL guard (scheme + optional host allowlist) in both
    modules, including the real urllib fetch path over loopback http;
  * the _sibling non-literal-import allowlist (fail closed);
  * the cookie_secure one-time opt-out warning;
  * the deliberately-unchanged PKCE derivation (regression pin).
"""

from __future__ import annotations

import base64
import hashlib
import hmac as hmac_mod
import http.server
import json
import logging
import os
import sys
import threading
from pathlib import Path

#: A literal public IPv4 (no DNS round trip needed in the tests).
PUBLIC_IP = "93.184.216.34"


# ---------------------------------------------------------------------------
# env scrub + import path, BEFORE filer_gate is imported (mirror the gate
# conftest: the vendored modules read PCAI_OIDC_ENV_PREFIX at import time).
# ---------------------------------------------------------------------------
for _inherited in list(os.environ):
    if _inherited.startswith(("OIDC_", "RAG_OIDC_", "FILERGATE_", "GATE_")) or _inherited in (
        "PCAI_OIDC_ENV_PREFIX",
        "UPSTREAM_URL",
    ):
        os.environ.pop(_inherited, None)

_REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO_ROOT / "gate" / "src"))

import pytest  # noqa: E402

from filer_gate import oidc_identity, oidc_sso  # noqa: E402

# ---------------------------------------------------------------------------
# URL guard - oidc_identity (the JWKS fetch)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "file:///etc/hostname",
        "ftp://idp.example.com/keys",
        "gopher://127.0.0.1:25/",
        "http://",
        "https://",
        f"http://{PUBLIC_IP}/jwks",
        "http://idp.example.com/jwks",  # public host: https required (DNS or not)
        "http://169.254.169.254/latest/meta-data/",  # link-local: cloud metadata (P2)
        "http://169.254.10.10/",  # link-local: any host in 169.254.0.0/16
        "http://100.64.0.1/",  # CGNAT: is_private accepts it, the guard must not
        "http://0.0.0.0/",  # 0.0.0.0/8: is_private accepts it, the guard must not
    ],
)
def test_identity_guard_refuses_bad_urls(url):
    with pytest.raises(ValueError, match="OIDC URL rejected"):
        oidc_identity.assert_fetch_url_allowed(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://idp.example.com/realms/x/protocol/openid-connect/certs",
        "https://idp.test/certs",  # https is allowed even for an unresolvable host
        "http://localhost:8080/certs",
        "http://127.0.0.1:8080/certs",
        "http://[::1]:8080/certs",
        "http://keycloak-headless.keycloak.svc.cluster.local:8080/certs",
        "http://keycloak.svc/certs",
        "http://idp.local/certs",
        "http://10.1.2.3/certs",
        "http://192.168.7.7/certs",
        "http://172.16.0.9/certs",
    ],
)
def test_identity_guard_allows_https_and_private_http(url):
    assert oidc_identity.assert_fetch_url_allowed(url) is None


def test_identity_guard_allowlist_narrows(monkeypatch):
    monkeypatch.setenv(oidc_identity.URL_HOST_ALLOWLIST_ENV, "idp.example.com, .corp.internal")
    oidc_identity.assert_fetch_url_allowed("https://idp.example.com/certs")
    oidc_identity.assert_fetch_url_allowed("https://sub.idp.example.com/certs")
    oidc_identity.assert_fetch_url_allowed("https://idp.corp.internal/certs")
    with pytest.raises(ValueError, match="not in"):
        oidc_identity.assert_fetch_url_allowed("https://other.example.com/certs")
    with pytest.raises(ValueError, match="not in"):
        oidc_identity.assert_fetch_url_allowed("https://notidp.example.com/certs")
    # the allowlist narrows; it never relaxes the scheme rule
    with pytest.raises(ValueError, match="private/in-cluster"):
        oidc_identity.assert_fetch_url_allowed("http://idp.example.com/certs")


def test_identity_guard_allowlist_unset_is_inert(monkeypatch):
    monkeypatch.delenv(oidc_identity.URL_HOST_ALLOWLIST_ENV, raising=False)
    oidc_identity.assert_fetch_url_allowed("https://anything.example.com/certs")
    with pytest.raises(ValueError, match="OIDC URL rejected"):
        oidc_identity.assert_fetch_url_allowed(f"http://{PUBLIC_IP}/jwks")


def test_identity_is_private_target():
    assert oidc_identity._is_private_target("localhost")
    assert oidc_identity._is_private_target("Keycloak.SVC")
    assert oidc_identity._is_private_target("keycloak-headless.keycloak.svc.cluster.local")
    assert oidc_identity._is_private_target("idp.local")
    assert oidc_identity._is_private_target("127.0.0.1")
    assert oidc_identity._is_private_target("10.1.2.3")
    assert oidc_identity._is_private_target("192.168.7.7")
    assert not oidc_identity._is_private_target(PUBLIC_IP)
    assert not oidc_identity._is_private_target("")


# ---------------------------------------------------------------------------
# URL guard - oidc_sso (discovery + token exchange both flow through
# _urlopen, so one guard call covers both)
# ---------------------------------------------------------------------------


def test_sso_guard_refuses_discovery_file_scheme():
    with pytest.raises(ValueError, match="OIDC URL rejected"):
        oidc_sso._fetch_discovery("file:///etc/passwd", 1.0)


def test_sso_guard_refuses_public_http_token_exchange(monkeypatch, caplog):
    """A public-HTTP token endpoint is refused BEFORE any request is made."""
    monkeypatch.setenv(oidc_sso.AUTHZ_ENDPOINT_ENV, "https://idp.example.com/auth")
    monkeypatch.setenv(oidc_sso.TOKEN_ENDPOINT_ENV, f"http://{PUBLIC_IP}/token")
    with caplog.at_level(logging.WARNING, logger="filer_gate.oidc_sso"):
        assert oidc_sso.exchange_code("some-code") is None
    assert any("OIDC URL rejected" in r.getMessage() for r in caplog.records)


def test_sso_guard_discovery_loopback_http_still_works(monkeypatch):
    """The D22 in-cluster convention (plain http, in-cluster host) keeps working."""
    # the IdP advertises its PUBLIC origin (the Keycloak hostname-v2 case):
    # the server-called token endpoint must be pinned to the discovery origin
    document = json.dumps(
        {
            "authorization_endpoint": "https://keycloak.example.com/realms/UA/protocol/openid-connect/auth",
            "token_endpoint": "https://keycloak.example.com/realms/UA/protocol/openid-connect/token",
        }
    ).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(document)))
            self.end_headers()
            self.wfile.write(document)

        def log_message(self, *args):
            return

    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except OSError:
        pytest.skip("loopback sockets unavailable")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    oidc_sso._discovery_cache.clear()
    oidc_sso._discovery_negative.clear()
    try:
        monkeypatch.setenv(oidc_sso.PROVIDER_URL_ENV, f"http://127.0.0.1:{port}/.well-known/openid-configuration")
        authz, token = oidc_sso.provider_config()
        # plain-http loopback discovery passes the guard AND the token
        # endpoint is pinned to the (private) discovery origin, as designed
        assert token == f"http://127.0.0.1:{port}/realms/UA/protocol/openid-connect/token"
        assert authz.startswith("https://keycloak.example.com/")
    finally:
        server.shutdown()
        server.server_close()


def test_sso_guard_allowlist_narrows(monkeypatch):
    monkeypatch.setenv(oidc_sso.URL_HOST_ALLOWLIST_ENV, "keycloak.svc")
    oidc_sso.assert_fetch_url_allowed("http://keycloak.svc/certs")
    with pytest.raises(ValueError, match="not in"):
        oidc_sso.assert_fetch_url_allowed("https://other.example.com/certs")


# ---------------------------------------------------------------------------
# The real urllib fetch path (JWKS over loopback http) still works end to end
# ---------------------------------------------------------------------------


def _rsa_jwk() -> dict:
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nums = key.public_key().public_numbers()

    def b64(n: int) -> str:
        data = n.to_bytes((n.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    return {"kty": "RSA", "use": "sig", "kid": "zone-c-kid", "n": b64(nums.n), "e": b64(nums.e)}


def test_identity_fetch_jwks_refuses_file_scheme():
    """The guard fires before urllib can touch the filesystem."""
    with pytest.raises(ValueError, match="OIDC URL rejected"):
        oidc_identity._fetch_jwks("file:///etc/hostname", 1.0)


def test_identity_fetch_jwks_over_loopback_http_still_works():
    document = json.dumps({"keys": [_rsa_jwk()]}).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(document)))
            self.end_headers()
            self.wfile.write(document)

        def log_message(self, *args):
            return

    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except OSError:
        pytest.skip("loopback sockets unavailable")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        keys = oidc_identity._fetch_jwks(f"http://127.0.0.1:{server.server_address[1]}/certs", 5.0)
        assert keys == {"zone-c-kid": keys["zone-c-kid"]}
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# _sibling non-literal-import allowlist (fail closed)
# ---------------------------------------------------------------------------


def test_identity_sibling_refuses_unknown_names():
    with pytest.raises(ImportError, match="not an allowed pcai_utils sibling"):
        oidc_identity._sibling("os.path", required=False)
    with pytest.raises(ImportError, match="not an allowed pcai_utils sibling"):
        oidc_identity._sibling("subprocess")
    with pytest.raises(ImportError, match="not an allowed pcai_utils sibling"):
        oidc_identity._sibling("admin_registry.evil")


def test_identity_sibling_allowed_names_keep_their_contract():
    """Allowed-but-not-shipped keeps the historical missing-sibling shape."""
    assert oidc_identity._sibling("admin_registry", required=False) is None
    with pytest.raises(ImportError, match="No module named"):
        oidc_identity._sibling("clients_registry")


def test_sso_sibling_refuses_unknown_names():
    with pytest.raises(ImportError, match="not an allowed pcai_utils sibling"):
        oidc_sso._sibling("os.path")
    with pytest.raises(ImportError, match="not an allowed pcai_utils sibling"):
        oidc_sso._sibling("filer_gate.app")


def test_sso_sibling_allowed_name_still_resolves():
    assert oidc_sso._sibling("oidc_identity") is oidc_identity


# ---------------------------------------------------------------------------
# cookie_secure: default on, opt-out warns exactly once
# ---------------------------------------------------------------------------


def test_cookie_secure_defaults_on(monkeypatch):
    monkeypatch.delenv(oidc_sso.COOKIE_SECURE_ENV, raising=False)
    assert oidc_sso.cookie_secure() is True


def test_cookie_secure_optout_warns_exactly_once(monkeypatch, caplog):
    oidc_sso._cookie_secure_warned.clear()  # hermetic one-shot reset
    monkeypatch.setenv(oidc_sso.COOKIE_SECURE_ENV, "0")
    with caplog.at_level(logging.WARNING, logger="filer_gate.oidc_sso"):
        assert oidc_sso.cookie_secure() is False
        assert oidc_sso.cookie_secure() is False
    hits = [r for r in caplog.records if "Secure flag" in r.getMessage()]
    assert len(hits) == 1
    assert oidc_sso.COOKIE_SECURE_ENV in hits[0].getMessage()


# ---------------------------------------------------------------------------
# PKCE: the derivation is deliberately UNCHANGED (ACCEPTED) - regression pin
# ---------------------------------------------------------------------------


def test_pkce_verifier_derivation_unchanged(monkeypatch):
    monkeypatch.setenv(oidc_sso.CLIENT_SECRET_ENV, "test-client-secret")
    v = oidc_sso.pkce_verifier("state-123")
    assert len(v) == 43
    assert v == oidc_sso.pkce_verifier("state-123")  # deterministic per state
    assert v != oidc_sso.pkce_verifier("state-456")
    expected = (
        base64.urlsafe_b64encode(hmac_mod.new(b"test-client-secret", b"pkce:state-123", hashlib.sha256).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert v == expected


# ---------------------------------------------------------------------------
# Cross-validation round (2026-12-10): self-sibling, redirects, link-local,
# set-but-blank allowlist
# ---------------------------------------------------------------------------


def test_sibling_self_name_is_allowed():
    """P1: the fleet's own test file imports each module by its own name.

    Importing yourself back is idempotent (same sys.modules entry).
    """
    assert oidc_identity._sibling("oidc_identity") is oidc_identity
    assert oidc_sso._sibling("oidc_sso") is oidc_sso


def test_guard_refuses_cloud_metadata_ip():
    """P2 pinned: 169.254.169.254 is link-local — ipaddress.is_private
    accepts it, the outbound guard must not."""
    for mod in (oidc_identity, oidc_sso):
        with pytest.raises(ValueError, match="OIDC URL rejected"):
            mod.assert_fetch_url_allowed("http://169.254.169.254/latest/meta-data/")


def _redirect_server(location: str):
    """Loopback http server that 302-redirects EVERY request to `location`.

    `hits` records every request the server itself receives, so a test can
    prove the redirect target was never dialed.",
    """
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _reply(self):
            hits.append(self.path)
            self.send_response(302)
            self.send_header("location", location)
            self.send_header("content-length", "0")
            self.end_headers()

        do_GET = do_POST = _reply

        def log_message(self, *args):
            return

    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except OSError:
        pytest.skip("loopback sockets unavailable")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, hits


def _stop(server):
    server.shutdown()
    server.server_close()


def test_jwks_redirect_to_public_is_refused():
    """P2: a 30x to a PUBLIC host is refused (ValueError), never dialed."""
    server, _ = _redirect_server(f"http://{PUBLIC_IP}/jwks")
    try:
        with pytest.raises(ValueError, match="redirect"):
            oidc_identity._fetch_jwks(f"http://127.0.0.1:{server.server_address[1]}/certs", 5.0)
    finally:
        _stop(server)


def test_jwks_redirect_to_private_is_refused_and_not_dialed():
    """P2: a 30x to another PRIVATE host is refused AND the target is never dialed."""
    target, hits = _redirect_server("http://127.0.0.1:1/nowhere")
    server, _ = _redirect_server(f"http://127.0.0.1:{target.server_address[1]}/certs")
    try:
        with pytest.raises(ValueError, match="redirect"):
            oidc_identity._fetch_jwks(f"http://127.0.0.1:{server.server_address[1]}/certs", 5.0)
    finally:
        _stop(server)
        _stop(target)
    assert hits == [], "the redirect target must never be dialed"


def test_sso_discovery_redirect_is_refused():
    """P2: discovery 302 -> public host is refused before any follow."""
    server, _ = _redirect_server(f"http://{PUBLIC_IP}/.well-known/openid-configuration")
    try:
        with pytest.raises(ValueError, match="redirect"):
            oidc_sso._fetch_discovery(
                f"http://127.0.0.1:{server.server_address[1]}/.well-known/openid-configuration", 5.0
            )
    finally:
        _stop(server)


def test_sso_token_exchange_redirect_is_refused(monkeypatch, caplog):
    """P2: the token POST's 302 is refused through exchange_code's fail-closed path."""
    server, _ = _redirect_server("https://keycloak.example.com/token")
    try:
        monkeypatch.setenv(oidc_sso.AUTHZ_ENDPOINT_ENV, "https://idp.example.com/auth")
        monkeypatch.setenv(oidc_sso.TOKEN_ENDPOINT_ENV, f"http://127.0.0.1:{server.server_address[1]}/token")
        with caplog.at_level(logging.WARNING, logger="filer_gate.oidc_sso"):
            assert oidc_sso.exchange_code("some-code") is None
        assert any("redirect" in r.getMessage() for r in caplog.records)
    finally:
        _stop(server)


def test_guard_set_but_blank_allowlist_refuses_every_fetch(monkeypatch, caplog):
    """P3: set-but-blank (",,") refuses EVERY fetch and warns exactly once —
    it must not silently mean "no allowlist".  Unset (delenv) stays inert.
    """
    oidc_identity._blank_allowlist_warned.clear()
    oidc_sso._blank_allowlist_warned.clear()
    monkeypatch.setenv(oidc_identity.URL_HOST_ALLOWLIST_ENV, ",,")
    with caplog.at_level(logging.WARNING, logger="filer_gate.oidc_identity"):
        with pytest.raises(ValueError, match="names no hosts"):
            oidc_identity.assert_fetch_url_allowed("https://anything.example.com/certs")
        with pytest.raises(ValueError, match="names no hosts"):
            oidc_identity.assert_fetch_url_allowed("http://localhost/certs")
    with (
        caplog.at_level(logging.WARNING, logger="filer_gate.oidc_sso"),
        pytest.raises(ValueError, match="names no hosts"),
    ):
        oidc_sso.assert_fetch_url_allowed("https://anything.example.com/certs")
    ident_hits = [
        r for r in caplog.records if "is SET but names no hosts" in r.getMessage() and r.name.endswith("oidc_identity")
    ]
    sso_hits = [
        r for r in caplog.records if "is SET but names no hosts" in r.getMessage() and r.name.endswith("oidc_sso")
    ]
    assert len(ident_hits) == 1, "one warning per module, not per fetch"
    assert len(sso_hits) == 1
