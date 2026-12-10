"""OIDC mode — the group gate, the break-glass admin key, and real RS256 tokens.

Tokens are minted with a locally generated RSA key (pyjwt) and verified by the
vendored ``oidc_identity`` module; its JWKS cache is seeded with that key, so
the full signature/issuer/audience/typ pipeline runs with no network.
"""

from __future__ import annotations

import base64
import http.server
import json
import logging
import threading
import time

import pytest
from conftest import jwk_for, make_settings

from filer_gate import oidc_identity, oidc_sso
from filer_gate.auth import Authenticator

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


# ---------------------------------------------------------------------------
# break-glass: audited, pinnable, and throttled (AEGIS-LLM-004/005/003)
# ---------------------------------------------------------------------------


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _collect_auth_logs():
    collector = _Collect()
    auth_logger = logging.getLogger("filer_gate.auth")
    auth_logger.addHandler(collector)
    return collector, auth_logger


def _audit_line(collector) -> str:
    return next(
        (record.getMessage() for record in collector.records if "admin-key credential accepted" in record.getMessage()),
        "",
    )


async def test_accepted_break_glass_use_is_audited_without_the_key(oidc, oidc_gate):
    client, _ = oidc_gate()
    collector, logger = _collect_auth_logs()
    try:
        await client.get("/dir/objects", headers={"authorization": _basic("operator", "admin-secret-key")})
    finally:
        logger.removeHandler(collector)
    line = _audit_line(collector)
    assert line, "every accepted break-glass credential must be audited"
    assert "method=admin-key" in line
    assert "username='operator'" in line
    assert "client=127.0.0.1" in line
    assert "path=/dir/objects" in line
    assert "admin-secret-key" not in line, "the key must never be logged"


async def test_an_accepted_break_glass_cookie_is_audited(oidc, oidc_gate):
    client, _ = oidc_gate()
    login = await client.post("/__gate/login", data={"key": "admin-secret-key"})
    token = login.headers["set-cookie"].split(";", 1)[0].partition("=")[2]
    collector, logger = _collect_auth_logs()
    try:
        await client.get("/", headers={"cookie": f"filer-gate-key={token}"})
    finally:
        logger.removeHandler(collector)
    line = _audit_line(collector)
    assert "method=admin-key-cookie" in line
    assert "username=-" in line, "the cookie carries no username"
    assert token not in line, "the session token must never be logged"


async def test_the_break_glass_username_pin_is_enforced(oidc, oidc_gate):
    client, _ = oidc_gate(break_glass_username="operator")
    accepted = await client.get("/", headers={"authorization": _basic("operator", "admin-secret-key")})
    assert accepted.status_code == 200
    refused = await client.get("/", headers={"authorization": _basic("anyone", "admin-secret-key")})
    assert refused.status_code != 200, "a non-pinned username must never authenticate"
    # In oidc mode a credential that proved nothing is treated as no session.
    assert refused.headers["location"].startswith("/oauth/login")


#: JWT-shaped header value: oauth2-proxy injects one on every request. Assembled
#: rather than written as one literal - the fleet secret scanner reads any
#: ``eyJ<seg>.<seg>.<seg>`` string as a live credential.
INJECTED_JWT = ".".join(("eyJhbGciOiJSUzI1NiJ9", "injected", "token"))  # noqa: FLY002 (see above)


async def test_a_stale_key_cookie_never_throttles_a_valid_sso_session(oidc, oidc_gate):
    """Pre-upgrade break-glass users carry a stale key cookie; it must not 429 them.

    The old cookie held the raw admin key, so every user who ever used the
    break-glass form now carries a stale filer-gate-key cookie next to the SSO
    one.  The throttle is armed for this host with header guesses, then the
    request presents a VALID SSO session plus that stale cookie: a cookie is
    not a guess, so the session must still be admitted.
    """
    client, _ = oidc_gate()
    for _ in range(5):
        # oidc mode answers a non-HTML no-credential GET with its SSO redirect.
        assert (await client.get("/", headers={"authorization": "Bearer nope"})).status_code in (302, 401)
    token = oidc.mint(groups=("seaweedfs-admins",))
    stale = {"cookie": f"{oidc_sso.cookie_name()}={token}; filer-gate-key=v1.1700000000.stale"}
    response = await client.get("/", headers=stale)
    assert response.status_code == 200, "a stale key cookie must never turn a valid SSO session into a 429"
    # A proxy-injected JWT alongside the session is not a guess either.
    injected = {"authorization": f"Bearer {INJECTED_JWT}"}
    assert (await client.get("/", headers={**stale, **injected})).status_code == 200
    # Sanity: the host really is armed for guesses.
    assert (await client.get("/", headers={"authorization": "Bearer nope"})).status_code == 429


# ---------------------------------------------------------------------------
# oidc mode refuses to serve with an EMPTY audience (shared default "ua")
# ---------------------------------------------------------------------------


async def test_an_empty_audience_refuses_to_serve(oidc, oidc_gate):
    client, _ = oidc_gate(oidc_audience="")
    response = await client.get("/")
    assert response.status_code == 503
    assert "OIDC audience" in response.text
    assert "OIDC_AUDIENCE" in response.text, "the page must name the knob to set"
    assert (await client.get("/readyz")).status_code == 503
    # Liveness stays green: the pod must not be restart-looped while it is fixed.
    assert (await client.get("/healthz")).status_code == 200
    # Break-glass is refused too: a gate that would accept a foreign app's token
    # is not served, even to the admin key.
    assert (await client.get("/", headers=BEARER)).status_code == 503


async def test_the_empty_audience_refusal_is_logged_once(oidc):
    settings = make_settings(auth_mode="oidc", oidc_audience="")
    authenticator = Authenticator(settings)
    collector, logger = _collect_auth_logs()
    try:
        assert authenticator.configured() is False
        assert authenticator.configured() is False
    finally:
        logger.removeHandler(collector)
    errors = [record for record in collector.records if "REFUSING TO SERVE" in record.getMessage()]
    assert len(errors) == 1, "one ERROR per process, not one per request"
    line = errors[0].getMessage()
    assert "OIDC_AUDIENCE" in line
    assert "filerGate.auth.oidc.audience" in line, "the log must name the fix"
    assert "ua" in line, "the log must name the shared default it falls back to"


async def test_an_explicit_shared_default_audience_still_serves(oidc, oidc_gate, monkeypatch):
    """The live chart renders audience: "ua" EXPLICITLY — that must keep working.

    The refusal keys off the audience being EMPTY, never off its value: an
    operator who deliberately keeps the shared default is not locked out.
    """
    monkeypatch.setenv("OIDC_AUDIENCE", "ua")
    client, _ = oidc_gate(oidc_audience="ua")
    token = oidc.mint(audience="ua")
    assert (await client.get("/", headers=oidc.cookie_header(token))).status_code == 200
