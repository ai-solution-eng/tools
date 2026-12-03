"""Explicit egress routing for upstream HTTP clients (remote endpoints).

WHY THIS EXISTS
---------------
Every client that talks to an upstream (model pools, admin probes, MCP
sessions, enrollment RAG, tracing) is built by
``routing.router.upstream_client`` with ``trust_env=False`` (audit L-1):
ambient HTTP(S)_PROXY must never reroute prompts, keys or completions
through a host the gateway does not control, and a bracketed-IPv6 NO_PROXY
entry must never crash the app at lifespan start.

That posture assumed every upstream is IN-CLUSTER. A REMOTE endpoint
(another PCAI box, a model behind the corporate egress proxy) is unreachable
that way when the only path out is a proxy. This module adds an EXPLICIT,
opt-in proxy for exactly those hosts:

  PCAI_LLM_UPSTREAM_EXTERNAL_PROXY     proxy URL (empty = direct, legacy)
  PCAI_LLM_UPSTREAM_EXTERNAL_NO_PROXY  comma-separated host suffixes/CIDRs
                                       that stay DIRECT (empty = the
                                       built-in cluster/private list below)

A request whose HOST matches the no-proxy list uses the direct transport;
everything else uses the proxy transport. ``trust_env`` stays False on BOTH
transports, so this is the ONLY way a proxy applies to an upstream call.
Matching is on the URL host, never on the resolved address: a remote
endpoint registered by DNS name is proxied even when it resolves into a
private range, and an in-cluster endpoint registered by ClusterIP stays
direct through the CIDR entries.
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Sequence
from typing import Any

import httpx2

log = logging.getLogger(__name__)

# In-cluster DNS suffixes + loopback/link-local/RFC1918. Same posture as the
# fleet's NO_PROXY convention: the gateway's legitimate upstreams are private
# services, so they must never be sent to an external proxy. Keep this in
# sync with the DEPLOYMENT.md env table.
DEFAULT_NO_PROXY: tuple[str, ...] = (
    ".svc",
    ".svc.cluster",
    ".svc.cluster.local",
    ".cluster.local",
    "localhost",
    "127.0.0.0/8",
    "::1/128",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "fe80::/10",
    "fc00::/7",
)


def parse_no_proxy(raw: str | None) -> tuple[str, ...]:
    """Split a comma-separated no-proxy list into normalized entries."""
    out: list[str] = []
    for item in (raw or "").split(","):
        item = item.strip().lower()
        if item:
            out.append(item)
    return tuple(out)


def effective_no_proxy(raw: str | None) -> tuple[str, ...]:
    """The entries actually used: an empty setting means the built-in list."""
    return parse_no_proxy(raw) or DEFAULT_NO_PROXY


def _bare_host(host: str) -> str:
    """Lowercase, drop an IPv6 bracket pair and a single trailing dot."""
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    return h.rstrip(".")


def host_is_direct(host: str, no_proxy: Sequence[str]) -> bool:
    """True when a request to `host` must bypass the external proxy.

    Entries are host suffixes (".svc.cluster.local", "localhost") or IP
    addresses/networks ("10.0.0.0/8", "::1"). An empty/unknown host is
    treated as DIRECT so a malformed URL fails against the real upstream
    (visible) instead of a proxy (confusing).
    """
    if not host:
        return True
    h = _bare_host(host)
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        addr = None
    for raw in no_proxy:
        entry = raw.strip().lower()
        if not entry:
            continue
        if "/" in entry:
            try:
                network = ipaddress.ip_network(entry, strict=False)
            except ValueError:
                continue
            if addr is not None and addr in network:
                return True
            continue
        try:
            literal = ipaddress.ip_address(entry)
        except ValueError:
            literal = None
        if literal is not None:
            if addr is not None and addr == literal:
                return True
            continue
        name = entry.lstrip(".")
        if name and (h == name or h.endswith("." + name)):
            return True
    return False


class UpstreamEgressTransport(httpx2.AsyncBaseTransport):
    """Per-request direct-vs-proxy transport for the upstream client.

    httpx has no per-request proxy switch, and one client serves BOTH the
    in-cluster fleet and the remote pools — so the choice is made here, on
    every request, from the URL host. Both inner transports are real
    AsyncHTTPTransports (connection pooling preserved).
    """

    def __init__(
        self,
        *,
        direct: httpx2.AsyncBaseTransport,
        proxied: httpx2.AsyncBaseTransport,
        no_proxy: Sequence[str],
    ) -> None:
        self._direct = direct
        self._proxied = proxied
        self._no_proxy = tuple(no_proxy)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if host_is_direct(request.url.host, self._no_proxy):
            return await self._direct.handle_async_request(request)
        return await self._proxied.handle_async_request(request)

    async def aclose(self) -> None:
        for transport in (self._direct, self._proxied):
            try:
                await transport.aclose()
            except Exception:  # close must not mask the other transport
                log.warning("upstream egress: transport close failed", exc_info=True)


def build_egress_transport(
    *,
    proxy_url: str,
    no_proxy: str | None,
    verify: Any = True,
    limits: httpx2.Limits | None = None,
) -> httpx2.AsyncBaseTransport:
    """Build the routing transport. Caller only reaches this when a proxy is set."""
    transport_kwargs: dict[str, Any] = {"verify": verify, "trust_env": False}
    if limits is not None:
        transport_kwargs["limits"] = limits
    return UpstreamEgressTransport(
        direct=httpx2.AsyncHTTPTransport(**transport_kwargs),
        proxied=httpx2.AsyncHTTPTransport(proxy=proxy_url, **transport_kwargs),
        no_proxy=effective_no_proxy(no_proxy),
    )
