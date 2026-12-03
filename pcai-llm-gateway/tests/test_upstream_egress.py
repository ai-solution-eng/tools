"""Remote-endpoint egress: explicit proxy routing for upstream clients.

The upstream factory pins trust_env=False (audit L-1) so ambient HTTP(S)_PROXY
can never reroute prompts/keys — which also made a remote endpoint behind a
proxy unreachable. These pin the opt-in: settings.upstream_external_proxy
routes NON-cluster hosts through the proxy while the in-cluster fleet stays
direct, and an explicit caller transport is never wrapped.
"""

from __future__ import annotations

import asyncio

import httpx2
import pytest

from pcai_llm.config import settings
from pcai_llm.core.egress import (
    DEFAULT_NO_PROXY,
    UpstreamEgressTransport,
    build_egress_transport,
    effective_no_proxy,
    host_is_direct,
    parse_no_proxy,
)
from pcai_llm.routing.router import upstream_client


@pytest.mark.parametrize(
    "host",
    [
        "m.ns.svc.cluster.local",
        "vllm.ns.svc",
        "vllm.ns.cluster.local",
        "localhost",
        "127.0.0.1",
        "10.1.2.3",
        "172.16.5.5",
        "192.168.1.9",
        "::1",
    ],
)
def test_default_no_proxy_keeps_in_cluster_and_private_direct(host: str) -> None:
    assert host_is_direct(host, DEFAULT_NO_PROXY) is True


@pytest.mark.parametrize(
    "host",
    [
        "glm.example.com",
        "glm-53-flash.project-user-andrew-bydlon.serving.ld7-0202-ai-application.pcai0202.ld7.hpecolo.net",
        "10.20.30.40.example.com",  # a NAME, even one that looks like an IP prefix
    ],
)
def test_remote_hosts_are_proxied(host: str) -> None:
    assert host_is_direct(host, DEFAULT_NO_PROXY) is False


def test_custom_suffix_matches_subdomains_and_apex() -> None:
    assert host_is_direct("a.example.com", (".example.com",)) is True
    assert host_is_direct("example.com", (".example.com",)) is True
    assert host_is_direct("notexample.com", (".example.com",)) is False


def test_cidr_entries_match_literal_ips_not_names() -> None:
    assert host_is_direct("10.20.30.40", ("10.0.0.0/8",)) is True
    assert host_is_direct("11.20.30.40", ("10.0.0.0/8",)) is False
    # Matching is on the URL host, never on a resolved address.
    assert host_is_direct("box.corp.example", ("10.0.0.0/8",)) is False


def test_bracketed_ipv6_host_is_unwrapped() -> None:
    assert host_is_direct("[::1]", ("::1/128",)) is True


def test_empty_host_is_direct() -> None:
    assert host_is_direct("", DEFAULT_NO_PROXY) is True


def test_parse_and_effective_no_proxy() -> None:
    assert parse_no_proxy(" .svc , 10.0.0.0/8 ,, ") == (".svc", "10.0.0.0/8")
    assert effective_no_proxy("") == DEFAULT_NO_PROXY
    assert effective_no_proxy(".corp") == (".corp",)


def _mock(label: str) -> httpx2.MockTransport:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=label)

    return httpx2.MockTransport(handler)


def test_transport_routes_by_url_host() -> None:
    async def run() -> None:
        transport = UpstreamEgressTransport(direct=_mock("direct"), proxied=_mock("proxy"), no_proxy=DEFAULT_NO_PROXY)
        try:
            direct_resp = await transport.handle_async_request(
                httpx2.Request("GET", "http://m.ns.svc.cluster.local/v1/models")
            )
            proxied_resp = await transport.handle_async_request(
                httpx2.Request("GET", "https://glm.example.com/v1/models")
            )
            assert direct_resp.text == "direct"
            assert proxied_resp.text == "proxy"
        finally:
            await transport.aclose()

    asyncio.run(run())


def test_build_egress_transport_returns_routing_transport() -> None:
    transport = build_egress_transport(proxy_url="http://proxy.corp:8080", no_proxy="")
    assert isinstance(transport, UpstreamEgressTransport)
    asyncio.run(transport.aclose())


def test_upstream_client_is_direct_without_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "upstream_external_proxy", "")
    client = upstream_client()
    try:
        assert not isinstance(client._transport, UpstreamEgressTransport)
    finally:
        asyncio.run(client.aclose())


def test_upstream_client_routes_when_proxy_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "upstream_external_proxy", "http://proxy.corp:8080")
    monkeypatch.setattr(settings, "upstream_external_no_proxy", "")
    client = upstream_client()
    try:
        assert isinstance(client._transport, UpstreamEgressTransport)
    finally:
        asyncio.run(client.aclose())


def test_explicit_transport_is_never_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "upstream_external_proxy", "http://proxy.corp:8080")
    mock = _mock("direct")
    client = upstream_client(transport=mock)
    try:
        assert client._transport is mock
    finally:
        asyncio.run(client.aclose())
