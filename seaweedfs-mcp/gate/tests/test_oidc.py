"""OIDC mode — the group gate, the break-glass admin key, and real RS256 tokens.

Tokens are minted with a locally generated RSA key (pyjwt) and verified by the
vendored ``oidc_identity`` module; its JWKS cache is seeded with that key, so
the full signature/issuer/audience/typ pipeline runs with no network.
"""

from __future__ import annotations

import base64
import http.server
import json
import threading
import time

import pytest
from conftest import jwk_for

from filer_gate import oidc_identity

BEARER = {"authorization": "Bearer admin-secret-key"}


def _basic(username: str, password: str) -> str:
    raw = f"{username}:{password}".encode()
    return "Basic " + base64.b64encode(raw).decode()


async def test_admin_group_session_is_allowed(oidc, oidc_gate, filer):
    token = oidc.mint(groups=("seaweedfs-admins",))
    client, _ = oidc_gate()
    response = await client.get("/dir/objects", headers=oidc.cookie_header(token))
    assert response.status_code == 200
    assert filer.last_request["path"] == "/dir/objects"


async def test_any_configured_admin_group_is_allowed(oidc, oidc_gate):
    token = oidc.mint(groups=("unrelated", "platform-ops"))
    client, _ = oidc_gate()
    assert (await client.get("/", headers=oidc.cookie_header(token))).status_code == 200


async def test_authenticated_non_admin_gets_403_never_a_downgrade(oidc, oidc_gate):
    token = oidc.mint(groups=("readers",), identity="bob")
    client, _ = oidc_gate()
    response = await client.get("/", headers=oidc.cookie_header(token))
    assert response.status_code == 403
    assert "bob" in response.text
    assert "GATE_OIDC_ADMIN_GROUPS" in response.text


async def test_missing_groups_claim_is_403(oidc, oidc_gate):
    token = oidc.mint(groups=None)
    client, _ = oidc_gate()
    assert (await client.get("/", headers=oidc.cookie_header(token))).status_code == 403


async def test_group_matching_is_exact(oidc, oidc_gate):
    client, _ = oidc_gate()
    for group in ("seaweedfs-admin", "SeaweedFS-Admins", "/seaweedfs-admins", "seaweedfs-admins-extra"):
        token = oidc.mint(groups=(group,))
        assert (await client.get("/", headers=oidc.cookie_header(token))).status_code == 403, group


async def test_groups_may_be_a_space_separated_string(oidc, oidc_gate):
    token = oidc.mint(groups=None, claims={"groups": "readers seaweedfs-admins"})
    client, _ = oidc_gate()
    assert (await client.get("/", headers=oidc.cookie_header(token))).status_code == 200


async def test_groups_claim_name_is_configurable(oidc, oidc_gate):
    token = oidc.mint(groups=None, claims={"roles": ["seaweedfs-admins"]})
    client, _ = oidc_gate(oidc_groups_claim="roles")
    assert (await client.get("/", headers=oidc.cookie_header(token))).status_code == 200


async def test_no_credential_redirects_a_browser_to_login(oidc, oidc_gate):
    client, _ = oidc_gate()
    response = await client.get("/dir/list?limit=5")
    assert response.status_code == 302
    assert response.headers["location"] == "/oauth/login?next=/dir/list%3Flimit%3D5"


async def test_no_credential_on_a_write_is_401_not_a_redirect(oidc, oidc_gate):
    client, _ = oidc_gate()
    response = await client.post("/upload", content=b"data")
    assert response.status_code == 401
    assert "www-authenticate" in response.headers


async def test_admin_key_bearer_is_break_glass(oidc, oidc_gate):
    """A broken IdP must never lock the operator out."""
    client, _ = oidc_gate()
    response = await client.get("/", headers=BEARER)
    assert response.status_code == 200


async def test_admin_key_basic_is_break_glass(oidc, oidc_gate):
    client, _ = oidc_gate()
    response = await client.get("/", headers={"authorization": _basic("anyone", "admin-secret-key")})
    assert response.status_code == 200


async def test_break_glass_works_with_the_idp_unreachable(oidc, oidc_gate, monkeypatch):
    monkeypatch.setenv("OIDC_JWKS_URL", "http://127.0.0.1:1/certs")
    oidc_identity._jwks_cache.clear()
    oidc_identity._jwks_negative.clear()
    client, _ = oidc_gate()
    assert (await client.get("/", headers=BEARER)).status_code == 200


async def test_forged_identity_headers_do_not_authenticate(oidc, oidc_gate, filer):
    client, _ = oidc_gate()
    response = await client.get(
        "/",
        headers={
            "x-auth-request-user": "admin",
            "x-auth-request-groups": "seaweedfs-admins",
            "x-forwarded-user": "admin",
            "x-forwarded-groups": "seaweedfs-admins",
        },
    )
    assert response.status_code == 302, "a client must not be able to forge an identity"
    assert filer.requests == [], "nothing may reach the filer unauthenticated"


async def test_garbage_session_cookie_is_treated_as_no_session(oidc, oidc_gate):
    client, _ = oidc_gate()
    response = await client.get("/", headers={"cookie": "pcai-sso=not-a-jwt"})
    assert response.status_code == 302
    assert response.headers["location"].startswith("/oauth/login")


async def test_expired_token_is_rejected(oidc, oidc_gate):
    token = oidc.mint(exp_delta=-3600)
    client, _ = oidc_gate()
    assert (await client.get("/", headers=oidc.cookie_header(token))).status_code == 302


async def test_wrong_audience_is_rejected(oidc, oidc_gate):
    """A token minted for another ua-fronted app must not authenticate here."""
    token = oidc.mint(audience="some-other-app")
    client, _ = oidc_gate()
    assert (await client.get("/", headers=oidc.cookie_header(token))).status_code == 302


async def test_wrong_issuer_is_rejected(oidc, oidc_gate):
    token = oidc.mint(issuer="http://other-idp.test/realms/x")
    client, _ = oidc_gate()
    assert (await client.get("/", headers=oidc.cookie_header(token))).status_code == 302


async def test_non_access_token_typ_is_rejected(oidc, oidc_gate):
    """The RFC 9068 typ guard from the vendored verifier is actually in force."""
    token = oidc.mint(typ="id_token")
    client, _ = oidc_gate()
    assert (await client.get("/", headers=oidc.cookie_header(token))).status_code == 302


async def test_unsigned_token_is_rejected(oidc, oidc_gate):
    def encode(doc: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(doc).encode()).rstrip(b"=").decode()

    header = encode({"alg": "none", "kid": oidc.kid, "typ": "at+jwt"})
    payload = encode(
        {
            "iss": oidc.issuer,
            "aud": oidc.audience,
            "sub": "mallory",
            "exp": int(time.time()) + 600,
            "groups": ["seaweedfs-admins"],
        }
    )
    client, _ = oidc_gate()
    response = await client.get("/", headers={"cookie": f"pcai-sso={header}.{payload}."})
    assert response.status_code == 302


async def test_the_real_jwks_fetch_path_works(oidc, oidc_gate, monkeypatch):
    """Serve the JWKS over loopback: the vendored urllib fetch, for real."""
    document = json.dumps({"keys": [jwk_for(oidc.private_key, oidc.kid)]}).encode()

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
    except OSError:  # pragma: no cover - environments without loopback sockets
        pytest.skip("loopback sockets unavailable")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # localhost (not 127.0.0.1): oidc_identity bypasses ambient proxies for it.
        monkeypatch.setenv("OIDC_JWKS_URL", f"http://localhost:{server.server_address[1]}/certs")
        oidc_identity._jwks_cache.clear()
        oidc_identity._jwks_negative.clear()
        oidc_identity._forced_refetch_at.clear()
        token = oidc.mint()
        client, _ = oidc_gate()
        response = await client.get("/", headers=oidc.cookie_header(token))
        assert response.status_code == 200
    finally:
        server.shutdown()
        server.server_close()
