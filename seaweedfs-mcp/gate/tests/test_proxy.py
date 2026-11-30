"""Proxy behaviour — the filer UI must keep working through the gate.

Everything here goes through the real ASGI stack: gate app -> auth middleware
-> streaming proxy -> the fake filer Starlette app.
"""

from __future__ import annotations

import hashlib

import httpx
from conftest import FakeFiler, build_gate, make_settings

BEARER = {"authorization": "Bearer admin-secret-key"}


async def test_root_and_directory_paths_pass_through_unchanged(gate, filer):
    client, _ = gate()
    assert (await client.get("/", headers=BEARER)).status_code == 200
    assert filer.last_request["path"] == "/"

    response = await client.get("/dir/a/b", headers=BEARER)
    assert response.status_code == 200
    assert filer.last_request["path"] == "/dir/a/b"


async def test_query_string_passes_through_unchanged(gate, filer):
    client, _ = gate()
    response = await client.get("/dir/list?limit=10&path=%2Fdeep&sort=name", headers=BEARER)
    assert response.status_code == 200
    assert filer.last_request["query"] == "limit=10&path=%2Fdeep&sort=name"


async def test_status_codes_pass_through_including_3xx(gate, filer):
    client, _ = gate()
    redirect = await client.get("/redirect", headers=BEARER)
    assert redirect.status_code == 302
    assert redirect.headers["location"] == "/"
    assert (await client.get("/status/404", headers=BEARER)).status_code == 404
    assert (await client.get("/status/418", headers=BEARER)).status_code == 418


async def test_content_type_is_preserved(gate, filer):
    client, _ = gate()
    response = await client.get("/plain", headers=BEARER)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text == "plain text body"


async def test_hop_by_hop_request_headers_are_dropped(gate, filer):
    client, _ = gate()
    response = await client.get(
        "/echo",
        headers={
            **BEARER,
            "connection": "close",
            "keep-alive": "timeout=5",
            "upgrade": "h2c",
            "te": "trailers",
            "trailer": "x-checksum",
        },
    )
    assert response.status_code == 200
    forwarded = filer.last_request["headers"]
    # The client's hop-by-hop values must not survive the hop.  (httpx emits its
    # own Connection header for the NEW connection, which is correct per RFC 7230
    # — hop-by-hop means per-hop, not end-to-end.)
    for name in ("keep-alive", "upgrade", "te", "trailer"):
        assert name not in forwarded, name
    assert forwarded.get("connection") != "close"


async def test_hop_by_hop_response_headers_are_dropped(gate, filer):
    client, _ = gate()
    response = await client.get("/hop", headers=BEARER)
    assert response.status_code == 200
    assert "connection" not in response.headers
    assert "keep-alive" not in response.headers
    assert "proxy-authenticate" not in response.headers
    assert response.headers["x-keep"] == "yes"


async def test_credentials_and_identity_headers_never_reach_the_filer(gate, filer):
    client, _ = gate()
    response = await client.get(
        "/echo",
        headers={
            **BEARER,
            "cookie": "pcai-sso=session-token; other=keep-me",
            "x-auth-request-user": "mallory",
            "x-auth-request-groups": "admins",
            "x-forwarded-user": "mallory",
            "x-forwarded-groups": "admins",
            "x-forwarded-for": "6.6.6.6",
            "x-forwarded-proto": "https",
            "x-forwarded-host": "evil.test",
        },
    )
    assert response.status_code == 200
    forwarded = filer.last_request["headers"]
    assert "authorization" not in forwarded
    assert forwarded["cookie"] == "other=keep-me"
    for name in (
        "x-auth-request-user",
        "x-auth-request-groups",
        "x-forwarded-user",
        "x-forwarded-groups",
        "x-real-ip",
    ):
        assert name not in forwarded, name
    # ... and the forwarding headers are OURS, derived from the connection.
    assert forwarded["x-forwarded-for"] == "127.0.0.1"
    assert forwarded["x-forwarded-proto"] == "http"
    assert forwarded["x-forwarded-host"] == "gate.test"


async def test_query_key_never_reaches_the_filer(gate, filer):
    client, _ = gate()
    response = await client.get("/echo?key=admin-secret-key&x=1")
    assert response.status_code == 200
    assert filer.last_request["query"] == "x=1"
    assert b"admin-secret-key" not in b"".join(name + b":" + value for name, value in filer.last_request["raw_headers"])


async def test_five_megabyte_upload_streams_through_intact(gate, filer):
    client, _ = gate()
    payload = bytes(range(256)) * (5 * 4096)
    assert len(payload) == 5 * 1024 * 1024

    async def body():
        for start in range(0, len(payload), 1024 * 1024):
            yield payload[start : start + 1024 * 1024]

    response = await client.post(
        "/upload",
        content=body(),
        headers={**BEARER, "content-type": "application/octet-stream"},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["size"] == len(payload)
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()
    assert result["chunks"] > 1, "the body was coalesced instead of streamed"


async def test_bytes_upload_with_content_length_is_intact(gate, filer):
    client, _ = gate()
    payload = b"z" * (512 * 1024)
    response = await client.post("/upload", content=payload, headers=BEARER)
    assert response.status_code == 200
    assert response.json()["sha256"] == hashlib.sha256(payload).hexdigest()


async def test_multi_megabyte_download_streams_through_intact(gate, filer):
    client, _ = gate()
    response = await client.get("/download", headers=BEARER)
    assert response.status_code == 200
    assert len(response.content) == 4 * 1024 * 1024
    assert response.content == b"D" * (4 * 1024 * 1024)
    assert response.headers["content-type"] == "application/octet-stream"


async def test_range_request_and_validators_pass_through(gate, filer):
    client, _ = gate()
    response = await client.get(
        "/range",
        headers={**BEARER, "range": "bytes=2-5", "if-range": '"abc123"', "if-none-match": '"abc123"'},
    )
    assert response.status_code == 206
    assert response.content == b"2345"
    assert response.headers["content-range"] == "bytes 2-5/10"
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["etag"] == '"abc123"'
    assert response.headers["last-modified"] == "Wed, 21 Oct 2015 07:28:00 GMT"
    forwarded = filer.last_request["headers"]
    assert forwarded["range"] == "bytes=2-5"
    assert forwarded["if-range"] == '"abc123"'
    assert forwarded["if-none-match"] == '"abc123"'


async def test_head_request_keeps_the_content_length_and_no_body(gate, filer):
    client, _ = gate()
    response = await client.head("/", headers=BEARER)
    assert response.status_code == 200
    assert response.content == b""
    assert int(response.headers["content-length"]) > 0


async def test_unusual_methods_are_proxied(gate, filer):
    client, _ = gate()
    response = await client.request("PROPFIND", "/echo", headers=BEARER)
    assert response.status_code == 200
    assert filer.last_request["method"] == "PROPFIND"


async def test_upstream_connection_failure_is_502(filer):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(refuse),
            base_url="http://filer.test",
            follow_redirects=False,
        )

    client, _ = build_gate(make_settings(), filer, client_factory=factory)
    response = await client.get("/", headers=BEARER)
    assert response.status_code == 502
    assert response.json() == {"error": "upstream_unavailable"}


async def test_proxy_does_not_follow_redirects(filer):
    """3xx is data for the browser, not something the gate chases."""
    client, _ = build_gate(make_settings(), FakeFiler())
    response = await client.get("/redirect", headers=BEARER)
    assert response.status_code == 302
    assert response.headers["location"] == "/"


def test_default_upstream_client_ignores_ambient_proxies(monkeypatch):
    """PCAI pods inherit HTTP_PROXY fleet-wide; the in-cluster filer must bypass it.

    A bracketed IPv6 ``NO_PROXY`` entry (``[::1]``, set on this platform) even
    makes httpx's env-proxy parser raise InvalidURL while CONSTRUCTING the
    client, so this is a regression test for a real 500-everything failure.
    """
    from filer_gate.app import _default_client

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1,[::1]")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1,[::1]")

    client = _default_client(make_settings())
    assert client._trust_env is False
