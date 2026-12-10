"""Key mode — the admin key is the only credential (three envelopes, constant time)."""

from __future__ import annotations

import base64

import filer_gate.auth as auth_module

BEARER = {"authorization": "Bearer admin-secret-key"}


def _basic(username: str, password: str) -> str:
    raw = f"{username}:{password}".encode()
    return "Basic " + base64.b64encode(raw).decode()


async def test_missing_credential_is_401_with_basic_challenge(gate):
    client, _ = gate()
    response = await client.get("/")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Basic realm="SeaweedFS"'


async def test_bearer_key_is_accepted(gate):
    client, _ = gate()
    response = await client.get("/", headers={"Authorization": "Bearer admin-secret-key"})
    assert response.status_code == 200
    assert b"unbranded" in response.content


async def test_bearer_scheme_is_case_insensitive(gate):
    client, _ = gate()
    response = await client.get("/", headers={"Authorization": "bearer admin-secret-key"})
    assert response.status_code == 200


async def test_basic_accepts_any_username(gate):
    client, _ = gate()
    for username in ("admin", "operator", "", "who-ever"):
        response = await client.get("/", headers={"Authorization": _basic(username, "admin-secret-key")})
        assert response.status_code == 200, username


async def test_basic_with_the_wrong_password_is_401(gate):
    client, _ = gate()
    response = await client.get("/", headers={"Authorization": _basic("admin", "wrong")})
    assert response.status_code == 401


async def test_basic_header_without_a_colon_is_401(gate):
    client, _ = gate()
    encoded = base64.b64encode(b"no-colon-here").decode()
    response = await client.get("/", headers={"Authorization": f"Basic {encoded}"})
    assert response.status_code == 401


async def test_query_key_is_accepted_for_get(gate):
    client, _ = gate()
    response = await client.get("/?key=admin-secret-key")
    assert response.status_code == 200


async def test_query_key_is_ignored_for_post(gate):
    """The weakest channel (a URL) is limited to the one method a browser link uses."""
    client, _ = gate()
    response = await client.post("/upload?key=admin-secret-key", content=b"data")
    assert response.status_code == 401


async def test_wrong_key_is_401(gate):
    client, _ = gate()
    assert (await client.get("/", headers={"Authorization": "Bearer nope"})).status_code == 401


async def test_key_mode_does_not_accept_a_jwt_session_cookie(gate):
    """In key mode the session cookie is not a credential at all."""
    client, _ = gate()
    response = await client.get("/", headers={"cookie": "pcai-sso=header.payload.signature"})
    assert response.status_code == 401


async def test_key_comparison_goes_through_compare_digest(monkeypatch, gate):
    """The constant-time primitive is the comparison actually on the auth path."""
    calls: list[tuple[bytes, bytes]] = []
    real = auth_module._compare_digest

    def spy(left, right):
        calls.append((left, right))
        return real(left, right)

    monkeypatch.setattr(auth_module, "_compare_digest", spy)
    client, _ = gate()

    accepted = await client.get("/", headers={"Authorization": "Bearer admin-secret-key"})
    assert accepted.status_code == 200
    assert calls, "the admin-key path never called compare_digest"
    left, right = calls[0]
    assert len(left) == len(right) == 32, "compare_digest must get equal-length digests"

    rejected = await client.get("/", headers={"Authorization": "Bearer x"})
    assert rejected.status_code == 401
    assert len(calls) == 2
    assert len(calls[1][0]) == len(calls[1][1]) == 32


# ---------------------------------------------------------------------------
# the legacy ?key= channel is a documented knob (default ON)
# ---------------------------------------------------------------------------


async def test_query_key_is_ignored_when_the_channel_is_disabled(gate):
    client, _ = gate(allow_query_key=False)
    assert (await client.get("/?key=admin-secret-key")).status_code == 401


async def test_the_query_key_is_still_stripped_when_the_channel_is_disabled(gate, filer):
    """Defence in depth: the parameter never reaches the filer, knob or not."""
    client, _ = gate(allow_query_key=False)
    response = await client.get("/echo?key=admin-secret-key&x=1", headers=BEARER)
    assert response.status_code == 200
    assert filer.last_request["query"] == "x=1"


async def test_a_query_key_response_is_not_cacheable_and_sends_no_referrer(gate):
    client, _ = gate()
    response = await client.get("/?key=admin-secret-key")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store", "the URL carried the credential"
    assert response.headers["referrer-policy"] == "no-referrer"


async def test_the_status_endpoint_authenticated_by_query_key_gets_the_headers(gate):
    client, _ = gate()
    response = await client.get("/__gate/status?key=admin-secret-key")
    assert response.status_code == 200
    assert response.json()["method"] == "admin-key"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"


async def test_a_header_authenticated_response_does_not_get_the_query_key_headers(gate):
    client, _ = gate()
    response = await client.get("/", headers=BEARER)
    assert response.status_code == 200
    assert "referrer-policy" not in response.headers


# ---------------------------------------------------------------------------
# the Basic username can be pinned (break-glass identity)
# ---------------------------------------------------------------------------


async def test_basic_username_is_pinned_when_configured(gate):
    client, _ = gate(break_glass_username="operator")
    accepted = await client.get("/", headers={"Authorization": _basic("operator", "admin-secret-key")})
    assert accepted.status_code == 200
    for username in ("anyone", "admin", "", "OPERATOR"):
        denied = await client.get("/", headers={"Authorization": _basic(username, "admin-secret-key")})
        assert denied.status_code == 401, username


async def test_the_username_pin_does_not_touch_bearer_or_the_cookie(gate):
    client, _ = gate(break_glass_username="operator")
    assert (await client.get("/", headers=BEARER)).status_code == 200
    login = await client.post("/__gate/login", data={"key": "admin-secret-key"})
    assert login.status_code == 303
    token = login.headers["set-cookie"].split(";", 1)[0].partition("=")[2]
    client.cookies.clear()
    assert (await client.get("/", headers={"cookie": f"filer-gate-key={token}"})).status_code == 200


# ---------------------------------------------------------------------------
# the JWT throttle exemption is STRUCTURAL, not a two-dot shape
# ---------------------------------------------------------------------------


#: A JWT-shaped value, ASSEMBLED rather than written as one literal: the fleet
#: secret scanner reads any ``eyJ<seg>.<seg>.<seg>`` string as a live credential,
#: and this one exists only to exercise the proxy-injected-token exemption.
INJECTED_JWT = ".".join(("eyJhbGciOiJSUzI1NiJ9", "injected", "token"))  # noqa: FLY002 (see above)


def test_the_jwt_exemption_needs_the_eyj_header_not_just_two_dots():
    """A guess written as a.b.c must not inherit the proxy-id_token exemption."""
    assert auth_module._looks_like_a_jwt(INJECTED_JWT) is True
    assert auth_module._looks_like_a_jwt("a.b.c") is False
    assert auth_module._looks_like_a_jwt("admin.key.value") is False
    assert auth_module._looks_like_a_jwt("eyJ-only-two") is False
    assert auth_module._looks_like_a_jwt("not-a-token") is False
