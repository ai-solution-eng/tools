"""Gate endpoints — probes, status, the SSO round trip and fail-closed."""

from __future__ import annotations

import httpx
from conftest import build_gate, make_settings

from filer_gate import oidc_sso

BEARER = {"authorization": "Bearer admin-secret-key"}


def _set_cookies(response) -> list[str]:
    return response.headers.get_list("set-cookie")


def _cookie_value(set_cookie: str) -> str:
    return set_cookie.split(";", 1)[0].partition("=")[2]


async def test_healthz_is_open_and_reveals_nothing(gate):
    client, _ = gate()
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_readyz_is_open_and_reports_the_upstream(gate):
    client, _ = gate()
    response = await client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_readyz_is_503_when_the_upstream_is_down(filer):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(refuse), base_url="http://filer.test")

    client, _ = build_gate(make_settings(), filer, client_factory=factory)
    response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["upstream"] == "unreachable"


async def test_readyz_is_503_when_the_gate_is_unconfigured(gate):
    client, _ = gate(admin_key="")
    response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["reason"] == "no_auth_configured"


async def test_status_requires_authentication(gate):
    client, _ = gate()
    response = await client.get("/__gate/status")
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"] == "no-credential"


async def test_status_reports_the_admin_key_identity(gate):
    client, _ = gate(branding_enabled=True)
    response = await client.get("/__gate/status", headers=BEARER)
    assert response.status_code == 200
    payload = response.json()
    assert payload["auth_mode"] == "key"
    assert payload["authenticated"] is True
    assert payload["method"] == "admin-key"
    assert payload["identity"] == "admin"
    assert payload["groups"] == []
    assert payload["branding"] is True
    assert "admin-secret-key" not in response.text


async def test_logout_clears_every_gate_cookie_and_lands_on_the_filer(gate):
    client, _ = gate()
    response = await client.get("/oauth/logout")
    assert response.status_code == 302
    assert response.headers["location"] == "/"
    cookies = _set_cookies(response)
    cleared = {cookie.split("=", 1)[0] for cookie in cookies}
    assert cleared == {
        oidc_sso.cookie_name(),
        oidc_sso.state_cookie_name(),
        "filer-gate-key",
    }
    for cookie in cookies:
        assert "Max-Age=0" in cookie
        assert "Path=/" in cookie


async def test_logout_alias_is_equivalent(gate):
    client, _ = gate()
    response = await client.get("/__gate/logout")
    assert response.status_code == 302
    assert len(_set_cookies(response)) == 3


async def test_oauth_login_is_404_when_sso_is_inert(gate):
    client, _ = gate()
    response = await client.get("/oauth/login")
    assert response.status_code == 404


async def test_oauth_login_redirects_to_the_idp_with_pkce_and_state(oidc, oidc_gate):
    client, _ = oidc_gate()
    response = await client.get("/oauth/login?next=/dir/page")
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("http://idp.test/auth?")
    assert "code_challenge_method=S256" in location
    assert "code_challenge=" in location
    assert "state=" in location
    cookies = _set_cookies(response)
    assert len(cookies) == 1
    assert cookies[0].startswith(f"{oidc_sso.state_cookie_name()}=")
    assert "HttpOnly" in cookies[0]
    assert "SameSite=Lax" in cookies[0]
    assert "Max-Age=600" in cookies[0]
    # The post-login target rides INSIDE the state cookie, percent-encoded.
    assert _cookie_value(cookies[0]).endswith("|/dir/page")


async def test_oauth_callback_rejects_a_state_mismatch(oidc, oidc_gate):
    client, _ = oidc_gate()
    response = await client.get(
        "/oauth/oidc/callback?code=abc&state=attacker-state",
        headers={"cookie": f"{oidc_sso.state_cookie_name()}=real-state|%2F"},
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("/__gate/login?sso=error"), location
    assert "next=" in location, "the real target survives a failed attempt"
    assert not any("pcai-sso=" in cookie for cookie in _set_cookies(response))


async def test_oauth_callback_rejects_a_missing_code(oidc, oidc_gate):
    client, _ = oidc_gate()
    response = await client.get("/oauth/oidc/callback?state=whatever")
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("/__gate/login?sso=error"), location
    assert "next=" in location, "the real target survives a failed attempt"


async def test_oauth_callback_establishes_a_session(monkeypatch, oidc, oidc_gate):
    token = oidc.mint(groups=("seaweedfs-admins",))
    captured: dict = {}

    def fake_exchange(code: str, code_verifier: str | None = None) -> dict:
        captured["code"] = code
        captured["verifier"] = code_verifier
        return {"access_token": token, "expires_in": 600}

    monkeypatch.setattr(oidc_sso, "exchange_code", fake_exchange)
    client, _ = oidc_gate()
    state = "the-login-state"
    response = await client.get(
        f"/oauth/oidc/callback?code=auth-code&state={state}",
        headers={"cookie": f"{oidc_sso.state_cookie_name()}={state}|%2Fdir%2Fpage"},
    )
    assert response.status_code == 302
    assert response.headers["location"] == "/dir/page"
    assert captured["code"] == "auth-code"
    assert captured["verifier"] == oidc_sso.pkce_verifier(state)
    cookies = _set_cookies(response)
    session = [cookie for cookie in cookies if cookie.startswith(f"{oidc_sso.cookie_name()}=")]
    cleared = [cookie for cookie in cookies if cookie.startswith(f"{oidc_sso.state_cookie_name()}=;")]
    assert len(session) == 1 and len(cleared) == 1
    assert token in session[0]
    assert "HttpOnly" in session[0]
    assert "Max-Age=" in session[0]
    max_age = int(session[0].split("Max-Age=")[1].split(";")[0])
    assert 60 <= max_age <= 600, "the cookie must be clamped to the token exp"


async def test_oauth_callback_refuses_a_token_that_does_not_verify(monkeypatch, oidc, oidc_gate):
    forged = oidc.mint(issuer="http://other-idp.test/realms/x")

    monkeypatch.setattr(oidc_sso, "exchange_code", lambda code, code_verifier=None: {"access_token": forged})
    client, _ = oidc_gate()
    response = await client.get(
        "/oauth/oidc/callback?code=abc&state=st",
        headers={"cookie": f"{oidc_sso.state_cookie_name()}=st|%2F"},
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("/__gate/login?sso=error"), location
    assert "next=" in location, "the real target survives a failed attempt"
    assert not any(cookie.startswith(f"{oidc_sso.cookie_name()}={forged}") for cookie in _set_cookies(response))


async def test_oauth_login_drops_an_offsite_next_target(oidc, oidc_gate):
    client, _ = oidc_gate()
    response = await client.get("/oauth/login?next=https://evil.test/steal")
    assert response.status_code == 302
    state_cookie = _set_cookies(response)[0]
    assert _cookie_value(state_cookie).endswith("|/"), "an open redirect must collapse to /"


async def test_unconfigured_gate_refuses_to_serve(gate):
    client, _ = gate(admin_key="")
    for path in ("/", "/dir/x", "/__gate/status"):
        response = await client.get(path)
        assert response.status_code == 503, path
        assert "GATE_ADMIN_KEY_FILE" in response.text


async def test_unconfigured_gate_still_answers_healthz(gate):
    client, _ = gate(admin_key="")
    assert (await client.get("/healthz")).status_code == 200


async def test_unknown_auth_mode_refuses_to_serve(gate):
    client, _ = gate(auth_mode="passthrough")
    response = await client.get("/", headers=BEARER)
    assert response.status_code == 503


async def test_status_never_leaks_a_token(oidc, oidc_gate):
    token = oidc.mint()
    client, _ = oidc_gate()
    response = await client.get("/__gate/status", headers=oidc.cookie_header(token))
    assert response.status_code == 200
    assert token not in response.text
    payload = response.json()
    assert payload["identity"] == "alice"
    assert payload["groups"] == ["seaweedfs-admins"]
    assert payload["method"] == "oidc"
    assert payload["oidc"]["enabled"] is True
    assert payload["oidc"]["admin_groups"] == ["seaweedfs-admins", "platform-ops"]
