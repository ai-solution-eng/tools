"""Key mode — the admin key is the only credential (three envelopes, constant time)."""

from __future__ import annotations

import base64

import filer_gate.auth as auth_module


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
