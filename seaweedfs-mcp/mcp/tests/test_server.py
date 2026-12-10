"""Server tests: app assembly (the auth matrix), tool surface, and the
no-bytes-in-context contract.

Fleet pattern: TestClient(server._build_http_app()) with monkeypatch.setenv for
the auth matrix, plus one httpx.AsyncClient(ASGITransport) pass for the
non-TestClient path, and direct MCP tool calls asserting parsed JSON.

Run:  python3 -m pytest tests/test_server.py -v
"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import re

import httpx
import mcp_auth
import pytest
from botocore.stub import Stubber
from seaweedfs_mcp import server
from seaweedfs_mcp.s3store import S3Config, S3ConfigError, S3Store, build_s3_client
from starlette.testclient import TestClient

S3_ENV = {
    "S3_ENDPOINT": "http://seaweedfs-s3:8333",
    "S3_ACCESS_KEY": "test-access-key",
    "S3_SECRET_KEY": "test-secret-key",
}

CLUSTER = "http://seaweedfs-s3:8333"
PUBLIC = "https://seaweedfs-s3.example.com"

#: TestClient's default Host ("testserver") is not loopback; the SDK's implicit
#: DNS-rebinding protection in dev mode (no MCP_HOSTNAME) accepts loopback only.
HOST = {"Host": "localhost:8000"}
ACCEPT = {"Accept": "application/json, text/event-stream"}

READ_TOOLS = {
    "list_buckets",
    "list_objects",
    "stat_object",
    "search_objects",
    "read_text",
    "presign_get",
    "presign_put",
    "whoami",
}
WRITE_TOOLS = {"put_text", "delete_object"}

#: A long run of base64 alphabet characters is what an inlined blob looks like.
BASE64_BLOB = re.compile(r"[A-Za-z0-9+/]{256,}={0,2}")

#: Keys a bytes-returning server would use; none may ever appear in a result.
FORBIDDEN_KEYS = {"content", "data", "body", "bytes", "base64", "content_base64", "blob"}


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


#: Auth env a test starts from unless it sets one explicitly.
AUTH_ENV = (
    "MCP_API_KEYS",
    "SEAWEEDFS_API_KEYS",
    "MCP_API_KEYS_FILE",
    "SEAWEEDFS_API_KEYS_FILE",
    "MCP_GROUP_KEYS_FILE",
    "MCP_IDENTITY_POLICY_FILE",
    "MCP_CALLER_TRUSTED_CIDRS",
    "MCP_TRUST_FORWARDED_TOKEN",
    "MCP_REQUIRE_API_KEYS",
)


def _clean_auth_env(monkeypatch) -> None:
    for name in AUTH_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in S3_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MCP_ALLOWED_BUCKETS", raising=False)
    monkeypatch.delenv("MCP_PRESIGN_ENDPOINT", raising=False)
    monkeypatch.delenv("S3_PUBLIC_ENDPOINT", raising=False)
    server.reset_store()
    server.reset_identity()


@pytest.fixture()
def app(monkeypatch):
    # The tool-surface tests are about what the tools DO, not about the auth
    # posture, and this server is MANDATORY-auth by default: a keyless app
    # answers /mcp with 503. Opt out here; the posture itself is pinned by the
    # dedicated tests below (and by tests/test_mcp_auth.py).
    _clean_auth_env(monkeypatch)
    monkeypatch.setenv("MCP_REQUIRE_API_KEYS", "0")
    return server._build_http_app()


@pytest.fixture()
def mandatory_app(monkeypatch):
    """The DEFAULT posture: no key configured, MCP_REQUIRE_API_KEYS unset."""
    _clean_auth_env(monkeypatch)
    return server._build_http_app()


def _post(client, body, headers=None):
    return client.post("/mcp", json=body, headers={**HOST, **ACCEPT, **(headers or {})})


def _rpc(client, method, params=None, headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return _post(client, body, headers)


def _call(client, name, arguments=None, headers=None):
    return _rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, headers)


def _json_result(response) -> dict:
    payload = response.json()["result"]
    assert payload["isError"] is False, payload
    return json.loads(payload["content"][0]["text"])


def _error_text(response) -> str:
    payload = response.json()["result"]
    assert payload["isError"] is True, payload
    return payload["content"][0]["text"]


def _inject_store(monkeypatch, **overrides) -> Stubber:
    """Point server.get_store() at a Stubber-wrapped store (no network possible)."""
    env = {**S3_ENV, **{name: str(value) for name, value in overrides.items()}}
    config = S3Config.from_env(env)
    client = build_s3_client(config, config.endpoint)
    stubber = Stubber(client)
    # The same stubbed client backs both roles: normal API calls and the
    # bounded readiness-probe client (a Stubber is bound to one client object).
    monkeypatch.setattr(server, "_STORE", S3Store(config, clients={"cluster": client, "ready": client}))
    return stubber


def _head(size: int, content_type: str = "text/plain") -> dict:
    return {"ContentLength": size, "ContentType": content_type, "ETag": '"etag"', "Metadata": {}}


def _get(body: bytes, content_type: str = "text/plain") -> dict:
    return {"Body": io.BytesIO(body), "ContentLength": len(body), "ContentType": content_type}


async def _list_tools(mcp_server):
    return await mcp_server.list_tools()


def _tool_names(mcp_server) -> set[str]:
    return {tool.name for tool in asyncio.run(_list_tools(mcp_server))}


def _tool_descriptions(mcp_server) -> dict[str, str]:
    return {tool.name: (tool.description or "") for tool in asyncio.run(_list_tools(mcp_server))}


def _assert_no_bytes(payload, path: str = "result") -> None:
    """Walk a tool result: no base64 blobs, no bytes-bearing keys, JSON-safe leaves."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            assert key not in FORBIDDEN_KEYS, f"forbidden bytes-bearing key {key!r} at {path}"
            _assert_no_bytes(value, f"{path}.{key}")
        return
    if isinstance(payload, list):
        for index, item in enumerate(payload):
            _assert_no_bytes(item, f"{path}[{index}]")
        return
    assert payload is None or isinstance(payload, (str, int, float, bool)), (
        f"non-JSON leaf at {path}: {type(payload).__name__}"
    )
    if isinstance(payload, str):
        assert not BASE64_BLOB.search(payload), f"base64-looking blob at {path}"


# ---------------------------------------------------------------------------
# App assembly
# ---------------------------------------------------------------------------


def test_build_http_app_is_auth_wrapped(app):
    assert isinstance(app, mcp_auth.ApiKeyAuthMiddleware)
    paths = {route.path for route in app.routes}
    assert {"/health", "/healthz", "/mcp"} <= paths


def test_health_probes_are_open_without_a_key(app, monkeypatch):
    monkeypatch.setenv("MCP_API_KEYS", "some-key")
    with TestClient(app) as client:
        for path in ("/health", "/healthz"):
            response = client.get(path, headers=HOST)
            assert response.status_code == 200
            assert response.json() == {"status": "ok", "server": "seaweedfs-mcp"}


def test_both_http_transports_assemble(app):
    both = server._build_http_app({"streamable-http", "sse"})
    paths = {route.path for route in both.routes}
    assert {"/health", "/healthz", "/mcp"} <= paths
    sse_only = server._build_http_app({"sse"})
    assert "/healthz" in {route.path for route in sse_only.routes}


def test_create_app_factory_builds_an_authenticated_app(app):
    built = server.create_app()
    assert isinstance(built, mcp_auth.ApiKeyAuthMiddleware)


def test_create_app_refuses_to_start_without_a_key_by_default(monkeypatch, capsys):
    """The uvicorn --factory entry point enforces the mandatory-auth posture."""
    _clean_auth_env(monkeypatch)
    with pytest.raises(SystemExit) as excinfo:
        server.create_app()
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "seaweedfs-mcp refuses to start" in err
    assert "MCP_REQUIRE_API_KEYS" in err


def test_create_app_starts_when_the_key_secret_is_wired(monkeypatch):
    _clean_auth_env(monkeypatch)
    monkeypatch.setenv("MCP_API_KEYS", "secret-1")
    assert isinstance(server.create_app(), mcp_auth.ApiKeyAuthMiddleware)


def test_create_app_accepts_a_group_key_file_as_the_gate(monkeypatch, tmp_path):
    """A group-key document is a gate of its own: no deployment key needed."""
    _clean_auth_env(monkeypatch)
    keys = tmp_path / "group-keys"
    keys.write_text("swfs-team-a: team-key-1\n", encoding="utf-8")
    monkeypatch.setenv("MCP_GROUP_KEYS_FILE", str(keys))
    server.reset_identity()
    assert isinstance(server.create_app(), mcp_auth.ApiKeyAuthMiddleware)


def test_create_app_can_opt_out_for_local_development(monkeypatch):
    _clean_auth_env(monkeypatch)
    monkeypatch.setenv("MCP_REQUIRE_API_KEYS", "0")
    assert isinstance(server.create_app(), mcp_auth.ApiKeyAuthMiddleware)


# ---------------------------------------------------------------------------
# Auth matrix (fleet middleware, keys re-read per request)
# ---------------------------------------------------------------------------


def test_mcp_is_open_when_the_mandatory_auth_opt_out_is_set(app):
    """MCP_REQUIRE_API_KEYS=0 keeps the shared module's documented dev mode."""
    with TestClient(app) as client:
        assert _rpc(client, "tools/list").status_code == 200


def test_mcp_503_by_default_when_no_key_is_configured(mandatory_app):
    """MANDATORY-auth server: a missing Secret must never serve /mcp OPEN."""
    with TestClient(mandatory_app) as client:
        response = _rpc(client, "tools/list")
        assert response.status_code == 503
        assert "MCP_REQUIRE_API_KEYS" in response.text
        # A misconfiguration is not an auth failure: no 401 challenge.
        assert "www-authenticate" not in response.headers
        # Probes stay up so the pod is not restarted for a Secret problem.
        assert client.get("/healthz", headers=HOST).status_code == 200


def test_mcp_401_without_a_key(app, monkeypatch):
    monkeypatch.setenv("MCP_API_KEYS", "secret-1")
    with TestClient(app) as client:
        response = _rpc(client, "tools/list")
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert "unauthorized" in response.text


def test_mcp_200_with_the_universal_key(app, monkeypatch):
    monkeypatch.setenv("MCP_API_KEYS", "secret-1")
    with TestClient(app) as client:
        assert _rpc(client, "tools/list", headers={"X-API-Key": "secret-1"}).status_code == 200
        assert _rpc(client, "tools/list", headers={"X-API-Key": "wrong"}).status_code == 401


def test_mcp_accepts_the_server_alias_and_bearer_scheme(app, monkeypatch):
    monkeypatch.setenv("SEAWEEDFS_API_KEYS", "alias-key")
    with TestClient(app) as client:
        assert _rpc(client, "tools/list", headers={"Authorization": "Bearer alias-key"}).status_code == 200


def test_empty_key_file_is_an_authoritative_deny(app, monkeypatch, tmp_path):
    """P1-15: an existing-but-empty key file revokes EVERY key (no fall-open)."""
    key_file = tmp_path / "api-keys"
    key_file.write_text("")
    monkeypatch.setenv("MCP_API_KEYS", "env-key-still-set")
    monkeypatch.setenv("MCP_API_KEYS_FILE", str(key_file))
    with TestClient(app) as client:
        assert _rpc(client, "tools/list").status_code == 401
        assert _rpc(client, "tools/list", headers={"X-API-Key": "env-key-still-set"}).status_code == 401
        assert client.get("/healthz", headers=HOST).status_code == 200


def test_forwarded_token_is_not_a_credential_from_an_untrusted_peer(app, monkeypatch):
    """AEGIS-LLM-007: the header is only a credential THROUGH the auth proxy."""
    monkeypatch.setenv("MCP_API_KEYS", "secret-1")
    with TestClient(app) as client:
        # No trusted CIDRs are configured, so the proxy header is ignored.
        response = _rpc(client, "tools/list", headers={"X-Auth-Request-Access-Token": "secret-1"})
        assert response.status_code == 401
        # The documented legacy escape hatch restores the unconditional read.
        monkeypatch.setenv("MCP_TRUST_FORWARDED_TOKEN", "any")
        response = _rpc(client, "tools/list", headers={"X-Auth-Request-Access-Token": "secret-1"})
        assert response.status_code == 200


def test_key_file_rotation_reaches_a_running_process(app, monkeypatch, tmp_path):
    key_file = tmp_path / "api-keys"
    key_file.write_text("old-key\n")
    monkeypatch.setenv("MCP_API_KEYS_FILE", str(key_file))
    with TestClient(app) as client:
        assert _rpc(client, "tools/list", headers={"X-API-Key": "old-key"}).status_code == 200
        key_file.write_text("new-key\n")
        assert _rpc(client, "tools/list", headers={"X-API-Key": "old-key"}).status_code == 401
        assert _rpc(client, "tools/list", headers={"X-API-Key": "new-key"}).status_code == 200


# ---------------------------------------------------------------------------
# Tool surface
# ---------------------------------------------------------------------------


def test_tools_list_read_only_surface_by_default(app):
    with TestClient(app) as client:
        response = _rpc(client, "tools/list")
        assert response.status_code == 200
        tools = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
    assert set(tools) == READ_TOOLS
    assert not WRITE_TOOLS & set(tools)
    read_only_hints = {name: tool.get("annotations", {}).get("readOnlyHint") for name, tool in tools.items()}
    assert read_only_hints["list_buckets"] is True
    assert read_only_hints["read_text"] is True
    assert read_only_hints["presign_get"] is True
    # presign_put performs no mutation but hands out a WRITE capability URL.
    assert read_only_hints["presign_put"] is False
    # Every tool documents the no-bytes contract or its write gating.
    assert "never" in tools["read_text"]["description"].lower()


def test_write_tools_registered_only_when_mcp_allow_write_is_set(monkeypatch):
    monkeypatch.setenv("MCP_ALLOW_WRITE", "1")
    try:
        reloaded = importlib.reload(server)
        assert WRITE_TOOLS <= _tool_names(reloaded.mcp)
        descriptions = _tool_descriptions(reloaded.mcp)
        assert "MCP_ALLOW_WRITE" in descriptions["put_text"]
        assert "MCP_ALLOW_WRITE" in descriptions["delete_object"]
        assert WRITE_TOOLS <= {tool.name for tool in asyncio.run(_list_tools(reloaded.mcp))}
    finally:
        monkeypatch.delenv("MCP_ALLOW_WRITE", raising=False)
        importlib.reload(server)
    assert not WRITE_TOOLS & _tool_names(server.mcp)


# ---------------------------------------------------------------------------
# Tool calls end to end (stubbed S3, real MCP transport)
# ---------------------------------------------------------------------------


def test_tool_call_list_buckets_round_trip(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    stubber.add_response(
        "list_buckets",
        {"Buckets": [{"Name": "documents", "CreationDate": "2026-01-02T03:04:05+00:00"}]},
        {},
    )
    stubber.activate()
    with TestClient(app) as client:
        result = _json_result(_call(client, "list_buckets"))
    assert result == {"buckets": [{"name": "documents", "creation_date": "2026-01-02T03:04:05Z"}]}
    stubber.assert_no_pending_responses()


def test_tool_call_read_text_pages_through_an_object(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    body = b"hello world"
    stubber.add_response("head_object", _head(len(body)), {"Bucket": "b1", "Key": "greeting.txt"})
    stubber.add_response(
        "get_object",
        _get(body[:5]),
        {"Bucket": "b1", "Key": "greeting.txt", "Range": "bytes=0-4"},
    )
    stubber.activate()
    with TestClient(app) as client:
        first = _json_result(_call(client, "read_text", {"bucket": "b1", "key": "greeting.txt", "max_bytes": 5}))
    assert first["text"].startswith("hello")
    assert "[... truncated" in first["text"]
    assert first["truncated"] is True
    assert first["next_offset"] == 5
    assert first["untrusted_content_notice"] is True
    _assert_no_bytes(first)


def test_tool_call_binary_refusal_points_at_presign_get(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    stubber.add_response("head_object", _head(2048, "image/png"), {"Bucket": "b1", "Key": "logo.png"})
    stubber.activate()
    with TestClient(app) as client:
        response = _call(client, "read_text", {"bucket": "b1", "key": "logo.png"})
    message = _error_text(response)
    assert "presign_get" in message
    assert "never returns object bytes" in message
    stubber.assert_no_pending_responses()


def test_tool_call_presign_ttl_follows_the_server_default(app, monkeypatch):
    monkeypatch.setenv("MCP_PRESIGN_TTL", "120")
    with TestClient(app) as client:
        result = _json_result(_call(client, "presign_get", {"bucket": "b1", "key": "k"}))
    assert result["expires_in"] == 120
    assert result["expires_in_seconds"] == 120


def test_tool_call_presign_get_uses_the_configured_default_endpoint(app, monkeypatch):
    monkeypatch.setenv("S3_PUBLIC_ENDPOINT", PUBLIC)
    monkeypatch.setenv("MCP_PRESIGN_ENDPOINT", "public")
    with TestClient(app) as client:
        result = _json_result(_call(client, "presign_get", {"bucket": "b1", "key": "report.pdf"}))
    assert result["endpoint_used"] == "public"
    assert result["download_url"] == result["url"]
    assert result["url"].startswith(PUBLIC + "/b1/report.pdf?")


def test_tool_call_whoami_exposes_the_presign_default(app, monkeypatch):
    monkeypatch.setenv("S3_PUBLIC_ENDPOINT", PUBLIC)
    with TestClient(app) as client:
        result = _json_result(_call(client, "whoami"))
    assert result["endpoint_public"] == PUBLIC
    assert result["presign_endpoint"] == "auto"
    assert result["presign_endpoint_default"] == "public"
    assert result["write_enabled"] is False
    assert result["max_read_bytes"] == 65536


def test_tool_error_mapping_for_a_missing_object(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    stubber.add_client_error(
        "head_object",
        service_error_code="NoSuchKey",
        http_status_code=404,
        expected_params={"Bucket": "b1", "Key": "nope"},
    )
    stubber.activate()
    with TestClient(app) as client:
        message = _error_text(_call(client, "stat_object", {"bucket": "b1", "key": "nope"}))
    assert "not found" in message


# ---------------------------------------------------------------------------
# Probes: /healthz is liveness only, /readyz checks S3
# ---------------------------------------------------------------------------


def test_readyz_200_when_the_store_answers(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    stubber.add_response("list_buckets", {"Buckets": [{"Name": "b1"}]}, {})
    stubber.activate()
    with TestClient(app) as client:
        response = client.get("/readyz", headers=HOST)
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "s3": "ok"}


def test_readyz_503_when_the_store_raises(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    stubber.add_client_error(
        "list_buckets",
        service_error_code="AccessDenied",
        service_message="Access Denied",
        http_status_code=403,
    )
    stubber.activate()
    with TestClient(app) as client:
        response = client.get("/readyz", headers=HOST)
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not-ready"
    assert "access denied" in body["s3"]


def test_readyz_503_body_never_leaks_credentials(app, monkeypatch):
    stubber = _inject_store(
        monkeypatch,
        S3_ACCESS_KEY="AKIAREADYKEYVALUE",
        S3_SECRET_KEY="READYSECRETVALUE",
    )
    stubber.add_client_error(
        "list_buckets",
        service_error_code="InvalidAccessKeyId",
        service_message="The AWS Access Key Id you provided does not exist in our records.",
        http_status_code=403,
    )
    stubber.activate()
    with TestClient(app) as client:
        response = client.get("/readyz", headers=HOST)
    assert response.status_code == 503
    assert "AKIAREADYKEYVALUE" not in response.text
    assert "READYSECRETVALUE" not in response.text
    assert "not-ready" in response.text


def test_readyz_503_when_configuration_is_missing(app, monkeypatch):
    for name in ("S3_ENDPOINT", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    server.reset_store()
    with TestClient(app) as client:
        response = client.get("/readyz", headers=HOST)
    assert response.status_code == 503
    assert response.json()["status"] == "not-ready"


def test_probes_are_public_while_mcp_stays_gated(app, monkeypatch):
    monkeypatch.setenv("MCP_API_KEYS", "secret-1")
    stubber = _inject_store(monkeypatch)
    stubber.add_response("list_buckets", {"Buckets": []}, {})
    stubber.add_client_error("list_buckets", service_error_code="SlowDown", http_status_code=503)
    stubber.activate()
    with TestClient(app) as client:
        # No API key on any probe, exactly like a Kubernetes probe.
        assert client.get("/readyz", headers=HOST).status_code == 200
        assert client.get("/healthz", headers=HOST).status_code == 200
        # S3 down: readiness fails, liveness does not (no restart loop).
        assert client.get("/readyz", headers=HOST).status_code == 503
        assert client.get("/healthz", headers=HOST).status_code == 200
        assert client.get("/health", headers=HOST).status_code == 200
        # The MCP surface is still behind the key.
        assert _rpc(client, "tools/list").status_code == 401


# ---------------------------------------------------------------------------
# THE contract: no tool result can carry bytes or base64
# ---------------------------------------------------------------------------


def test_no_tool_result_contains_bytes_or_base64(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    stubber.add_response("list_buckets", {"Buckets": [{"Name": "b1", "CreationDate": "2026-01-02T03:04:05Z"}]}, {})
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": [{"Key": "a.txt", "Size": 5, "ETag": '"e"', "LastModified": "2026-01-02T03:04:05Z"}],
            "IsTruncated": False,
        },
        {"Bucket": "b1", "MaxKeys": 200, "Delimiter": "/"},
    )
    stubber.add_response("head_object", _head(11), {"Bucket": "b1", "Key": "a.txt"})
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": "a.txt", "Size": 5, "ETag": '"e"'}], "IsTruncated": False},
        {"Bucket": "b1", "MaxKeys": 1000},
    )
    stubber.add_response("head_object", _head(11), {"Bucket": "b1", "Key": "a.txt"})
    stubber.add_response("get_object", _get(b"hello world"), {"Bucket": "b1", "Key": "a.txt", "Range": "bytes=0-10"})
    stubber.activate()
    with TestClient(app) as client:
        calls = {
            "list_buckets": {},
            "list_objects": {"bucket": "b1"},
            "stat_object": {"bucket": "b1", "key": "a.txt"},
            "search_objects": {"bucket": "b1", "query": "txt"},
            "read_text": {"bucket": "b1", "key": "a.txt"},
            "presign_get": {"bucket": "b1", "key": "a.txt"},
            "presign_put": {"bucket": "b1", "key": "a.txt"},
            "whoami": {},
        }
        for name, arguments in calls.items():
            response = _call(client, name, arguments)
            result = _json_result(response)
            _assert_no_bytes(result)
            # The raw wire payload must be blob-free too, not just the parsed view.
            assert not BASE64_BLOB.search(response.text), f"base64 blob in the {name} wire payload"
    stubber.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# Failure modes
# ---------------------------------------------------------------------------


def test_missing_s3_configuration_fails_loud(monkeypatch):
    for name in ("S3_ENDPOINT", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    server.reset_store()
    with pytest.raises(S3ConfigError) as excinfo:
        server.get_store()
    assert "S3_ENDPOINT" in str(excinfo.value)


# ---------------------------------------------------------------------------
# httpx ASGITransport pass (no TestClient) — the lifespan must start the MCP
# session manager, so it is driven explicitly around the client.
# ---------------------------------------------------------------------------


async def test_async_asgi_transport_health_and_auth(app, monkeypatch):
    monkeypatch.setenv("MCP_API_KEYS", "async-key")
    async with app.app.router.lifespan_context(app.app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
            health = await client.get("/healthz")
            assert health.status_code == 200
            assert health.json() == {"status": "ok", "server": "seaweedfs-mcp"}
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            unauthorized = await client.post("/mcp", json=body, headers=ACCEPT)
            assert unauthorized.status_code == 401
            authorized = await client.post("/mcp", json=body, headers={**ACCEPT, "Authorization": "Bearer async-key"})
            assert authorized.status_code == 200
            assert "tools" in authorized.json()["result"]
