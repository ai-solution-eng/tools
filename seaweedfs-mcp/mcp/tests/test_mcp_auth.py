"""Unit tests for the shared mcp_auth middleware - the two 2026-12 fixes.

The middleware is the fleet credential gate, so these tests pin the pieces the
AEGIS wave added:

* ``MCP_REQUIRE_API_KEYS`` / ``require_keys`` - opt-in fail-CLOSED auth (503 on
  a keyless deployment instead of the documented OPEN development mode), and
  the startup refusal.  The shared default stays OPEN: that is the fleet
  contract, and changing it here would change ~15 consumers at once.
* forwarded-token trust - ``X-Auth-Request-Access-Token`` is a candidate only
  from a peer inside ``MCP_CALLER_TRUSTED_CIDRS`` (AEGIS-LLM-007), with the
  ``MCP_TRUST_FORWARDED_TOKEN=any|none`` overrides.

Run:  python3 -m pytest tests/test_mcp_auth.py -v
"""

from __future__ import annotations

import asyncio
import json

import mcp_auth
import pytest

KEY = "unit-test-key-00000001"
FORWARDED_HEADER = b"x-auth-request-access-token"


async def _ok_app(scope, receive, send) -> None:
    """The wrapped app every test asserts reached-or-not."""
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
    await send({"type": "http.response.body", "body": b"ok"})


def _request(middleware, *, path: str = "/mcp", headers=(), client=None) -> tuple[int, bytes]:
    """Drive ONE ASGI request through the middleware, return (status, body)."""
    scope: dict = {"type": "http", "path": path, "method": "GET", "headers": list(headers)}
    if client is not None:
        scope["client"] = client
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    asyncio.run(middleware(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return int(start["status"]), body


@pytest.fixture(autouse=True)
def _isolated_env() -> None:
    """Every test starts with no auth env and a clean warning ledger."""
    mcp_auth._WARNED.clear()
    yield
    mcp_auth._WARNED.clear()


@pytest.fixture(autouse=True)
def _clean_auth_env(monkeypatch) -> None:
    for name in (
        "MCP_API_KEYS",
        "MCP_API_KEYS_FILE",
        "SEAWEEDFS_API_KEYS",
        "MCP_REQUIRE_API_KEYS",
        "MCP_TRUST_FORWARDED_TOKEN",
        "MCP_CALLER_TRUSTED_CIDRS",
    ):
        monkeypatch.delenv(name, raising=False)


def _middleware(**kwargs) -> mcp_auth.ApiKeyAuthMiddleware:
    return mcp_auth.ApiKeyAuthMiddleware(_ok_app, env_names=("MCP_API_KEYS",), **kwargs)


# ---------------------------------------------------------------------------
# require-keys: opt-in fail-CLOSED auth (AEGIS-LLM-006)
# ---------------------------------------------------------------------------


def test_shared_default_stays_open():
    """The FLEET contract: unset MCP_REQUIRE_API_KEYS => keyless means OPEN."""
    assert mcp_auth.require_keys_enabled() is False
    assert mcp_auth.require_keys_enabled(None) is False
    status, _ = _request(_middleware())
    assert status == 200


def test_require_keys_on_returns_503_not_401():
    """A missing Secret is a misconfiguration: 503, and the body says so."""
    status, body = _request(_middleware(require_keys=True))
    assert status == 503
    payload = json.loads(body)
    assert "MCP_REQUIRE_API_KEYS" in payload["error"]
    assert "no API keys" in payload["error"]
    # Not the fleet 401 body: no credential can fix a misconfiguration.
    assert body != mcp_auth.UNAUTHORIZED_BODY


def test_require_keys_off_keeps_the_legacy_pass_through():
    status, body = _request(_middleware(require_keys=False))
    assert (status, body) == (200, b"ok")


def test_require_keys_env_is_read_when_the_kwarg_is_none(monkeypatch):
    monkeypatch.setenv("MCP_REQUIRE_API_KEYS", "true")
    assert mcp_auth.require_keys_enabled() is True
    assert _request(_middleware())[0] == 503
    monkeypatch.setenv("MCP_REQUIRE_API_KEYS", "0")
    assert mcp_auth.require_keys_enabled() is False
    assert _request(_middleware())[0] == 200


def test_explicit_kwarg_beats_the_env_both_ways(monkeypatch):
    """An explicit constructor decision is never overridden by the env."""
    monkeypatch.setenv("MCP_REQUIRE_API_KEYS", "1")
    assert _request(_middleware(require_keys=False))[0] == 200
    monkeypatch.setenv("MCP_REQUIRE_API_KEYS", "0")
    assert _request(_middleware(require_keys=True))[0] == 503


def test_configured_keys_still_authenticate_with_require_keys_on(monkeypatch):
    """require-keys only changes the EMPTY key set; auth itself is untouched."""
    monkeypatch.setenv("MCP_API_KEYS", KEY)
    middleware = _middleware(require_keys=True)
    assert _request(middleware)[0] == 401
    assert _request(middleware, headers=[(b"x-api-key", KEY.encode())])[0] == 200
    assert _request(middleware, headers=[(b"x-api-key", b"wrong")])[0] == 401


def test_authoritative_empty_key_file_stays_a_401_revocation(monkeypatch, tmp_path):
    """P1-15 wins over require-keys: a deliberate revocation is 401, not 503.

    An operator who empties the key file must revoke access, not crash-loop the
    pod through the startup refusal - and the two states are distinguishable.
    """
    key_file = tmp_path / "api-keys"
    key_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("MCP_API_KEYS", "env-snapshot-key")
    monkeypatch.setenv("MCP_API_KEYS_FILE", str(key_file))
    status, body = _request(_middleware(require_keys=True))
    assert status == 401
    assert body == mcp_auth.UNAUTHORIZED_BODY


def test_probes_stay_open_while_required_keys_are_missing():
    status, _ = _request(_middleware(require_keys=True), path="/healthz")
    assert status == 200


def test_enforce_required_keys_refuses_to_start_without_a_key(capsys):
    with pytest.raises(SystemExit) as excinfo:
        mcp_auth.enforce_required_keys("unit-server", ("MCP_API_KEYS",), require_keys=True)
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "unit-server refuses to start" in err
    assert "MCP_REQUIRE_API_KEYS" in err
    assert "MCP_API_KEYS" in err


def test_enforce_required_keys_accepts_a_configured_key(monkeypatch):
    monkeypatch.setenv("MCP_API_KEYS", KEY)
    mcp_auth.enforce_required_keys("unit-server", ("MCP_API_KEYS",), require_keys=True)


def test_enforce_required_keys_is_inert_when_not_required():
    mcp_auth.enforce_required_keys("unit-server", ("MCP_API_KEYS",), require_keys=False)
    # And with the env unset (the shared fleet default).
    mcp_auth.enforce_required_keys("unit-server", ("MCP_API_KEYS",))


def test_enforce_required_keys_tolerates_an_authoritative_empty_file(monkeypatch, tmp_path):
    key_file = tmp_path / "api-keys"
    key_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("MCP_API_KEYS", "env-snapshot-key")
    monkeypatch.setenv("MCP_API_KEYS_FILE", str(key_file))
    mcp_auth.enforce_required_keys("unit-server", ("MCP_API_KEYS",), require_keys=True)


# ---------------------------------------------------------------------------
# Forwarded OIDC token: trusted peer only (AEGIS-LLM-007)
# ---------------------------------------------------------------------------


def _scope(headers, client=None) -> dict:
    scope: dict = {"type": "http", "headers": list(headers)}
    if client is not None:
        scope["client"] = client
    return scope


def test_forwarded_token_is_ignored_from_an_untrusted_peer():
    """Default posture: an unset CIDR list trusts NOBODY (fail-closed)."""
    scope = _scope([(FORWARDED_HEADER, b"Bearer sso-token")], client=("192.0.2.9", 4444))
    assert mcp_auth.presented_keys(scope) == []
    assert mcp_auth.presented_keys_with_source(scope) == []


def test_forwarded_token_is_ignored_without_a_peer_address():
    """No scope["client"] (unix socket / test transport): never trusted."""
    assert mcp_auth.presented_keys(_scope([(FORWARDED_HEADER, b"Bearer sso-token")])) == []


def test_forwarded_token_is_accepted_from_a_trusted_cidr_peer(monkeypatch):
    monkeypatch.setenv("MCP_CALLER_TRUSTED_CIDRS", "10.0.0.0/8")
    scope = _scope([(FORWARDED_HEADER, b"Bearer sso-token")], client=("10.1.2.3", 4444))
    assert mcp_auth.presented_keys(scope) == ["sso-token"]
    assert mcp_auth.presented_keys_with_source(scope) == [("sso-token", "forwarded")]


def test_forwarded_token_trust_any_restores_the_legacy_behaviour(monkeypatch, capsys):
    monkeypatch.setenv("MCP_TRUST_FORWARDED_TOKEN", "any")
    scope = _scope([(FORWARDED_HEADER, b"sso-token")], client=("192.0.2.9", 4444))
    assert mcp_auth.presented_keys(scope) == ["sso-token"]
    assert mcp_auth.presented_keys(scope) == ["sso-token"]
    err = capsys.readouterr().err
    assert "MCP_TRUST_FORWARDED_TOKEN=any" in err
    assert err.count("MCP_TRUST_FORWARDED_TOKEN=any") == 1  # one loud warning


def test_forwarded_token_trust_none_ignores_the_header_even_from_a_trusted_peer(monkeypatch):
    monkeypatch.setenv("MCP_CALLER_TRUSTED_CIDRS", "10.0.0.0/8")
    monkeypatch.setenv("MCP_TRUST_FORWARDED_TOKEN", "none")
    scope = _scope([(FORWARDED_HEADER, b"Bearer sso-token")], client=("10.1.2.3", 4444))
    assert mcp_auth.presented_keys(scope) == []
    assert mcp_auth.presented_keys_with_source(scope) == []


def test_forwarded_token_trust_trusted_matches_the_default(monkeypatch):
    monkeypatch.setenv("MCP_TRUST_FORWARDED_TOKEN", "trusted")
    untrusted = _scope([(FORWARDED_HEADER, b"t")], client=("192.0.2.9", 1))
    assert mcp_auth.presented_keys(untrusted) == []
    monkeypatch.setenv("MCP_CALLER_TRUSTED_CIDRS", "10.0.0.0/8")
    trusted = _scope([(FORWARDED_HEADER, b"t")], client=("10.0.0.1", 1))
    assert mcp_auth.presented_keys(trusted) == ["t"]


def test_unknown_forwarded_token_trust_fails_closed_with_a_warning(monkeypatch, capsys):
    monkeypatch.setenv("MCP_TRUST_FORWARDED_TOKEN", "sometimes")
    untrusted = _scope([(FORWARDED_HEADER, b"t")], client=("192.0.2.9", 1))
    assert mcp_auth.presented_keys(untrusted) == []
    err = capsys.readouterr().err
    assert "unknown MCP_TRUST_FORWARDED_TOKEN" in err
    # A typo must not widen trust: a trusted peer still works.
    monkeypatch.setenv("MCP_CALLER_TRUSTED_CIDRS", "10.0.0.0/8")
    trusted = _scope([(FORWARDED_HEADER, b"t")], client=("10.0.0.1", 1))
    assert mcp_auth.presented_keys(trusted) == ["t"]


def test_bearer_and_x_api_key_are_unaffected_by_the_forwarded_token_rule():
    scope = _scope([(b"authorization", b"Bearer direct-key"), (b"x-api-key", b"other-key")])
    assert mcp_auth.presented_keys(scope) == ["direct-key", "other-key"]
    assert mcp_auth.presented_keys_with_source(scope) == [
        ("direct-key", "authorization"),
        ("other-key", "x-api-key"),
    ]


def test_capture_caller_does_not_match_a_forwarded_token_from_an_untrusted_peer(monkeypatch):
    """Attribution must not say "authenticated as KEY" for an ignored header."""
    monkeypatch.setenv("MCP_API_KEYS", KEY)
    untrusted = mcp_auth.capture_caller(_scope([(FORWARDED_HEADER, KEY.encode())], client=("192.0.2.9", 1)))
    assert untrusted.key_fp is None
    monkeypatch.setenv("MCP_CALLER_TRUSTED_CIDRS", "10.0.0.0/8")
    trusted = mcp_auth.capture_caller(_scope([(FORWARDED_HEADER, KEY.encode())], client=("10.0.0.1", 1)))
    assert trusted.key_fp == "sha256:" + mcp_auth._key_fingerprint(KEY)
