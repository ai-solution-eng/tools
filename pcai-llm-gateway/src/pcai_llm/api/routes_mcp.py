"""Federated /mcp endpoint: MCP 2.0 streamable-http front door to the fleet's
upstream MCP servers, behind gateway virtual-key auth and per-tool ACLs.

Wiring (mirrors mcp_servers/applygate_mcp/server.py + mcp_auth.py):

* The streamable-http ASGI app (json_response=True, stateless_http=True —
  any replica serves any request) is mounted at /mcp behind a pure-ASGI
  bearer-auth wrapper that authenticates EVERY request via
  core.keys.authenticate (fail closed: 401 on missing/invalid/revoked/
  expired) and additionally requires the "mcp" scope (403). 401/403 are
  returned as plain JSON before the MCP session manager ever sees them.
* ``mount(app)`` appends a Starlette Route("/mcp", <wrapper>) directly to
  the app's router and merges the MCP session-manager's run() context into
  the app's lifespan. app.py calls ``routes_mcp.mount(app)`` exactly once
  at factory time. Why a Route (not app.mount): a Mount at "/mcp" makes the
  MCP SDK's internal Route("/mcp") live at /mcp/mcp (and 307-redirects the
  exact /mcp path, which streamable-http clients refuse to follow);
  appending the route keeps the SDK's /mcp path working as-is under the
  FastAPI router.

Tool surface — TWO layers, ONE gate chain:

* Flat per-tool exposure (default, ``PCAI_LLM_MCP_FLAT_TOOLS=1``): tools/list
  returns the CALLING KEY's granted tools as individual MCP tools named
  ``{server}__{tool}`` (sanitized to the MCP name grammar, see
  ``flat_tool_name``), each carrying the upstream tool's real inputSchema and
  annotations. Statelessness makes the per-request listing natural: the auth
  wrapper binds the caller before the MCP app runs, and the gateway's
  MCPServer subclass serves tools/list dynamically per request (see
  _GatewayMCPServer for the inspected SDK extension point and the contextvar
  evidence test). A server on which the key holds ZERO grants contributes NO
  tools and NO URL anywhere in the response — the same discipline as the
  catalog's granted_servers filter. Zero grants also means zero upstream
  fetches.
* The two gateway-level tools — ``mcp_catalog`` (what can this key see?) and
  ``mcp_call`` (call one granted tool on one upstream server by explicit
  name) — KEEP WORKING unchanged as the compat surface for off-cluster
  consumers (sproket et al.) that still list/call by explicit name.

Preserved choke point (the reason this stays safe): tools/call accepts BOTH
flattened names and the gateway tool names, and EVERY path funnels through
the same gate chain in ``_gated_mcp_call`` — validation → RPM rate limit →
registry lookup → per-key ACL (default-deny) → ARGUMENT/GRANT POLICY STAGE
(mcpf.arg_policy.gate_call: admin-tool refusal → argument destination policy →
payload telemetry → read+egress separation, hardening P0-1) → server
tool-policy → TOOL-PIN DISPATCH GATE (recommendation B3: in ``block`` mode a
tool whose definition changed or vanished since it was pinned is refused here
— after the ACL and before the upstream session opens, the same position the
relay's own gate uses) → DESTRUCTIVE-TOOL APPROVAL GATE (B8, 2026-11-23: in
``enforce`` mode a listed destructive tool with no matching live approval token
is refused here; ``warn`` records the request and passes; ``off`` is inert) →
proxied call → ledger settle; the result is then
SCREENED for injected instructions (B3: core.tool_injection, gated by
``settings.tool_injection_screen``) before it is handed back. The SAME stage
runs on the relay path (routes_proxy._relay_executor), which is where a
model's own tool calls execute. The flat surface re-exposes upstream tools by NAME
only; it does not create a second enforcement path. ``_mcp_call`` is now a
thin wrapper over that chain (failover disabled — an explicit target never
silently moves), while flattened calls additionally FAILOVER on
transport-level failure to the next priority-ordered enabled server that (a)
exposes the same tool per the cached listing, (b) the key holds an explicit
grant on, (c) passes tool policy — bounded by ``PCAI_LLM_MCP_FAILOVER_
ATTEMPTS`` retries after the primary. A DISPATCH-PIN REFUSAL on one
candidate is a per-candidate skip like a transport fault (wave 3, R1): a
granted, approved later candidate still serves the call, and the pin reason
becomes the call's answer only when no candidate can serve. THIS ASYMMETRY IS
DELIBERATE:
``mcp_call(server, tool)`` names its target, so moving it would silently
change what the caller addressed; a flattened call names only a tool, and
the fleet priority order is the documented tiebreak. Kill switch: setting
``PCAI_LLM_MCP_FLAT_TOOLS=0`` reverts tools/list to exactly the two gateway
tools and unknown-tools flattened calls — the pre-flat surface, bit-for-bit.

Tool-trust controls (recommendation B3, 2026-11-23): the relay has carried
tool-DEFINITION pinning (core.tool_pin) and tool-RESULT screening
(core.tool_injection) since 2026-11-10, but this surface — one OTLP window put it at
relay's tool-call traffic — was neither pinned nor screened, so the controls
covered the minority path. Both now run here, reusing those modules and the
relay's process-wide pin store (one approval per server definition, whichever
surface observed it; no second implementation exists to drift): tools/list and
mcp_catalog observe every offered definition's fingerprint (the OFFER half —
``block`` drops a rewritten tool from the surface), ``_gated_mcp_call``
re-checks the definition at dispatch (the DISPATCH half — ``block`` refuses a
rewritten or vanished tool, AND a pinned tool whose current definition cannot
be verified because no listing is cached: the cold window fails CLOSED for a
pinned tool, wave 3 R2) and screens every result payload before it returns.
Defaults are unchanged and byte-identical: ``warn`` logs and passes through,
``off`` is inert. See the "Tool-trust controls on /mcp" section below for the
latency argument (no I/O, no DB, no extra upstream call) and for the cold-cache
rule that qualifies it.

Listing cache: raw per-server upstream listings are cached per server for
``PCAI_LLM_MCP_CATALOG_CACHE_S`` seconds (key-independent payload; ACL
filtering stays per-request) and invalidated on every admin MCP-registry
mutation via the registry-change hook (core.registry.on_mcp_registry_change).
A dead upstream is skipped-with-error exactly as before; a STALE cached
listing is preferred over an error (marked choice: discovery availability
beats freshness).

Caller identity: the auth wrapper records the authenticated KeyRecord in a
contextvar. The stateless session manager serves requests inline in the
request task (json_response mode) / spawns handlers from it (task groups
inherit contextvars), so BOTH tools/call and tools/list read the calling key
without the MCP SDK needing custom auth plumbing — pinned by the HTTP-level
test in tests/test_mcp_flat.py.

Upstream calls: a conservative per-(loop, url, headers, timeout) MCP session
pool (audit P2-10; see "Upstream MCP session pool" below), explicit
settings.upstream_timeout_s timeouts (listings bounded to 15 s — the
metadata-fetch audit), and follow_redirects=False — SSRF hardening from the
fleet audit. The registry is admin-controlled, but a 30x that bounces an
in-cluster URL toward a metadata/private address must not be followed; with
redirects off a redirect surfaces as a plain error.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import re
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, TypeVar
from urllib.parse import urlsplit, urlunsplit

import fastapi
import httpx2
from fastapi import APIRouter, FastAPI
from fastapi.routing import _merge_lifespan_context
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, InputRequiredResult, TextContent, ToolAnnotations
from mcp.types import Tool as MCPTool
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from ..config import settings
from ..core import approval, registry, secretbox, tool_injection, tool_pin, tool_span, toolrelay, tracing
from ..core import metrics as _metrics
from ..core.budgets import check_rate_limit, settle
from ..core.identity import (
    KIND_KEY_BOUND,
    MCP_CALLER_CLASS_HEADER,
    MCP_CALLER_HEADER,
    MCP_CALLER_HOP_SUFFIX,
    MCP_CALLER_SUBJECT_HEADER,
    sanitize_caller_value,
    subject_for_key,
)
from ..core.keys import KeyRecord, authenticate
from ..core.toolrelay import (
    UNKNOWN_SERVER_LABEL,
    pin_catalog_with_verdicts_async,
    pin_dispatch_refusal_async,
)
from ..db import db
from ..mcpf import arg_policy
from ..mcpf.federation import is_allowed, load_grants, server_allows
from ..routing.router import upstream_client
from . import auth

log = logging.getLogger(__name__)

# Routing/hop headers a tenant credential override must never set (audit
# P1-5 + review round 2): the write path reserves these names
# (routes_enroll.RESERVED_HEADER_NAMES); this is the matching post-merge
# strip, compared case-insensitively. Transfer-Encoding/Connection/TE/
# Upgrade are hop-by-hop (a tenant TE alongside httpx2's own
# Content-Length is smuggling-shaped for a lenient upstream);
# X-HTTP-Method-Override / X-Original-URL / X-Rewrite-URL are classic
# reverse-proxy ACL bypasses against envoy-fronted in-cluster MCPs.
_RESERVED_HOP_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-forwarded-port",
        "x-forwarded-prefix",
        "x-real-ip",
        "transfer-encoding",
        "connection",
        "te",
        "upgrade",
        "x-http-method-override",
        "x-original-url",
        "x-rewrite-url",
    }
)

# Caller-identity attribution headers (audit MCP-3): stripped UNCONDITIONALLY
# at the post-merge strip in resolve_mcp_headers, independent of the
# mcp_caller_attribution flag. A credential-override row written before the
# write path reserved these names (or via a direct DB write) must never assert
# a caller identity on a call where the gateway deliberately stamps none
# (attribution off, unbound key, or keyless server-level call); when
# attribution is on, the gateway stamps them AFTER the strip. The write path
# already reserves the same three names (routes_enroll.RESERVED_HEADER_NAMES).
_RESERVED_CALLER_HEADERS = frozenset(
    {
        MCP_CALLER_HEADER.lower(),
        MCP_CALLER_SUBJECT_HEADER.lower(),
        MCP_CALLER_CLASS_HEADER.lower(),
    }
)
_RESERVED_UPSTREAM_HEADERS = _RESERVED_HOP_HEADERS | _RESERVED_CALLER_HEADERS


# Contract surface: the /mcp endpoint itself is a mounted ASGI app (the MCP
# SDK owns its route table), so this router intentionally carries no routes;
# anything FastAPI-native later added under /mcp/* can live here.
router = APIRouter(tags=["mcp"])


# ---------------------------------------------------------------------------
# Caller identity (contextvar set by the auth wrapper, read by the tools)
# ---------------------------------------------------------------------------

_caller: contextvars.ContextVar[KeyRecord | None] = contextvars.ContextVar("mcp_caller", default=None)

# Per-call facts the tools/call span needs but that are resolved DEEPER than the
# span's finally block (inside _gated_mcp_call): which upstream server/tool the
# requested name actually resolved to, and the request_id the ledger row carries.
# Without them a span said only "mcp_call" — no server, no tool, no join key.
_resolved_target: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "mcp_resolved_target", default=None
)
_call_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("mcp_call_request_id", default=None)


def _current_key() -> KeyRecord:
    """The authenticated calling key, or raise (defensive: the auth wrapper
    guarantees this is set for every request that reaches a tool)."""
    key = _caller.get()
    if key is None:  # pragma: no cover - wrapper guarantees presence
        raise RuntimeError("no authenticated key on /mcp request")
    return key


# ---------------------------------------------------------------------------
# Pure-ASGI bearer-auth wrapper (applygate mcp_auth.py pattern, DB-backed)
# ---------------------------------------------------------------------------

_UNAUTHORIZED_BODY = b'{"error": "unauthorized: missing, invalid, or revoked key"}'
_FORBIDDEN_BODY = b'{"error": "key lacks the required scope: mcp"}'


def _send_json_error(status: int, body: bytes, send: Send) -> Awaitable[None]:
    """Emit a small JSON error response over raw ASGI (before the MCP app)."""
    return _send_json_error_impl(status, body, send)


async def _send_json_error_impl(status: int, body: bytes, send: Send) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"www-authenticate", b"Bearer"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class _McpAuthASGI:
    """Authenticate every request BEFORE the MCP session manager sees it.

    Fail closed on every error path: missing header, non-bearer scheme,
    unknown/revoked/expired key (authenticate -> None) and DB failures all
    end in 401 — a broken key ledger must never open the federation surface.
    A valid key without the "mcp" scope gets 403 (authenticated, not
    authorized — the two conditions are reported differently on purpose).

    Phase B — the identity ladder's TOKEN RUNG (core.identity): a
    JWT-shaped bearer is first tried as a Keycloak token when token
    validation is configured. THE FALL-THROUGH RULE (review §1.1): an
    INVALID token is NOT a hard 401 while the same bearer also
    authenticates as a virtual key — the key wins. A token that VALIDATES
    still authorizes nothing by itself: authorization requires the
    subject's ledger key — the shadow key (existing, or lazily
    provisioned under PCAI_LLM_TOKEN_SHADOW_KEYS; its scopes carry the
    "mcp" the gate below requires). Valid token, no key: the resolved
    identity is recorded on the scope (attribution) and the request is
    401'd — anonymous-fp posture, flag off. An hllm- key NEVER reaches
    the token path (the JWT shape gate filters it), so the pure-key path
    is byte-for-byte today's behavior.

    SSO envelope (brief §Z1) — ``X-API-Key``: the SAME envelope and
    precedence the REST surface (api/auth.require_key) applies, via the
    SAME shared resolver (api/auth.resolve_bearer_key) so the two
    surfaces cannot drift: an explicit ``X-API-Key`` OUTRANKS the
    co-forwarded proxy Bearer (fleet convention D19, de-escalation-only),
    and an X-API-Key that fails authenticate() is a hard 401 regardless
    of the Bearer (two keys presented with one dead = refuse). With no
    X-API-Key header the resolution is byte-for-byte the pre-envelope
    behavior.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope.get("headers", [])}

        class _ScopeState:
            """Attribute facade over the scope's state dict — the
            write-through the resolver's caller-record needs (F1, wave-1
            review): the resolver records the attributed caller as a
            plain ATTRIBUTE assignment (``request.state.caller = caller``),
            so a bare dict there raised AttributeError on a ROUTINE
            valid-token-no-key refusal — broken attribution plus a logged
            traceback from the fail-closed 401 handler. Writes land in the
            scope's state dict (the pre-envelope contract,
            ``scope['state']['pcai_caller']``, readable downstream holds
            byte-for-byte); reads resolve from the same dict."""

            def __init__(self, state: dict[str, Any]) -> None:
                self._state = state

            def __getattr__(self, name: str) -> Any:
                return self._state[name]

            def __setattr__(self, name: str, value: Any) -> None:
                if name == "_state":
                    super().__setattr__(name, value)
                    return
                self._state[name] = value

        class _ScopeRequest:
            """Minimal request shim over the raw scope so the shared
            resolver's caller-record path (``request.state.caller``)
            writes the same scope-state slot this wrapper has always
            used (``scope['state']['pcai_caller']``)."""

            def __init__(self, scope: Scope) -> None:
                self.headers = headers
                self.state = _ScopeState(scope.setdefault("state", {}))

        plaintext = auth._bearer_of_mapping(headers)
        envelope = headers.get(auth.API_KEY_HEADER, "").strip()
        if not plaintext and not envelope:
            await _send_json_error(401, _UNAUTHORIZED_BODY, send)
            return
        try:
            key, _caller_obj = await auth.resolve_bearer_key(
                _ScopeRequest(scope),
                authenticate=authenticate,
                headers=headers,
            )
        except fastapi.HTTPException as exc:
            # The resolver's credential refusals (missing/invalid/revoked/
            # expired key, or the token-validation-unavailable posture)
            # surface here as this wrapper's own 401 body — the same
            # refusal shapes the inline paths below have always emitted.
            log.info("mcp auth: refusing request: %s", exc.detail)
            await _send_json_error(401, _UNAUTHORIZED_BODY, send)
            return
        except Exception:
            # DB down / pool exhausted / JWKS failure: fail CLOSED (the
            # applygate lesson — an unavailable ledger is a refusal
            # condition, not a bypass).
            log.exception("mcp auth: key lookup failed; refusing request")
            await _send_json_error(401, _UNAUTHORIZED_BODY, send)
            return
        if "mcp" not in key.scopes:
            await _send_json_error(403, _FORBIDDEN_BODY, send)
            return
        token = _caller.set(key)
        try:
            await self.app(scope, receive, send)
        finally:
            _caller.reset(token)


# ---------------------------------------------------------------------------
# Upstream MCP client helpers (per-call client; SSRF-safe)
# ---------------------------------------------------------------------------


def build_mcp_headers(
    base: dict[str, str],
    auth_secret: str | None,
    auth_token_enc: str | None = None,
) -> dict[str, str]:
    """Static headers + Bearer auth for one upstream MCP server.

    Resolution ORDER (first hit wins):
    1. `auth_token_enc` — Fernet ciphertext from the admin panel, decrypted
       per call with PCAI_LLM_SECRETS_MASTER_KEY.
    2. `auth_secret` — BY-REFERENCE: K8s Secret NAME whose contents the chart
       injects as env PCAI_LLM_MCP_KEY__<NAME_NORMALIZED>. Missing env ->
       warn + unauthenticated (the fleet server 401s visibly).
    """
    headers = dict(base)
    if auth_token_enc:
        from ..core import secretbox

        token = secretbox.decrypt(auth_token_enc)
        if token:
            headers["Authorization"] = f"Bearer {token}"
            _metrics.upstream_auth_degraded(auth_secret or "panel-token", False)
            return headers
        log.error(
            "mcp server has a stored credential but it is undecryptable "
            "(master key missing/rotated) — calling unauthenticated"
        )
    if auth_secret:
        env_name = "PCAI_LLM_MCP_KEY__" + auth_secret.upper().replace("-", "_")
        secret = os.environ.get(env_name)
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
            _metrics.upstream_auth_degraded(auth_secret or "panel-token", False)
        else:
            log.warning(
                "mcp auth secret %r not found as env %s — calling without Authorization header",
                auth_secret,
                env_name,
            )
            _metrics.upstream_auth_degraded(auth_secret or "panel-token", True)
    return headers


# ---------------------------------------------------------------------------
# Per-key MCP credential overrides (memory-MCP dataset/password pattern)
# ---------------------------------------------------------------------------


def _header_value_safe(value: str) -> bool:
    """True when a credential-override VALUE is printable ASCII (plus tab).

    Audit 2026-11-10 P2-3, READ side: the write path bounds LENGTH but not
    charset (routes_enroll owns the write-side validation — a separate fix in
    another zone), so a stored row can carry CR/LF/NUL or non-ASCII:
    header-splitting-shaped bytes that httpx2 either rejects (failing the whole
    call) or, against a lenient in-cluster upstream, splits. The read side is
    the last place that can refuse them, so an unsafe value is DROPPED (logged
    by NAME, never by value — the degrade-not-fail contract above: a bad
    override must never take down an otherwise-authorized call).
    """
    return all(ch == "\t" or " " <= ch <= "~" for ch in value)


async def key_override_headers(key_id: uuid.UUID, server_name: str) -> dict[str, str]:
    """Decrypt one key's stored header overrides (mcp_server_creds) for one
    server — the per-tenant identity headers (e.g. X-Memory-Dataset /
    X-Dataset-Password) an admin attached to this key.

    Degrade-not-fail on EVERY failure path (no row, master key missing or
    rotated, corrupt JSON, DB unavailable): overrides are enrichment, and a
    broken lookup must never take down a call that was otherwise fully
    authorized — the upstream's own 401/404 keeps a missing-credential
    misconfiguration visible.
    """
    try:
        row = await db.fetchrow(
            "SELECT headers_enc FROM mcp_server_creds WHERE key_id = $1 AND server_name = $2",
            key_id,
            server_name,
        )
    except Exception as exc:
        log.warning(
            "mcp creds lookup failed for key %s/%s — overrides ignored: %s", key_id, server_name, type(exc).__name__
        )
        return {}
    if row is None:
        return {}
    raw = secretbox.decrypt(row["headers_enc"])
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        log.warning("mcp creds for key %s/%r: stored JSON undecodable — overrides ignored", key_id, server_name)
        return {}
    if not isinstance(parsed, dict):
        return {}
    headers: dict[str, str] = {}
    for name, value in parsed.items():
        text = str(value)
        if not _header_value_safe(text):
            log.warning(
                "mcp creds for key %s/%r: dropping override %r — value is outside printable ASCII",
                key_id,
                server_name,
                str(name),
            )
            continue
        headers[str(name)] = text
    return headers


async def resolve_mcp_headers(
    target: dict[str, Any],
    key_id: uuid.UUID | None = None,
    *,
    caller_subject: str | None = None,
) -> dict[str, str]:
    """Full header resolution for one upstream MCP call, for one calling key.

    Merge ORDER: build_mcp_headers first (static headers + server-level
    auth, first-hit wins inside it), then the key's decrypted overrides
    merged LAST-WINS — a tenant override may ADD headers or REPLACE a
    server-level one (e.g. a per-tenant Authorization). Only the CALL paths
    (direct /mcp via _mcp_call and the relay executor) use this; catalog /
    metadata fetches stay key-independent.

    Phase A attribution: AFTER the last-wins override merge, the gateway
    stamps ``X-MCP-Caller: <subject or key-fp>`` (gated on
    PCAI_LLM_MCP_CALLER_ATtribution, default on — see
    settings.mcp_caller_attribution; set to False to restore the pre-stamp
    surface byte-for-byte). THE STAMP RUNS AFTER THE MERGE AND OVERWRITES:
    per-key credential overrides could otherwise spoof the header (the name
    passes the token-ish grammar and the merge is last-wins — the verified
    vector from review §1.4; the write path additionally reserves the name
    with a 400). The value is sanitized (control chars stripped, 200 cap)
    and suffixed ``@gateway`` for hop legibility. ATTRIBUTION-NEVER-
    AUTHORIZATION: upstreams may record it in their audit chain; they must
    never authorize off it.

    Relay-attribution companions (SQLhandler identity.py rung 1): when a
    REAL subject resolved — a bound key, the degrade-not-fail lookup found a
    row — the SAME gated, post-merge block additionally stamps
    ``X-MCP-Caller-Subject: <subject>`` (bare, no @gateway suffix: the
    downstream sanitizes/parses it as an identity) and
    ``X-MCP-Caller-Class: <subject_kind>``. Only the key-fp fallback
    (unbound key, or the lookup failed) stamps NEITHER companion — an
    unbound key must not advertise a subject it does not have, and a stale
    tenant-supplied value must never upgrade a pseudonymous call downstream.
    The class value stays in the gateway's subject_kind vocabulary
    (KIND_KEY_BOUND here; SQLhandler's _KIND_CLASS_MAP maps it to its own
    bounded class labels).

    Args:
        caller_subject: the caller's resolved subject (core.identity), when
            known. None (the common case until the resolver is wired into
            the auth surfaces in Phase B) falls back to a degrade-not-fail
            subject lookup for the key (identity.subject_for_key), then to
            the key fingerprint; key_id=None (server-level callers like the
            offpeak evaluator) stamps nothing.
    """
    headers = build_mcp_headers(
        target.get("headers") or {},
        target.get("auth_secret"),
        target.get("auth_token_enc"),
    )
    if key_id is not None:
        headers.update(await key_override_headers(key_id, str(target.get("name") or "")))
    # Belt and braces (audit P1-5 + review flag: the stored dict is
    # case-PRESERVING, so a lowercase .pop is a no-op for any other
    # spelling — a pre-existing 'Host'/'HOST' row survived an earlier
    # version of this strip). Rebuild case-insensitively over the full
    # hop/routing-reserved set: caller-chosen hop-by-hop and proxy
    # routing headers never reach an in-cluster MCP upstream.
    #
    # MCP-3 (audit 2026-12-21): the strip ALSO covers the gateway's three
    # caller-identity headers and runs UNCONDITIONALLY — NOT only under
    # mcp_caller_attribution. With attribution off, a pre-existing cred row
    # carrying X-MCP-Caller / X-MCP-Caller-Subject / X-MCP-Caller-Class (written
    # before the write-path reservation existed, or via a direct DB write) used
    # to reach the upstream verbatim: a tenant-supplied identity assertion on
    # calls where the gateway deliberately stamps none. Attribution-on stamps
    # the gateway's values BELOW, after this strip.
    headers = {name: value for name, value in headers.items() if name.lower() not in _RESERVED_UPSTREAM_HEADERS}
    if key_id is not None and settings.mcp_caller_attribution:
        subject = caller_subject if caller_subject is not None else await subject_for_key(key_id)
        stamp = sanitize_caller_value(subject or "") or str(key_id)
        if stamp:
            headers[MCP_CALLER_HEADER] = stamp + MCP_CALLER_HOP_SUFFIX
        # Companion rung only on a REAL subject: '' (or whitespace-only)
        # means unbound key / failed lookup → key-fp rung → neither
        # companion header (an unbound key must not advertise a subject).
        attributed = sanitize_caller_value(subject or "")
        if attributed:
            headers[MCP_CALLER_SUBJECT_HEADER] = attributed
            headers[MCP_CALLER_CLASS_HEADER] = sanitize_caller_value(KIND_KEY_BOUND)
    return headers


# PEP 695 type-parameter lists (def f[T]()) are Python 3.12+ syntax; the
# package floor is 3.11 (pyproject requires-python) — audit #40. A
# module-level TypeVar is the 3.11-compatible spelling of the same generic
# signature (T is private to this helper; _T keeps that scope explicit).
# ruff's UP047 asks for the PEP 695 form, which is exactly what would break
# the declared floor; the noqa is the floor winning over the moderniser.
_T = TypeVar("_T")


# ---------------------------------------------------------------------------
# Upstream MCP session pool (audit P2-10 / P2-11)
# ---------------------------------------------------------------------------
# WHY: /mcp is the gateway's highest-frequency surface (this module's own
# measurement: 488 tools/call requests vs 56 relay model calls in one window)
# and the monitoring timers poll Prometheus through the same MCP client. Before
# the pool, every call built a NEW httpx client + streamable-http transport +
# ClientSession + initialize() round-trips — pure per-call overhead against the
# same in-cluster servers, and ~44 fresh sessions/min/pod on G2 for monitoring
# alone.
#
# DESIGN (conservative):
#   * Key: (id(running_loop), url, fingerprint of resolved headers, effective
#     timeout). Headers are IN the key so per-key credentials (Authorization,
#     per-tenant overrides, attribution stamps) NEVER share a session; the
#     fingerprint is SHA-256 over the canonical header list — raw values are
#     never logged. The effective timeout is in the key so a short
#     metadata-bound listing session (15 s) is never reused by a long
#     model-paced tool call (settings.upstream_timeout_s): the per-call timeout
#     contract stays exact.
#   * Capacity: at most _POOL_MAX_PER_KEY (2) idle pooled sessions per key and
#     _POOL_MAX_TOTAL (16) across the process. Acquire picks an idle entry for
#     the key; else opens a new session, pooling it only when both caps allow,
#     otherwise EPHEMERAL and closed on release ("close on pool overflow").
#   * Acquire is atomic where it must be: the single-threaded loop runs the
#     "find idle + mark in_use" check-and-set with no await in between, and
#     capacity is RESERVED synchronously before the open awaits, so concurrent
#     acquires cannot overshoot the caps.
#   * Release: on success the entry goes back to the pool (in_use=False,
#     last_used stamped). On ANY exception — initialize/open OR the operation —
#     the entry is removed and closed, then the exception propagates: a failed
#     session is never reused, and the pool NEVER retries a tool call (MCP
#     tools need not be idempotent).
#   * Idle eviction: each acquire closes pooled entries idle longer than
#     _POOL_IDLE_TTL_S (60 s). A reused session the upstream already closed
#     surfaces as an operation error; the exception path closes/drops it and a
#     later call opens a fresh session.
#   * Loop/task affinity: the MCP SDK's ClientSession and streamable-http
#     transport enter anyio task groups / cancel scopes when opened, and anyio
#     requires a cancel scope to be exited by the SAME task that entered it (a
#     pooled session therefore cannot be opened by one request's task and
#     closed by another's). Each pooled connection owns a dedicated task that
#     enters the stack, initializes, then parks inside it; operations are
#     awaited in the caller's task (the SDK dispatcher is task-agnostic, and
#     its ContextSendStream restores the CALLER's contextvars in the POST
#     task, so the request-level traceparent hook below sees the current
#     request's trace).
_POOL_MAX_PER_KEY = 2
_POOL_MAX_TOTAL = 16
_POOL_IDLE_TTL_S = 60.0
_POOL_CLOSE_TIMEOUT_S = 5.0
# Monotonic-clock seam for deterministic idle-eviction tests.
_pool_clock: Callable[[], float] = time.monotonic

_PoolKey = tuple[int, str, str, float]
# Entries hold a weakref to their loop object, so a reused id() after a loop
# was GC'd can never resurrect a dead loop's session.
_session_pool: dict[_PoolKey, list[_PoolEntry]] = {}
_pool_pending_by_key: dict[_PoolKey, int] = {}
_pool_pending_total = 0
_pool_generation = 0


def _headers_fingerprint(headers: dict[str, str]) -> str:
    """Domain-separated SHA-256 of the resolved headers (names lower-cased,
    sorted, values exact). Only the digest enters the pool key/logs; header
    VALUES are never logged."""
    canonical = json.dumps(
        sorted((str(name).lower(), str(value)) for name, value in headers.items()),
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(b"pcai-mcp-session-pool\x00" + canonical.encode("utf-8")).hexdigest()


async def _stamp_traceparent(request: httpx2.Request) -> None:
    """httpx2 request hook: carry the CURRENT call's W3C traceparent.

    _upstream_session still runs tracing.with_traceparent(headers) (the
    structural contract pinned by tests/test_trace_context.py), but the
    traceparent it adds is per-request, so it is deliberately left OUT of the
    pooled client's static header defaults and out of the pool key. This hook
    stamps the current context's traceparent onto every pooled HTTP request
    instead. The MCP SDK's ContextSendStream restores the CALLER's contextvars
    in the POST task, so the value is the current request's trace — not the
    trace of whichever request happened to open the session. An explicit
    traceparent already on the request always wins (tracing.with_traceparent
    semantics). Never raises: a tracing fault must not fail the call.
    """
    try:
        if any(name.lower() == "traceparent" for name in request.headers):
            return
        traceparent = tracing.with_traceparent({}).get("traceparent")
        if traceparent:
            request.headers["traceparent"] = traceparent
    except Exception:
        return


class _PooledConnection:
    """One live upstream MCP session, owned by a dedicated task.

    Exposes the connection surface the pool (and fake-connection tests) use:
    session (handed to the caller's operation), alive and await close(). The
    owner task is the only task that enters/exits the SDK context stack (anyio
    task-group / cancel-scope affinity); the caller awaits its operation against
    the session in its own task.
    """

    def __init__(self, url: str, headers: dict[str, str], timeout_s: float) -> None:
        self._url = url
        self._headers = dict(headers)
        self._timeout_s = timeout_s
        self._loop = asyncio.get_running_loop()
        self._close_event = asyncio.Event()
        self._ready: asyncio.Future[None] = self._loop.create_future()
        self._done = False
        self.session: Any = None
        self._task = self._loop.create_task(self._serve(), name="mcp-pooled-session")

    @property
    def alive(self) -> bool:
        return not self._done and not self._task.done() and not self._close_event.is_set()

    async def _serve(self) -> None:
        eff_timeout = self._timeout_s
        # Same upstream-TLS contract as the model router (config.py): verify=True
        # unconditional; the site CA bundle rides when configured.
        verify: str | bool = settings.upstream_ca_bundle or True
        try:
            async with (
                upstream_client(
                    timeout=httpx2.Timeout(eff_timeout, connect=10.0),
                    follow_redirects=False,
                    headers=self._headers,
                    verify=verify,
                    # Per-request traceparent (see _stamp_traceparent): the
                    # static headers intentionally omit the per-call traceparent
                    # _upstream_session computed for the pool key.
                    event_hooks={"request": [_stamp_traceparent]},
                ) as http,
                streamable_http_client(self._url, http_client=http) as (read, write),
            ):
                session = ClientSession(read, write, read_timeout_seconds=eff_timeout)
                async with session:
                    await session.initialize()
                    self.session = session
                    if not self._ready.done():
                        self._ready.set_result(None)
                    await self._close_event.wait()
        except asyncio.CancelledError:
            if not self._ready.done():
                self._ready.set_exception(RuntimeError("upstream MCP session closed during setup"))
            raise
        except BaseException as exc:
            if not self._ready.done():
                self._ready.set_exception(exc)
            else:
                # Already handed out and died while idle: no caller awaits this
                # task, so log it and let alive go False (a later operation on
                # the session surfaces the failure, and that call's exception
                # path closes/drops the entry).
                log.warning("mcp session pool: upstream session ended unexpectedly (%s)", type(exc).__name__)
        finally:
            self.session = None
            self._done = True
            if not self._ready.done():
                try:
                    self._ready.set_exception(RuntimeError("upstream MCP session closed before it was ready"))
                except asyncio.InvalidStateError:  # pragma: no cover - defensive
                    pass

    async def close(self) -> None:
        """Close the session and unwind its context stack in the owner task.

        Bounded and best-effort: a hung teardown is cancelled after
        _POOL_CLOSE_TIMEOUT_S. Caller cancellation cancels the owner task and
        re-raises; an owner-task failure is swallowed (the operation/initialize
        error the caller is handling is the one that matters).
        """
        task = self._task
        try:
            if not task.done():
                if not self._done:
                    self._close_event.set()
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=_POOL_CLOSE_TIMEOUT_S)
                except TimeoutError:
                    log.warning("mcp session pool: closing an upstream session timed out — cancelling it")
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass
                except asyncio.CancelledError:
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass
                    raise
                except BaseException:
                    pass
        finally:
            self._done = True
            self._retrieve_ready()

    def _retrieve_ready(self) -> None:
        """Mark the readiness future's / owner task's outcome as retrieved so
        no 'exception was never retrieved' warning leaks from a dropped entry."""
        if self._ready.done() and not self._ready.cancelled():
            self._ready.exception()
        if self._task.done() and not self._task.cancelled():
            try:
                self._task.exception()
            except BaseException:
                pass


async def _open_pooled_session(url: str, headers: dict[str, str], timeout_s: float) -> Any:
    """Open ONE upstream MCP session and return its connection object.

    Module-level seam: unit tests replace this with a fake connection exposing
    the same surface (session, alive, await close()) so the pool logic is
    testable with no network/SDK.
    """
    conn = _PooledConnection(url, headers, timeout_s)
    try:
        await conn._ready
    except BaseException:
        # Open/initialize failed: tear the connection down before propagating.
        try:
            await conn.close()
        except BaseException:
            pass
        raise
    return conn


class _PoolEntry:
    """One pool slot: a connection lease plus its bookkeeping."""

    __slots__ = ("conn", "in_use", "key", "last_used", "loop_ref", "pooled")

    def __init__(self, key: _PoolKey, loop: asyncio.AbstractEventLoop, conn: Any, *, pooled: bool) -> None:
        self.key = key
        self.loop_ref = weakref.ref(loop)
        self.conn = conn
        self.in_use = True
        self.last_used = _pool_clock()
        self.pooled = pooled


def _remove_pool_entry(entry: _PoolEntry) -> None:
    bucket = _session_pool.get(entry.key)
    if bucket is None:
        return
    kept = [e for e in bucket if e is not entry]
    if kept:
        _session_pool[entry.key] = kept
    else:
        _session_pool.pop(entry.key, None)


def _release_pending(key: _PoolKey) -> None:
    global _pool_pending_total
    n = _pool_pending_by_key.get(key, 0)
    if n <= 1:
        _pool_pending_by_key.pop(key, None)
    else:
        _pool_pending_by_key[key] = n - 1
    _pool_pending_total = max(0, _pool_pending_total - 1)


async def _close_pooled_entry(entry: _PoolEntry) -> None:
    """Remove an entry from the pool and close its connection best-effort."""
    _remove_pool_entry(entry)
    entry.in_use = False
    try:
        await entry.conn.close()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.debug("mcp session pool: closing an upstream session failed", exc_info=True)


async def _acquire_pooled_session(
    key: _PoolKey,
    url: str,
    headers: dict[str, str],
    timeout_s: float,
) -> _PoolEntry:
    """Acquire one session entry for key: idle reuse, else open (pooled or
    ephemeral). Evicts idle-expired / dead entries on every acquire."""
    global _pool_pending_total
    loop = asyncio.get_running_loop()
    now = _pool_clock()
    gen = _pool_generation

    # --- 1. Synchronous selection phase: NO awaits, so check-and-claim is
    # atomic on this single-threaded event loop. ---
    to_close: list[_PoolEntry] = []
    for pool_key, entries in list(_session_pool.items()):
        keep: list[_PoolEntry] = []
        for entry in entries:
            entry_loop = entry.loop_ref()
            if entry_loop is None or (entry_loop is not loop and entry_loop.is_closed()):
                # Dead/other loop: its resources cannot be awaited from here,
                # and a reused id() must never resurrect them. Forget the entry.
                continue
            if (
                entry_loop is loop
                and not entry.in_use
                and (now - entry.last_used > _POOL_IDLE_TTL_S or not entry.conn.alive)
            ):
                to_close.append(entry)
                continue
            keep.append(entry)
        if keep:
            _session_pool[pool_key] = keep
        else:
            _session_pool.pop(pool_key, None)

    chosen: _PoolEntry | None = None
    bucket = _session_pool.get(key)
    if bucket:
        for entry in bucket:
            if entry.loop_ref() is loop and not entry.in_use and entry.conn.alive:
                entry.in_use = True
                entry.last_used = now
                chosen = entry
                break

    reserve_pooled = False
    if chosen is None:
        per_key = sum(1 for e in (bucket or []) if e.loop_ref() is loop) + _pool_pending_by_key.get(key, 0)
        total = sum(len(b) for b in _session_pool.values()) + _pool_pending_total
        reserve_pooled = per_key < _POOL_MAX_PER_KEY and total < _POOL_MAX_TOTAL
        if reserve_pooled:
            _pool_pending_by_key[key] = _pool_pending_by_key.get(key, 0) + 1
            _pool_pending_total += 1

    # --- 2. Awaits: idle-eviction closes first (bounded), then reuse/open. ---
    if to_close:
        await asyncio.gather(*(_close_pooled_entry(e) for e in to_close), return_exceptions=True)

    if chosen is not None:
        return chosen

    try:
        conn = await _open_pooled_session(url, headers, timeout_s)
    except BaseException:
        if reserve_pooled:
            _release_pending(key)
        raise

    entry = _PoolEntry(key, loop, conn, pooled=reserve_pooled)
    if reserve_pooled:
        _release_pending(key)
        if gen != _pool_generation:
            # The pool was closed while this session was opening: do not
            # re-populate it; hand the entry back as ephemeral (closed on release).
            entry.pooled = False
        else:
            _session_pool.setdefault(key, []).append(entry)
    return entry


async def _release_pooled_session(entry: _PoolEntry) -> None:
    """Release a successful lease: return to the pool, or close if ephemeral /
    dead / no longer tracked."""
    entry.in_use = False
    entry.last_used = _pool_clock()
    if not entry.pooled or not entry.conn.alive:
        await _close_pooled_entry(entry)
        return
    bucket = _session_pool.get(entry.key)
    if bucket is None or not any(e is entry for e in bucket):
        # Pool cleared while the call was in flight (shutdown/test reset).
        await _close_pooled_entry(entry)


async def _discard_pooled_session(entry: _PoolEntry) -> None:
    """Drop a failed lease: remove from the pool and close it. NEVER retries:
    the operation's exception is the caller's answer."""
    await _close_pooled_entry(entry)


async def close_pooled_sessions() -> None:
    """Close every pooled upstream session on the running loop.

    Called from the /mcp lifespan shutdown (mount_server); tests call it too to
    leave no owner tasks behind. Entries belonging to another loop are only
    dropped: their resources belong to that loop and cannot be awaited here.
    """
    global _pool_generation, _pool_pending_total
    loop = asyncio.get_running_loop()
    entries: list[_PoolEntry] = []
    for bucket in list(_session_pool.values()):
        for entry in bucket:
            if entry.loop_ref() is loop:
                entries.append(entry)
    _session_pool.clear()
    _pool_pending_by_key.clear()
    _pool_pending_total = 0
    _pool_generation += 1
    if entries:
        await asyncio.gather(*(_close_pooled_entry(e) for e in entries), return_exceptions=True)


async def _upstream_session(  # noqa: UP047
    url: str,
    headers: dict[str, str],
    operation: Callable[[ClientSession], Awaitable[_T]],
    timeout_s: float | None = None,
) -> _T:
    """Run one async operation against an upstream MCP server via the session
    pool (audit P2-10): reuse an idle pooled session for the same
    (loop, url, headers, timeout), open one when none is idle (pooled while
    under the per-key/total caps, ephemeral otherwise), close/drop the entry on
    ANY exception and re-raise — never retry a tool call. SSRF hardening:
    follow_redirects=False (and the MCP SDK origin-pins redirects itself).

    SSRF note (moved from the deleted _upstream_timeout helper — audit
    finding 20, dead code carrying the load-bearing rationale): the MCP SDK
    never consults client-level follow_redirects — it origin-pins redirects
    itself (same-origin 30x followed transparently, cross-origin refused).
    The client-level flag is inert for MCP traffic; the origin pinning is
    the control that holds.

    timeout_s=None = the full upstream timeout (model-paced tool calls);
    metadata callers (catalogs) pass a short bound — a hung server must not
    park the caller for 600s (the "frozen console/chat" incident). The
    effective timeout is part of the pool key so the bounds remain per-call.
    """
    eff_timeout = timeout_s if timeout_s is not None else settings.upstream_timeout_s
    # CROSS-LAYER JOIN (C3): carry this request's W3C trace context to the
    # upstream MCP server, so the server's own span continues OUR trace instead
    # of starting an unrelated one. with_traceparent returns the headers
    # unchanged when tracing is off, the trace is unsampled, or the caller
    # already set an explicit traceparent — so the disabled path sends exactly
    # the headers it sent before.
    headers = dict(headers)
    explicit_traceparent = any(name.lower() == "traceparent" for name in headers)
    headers = tracing.with_traceparent(headers)
    # The traceparent just added is PER-REQUEST: keep it out of the pool
    # identity and off the pooled client's static header defaults. A pooled
    # connection stamps the current caller's traceparent per HTTP request via
    # _stamp_traceparent (the SDK restores the caller's contextvars in the POST
    # task), so a session opened by request A never sends A's trace id for
    # request B. An explicit caller-supplied traceparent stays in the headers,
    # the pool key and the client defaults (it wins, as with_traceparent says).
    pool_headers = headers
    if not explicit_traceparent:
        pool_headers = {name: value for name, value in headers.items() if name.lower() != "traceparent"}
    key: _PoolKey = (id(asyncio.get_running_loop()), url, _headers_fingerprint(pool_headers), float(eff_timeout))
    entry = await _acquire_pooled_session(key, url, pool_headers, eff_timeout)
    try:
        result = await operation(entry.conn.session)
    except BaseException:
        try:
            await _discard_pooled_session(entry)
        except BaseException:
            # Cleanup must never mask the operation's failure (or cancellation).
            pass
        raise
    else:
        await _release_pooled_session(entry)
        return result


async def _fetch_tools(url: str, headers: dict[str, str], timeout_s: float | None = None) -> list[dict[str, Any]]:
    """Live list_tools from one upstream server.

    Returns [{"tool", "description", "inputSchema"?, "annotations"?}].
    inputSchema (the MCP Tool.inputSchema JSON Schema, when the server
    declares one) rides along for the approval-passthrough path: forwarded
    tool calls are executed by the CLIENT against the real server, so the
    model needs the real argument schema, not a generic {"type":"object"}.
    annotations (read_only_hint/destructive_hint/... — dumped to plain JSON)
    ride along so the flat per-tool surface can re-expose them verbatim.
    Both keys are ADDITIVE: the relay catalog and /mcp catalog consumers
    read the keys they know and ignore the rest.
    """

    async def do(session: ClientSession) -> list[dict[str, Any]]:
        result = await session.list_tools()
        out: list[dict[str, Any]] = []
        for tool in result.tools:
            entry: dict[str, Any] = {"tool": tool.name, "description": tool.description or ""}
            # Attribute spelling depends on the installed SDK generation: the
            # current mcp_types uses snake_case (input_schema) with camelCase
            # aliases only on the WIRE, so reading 'inputSchema' off the
            # object silently yielded None and DROPPED every upstream schema
            # (the relay's approval passthrough then sent a generic
            # {"type":"object"}). Read snake_case first, camelCase as the
            # older-SDK fallback.
            schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
            if isinstance(schema, dict):
                entry["inputSchema"] = schema
            annotations = getattr(tool, "annotations", None)
            if annotations is not None:
                entry["annotations"] = annotations.model_dump(mode="json", exclude_none=True)
            out.append(entry)
        return out

    return await _upstream_session(url, headers, do, timeout_s=timeout_s)


# ---------------------------------------------------------------------------
# Per-server upstream listing cache (TTL, key-independent)
# ---------------------------------------------------------------------------

_LISTING_TIMEOUT_S = 15.0
"""Metadata-fetch bound (the catalog audit): a hung upstream must not park
discovery — or now the flat tools/list — for the full 600 s upstream timeout."""

# F1 (audit w6): the per-request ceiling on the DISCOVERY fan-out. The rate
# gate meters requests; this caps what ONE cold request may open at once,
# so a cold-TTL tools/list cannot open one upstream session per registered
# server simultaneously. Per-request semaphore — never cross-tenant
# contention. _flat_tools is already serial and needs no cap.
_CATALOG_FETCH_CONCURRENCY = 4

_tools_listing_cache: dict[tuple[str, ...], tuple[float, list[dict[str, Any]]]] = {}

# Single-flight leaders (audit P2-33): cache key -> the in-flight fetch's
# future. A COLD cache under concurrency used to open one upstream session per
# concurrent request per server, and every admin registry edit clears the cache
# fleet-wide — so a cache clear during a burst multiplied the fan-out. Followers
# await the leader's future instead of starting a second fetch. The future is
# shielded on await (a cancelled FOLLOWER must not cancel the leader's fetch)
# and removed in the leader's finally, so a failed fetch is retried by the next
# request rather than pinned.
_tools_listing_inflight: dict[tuple[str, ...], asyncio.Future[list[dict[str, Any]]]] = {}
# Bumped by listing_cache_clear(): a fetch that started before a registry edit
# must not publish its pre-edit snapshot after the edit (2026-11-10).
_listing_generation = 0


def _listing_cache_key(server: dict[str, Any]) -> tuple[str, ...]:
    """Identity of everything a listing REQUEST depends on (name/url/headers/
    credential state) — deliberately NOT the calling key: the cached payload
    is the KEY-INDEPENDENT raw upstream listing; per-key ACL filtering stays
    per-request, after the cache."""
    return (
        str(server.get("name")),
        str(server.get("url")),
        json.dumps(sorted((server.get("headers") or {}).items()), sort_keys=True, default=str),
        str(server.get("auth_secret") or ""),
        str(server.get("auth_token_enc") or ""),
    )


def listing_cache_clear() -> None:
    """Drop the whole listing cache AND any in-flight fetch futures.

    Registered as a registry-change hook (core.registry.on_mcp_registry_
    change): every admin mutation of the MCP registry funnels through
    registry.refresh(), which fires the hook — the cache is DERIVED state of
    the registry snapshot and must never outlive it. routes_admin never
    reaches into this module's cache directly.

    GENERATION (2026-11-10): the bump also invalidates any fetch already in
    flight. Without it a listing fetch started BEFORE a registry edit could
    complete afterwards and repopulate the cache with a pre-edit snapshot for
    a full TTL — the single-flight future is per-key, not per-generation, so
    clearing the dict alone does not cover it.
    """
    global _listing_generation
    _listing_generation += 1
    _tools_listing_cache.clear()


def _peek_cached_tools(server: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Cached listing WITHOUT triggering a fetch (stale entries included).

    Failover eligibility only: a candidate is tried when its last known
    listing exposes the tool. Stale-on-purpose — the primary has already
    failed; a fresh fan-out to probe candidates would turn one dead server
    into a fleet-wide latency spike, and a stale candidate that no longer
    exposes the tool simply reports a real upstream error.
    """
    entry = _tools_listing_cache.get(_listing_cache_key(server))
    return None if entry is None else entry[1]


async def _cached_upstream_tools(server: dict[str, Any]) -> list[dict[str, Any]]:
    """Raw upstream list_tools for one server, TTL-cached.

    - Payload is KEY-INDEPENDENT (design doc §5): shared by tools/list and
      mcp_catalog; per-key ACL filtering happens per request, after the
      fetch. Listings authenticate with the SERVER-level headers only —
      per-key overrides never apply to discovery.
    - TTL: settings.mcp_catalog_cache_s (monotonic clock).
    - Stale-on-error (chosen, marked): on a fetch failure with ANY cached
      entry present, serve the STALE listing (logged) — discovery
      availability beats freshness; without an entry the error propagates
      and the caller skips the server with an error entry.
    - SINGLE-FLIGHT (audit P2-33): concurrent callers for the same cache key
      share ONE upstream fetch. The leader publishes its outcome (listing or
      exception, stale-on-error already applied) through a future; followers
      await it shielded, so a cancelled follower never cancels the fetch.
    """
    cache_key = _listing_cache_key(server)
    now = time.monotonic()
    entry = _tools_listing_cache.get(cache_key)
    if entry is not None and entry[0] > now:
        return entry[1]
    pending = _tools_listing_inflight.get(cache_key)
    if pending is not None and pending.get_loop() is asyncio.get_running_loop():
        # Shield: cancelling THIS request must not cancel the shared fetch the
        # other followers are waiting on. The loop check keeps a future from a
        # DIFFERENT loop (tests drive this function with one asyncio.run per
        # call) out of this await — it would raise RuntimeError instead of
        # sharing, so that caller simply fetches for itself.
        return await asyncio.shield(pending)
    # Capture the generation BEFORE the await: a registry edit that lands while
    # this fetch is in flight bumps it, and the result must then be DISCARDED
    # rather than cached (see listing_cache_clear).
    gen = _listing_generation
    fut: asyncio.Future[list[dict[str, Any]]] = asyncio.get_running_loop().create_future()
    _tools_listing_inflight[cache_key] = fut
    headers = build_mcp_headers(
        server.get("headers") or {},
        server.get("auth_secret"),
        server.get("auth_token_enc"),
    )
    try:
        try:
            tools = await _fetch_tools(str(server["url"]), headers, timeout_s=_LISTING_TIMEOUT_S)
        except Exception as exc:
            if entry is not None:
                log.warning("mcp listing cache: upstream %r failed — serving stale listing", server.get("name"))
                fut.set_result(entry[1])
                return entry[1]
            fut.set_exception(exc)
            # Mark the exception as retrieved: with no follower waiting, the
            # future would otherwise log "exception was never retrieved" at GC.
            fut.exception()
            raise
        if gen == _listing_generation:
            _tools_listing_cache[cache_key] = (now + settings.mcp_catalog_cache_s, tools)
        else:
            # A registry edit superseded this fetch. Serve the caller (its
            # answer is still a valid listing for the server it asked about)
            # but do not publish it: the next caller re-fetches the new shape.
            log.debug("mcp listing cache: discarding a pre-edit snapshot for %r", server.get("name"))
        fut.set_result(tools)
        return tools
    except asyncio.CancelledError:
        # The leader was cancelled: release the followers with the same
        # outcome instead of leaving them parked on a future nothing resolves.
        if not fut.done():
            fut.cancel()
        raise
    finally:
        _tools_listing_inflight.pop(cache_key, None)


# ---------------------------------------------------------------------------
# Tool-trust controls on /mcp: definition pinning + result screening (B3)
# ---------------------------------------------------------------------------
# WHY HERE (recommendation B3, 2026-11-23): core.tool_pin and
# core.tool_injection were wired into the RELAY only. This module is the
# federated /mcp front door and — by this file's own measurement (see
# _GatewayMCPServer.call_tool) — 488 tools/call requests against 56 relay-side
# MODEL calls in the same window (~8.7x); the relay's own tool-CALL count in that
# window was never measured separately, so this is an observation, not a ratio:
# the controls that existed covered the MINORITY path. Both halves are now
# observed here as well, and both REUSE the relay's implementation: the pin
# store is toolrelay._PIN_STORE (one approval per server definition, no matter
# which surface recorded it) and the policy lives in tool_pin / tool_injection.
# There is deliberately no second pinning or screening implementation to
# drift from the relay's.
#
# THE SPLIT is the relay's, exactly:
#   * DEFINITIONS (tools/list, mcp_catalog) -> PINNING. A grant approves a
#     NAME; pinning remembers the DEFINITION that name resolved to. Offer
#     half: a rewritten tool is dropped from the offered surface in "block"
#     mode. Dispatch half: the definition is re-checked when the call
#     ARRIVES, because a model can name a tool it saw in an earlier turn
#     without ever consulting the offer.
#   * RESULTS (tools/call) -> INJECTION SCREENING. A tool result is
#     attacker-controlled text that re-enters the model's context; the
#     gateway is the last place that sees it first.
#
# LATENCY (the /mcp path is the main path) — what this actually costs:
#   * NO extra upstream call, and NO blocking I/O in the request path. The offer
#     half hashes definitions ALREADY in hand from the TTL-cached listing; the
#     dispatch half hashes ONE definition read with _peek_cached_tools — a dict
#     lookup that never triggers a fetch.
#   * BUT that peek can come back EMPTY (pod start, HPA scale-up, or a registry
#     edit that cleared the cache), and an empty peek is NOT a licence to
#     dispatch blind: a PINNED tool is REFUSED in "block" mode while its current
#     definition is unverifiable (see _pin_gate_refusal). The cold window fails
#     CLOSED for a pinned tool and open only for a tool that was NEVER pinned —
#     which is what keeps a first run working. So the dispatch half verifies
#     every block-mode dispatch it CAN and refuses the ones it cannot; it never
#     silently blesses a pinned definition it could not read. (Corrected
#     2026-11-23, wave 3: this comment used to imply every dispatch was
#     verified, while the cold-cache path actually dispatched unverified.)
#   * BUT it DOES touch Postgres, in any non-off mode: the pin store is
#     persistent (2026-11-23, B2), so every FIRST_SEEN enqueues one upsert and
#     every MATCH older than TOUCH_INTERVAL_S (300s) enqueues one last_seen
#     UPDATE, fire-and-forget on the caller's loop (tool_pin._DbPinBackend).
#     Corrected 2026-11-23 after cross-review: an earlier version of this
#     comment claimed the path "never issues a query", which was false in the
#     DEFAULT warn configuration and misinformed the reader about exactly the
#     cost this paragraph exists to bound.
#   * Off mode is genuinely inert (no observe() call at all).
# The store still needs no memoisation tier of its own: the listing cache IS the
# per-generation memo (cleared on every registry edit via listing_cache_clear),
# so the write is once per key per generation, not once per request.


def _pin_entry(server: str, entry: dict[str, Any]) -> dict[str, Any]:
    """One raw listing entry in the shape core.tool_pin.fingerprint pins.

    tool_pin.fingerprint() hashes (name, description, inputSchema,
    annotations) — the four fields a reviewer approves, and the four a
    rug-pull can rewrite while keeping the NAME the ACL admitted. The raw
    listing entry (_fetch_tools) carries exactly those under "tool",
    "description", "inputSchema" and "annotations", so this is a rename, not
    a transformation: the digest computed on /mcp is the digest the relay
    computes for the SAME upstream definition. An absent schema/annotations
    normalises to {} inside the fingerprint, so a server that omits an empty
    object and one that sends it explicitly pin the same definition.
    """
    return {
        "server": server,
        "tool": entry.get("tool"),
        "description": entry.get("description"),
        "inputSchema": entry.get("inputSchema"),
        "annotations": entry.get("annotations"),
    }


async def _pin_offered(
    catalog: list[dict[str, Any]], grants: set[tuple[str, str]] | None = None
) -> set[tuple[str, str]]:
    """OFFER half of the definition pin: which (server, tool) may be offered.

    Thin adapter over the relay's pin_catalog_with_verdicts — the SAME
    function, mode resolution, store and log contract the relay uses, so the
    two surfaces cannot disagree about what a pin means. It observes the
    fingerprint of every definition in catalog and returns the keys that
    survive (AWAITs the relay's async wrapper: audit P2-3 — the sync pin
    store may do a blocking DB load on a memory miss, which must not run on
    the event loop):

      * "off"  -> every key (the call returns before touching the store).
      * "warn" -> every key; a CHANGED definition is logged, never dropped.
      * "block" -> a CHANGED definition is ABSENT from the result, i.e. the
        tool is not offered at all (the relay's treatment of its catalog).
        The APPROVED fingerprint stays on record, so a rewrite cannot
        re-approve itself on the next listing.

    grants (the caller's grant set) enables the relay's vanished pass: a
    tool this key is granted, that was pinned, and that the listing no longer
    carries is reported exactly as the relay reports it.

    FAILS OPEN, deliberately: the relay function already returns the catalog
    unchanged on any internal fault, and the extra guard here means even an
    unforeseen raise cannot empty a tenant's tool surface — a defence that
    can break discovery is a liability, not a control.
    """
    keys = {(str(e.get("server") or ""), str(e.get("tool") or "")) for e in catalog}
    if not catalog:
        return keys
    try:
        kept, _verdicts = await pin_catalog_with_verdicts_async(catalog, grants)
    except Exception:
        log.exception("mcp: tool pin (offer) failed — offering the catalog unchanged")
        return keys
    return {(str(e.get("server") or ""), str(e.get("tool") or "")) for e in kept}


def _live_pin_fingerprint(server: str, tool: str) -> str:
    """The LIVE approved fingerprint for one tool, or "" (never pinned/expired).

    Reads the relay's process-wide store directly: there is no public "is this
    pinned?" query, and the relay's own pin_dispatch_refusal does the same store
    lookup for its vanished-tool fallback (toolrelay.py). ``ttl_s`` is refreshed
    the way pin_catalog_with_verdicts refreshes it, so an EXPIRED pin reads as
    never pinned here too — dispatch, exactly like a first run — instead of a
    refusal.

    recheck() (not pinned()) because this is a REFUSAL path: it re-reads the
    durable approval record (rate-limited) so a clearance served by a sibling
    replica is honoured here without a restart. A cleared pin reads as "" and
    the cold-cache refusal below turns into a normal dispatch.
    """
    store = toolrelay._PIN_STORE
    store.ttl_s = float(getattr(settings, "tool_pin_ttl_s", 0.0) or 0.0)
    return store.recheck(server, tool)


def _unverified_pin_reason(tool: str, approved: str) -> str:
    """WHY a pinned tool cannot be verified right now, in one clause.

    ONE text, shared by the block-mode refusal and the warn-mode warning, so the
    two modes can never describe the same cold window differently.
    """
    return (
        f"the tool is pinned (approved fingerprint {approved or 'unknown'}) but this gateway has"
        " no cached listing for its server to verify the current definition against — block mode"
        " cannot prove the approved definition is still the one on offer"
    )


def _unverified_pin_refusal(server: str, tool: str, approved: str) -> str:
    """The refusal text for a PINNED tool whose definition cannot be verified.

    Cold-cache fail-closed (wave 3, R2): an ordinary tool error in the same
    shape as tool_pin.dispatch_refusal — it names the tool and the approved
    fingerprint, says the call was NOT executed, and names the way out (cache
    one listing, or re-approve), so a model does not simply retry the call.
    """
    return (
        f"error: the gateway refused to run {server}__{tool}:"
        f" {_unverified_pin_reason(tool, approved)}. The call was NOT executed. It dispatches"
        " again once a tools/list has cached that server's current definitions, or after an"
        " operator re-approves the tool."
    )


def _pin_unavailable_refusal(server: str, tool: str) -> str:
    """Refusal text for a BLOCK-mode call when the pin store itself could not
    be consulted (audit MCP-4): a store fault must not turn block into
    unverified dispatch. Same ordinary-tool-error shape as the other pin
    refusals (names the tool, says NOT executed, names the way out)."""
    return (
        f"error: the gateway refused to run {server}__{tool}: pin verification unavailable —"
        " the tool-pin store could not be consulted and block mode cannot dispatch an unverified"
        " definition. The call was NOT executed. It dispatches again once the pin store is"
        " reachable."
    )


async def _pin_gate_refusal(server: dict[str, Any], tool: str) -> str | None:
    """DISPATCH half: the refusal text for ONE call about to be proxied, or None.

    WHERE: _gated_mcp_call, AFTER the per-call ACL admits the call (an
    ungranted tool is an ACL denial, never a pin report) and BEFORE the
    upstream session opens — the last point at which the gateway can still
    say no, which is exactly where the relay puts its own gate.

    WHY: dropping a changed tool from the OFFERED surface is not a gate. A
    model that names the tool from conversation history (a replayed
    tool_calls turn, a definition it read before the rewrite) never consults
    the offer, so block mode alone was a speed bump. The definition to compare
    against is the one the LAST listing carried, which is the cached listing
    _peek_cached_tools returns (stale-on-purpose: no fetch on the call path).

    The comparison itself is the relay's: the current definition is observed
    through pin_catalog_with_verdicts (one hash), then pin_dispatch_refusal
    applies the mode and the store fallback — so a tool that VANISHED from the
    listing is refused on the same path as one that changed, and "warn"/"off"
    never refuse a definition they CAN verify (the offer half already logged
    the change).

    NO CACHED LISTING (wave 3, R2 — the cold window: the first call after every
    pod start / scale-up, and after a registry edit) — TWO cases, deliberately
    NOT conflated, because "unknown" is not one thing:
      * the tool was NEVER pinned: DISPATCH. A first run must work — the relay
        applies exactly this rule ("a tool that was NEVER pinned still
        dispatches: the defence must not break a first run").
      * the tool IS pinned but there is no cached listing to verify it
        against: "block" mode REFUSES, naming that reason. We KNOW the operator
        approved a definition; we cannot PROVE the current one still matches
        it, and block means block — the cold window is exactly the window
        durable pinning exists to close. "warn" mode dispatches and logs the
        same reason at WARNING. The tool becomes callable again as soon as one
        listing caches its server's definitions (the normal comparison then
        decides), or after an operator re-approves it.
    An earlier version of this gate failed OPEN in BOTH cases, which made every
    pod start an unverified-dispatch window for a tool the store already held an
    approval for. That claim is retired: the cold-cache path is fail-closed for
    a pinned tool in block mode, and only the never-pinned case stays open.

    STORE FAULT (audit MCP-4): an exception while consulting the pin store is
    NOT a licence to dispatch blind in block mode. Block means block: an
    unreachable/failing pin store yields the same "pin verification unavailable"
    refusal as the cold-cache branch above (with the tool NOT executed). Warn
    mode keeps its fail-open contract: a pinning fault must not break a turn on
    the default (visible-but-inert) configuration.

    NEVER raises: any fault returns a refusal in block mode and None (dispatch
    normally) in warn mode. AWAITs the relay's async pin wrappers (audit P2-3)
    so a blocking pin-store DB load never runs on the event loop; the cold
    cache recheck (_live_pin_fingerprint) is also handed to a worker thread.
    """
    try:
        mode = tool_pin.resolve_mode(getattr(settings, "tool_pin_mode", tool_pin.DEFAULT_MODE))
    except Exception:  # pragma: no cover - resolve_mode is pure; belt-and-braces
        mode = tool_pin.DEFAULT_MODE
    if mode == tool_pin.MODE_OFF:
        return None
    name = str(server.get("name") or "")
    try:
        listing = _peek_cached_tools(server)
        if listing is None:
            approved = await asyncio.to_thread(_live_pin_fingerprint, name, tool)
            if not approved:
                # NEVER pinned: a first run must work (the relay's own rule).
                return None
            reason = _unverified_pin_reason(tool, approved)
            if mode == tool_pin.MODE_BLOCK:
                log.error("mcp: REFUSED dispatch of %r/%r — %s", name, tool, reason)
                return _unverified_pin_refusal(name, tool, approved)
            log.warning("mcp: dispatching %r/%r UNVERIFIED (warn mode) — %s", name, tool, reason)
            return None
        if mode != tool_pin.MODE_BLOCK:
            return None
        current = [_pin_entry(name, entry) for entry in listing if str(entry.get("tool") or "") == tool]
        _kept, verdicts = await pin_catalog_with_verdicts_async(current)
        return await pin_dispatch_refusal_async(name, tool, verdicts)
    except Exception:
        if mode == tool_pin.MODE_BLOCK:
            log.exception(
                "mcp: tool-pin dispatch check failed (%s/%s) — REFUSING dispatch (block mode)", name, tool
            )
            return _pin_unavailable_refusal(name, tool)
        log.exception("mcp: tool-pin dispatch check failed (%s/%s) — dispatching (warn mode)", name, tool)
        return None


# Work bounds for the /mcp result screen (CV1-F1b, recalibrated by CV3 P2-2).
# The detector cost is NOT linear in characters: NFKC expands some code points
# (U+FDFA -> 18 chars), so measured 128 KiB scan: ASCII ~18 ms, e+combining
# ~100 ms, U+FDFA ~0.9-1.0 s. A field is therefore full-scanned only when it is
# cheap: length <= _MCP_SCREEN_FULL_SCAN_CHARS AND weighted cost
# (len + 8 * non_ascii_count) <= _MCP_SCREEN_FULL_SCAN_WEIGHT. Everything else
# gets a bounded head+tail window (8k + 2k -> worst U+FDFA ~80 ms), and ONE
# result payload shares an aggregate weight budget and window-chars budget so
# many blocks cannot multiply the cost (measured: 8 x 128 KiB U+FDFA blocks
# went from ~7.7 s to well under a second). Accepted residual: the middle of a
# >128 KiB (or dense non-ASCII > ~14 KiB) result text is not scanned while
# render() delivers the full body — pinned by tests.
_MCP_SCREEN_FULL_SCAN_CHARS = 131_072
_MCP_SCREEN_FULL_SCAN_WEIGHT = 131_072
_MCP_SCREEN_WINDOW_HEAD = 8_000
_MCP_SCREEN_WINDOW_TAIL = 2_000
_MCP_SCREEN_FALLBACK_HEAD = 2_000
_MCP_SCREEN_PAYLOAD_WEIGHT_BUDGET = 262_144
_MCP_SCREEN_PAYLOAD_WINDOW_BUDGET = 40_000
_MCP_SCREEN_GAP = "\n...\n"


def _mcp_screen_weight(text: str) -> int:
    """Cheap cost proxy for one scan: len + 8 per non-ASCII char (NFKC work)."""
    if text.isascii():
        return len(text)
    return len(text) + 8 * sum(1 for ch in text if ord(ch) > 127)


def _mcp_screen_input(text: str, budget: dict[str, int]) -> str:
    """The text handed to tool_injection.scan for one /mcp field (CV3 P2-2)."""
    weight = _mcp_screen_weight(text)
    full_ok = (
        len(text) <= _MCP_SCREEN_FULL_SCAN_CHARS
        and weight <= _MCP_SCREEN_FULL_SCAN_WEIGHT
        and weight <= budget["weight"]
    )
    if full_ok:
        budget["weight"] -= weight
        return text
    window = _MCP_SCREEN_WINDOW_HEAD + _MCP_SCREEN_WINDOW_TAIL
    if budget["window"] >= window:
        budget["window"] -= window
        if len(text) <= window:
            return text
        return text[:_MCP_SCREEN_WINDOW_HEAD] + _MCP_SCREEN_GAP + text[-_MCP_SCREEN_WINDOW_TAIL:]
    # Aggregate budget spent: smallest useful window only (bounded per field).
    return text[:_MCP_SCREEN_FALLBACK_HEAD]


def _new_mcp_screen_budget() -> dict[str, int]:
    return {"weight": _MCP_SCREEN_PAYLOAD_WEIGHT_BUDGET, "window": _MCP_SCREEN_PAYLOAD_WINDOW_BUDGET}


def _screen_mcp_text(
    text: str,
    *,
    server: str,
    tool: str,
    mode: str,
    budget: dict[str, int] | None = None,
) -> str:
    """Screen ONE model-visible text under an already-resolved mode.

    The POLICY is core.tool_injection's (scan/render): this call site owns only
    the logging, exactly as the relay's _screen_tool_text does — a hit is
    worth an operator-visible line in every mode except "off", and the level
    says what happened to the content.

    NEVER raises and never drops the call: a screening fault returns the text
    untouched, because a defence that can break a turn is a liability.

    BOUNDED SCAN (audit 2026-12-21 P1-1 + CV1-F1b, recalibrated CV3 P2-2):
    tool_injection.scan() runs in FULL only for texts that are cheap to scan —
    length <= _MCP_SCREEN_FULL_SCAN_CHARS AND weighted cost (len + 8 per
    non-ASCII char) <= _MCP_SCREEN_FULL_SCAN_WEIGHT AND the payload's shared
    weight budget still covers it (measured: 128 KiB ASCII ~18 ms, e+combining
    ~100 ms, U+FDFA ~0.9-1.0 s — the weight gate routes dense non-ASCII to the
    windowed path). Everything else gets a bounded head+tail window
    (8k + 2k; worst U+FDFA ~80 ms), shrinking to a 2k head when the payload's
    aggregate window budget is spent. render() still receives the ORIGINAL
    text, so annotate/block act on the whole body. ACCEPTED RESIDUAL: the MIDDLE
    of a >128 KiB (or dense non-ASCII > ~14 KiB) result is not scanned while
    the full body is delivered — pinned by tests in
    tests/test_cv_wave1_fixes_20261221.py. Clean text within the bound is
    returned unchanged.
    """
    if not text:
        return text
    try:
        # Cross-validation F1 (2026-12-21): full coverage up to a bounded work
        # budget, head+tail above it. The P1-1 bounded scan alone would leave
        # the middle of a >36k result unscanned while render() still delivered
        # the whole body; 128 KiB is ~0.02 s ASCII / ~0.10 s worst-case
        # combining-char for the detector, so texts up to that size are fully
        # scanned and only larger /mcp result texts fall back to head+tail
        # (documented residual: middle window beyond 128 KiB is not scanned).
        scan_input = _mcp_screen_input(text, budget if budget is not None else _new_mcp_screen_budget())
        result = tool_injection.scan(scan_input)
        if result.severity == tool_injection.SEVERITY_NONE:
            return text
        reasons = "; ".join(result.reasons)
        if mode == tool_injection.MODE_BLOCK:
            log.error("mcp: tool-result injection screen WITHHELD %s/%s (%s)", server, tool, reasons)
        elif mode == tool_injection.MODE_ANNOTATE:
            log.info("mcp: tool-result injection screen annotated %s/%s (%s)", server, tool, reasons)
        else:
            log.warning(
                "mcp: tool-result injection screen hit on %s/%s (%s) — passing through (warn)",
                server,
                tool,
                reasons,
            )
        return tool_injection.render(text, result, server=server, tool=tool, mode=mode)
    except Exception:
        log.exception("mcp: tool-result injection screen failed (%s/%s) — passing the result through", server, tool)
        return text


def _screen_mcp_result(payload: dict[str, Any], *, server: str, tool: str) -> dict[str, Any]:
    """Screen every model-visible TEXT field of ONE /mcp result payload.

    WHERE: _gated_mcp_call builds the payload the caller receives — the single
    point at which a proxied tool result leaves the gateway on this surface,
    for flattened names AND the mcp_call compat tool alike.

    WHY PER FIELD, NOT THE WHOLE BODY: the relay's results are plain text, so
    its screen can render the entire result. Here the model-facing text is a
    JSON envelope that clients parse, so the screen is applied to the FIELDS
    that carry upstream content — each text block's text (and, for an
    embedded resource block, its resource text), plus the "error" string of an
    upstream tool-error result. The envelope therefore stays valid JSON in
    every mode, and the block text is the UNESCAPED form, which is the
    strongest form to match against (a real newline stays a real newline).

    MODES (settings.tool_injection_screen, core.tool_injection): "off" inert;
    "warn" logs the findings and passes the text through; "annotate" prepends
    the gateway provenance header and keeps the content; "block" substitutes
    the refusal text for the content (the call itself still succeeds, so the
    envelope keeps ok=true and a valid, non-empty body).

    MUTATES payload in place and returns it: in warn/off every assignment is a
    no-op, so the serialized result is byte-for-byte the pre-B3 one.
    """
    mode = tool_injection.resolve_mode(getattr(settings, "tool_injection_screen", tool_injection.DEFAULT_MODE))
    if mode == tool_injection.MODE_OFF:
        return payload
    # ONE aggregate budget per result payload (CV3 P2-2): a server that returns
    # many text blocks cannot multiply the detector cost.
    budget = _new_mcp_screen_budget()
    error = payload.get("error")
    if isinstance(error, str) and error:
        payload["error"] = _screen_mcp_text(error, server=server, tool=tool, mode=mode, budget=budget)
    for block in payload.get("content") or ():
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if block.get("type") == "text" and isinstance(text, str):
            block["text"] = _screen_mcp_text(text, server=server, tool=tool, mode=mode, budget=budget)
            continue
        resource = block.get("resource")
        if isinstance(resource, dict) and isinstance(resource.get("text"), str):
            resource["text"] = _screen_mcp_text(resource["text"], server=server, tool=tool, mode=mode, budget=budget)
    return payload


# ---------------------------------------------------------------------------
# Flat per-tool naming: sanitize + resolve (design doc §2/§4)
# ---------------------------------------------------------------------------

_FLAT_SEP = "__"
_FLAT_NAME_MAX = 64  # MCP tool-name grammar: [a-zA-Z0-9_-]{1,64}
_FLAT_SUFFIX_LEN = 8
_MCP_NAME_STRIP_RE = re.compile(r"[^A-Za-z0-9_-]")

# sanitized flat name -> (server, tool). See _remember_sanitized for the
# lifecycle; the primary parse path is longest-prefix against the CURRENT
# registry, this map is only the fallback for names sanitization mangled.
_sanitized_flat_names: dict[str, tuple[str, str]] = {}


def flat_tool_name(server: str, tool: str) -> str:
    """Deterministic flattened MCP tool name for one upstream (server, tool).

    MCP tool names must match [a-zA-Z0-9_-]{1,64}; server names may contain
    dots (and tools anything), so disallowed characters are replaced with
    "_". Names longer than 64 chars are truncated to 56 and suffixed with an
    8-char sha256 of the FULL raw name — deterministic (same input, same
    output across replicas/restarts), collision-proof for practical
    purposes, and never ambiguous because server names are unique.

    Mapping lifecycle (design doc §4): every flat tools/list records the
    sanitized -> (server, tool) pairs it produced (see
    _remember_sanitized); resolution tries longest-prefix against the live
    registry FIRST and only falls back to the map — a sanitized name stays
    resolvable even after a registry change reshuffled the map, as long as
    either the raw server prefix or a recorded entry survives.
    """
    raw = f"{server}{_FLAT_SEP}{tool}"
    sanitized = _MCP_NAME_STRIP_RE.sub("_", raw)
    if len(sanitized) > _FLAT_NAME_MAX:
        digest = hashlib.sha256(raw.encode()).hexdigest()[:_FLAT_SUFFIX_LEN]
        sanitized = sanitized[: _FLAT_NAME_MAX - _FLAT_SUFFIX_LEN] + digest
    return sanitized


def _remember_sanitized(mapping: dict[str, tuple[str, str]]) -> None:
    """Record one listing's sanitized-name mappings (MERGE, not replace).

    Lifecycle (design doc §4): extended by every flat tools/list; the map
    exists so parsing stays reversible for names sanitization mangled.
    Merging (instead of swapping to only the last listing) keeps a
    concurrent key's names resolvable — two keys list different grant sets,
    and a name either key listed must stay callable for that key. A stale
    entry is harmless: it can only resolve into the gate chain's registry
    lookup + ACL check, which refuse anything the current state no longer
    admits. The only true ambiguity (two servers whose names collide AFTER
    sanitization, e.g. 'a-b' vs 'a_b') resolves last-write-wins; operators
    should avoid such names — server names are unique raw, not necessarily
    post-sanitization.
    """
    _sanitized_flat_names.update(mapping)


def resolve_flat_name(name: str, server_names: list[str]) -> tuple[str, str]:
    """Split a flattened ``{server}__{tool}`` name into (server, tool).

    Resolution ORDER (design doc §2):
    1. LONGEST-PREFIX match against the CURRENT enabled registry server
       names — server names are unique and tool names may themselves
       contain ``__``, so the split point is the longest server name whose
       ``<name>__`` prefix covers the whole string;
    2. fallback to the sanitization map (for names whose raw form was
       mangled, e.g. dots replaced).

    No match -> ToolError: the caller surfaces it as a tool-error
    CallToolResult (never an HTTP error — streamable-http clients expect a
    JSON-RPC result for tools/call).
    """
    for server in sorted(server_names, key=len, reverse=True):
        prefix = server + _FLAT_SEP
        if name.startswith(prefix) and len(name) > len(prefix):
            return server, name[len(prefix) :]
    hit = _sanitized_flat_names.get(name)
    if hit is not None:
        return hit
    raise ToolError(f"unknown tool {name!r}: not a '<server>__<tool>' name in the current registry")


# ---------------------------------------------------------------------------
# The two gateway-level tools
# ---------------------------------------------------------------------------


# One-line summary length in the catalog DIRECTORY. The directory is an index,
# not the documentation: full text arrives with detail="full". 120 chars keeps
# a 111-tool directory near ~2k tokens instead of ~69k.
_CATALOG_SUMMARY_CHARS = 120


def _catalog_summary(text: Any, cap: int = _CATALOG_SUMMARY_CHARS) -> str:
    """Whitespace-collapsed, hard-capped one-liner. PURE.

    Collapsing newlines is also the injection bound: an upstream description
    cannot forge extra lines in the directory (it stays one line).
    """
    s = " ".join(str(text or "").split())
    if len(s) <= cap:
        return s
    return s[: cap - 1].rstrip() + "\u2026"


def _catalog_url(url: Any) -> str:
    """The upstream URL as the tenant-visible catalog may render it.

    Audit 2026-11-10 P3: the catalog discloses in-cluster upstream URLs to any
    key holding one grant on that server. The address itself stays (operators
    debug with it, and the shape is test-pinned), but USERINFO never renders: a
    registry URL that ever carries credentials must not hand them to a tenant.
    An unparseable or relative value renders as "" — the caller then emits no
    url key at all, exactly as for a blank one.
    """
    text = str(url or "")
    if "@" not in text:
        return text
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    if not parsed.scheme or not parsed.hostname:
        return ""
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    try:
        netloc = f"{host}:{parsed.port}" if parsed.port else host
    except ValueError:
        return ""
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


async def _mcp_catalog(server: str | None = None) -> str:
    """Catalog of the calling key's visible MCP tools across enabled servers.

    2026-10-28 — SIZE (measured): the previous payload was 274,925 chars
    (~69k tokens) because every tool was emitted TWICE (once under
    servers[].tools with its full inputSchema+annotations, once under a
    "granted" union) and every description rode verbatim. That is twice the
    flat surface it replaced, so turning mcp_flat_tools OFF was a REGRESSION
    until this changed. Measured after: ~18-24k chars (~4.6-6k tokens) for
    all 10 servers / 111 tools, ~2-3k chars for one server.

    THE CONTRACT IS ONE OPTIONAL PARAMETER:
      * no argument     -> every server, every tool, with descriptions.
      * server="<name>" -> that server only.
    There is deliberately NO detail/schema switch: inputSchema is dropped
    from this payload, and mcp_call takes the arguments directly (the
    upstream validates them). A caller that needs an exact schema reads the
    tool description here, which is the same text the model sees.

    WHY: a model calling this with no arguments must get something it can
    afford to keep in context for the rest of the session. Making the
    firehose the default is what made the two-tool surface worse than the
    flat one it replaced.

    For each enabled registry server (PRIORITY-ORDERED: priority ASC, name
    ASC — the fleet failover order): fetch its (TTL-cached) tool list, then
    filter the union through the key's ACL grants (default-deny). A server
    that is down, slow, or misconfigured is SKIPPED with a warning entry —
    never a raised error — so one dead upstream cannot hide the rest of the
    catalog.

    Returns ONE "servers" key (no duplicated flat union any more):
        {"servers": [
            {"server", "url", "tools": [{"tool", "description"}, ...]},
            {"server", "error"},          # upstream unreachable
        ]}
    Each server's "tools" carries ONLY the (server, tool) pairs the calling
    key holds (REMEDIATION 11c; see the per-server filter below).
    """
    await _gate_discovery("mcp_catalog")
    key = _current_key()
    servers = await registry.mcp_servers()  # priority-ordered (priority ASC, name ASC)
    grants = await load_grants(key.id)
    # REMEDIATION 11c closure — granted-tool sets per server, derived once
    # from the key's grant pairs. The raw upstream listing is
    # KEY-INDEPENDENT (the TTL cache payload is shared fleet-wide), so the
    # per-key ACL filter MUST be applied per request, after the fetch:
    # both to the flat `catalog` union (through visible_tools below) and to
    # each server's "tools" list in out_servers — the latter previously
    # shipped the server's FULL raw inventory to any key holding a single
    # grant on it (inventory disclosure; calls were already gated).
    granted_by_server: dict[str, set[str]] = {}
    for g_server, g_tool in grants:
        granted_by_server.setdefault(g_server, set()).add(g_tool)
    out_servers: list[dict[str, Any]] = []
    # Perf (audit P2-2): the fetch stays UNCONDITIONAL over every enabled
    # server (deliberate, test-pinned: the 15 s metadata bound is exercised
    # fleet-wide and the TTL cache warms for all servers, not just this
    # key's grants) — but the fan-out is now CONCURRENT (asyncio.gather;
    # independent bounded fetches) instead of serial. A cold cache costs
    # max(per-server bound) instead of N x bound. F1: the fan-out is BOUNDED
    # (_CATALOG_FETCH_CONCURRENCY), not N-parallel — the rate gate meters
    # requests, this caps the per-request amplification.
    sem = asyncio.Semaphore(_CATALOG_FETCH_CONCURRENCY)

    async def _bounded_fetch(srv: dict[str, Any]) -> list[dict[str, Any]]:
        async with sem:
            return await _cached_upstream_tools(srv)

    fetches = [_bounded_fetch(server) for server in servers]
    listings = await asyncio.gather(*fetches, return_exceptions=True)
    # NOTE: the loop variable MUST NOT be named `server` — it would shadow the
    # `server` PARAMETER, so the narrowing below would read the last iterated
    # server instead of the caller's argument (2026-10-28: that shadowing made
    # every call behave as if a server had been requested).
    for srv, listing in zip(servers, listings):
        granted_tools = granted_by_server.get(srv["name"]) or set()
        if isinstance(listing, BaseException):
            # Skip-and-warn: catalog availability must not depend on the
            # healthiest denominator of upstreams. REDACTED: raw exception
            # text can carry internal hostnames — tenants get a stable
            # marker, the detail goes to the log only.
            log.warning("mcp_catalog: server %r unavailable: %s", srv["name"], type(listing).__name__)
            out_servers.append({"server": srv["name"], "error": "unavailable"})
            continue
        tools = listing
        # REMEDIATION 11c closure: per-server "tools" carries ONLY the
        # granted (server, tool) pairs. The key holds ≥1 grant on this
        # server (else the entry is dropped below), so the server and its
        # URL — which operators may need for debugging — stay visible, but
        # the rest of its raw inventory does not (it used to: any single
        # grant exposed the full tool listing + the in-cluster URL).
        # ACL filter: the key sees ONLY its granted (server, tool) pairs, never
        # the server's raw inventory (REMEDIATION 11c — a single grant used to
        # expose the whole tool list). No separate flat union is built any more:
        # servers[].tools IS the list (2026-10-28), which is what removed the
        # duplicated half of the payload.
        granted_tools_here = [tool for tool in tools if tool["tool"] in granted_tools]
        out_servers.append({"server": srv["name"], "url": srv["url"], "tools": granted_tools_here})
    # OFFER half of the definition pin (B3): the catalog is the /mcp discovery
    # surface for callers that list by explicit server name, so it observes the
    # same definitions the flat tools/list does — and from the RAW listing
    # entries (full description/inputSchema/annotations), NOT from the
    # 120-char summary this payload ships, because the pin must fingerprint
    # what the upstream declared, not what this response abbreviates. In
    # "block" mode a tool whose definition changed since it was pinned is
    # dropped here exactly as it is dropped from the flat listing; "warn" and
    # "off" keep every tool, so the payload below is byte-for-byte the pre-B3
    # one.
    pin_catalog = [
        _pin_entry(sv["server"], t) for sv in out_servers if not sv.get("error") for t in sv.get("tools") or []
    ]
    allowed = await _pin_offered(pin_catalog, grants)
    for sv in out_servers:
        if sv.get("error"):
            continue
        sv["tools"] = [t for t in sv.get("tools") or [] if (sv["server"], t["tool"]) in allowed]
    # Tenant-visible inventory is ACL-FILTERED: servers/URLs the key has no
    # grant on are dropped entirely (previously the full fleet inventory +
    # internal URLs leaked to any mcp-scoped key). A server with ZERO
    # granted tools therefore never appears in "servers" at all.
    granted_servers = {g_server for g_server, _ in grants}
    visible_servers = [sv for sv in out_servers if sv["server"] in granted_servers]

    # --- narrowing (2026-10-28) -------------------------------------------
    wanted = str(server or "").strip()
    if wanted:
        visible_servers = [sv for sv in visible_servers if sv["server"] == wanted]
        if not visible_servers:
            known = sorted(sv["server"] for sv in out_servers if sv["server"] in granted_servers)
            return json.dumps(
                {
                    "error": f"no granted tools on server {wanted!r}",
                    "servers_available": known,
                },
                indent=2,
            )

    # ONE payload, ONE shape, each tool emitted ONCE (2026-10-28). The old
    # output repeated every tool twice — once under servers[].tools with its
    # full inputSchema+annotations, once under "granted" — for 274,925 chars
    # (~69k tokens), twice the flat surface it was meant to replace. Schemas
    # are DROPPED here: this is the directory, and mcp_call does not need them
    # (the model supplies arguments it can infer from the description).
    # An UNREACHABLE server keeps its error marker (the skip-and-warn
    # contract: one dead upstream must never hide the rest, and the caller
    # must be able to tell "no tools" from "could not ask"). Rebuilding the
    # entry naively dropped it — caught by test_catalog_unavailable_marker.
    out: list[dict[str, Any]] = []
    for sv in visible_servers:
        if sv.get("error"):
            out.append({"server": sv["server"], "error": sv["error"]})
            continue
        entry: dict[str, Any] = {"server": sv["server"]}
        if sv.get("url"):
            # url only when there is one, and never as "" (which would read
            # as "configured but blank"). _catalog_url strips any USERINFO
            # (audit P3) — the address is for operator debugging, a credential
            # embedded in it is not the tenant's to see.
            redacted = _catalog_url(sv["url"])
            if redacted:
                entry["url"] = redacted
        entry["tools"] = [
            {"tool": t["tool"], "description": _catalog_summary(t.get("description"))} for t in sv.get("tools") or []
        ]
        out.append(entry)
    return json.dumps({"servers": out}, indent=2)


async def _settle_quiet(
    key_id: uuid.UUID,
    endpoint: str,
    status: str,
    started: float,
    request_id: str,
    *,
    arguments: dict[str, Any] | None = None,
    detail: str = "",
    model: str = "",
    metric_server: str | None = None,
) -> None:
    """Best-effort ledger settle for one gated call attempt (ledger truth:
    refusals and errors are recorded like real calls, but a settle failure
    must never mask the caller's actual result — swallowed + logged).

    ALSO the single write point for the two P2 records this wave adds on BOTH
    MCP paths:

    * gateway_mcp_calls_total{server,outcome,model} (P2-1). Ticked here for
      ok / error / denied only. A policy_blocked outcome is NOT ticked here:
      mcpf.arg_policy._count_block already counts it with its bounded reason,
      and ticking it twice would double every refusal in the one series an
      operator alerts on. "denied" is its own outcome (not "error") so an
      error-rate alert never fires on policy activity.
    * the hash-chained mcp_call_audit row (P2-2) - server, tool, an arguments
      DIGEST (never the arguments), outcome, model, request id. This is the
      "which model asked for what" trail the plan says is the one you need
      for this attack class, and it is chained so an edited row is
      detectable.

    model is "" on the /mcp surface (an off-cluster MCP client is a program,
    not a model turn) and the SERVED MODEL on the relay path once the
    executor passes it - the honest split, not a guess.

    metric_server is the RESOLVED registry name for the gateway_mcp_calls_total
    label, or None when no registry lookup has happened (the unknown-server
    path, a discovery endpoint). The label is NEVER the caller's string: a
    None ticks the fixed UNKNOWN_SERVER_LABEL bucket, because metrics.py states
    the invariant "server - bounded by the MCP registry" and the caller's
    server argument would otherwise mint one Prometheus series per RPM unit
    (audit P1-5). The endpoint-derived _server below still feeds the ledger and
    the chained audit row, which are access-controlled."""
    _server, _, _rest = endpoint.partition(":")[2].partition(":")
    try:
        await settle(
            key_id,
            model or "*",
            endpoint,
            0,
            0,
            status,
            int((time.monotonic() - started) * 1000),
            request_id,
        )
    except Exception:
        log.exception("mcp: settle failed (%s %s)", status, endpoint)
    # "denied" is a distinct outcome, not an error: an operator alerting on the
    # error rate must not fire on policy activity (P2-2 fidelity, wave-2 review).
    if status in ("ok", "error", "denied"):
        _metrics.observe_mcp_call(metric_server or UNKNOWN_SERVER_LABEL, status, model)
    from ..core.chain_audit import write_mcp_call

    await write_mcp_call(
        key_id=key_id,
        server=_server,
        tool=_rest,
        arguments=arguments if arguments is not None else {},
        outcome=status,
        model=model,
        request_id=request_id,
        detail=detail,
    )


async def _gate_discovery(surface: str) -> None:
    """F1 (audit w6): tools/list and mcp_catalog are the /mcp DISCOVERY
    surfaces and ran NO rate gate — with a cold TTL one request opens N
    concurrent upstream listing sessions (one per server), so a cheap
    caller could amplify into the upstream fleet. Metered like every other
    call on this surface — the SAME check_rate_limit, the SAME refusal
    shape (settle "rate_limited" + ToolError, F6) — under a discovery
    endpoint. No new limiter, no new status vocabulary.

    FAIL-OPEN vs FAIL-CLOSED (w6 follow-up): the gate distinguishes "the
    limiter could not be evaluated" from "the limit was exceeded". A DB
    blip raises INSIDE check_rate_limit; refusing there would turn a
    limiter outage into a discovery outage for every key, so an
    INFRASTRUCTURE error is logged at WARNING and the listing proceeds —
    the amplification stays capped even ungated (TTL caches, the 15 s
    metadata bound, _CATALOG_FETCH_CONCURRENCY). An EXCEEDED limit still
    refuses exactly as before: fail-open NEVER applies to the over-limit
    path."""
    key = _current_key()
    started = time.monotonic()
    request_id = f"mcp-{uuid.uuid4()}"
    try:
        gate = await check_rate_limit(key.id, key.rate_limit_rpm, key.rate_limit_tpm, 0)
    except Exception as exc:
        # INFRASTRUCTURE failure only — the DB-backed limiter could not be
        # evaluated. Loud (WARNING) so a broken limiter is visible, but the
        # listing proceeds; see the docstring for the trade and the caps
        # that still bound an ungated request.
        log.warning(
            "mcp discovery rate gate unavailable (%s: %s) — discovery proceeding, ungated this request",
            type(exc).__name__,
            exc,
        )
        return
    if not gate.ok:
        await _settle_quiet(key.id, f"mcp:_discovery:{surface}", "rate_limited", started, request_id)
        raise ToolError(f"rate limited: {gate.reason}")


async def _gated_mcp_call(
    server: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    failover: bool = False,
) -> str:
    """The ONE gate chain for upstream tool calls — the choke point.

    Both surfaces funnel through here: the ``mcp_call`` gateway tool
    (failover=False — the caller NAMED the server, so it never silently
    moves) and flattened ``{server}__{tool}`` calls (failover=True — a
    transport-dead or dispatch-pin-refused primary hands off to the next
    priority-ordered eligible server, see ``_failover_candidates``).

    Chain, in order: explicit validation → RPM rate gate (once per request)
    → registry lookup → per-key ACL (default-deny) → argument/grant policy →
    server tool-policy → dispatch-time tool-pin gate → destructive-tool
    approval gate (B8: enforce only -- warn records and passes, off is inert)
    → proxied call → ledger settle per attempt under its actual
    ``mcp:<server>:<tool>`` endpoint. ALL
    refusals raise ToolError so the SDK turns them into is_error
    CallToolResults (not HTTP errors — streamable-http clients expect a
    JSON-RPC result for tools/call).

    PER-CANDIDATE failures do NOT raise: a transport fault, the candidate's
    own arg-policy refusal and (wave 3, R1) a dispatch-pin refusal are each
    recorded and the chain continues. When no candidate serves, a pin refusal
    becomes the raised refusal (its reason must not be flattened into a
    transport error); otherwise the pre-failover ok=false JSON is returned.

    Returns:
        JSON string {"ok": bool, "server", "tool", ...} — on upstream tool
        error or transport failure, ok=false with the upstream's error text
        (plus "attempts" when failover had more than one candidate).

    Raises:
        ToolError on validation/gate refusal (including a dispatch-pin
        refusal when no candidate could serve an approved definition).
    """
    key = _current_key()
    started = time.monotonic()
    request_id = f"mcp-{uuid.uuid4()}"
    # Publish for the tools/call span (read + cleared in call_tool's finally).
    # Set BEFORE any gate, so a refused call is still attributed to its target.
    _resolved_target.set((server, tool))
    _call_request_id.set(request_id)

    # --- validation (defensive; the JSON schema already narrows most) ---
    arguments = _unwrap_stringy_arguments(arguments)
    # MCP-2 (audit 2026-12-15): these refusals fire BEFORE the rate gate, but
    # the module's refusal contract says refused calls are recorded like real
    # calls — previously they left NO ledger row and NO mcp_call_audit row.
    # Bound the identity parts defensively (an invalid type is not an endpoint)
    # and record settle "error" + bounded metric + chained audit row before
    # raising ToolError. detail="invalid_call" keeps the reason auditable.
    _v_server = server[:200] if isinstance(server, str) else ""
    _v_tool = tool[:200] if isinstance(tool, str) else ""
    _v_endpoint = f"mcp:{_v_server}:{_v_tool}"
    _v_args = arguments if isinstance(arguments, dict) else None

    async def _refuse_invalid_call(message: str) -> ToolError:
        await _settle_quiet(
            key.id,
            _v_endpoint,
            "error",
            started,
            request_id,
            arguments=_v_args,
            detail="invalid_call",
        )
        return ToolError(message)

    if not isinstance(server, str) or not server:
        raise await _refuse_invalid_call("invalid call: server must be a non-empty string")
    if not isinstance(tool, str) or not tool:
        raise await _refuse_invalid_call("invalid call: tool must be a non-empty string")
    if not isinstance(arguments, dict):
        raise await _refuse_invalid_call("invalid call: arguments must be an object")
    # Cap + sanitize the ledger endpoint string (audit finding 20): on the
    # EARLY refusal paths below, caller-chosen server/tool text lands in
    # usage_ledger.endpoint verbatim — unbounded and unfiltered otherwise.
    server = server[:200]
    tool = tool[:200]
    endpoint = f"mcp:{server}:{tool}"

    # Rate gate (RPM axis): the proxy path rate-limits every call; MCP
    # calls consume 0 tokens so token budgets are blind to them — this is
    # the only burst guard (F6, audit). Once per REQUEST, not per attempt.
    gate = await check_rate_limit(key.id, key.rate_limit_rpm, key.rate_limit_tpm, 0)
    if not gate.ok:
        # F6 (audit 2026-10-29): settle the SAME outcome the chat path stamps
        # for a rate-gate refusal (routes_proxy settles "rate_limited"). "error"
        # made a tenant exceeding ITS OWN rpm budget inflate the error-rate
        # alert — an operator-owned policy event, not a gateway failure.
        await _settle_quiet(key.id, endpoint, "rate_limited", started, request_id, arguments=arguments)
        raise ToolError(f"rate limited: {gate.reason}")

    servers = await registry.mcp_servers()  # priority-ordered (priority ASC, name ASC)
    target = next((s for s in servers if s["name"] == server), None)
    if target is None:
        await _settle_quiet(key.id, endpoint, "error", started, request_id, arguments=arguments)
        raise ToolError(f"unknown server {server!r}: not in the enabled registry")

    # --- ACL gate (default-deny; denials are results, not HTTP errors) ---
    grants = await load_grants(key.id)
    if not is_allowed(grants, server, tool):
        _metrics.observe_acl_denial(server)
        await _settle_quiet(key.id, endpoint, "denied", started, request_id, arguments=arguments, metric_server=server)
        raise ToolError(f"denied: key is not granted tool {tool!r} on server {server!r}")

    # --- argument/grant-level policy stage (hardening P0-1, SPEC 3.2) ---
    # Runs AFTER the ACL gate (an ungranted tool must never learn policy
    # details) and BEFORE the tool-policy gate + the upstream session: a
    # refusal here must not open a session to the server it refuses to reach.
    # The SAME mcpf.arg_policy.gate_call runs on the relay path
    # (routes_proxy._relay_executor) — one implementation, two call sites.
    decision = arg_policy.gate_call(
        server,
        tool,
        arguments,
        key_mcp_admin=getattr(key, "mcp_admin", False),
        grants=grants,
    )
    if decision.refused:
        await _settle_quiet(key.id, endpoint, "policy_blocked", started, request_id, arguments=arguments)
        raise ToolError(decision.message)

    # --- server tool-policy gate (defense-in-depth over the key ACL) ---
    if not server_allows(target, tool):
        _metrics.observe_acl_denial(server)
        await _settle_quiet(key.id, endpoint, "denied", started, request_id, arguments=arguments, metric_server=server)
        raise ToolError(
            f"denied: {server!r} policy is '{target.get('tool_policy')}' and tool {tool!r} is not in its allowlist"
        )

    # --- candidates: primary first; flattened calls may fail over ---
    candidates: list[dict[str, Any]] = [target]
    if failover:
        candidates.extend(await _failover_candidates(servers, server, tool, grants))

    transport_errors: list[str] = []
    # R1 (wave 3, 2026-11-23): a dispatch-pin refusal on ONE candidate is a
    # PER-CANDIDATE skip, exactly like a transport fault or the candidate's own
    # arg-policy refusal — it must not abort the chain, because a failover
    # target is a different server with a different (possibly approved)
    # definition and G2 runs block mode WITH failover enabled. The refusals are
    # kept so that, when NO candidate can serve, the call is refused with the
    # PIN reason instead of a generic transport error.
    pin_refusals: list[str] = []
    # B8: approval refusals accumulate the same way -- a failover candidate is
    # a different server with its own token scope, so one candidate's refusal
    # says nothing about the next.
    approval_refusals: list[str] = []
    for candidate in candidates:
        candidate_name = str(candidate["name"])
        # Each attempt settles under its ACTUAL endpoint — a failover hit is
        # billed/audited against the server that really served it.
        candidate_endpoint = f"mcp:{candidate_name}:{tool}"
        # THE ARGUMENT STAGE IS PER-SERVER, so a failover target must run it
        # again (cross-validation wave 1, P3): server CLASS is what decides
        # whether a cluster-internal URL is a refusal (egress-class servers
        # only), so the primary's verdict does NOT transfer to a different
        # server. The primary's run above already covered the common case;
        # this re-run only happens for a candidate whose name differs. An
        # ineligible candidate is SKIPPED (not fatal): the caller gets the
        # same "upstream call failed" answer it would have got with no
        # failover, plus the refusal in 'attempts' when more than one
        # candidate was tried.
        if candidate_name != server:
            candidate_decision = arg_policy.gate_call(
                candidate_name,
                tool,
                arguments,
                key_mcp_admin=getattr(key, "mcp_admin", False),
                grants=grants,
            )
            if candidate_decision.refused:
                await _settle_quiet(
                    key.id, candidate_endpoint, "policy_blocked", started, request_id, arguments=arguments
                )
                transport_errors.append(f"{candidate_name}: {candidate_decision.reason}")
                continue
        # --- dispatch-time tool-pin gate (B3, 2026-11-23) ------------------
        # The ACL above admitted the NAME; the pin decides whether the
        # DEFINITION is still the one the grant approved. Same position as
        # the relay's gate (toolrelay.pin_dispatch_refusal: after the grant
        # check, before the executor): block mode removed a rewritten tool
        # from the OFFERED surface, but a call replayed from conversation
        # history never consults the offer, so this is the last point at
        # which the gateway can still refuse it. Run per CANDIDATE — a
        # failover target is a different server with a different definition,
        # so the primary's verdict does not transfer.
        # A REFUSAL IS PER-CANDIDATE, NOT FATAL (wave 3, R1): a rug-pulled
        # primary says nothing about a granted, approved secondary, and the
        # chain exists to survive a bad candidate — so record the refusal,
        # settle the denial against the candidate that was refused, and let the
        # next candidate try. It becomes the call's answer only if NO candidate
        # serves (after the loop). "warn"/"off" never refuse a definition they
        # can verify, so the default path is unchanged.
        pin_refusal = await _pin_gate_refusal(candidate, tool)
        if pin_refusal is not None:
            await _settle_quiet(
                key.id,
                candidate_endpoint,
                "denied",
                started,
                request_id,
                arguments=arguments,
                detail="tool_pin",
                metric_server=candidate_name,
            )
            pin_refusals.append(pin_refusal)
            continue
        # --- destructive-tool approval gate (B8 phase 1, 2026-11-23) ------
        # Position: AFTER the ACL/argument/tool-policy gates and the dispatch
        # pin, BEFORE the upstream session opens -- the same place as the pin
        # gate, for the same reason: refuse before side effects, never after.
        # The ACL answers "may this key call this tool"; this answers "should
        # THIS call happen", from a pre-authorization token scoped to the
        # arguments fingerprint, with a mandatory use count and expiry.
        #
        # PER-CANDIDATE, like the pin gate (R1): a failover target is a
        # DIFFERENT server, and a token for one server must never authorize
        # another, so each candidate is checked on its own; the refusal becomes
        # the call's answer only when no candidate can serve.
        #
        # OFF (the default this wave ships) is INERT: gate_call() returns before
        # any store access, so the call path is byte-identical to pre-B8. WARN
        # records the request and lets the call through untouched. ENFORCE
        # refuses without a live token and FAILS CLOSED on a store fault -- the
        # deliberate asymmetry with pinning (design section 4): a broken pinning
        # gate must not break a turn, a broken approval gate must not let a
        # destructive call through.
        approval_decision = await approval.gate_call(key.id, candidate_name, tool, arguments)
        if approval_decision.refused:
            await _settle_quiet(
                key.id,
                candidate_endpoint,
                "denied",
                started,
                request_id,
                arguments=arguments,
                detail=approval.REFUSAL_DETAIL,
                metric_server=candidate_name,
            )
            approval_refusals.append(approval_decision.reason)
            continue
        # The consumed token joins the hash-chained mcp_call_audit row for this
        # attempt (design section 3.3): an approval that is not in the chain did
        # not happen. Empty in off/warn mode, so those rows are unchanged.
        approval_detail = f"approval:{approval_decision.token_id}" if approval_decision.token_id else ""
        call_headers = await resolve_mcp_headers(candidate, key_id=key.id)

        async def do(session: ClientSession) -> Any:
            return await session.call_tool(tool, arguments)

        try:
            result = await _upstream_session(candidate["url"], call_headers, do)
        except Exception as exc:
            # Transport/protocol failure (unreachable, timeout, 5xx): settle
            # as error and — on flattened calls — hand off to the next
            # candidate. Never an HTTP error; reported INSIDE the result.
            log.warning("mcp call: upstream %r/%r failed: %s", candidate_name, tool, exc)
            await _settle_quiet(
                key.id,
                candidate_endpoint,
                "error",
                started,
                request_id,
                arguments=arguments,
                detail=approval_detail,
                metric_server=candidate_name,
            )
            transport_errors.append(f"{candidate_name}: {type(exc).__name__}")
            continue

        if result.is_error:
            # Upstream tool-error results are REAL ANSWERS (the tool ran and
            # refused/failed) — never a failover trigger.
            await _settle_quiet(
                key.id,
                candidate_endpoint,
                "error",
                started,
                request_id,
                arguments=arguments,
                detail=approval_detail,
                metric_server=candidate_name,
            )
            # The result is SCREENED before it re-enters the model (B3):
            # an upstream tool-error's text is as attacker-controlled as a
            # success body, so the same screen applies to it.
            return json.dumps(
                _screen_mcp_result(
                    {
                        "ok": False,
                        "server": candidate_name,
                        "tool": tool,
                        "error": "; ".join(getattr(block, "text", str(block)) for block in result.content),
                    },
                    server=candidate_name,
                    tool=tool,
                ),
                indent=2,
            )
        await _settle_quiet(
            key.id,
            candidate_endpoint,
            "ok",
            started,
            request_id,
            arguments=arguments,
            detail=approval_detail,
            metric_server=candidate_name,
        )
        # The result is SCREENED before it re-enters the model (B3): the
        # tool text is attacker-controlled content (a document, a web page, a
        # log line) and this is the last place the gateway owns it.
        return json.dumps(
            _screen_mcp_result(
                {
                    "ok": True,
                    "server": candidate_name,
                    "tool": tool,
                    "content": [block.model_dump(mode="json", exclude_none=True) for block in result.content],
                },
                server=candidate_name,
                tool=tool,
            ),
            indent=2,
        )

    # No candidate served. A PIN refusal is a SECURITY decision, so it must not
    # be flattened into the generic transport-error payload below: when the gate
    # refused at least one candidate and nothing served, the pin reason is the
    # call's answer (R1: "the final error must name the pin reason, not a
    # generic transport error"). The single-candidate shape is unchanged — an
    # explicit mcp_call() whose only target is refused still raises that refusal.
    # B8: an approval refusal takes precedence over a pin reason when both fired
    # on different candidates -- it names the exact operator command that
    # unblocks the call, which is the more actionable answer. The pin R1
    # contract is otherwise unchanged.
    if approval_refusals:
        raise ToolError(approval_refusals[0])
    if pin_refusals:
        raise ToolError(pin_refusals[0])

    # Every attempt transport-failed. Single-candidate shape is unchanged
    # from the pre-failover contract; multi-candidate adds "attempts".
    payload: dict[str, Any] = {
        "ok": False,
        "server": server,
        "tool": tool,
        "error": f"upstream call failed: {transport_errors[-1].split(': ', 1)[-1]}"
        if transport_errors
        else "upstream call failed",
    }
    if len(candidates) > 1:
        payload["attempts"] = transport_errors
    # Gateway-generated text only (exception TYPE names, arg-policy reasons),
    # but it leaves by the same door as every other result, so it is screened
    # on the same path: "off"/"warn" leave it byte-identical.
    return json.dumps(_screen_mcp_result(payload, server=server, tool=tool), indent=2)


async def _failover_candidates(
    servers: list[dict[str, Any]],
    primary: str,
    tool: str,
    grants: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Priority-ordered failover candidates for a FLATTENED call whose
    primary failed (transport fault, or a dispatch-pin refusal — R1) or was
    never tried. Eligibility — ALL three, so default-deny
    survives failover (no grant, no candidate):
    (a) the candidate's CACHED listing exposes the same tool name — cache
        peek only, never a fresh fetch: one dead server must not become a
        fleet-wide fan-out;
    (b) the calling key holds an explicit (server, tool) grant;
    (c) the candidate's tool_policy admits the tool.

    Bounded by settings.mcp_failover_attempts retries AFTER the primary.
    Explicit ``mcp_call(server, tool)`` targets never get here (the caller
    named the server — documented asymmetry).
    """
    out: list[dict[str, Any]] = []
    for candidate in servers:  # already priority-ordered
        if len(out) >= max(0, settings.mcp_failover_attempts):
            break
        if candidate["name"] == primary:
            continue
        if not is_allowed(grants, candidate["name"], tool):
            continue
        if not server_allows(candidate, tool):
            continue
        cached = _peek_cached_tools(candidate)
        if cached is None or not any(entry.get("tool") == tool for entry in cached):
            continue
        out.append(candidate)
    return out


async def _mcp_call(server: str, tool: str, arguments: dict[str, Any]) -> str:
    """Proxy one tool call to one upstream MCP server, gated by ACLs — the
    explicit-name compat surface (sproket et al.).

    Thin wrapper over the shared gate chain (``_gated_mcp_call``) with
    failover DISABLED: the caller named this server explicitly, so a
    transport failure is reported as-is rather than silently moving the
    call to another server (the documented failover asymmetry).

    Returns:
        JSON string {"ok": bool, "server", "tool", ...} — see
        ``_gated_mcp_call``.

    Raises:
        ToolError on validation/ACL refusal so the SDK turns it into an
        is_error CallToolResult (verified against the installed SDK).
    """
    return await _gated_mcp_call(server, tool, arguments, failover=False)


# ---------------------------------------------------------------------------
# Flat per-tool surface: the MCPServer subclass (design doc §1/§3)
# ---------------------------------------------------------------------------

_GATEWAY_TOOLS = frozenset({"mcp_catalog", "mcp_call"})


def _unwrap_stringy_arguments(arguments: Any) -> Any:
    """Undo the ONE pathological client-side double-encoding: a call whose
    entire arguments object is a single 'arguments' key carrying either a
    JSON string or an object — the exact shape observed live from a harness
    that stringifies the model's arguments and re-wraps them (fleet pydantic
    models then reject it as missing-field, or silently ignore the payload
    when every field is defaulted).

    Unwraps exactly one level, ONLY for the unambiguous pathological shape:
    {'arguments': '<json-string>'} where the string parses to a JSON OBJECT.
    Everything else passes through untouched — in particular a dict payload
    or a non-JSON string, because a compliant upstream tool may legitimately
    own a parameter named 'arguments' (e.g. a meta-tool or a code runner
    taking raw source); guessing there would rewrite valid calls. A wrapped
    but non-JSON string raises the upstream's own missing-field error so
    misshapen calls stay visible instead of being masked.

    Returns the original object when no rule fires — the input is NEVER
    mutated.
    """
    if (
        not settings.mcp_unwrap_arguments
        or not isinstance(arguments, dict)
        or set(arguments.keys()) != {"arguments"}
        or not isinstance(arguments["arguments"], str)
    ):
        return arguments
    try:
        decoded = json.loads(arguments["arguments"])
    except (json.JSONDecodeError, ValueError):
        return arguments  # wrapped-but-not-JSON: let the upstream error on it
    if isinstance(decoded, dict):
        return decoded
    return arguments  # JSON list/str/num: arity-changing, refuse to guess


def _tool_annotations(dump: dict[str, Any] | None) -> ToolAnnotations | None:
    """Rebuild ToolAnnotations from a _fetch_tools dump — degrade-not-fail:
    unparsable upstream hints are DROPPED (annotations are advisory), never
    allowed to fail the listing."""
    if not dump:
        return None
    try:
        return ToolAnnotations(**dump)
    except Exception:
        log.warning("flat tools/list: unparsable upstream annotations — dropping them")
        return None


class _GatewayMCPServer(MCPServer):
    """MCPServer subclass serving tools/list AND tools/call dynamically per
    request — the extension point for the flat per-tool surface.

    SDK evidence (inspected in the installed distribution,
    mcp/server/mcpserver/server.py): ``MCPServer.__init__`` wires the
    lowlevel Server with ``on_list_tools=self._handle_list_tools`` and
    ``on_call_tool=self._handle_call_tool``; ``_handle_list_tools`` awaits
    ``self.list_tools()`` and ``_handle_call_tool`` awaits ``self.call_tool(
    name, arguments, context)``. Overriding exactly these two async methods
    therefore serves per-request, per-key behavior WITHOUT touching the SDK
    and without re-registering handlers. In json_response mode the handler
    runs inline in the ASGI request task (mcp/server/_streamable_http_modern
    .py ``handle_modern_request``), so the auth wrapper's ``_caller``
    contextvar is visible here; tests/test_mcp_flat.py pins that with an
    HTTP round trip (the flat listing can only appear when the caller IS
    visible inside the SDK's dispatch path).

    Refusals inside call_tool raise ToolError, which the SDK's
    ``_handle_call_tool`` converts into an is_error CallToolResult — a
    tool-error RESULT, never an HTTP error (streamable-http contract).
    """

    async def list_tools(self) -> list[MCPTool]:
        """The two gateway tools + (flat mode) this key's granted flattened
        upstream tools. Fail-safe: any failure computing the flat layer
        degrades to the gateway tools — a broken OPTIONAL surface must never
        break discovery. The RATE gate is deliberately OUTSIDE that
        fail-safe (F1): a refused discovery is a refusal, not a degradation.
        """
        await _gate_discovery("tools_list")
        base = await super().list_tools()
        # SERVER DIRECTORY (2026-10-28). Without it the model must spend a
        # discovery call to learn that mm-rag even exists — measured live: an
        # agent turn burned five steps guessing flat names before it thought to
        # call mcp_catalog. The directory costs ~250 tokens for ten servers and
        # removes that whole detour. Built HERE because list_tools() runs per
        # request, so it reflects the live registry (descriptions included).
        try:
            base = await self._with_server_directory(base)
        except Exception:
            # A broken directory must never break discovery.
            log.warning("mcp tools/list: server directory unavailable", exc_info=True)
        if not settings.mcp_flat_tools:
            return base
        try:
            return base + await self._flat_tools()
        except Exception:
            log.exception("flat tools/list failed — serving the gateway tools only")
            return base

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[Any, Any] | None = None,
    ) -> CallToolResult | InputRequiredResult:
        """Route one tools/call: flattened names through the shared gate
        chain (with failover), gateway tool names through the SDK's
        ToolManager as before. With the kill switch off, EVERY name takes
        the legacy path — flattened names then produce the same
        unknown-tool ToolError as before the flat surface existed."""
        # OTLP span for ONE tools/call — the /mcp surface the harnesses call
        # directly. Live measurement put this far ahead of the relay path for
        # MCP traffic (488 tools/call requests vs 56 model calls in the same
        # window), so without this the bulk of MCP usage is invisible.
        #
        # Metadata only: tool name, duration, outcome. Arguments and results
        # can carry user data and are never exported.
        #
        # No-op when tracing is off (start_span returns the shared Noop), and
        # never raises: end() swallows everything, so the finally cannot turn
        # a tool error into a tracing error.
        _span_started = time.monotonic()
        _span_ok = True
        try:
            if settings.mcp_flat_tools and name not in _GATEWAY_TOOLS:
                servers = await registry.mcp_servers()
                server, tool = resolve_flat_name(name, [s["name"] for s in servers])
                result = await _gated_mcp_call(server, tool, arguments, failover=True)
                return CallToolResult(content=[TextContent(type="text", text=result)])
            return await super().call_tool(name, arguments, context)
        except BaseException:
            # Cancellation and real errors propagate untouched; the flag only
            # records the outcome for the span.
            _span_ok = False
            raise
        finally:
            _span_ms = int((time.monotonic() - _span_started) * 1000)
            # Identity: /mcp spans carried none, so a tool call could not be
            # attributed to a user or key and vanished under a user filter.
            try:
                _k = _current_key()
            except Exception:
                _k = None
            # Resolved target + ledger join key, published by _gated_mcp_call.
            # Read-and-clear so a later call on the same context cannot inherit
            # this one's target.
            _tgt = _resolved_target.get()
            _resolved_target.set(None)
            _rid = _call_request_id.get()
            _call_request_id.set(None)
            # Same key contract as the relay executor (core/tool_span.py).
            _attrs = tool_span.tool_span_attrs(
                server=_tgt[0] if _tgt else None,
                tool=_tgt[1] if _tgt else name,
                requested=name,
                surface="mcp",
                status="ok" if _span_ok else "error",
                ms=_span_ms,
                user_id=_k.user_id if _k is not None else None,
                key_name=_k.name if _k is not None else None,
                request_id=_rid,
            )
            tracing.start_span(
                name,
                _attrs,
                start_ns=time.time_ns() - _span_ms * 1_000_000,
            ).end()

    async def _with_server_directory(self, tools: list[MCPTool]) -> list[MCPTool]:
        """Append the live MCP server directory to the two gateway tools.

        WHY: the gateway tools describe HOW to call MCP but not WHAT is
        reachable, so a model that has never seen this fleet's server names
        either guesses (flat names that no longer exist in two-tool mode) or
        spends a discovery call finding out. One line per server removes both.

        Descriptions are operator-authored text (mcp_servers.description) and
        reach the model verbatim, so they are collapsed to one capped line —
        a description cannot forge extra directory lines.
        """
        servers = await registry.mcp_servers()
        if not servers:
            return tools
        # ACL FILTER — the directory obeys the same default-deny as the catalog:
        # a server this key holds NO grant on is not named at all (naming it
        # would leak fleet inventory to a tenant, the exact disclosure
        # REMEDIATION 11c closed for servers[]/urls). Any failure here falls back
        # to naming NOTHING rather than naming everything.
        try:
            granted = await load_grants(_current_key().id)
            granted_servers = {g_server for g_server, _ in granted}
            servers = [sv for sv in servers if sv["name"] in granted_servers]
        except Exception:
            log.warning("mcp tools/list: grant lookup failed (directory omitted)", exc_info=True)
            return tools
        if not servers:
            return tools
        lines: list[str] = []
        for sv in servers:
            desc = _catalog_summary(sv.get("description"))
            # The NAME goes through the same one-line collapse as the
            # description: McpServerUpsert.name has no charset validation, so
            # a name containing a newline could otherwise render a FORGED
            # directory entry that is indistinguishable from a real server
            # (proven in review 2026-10-28). Admin-only write path, but the
            # fix is one call.
            name = _catalog_summary(sv["name"])
            lines.append(f"  - {name}" + (f": {desc}" if desc else ""))
        directory = "\n".join(lines)
        note = "\n\nMCP servers reachable from this key:\n" + directory
        # mcp_call ONLY. It is the tool the model reaches for, and the directory
        # is ~207 tokens — paying it twice (mcp_catalog too) buys nothing:
        # mcp_catalog's own description already says it lists what is callable.
        return [
            t.model_copy(update={"description": (t.description or "") + note}) if t.name == "mcp_call" else t
            for t in tools
        ]

    async def _flat_tools(self) -> list[MCPTool]:
        """The calling key's granted tools as individual MCP tools.

        Per-key ACL filter applied AFTER the cached per-server listing is
        fetched; a server with ZERO grants for this key contributes NO tools
        and NO URL anywhere (it is not even fetched). Same default-deny
        discipline as the catalog's granted_servers filter.

        The fan-out is the CATALOG's bounded concurrent gather (audit P1-8).
        It used to be serial at the 15 s listing bound, so a cold cache with N
        servers cost up to N x 15 s — past most clients' 30-60 s timeout — and
        this IS the default discovery surface (mcp_flat_tools defaults True).
        _CATALOG_FETCH_CONCURRENCY caps the per-request amplification exactly
        as it does for the catalog, and gather preserves the registry priority
        order the output has always had."""
        key = _current_key()
        grants = await load_grants(key.id)
        if not grants:
            # default-deny fast path: zero grants -> ZERO upstream fetches,
            # zero URLs, zero tool names.
            return []
        granted_servers = {s for s, _ in grants}
        mapping: dict[str, tuple[str, str]] = {}
        out: list[MCPTool] = []
        servers = [sv for sv in await registry.mcp_servers() if sv["name"] in granted_servers]  # priority-ordered
        sem = asyncio.Semaphore(_CATALOG_FETCH_CONCURRENCY)

        async def _bounded_fetch(srv: dict[str, Any]) -> list[dict[str, Any]]:
            async with sem:
                return await _cached_upstream_tools(srv)

        listings = await asyncio.gather(*(_bounded_fetch(sv) for sv in servers), return_exceptions=True)
        # Collect the granted definitions first: the OFFER half of the
        # definition pin (B3) needs the whole catalog of one listing before it
        # can decide what may be offered, and the tools it keeps must be the
        # ones _remember_sanitized maps (a dropped tool must not be resolvable
        # by a flattened name).
        catalog: list[dict[str, Any]] = []
        offered: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for server, listing in zip(servers, listings):
            if isinstance(listing, BaseException):
                # skip-with-error, same discipline as _mcp_catalog: a dead
                # upstream must not break discovery. (The catalog JSON's
                # error entry has no tools/list equivalent — the skip is
                # silent to the client, loud in the logs.)
                log.warning("flat tools/list: server %r unavailable: %s", server["name"], listing)
                continue
            for entry in listing:
                if (server["name"], entry["tool"]) not in grants:
                    continue  # per-tool ACL filter, after the cached fetch
                catalog.append(_pin_entry(server["name"], entry))
                offered.append((server, entry))
        # OFFER half of the definition pin (B3, 2026-11-23): in "block" mode a
        # tool whose definition changed since it was pinned is NOT offered at
        # all — the relay's treatment of its catalog, and the reason a rug-pull
        # cannot be handed to the model here. warn/off keep every tool, so this
        # listing is exactly the pre-B3 listing on the default path.
        allowed = await _pin_offered(catalog, grants)
        for server, entry in offered:
            if (server["name"], entry["tool"]) not in allowed:
                continue
            flat = flat_tool_name(server["name"], entry["tool"])
            mapping[flat] = (server["name"], entry["tool"])
            out.append(
                MCPTool(
                    name=flat,
                    description=entry.get("description") or None,
                    input_schema=entry.get("inputSchema") or {"type": "object"},
                    annotations=_tool_annotations(entry.get("annotations")),
                )
            )
        _remember_sanitized(mapping)
        return out


# ---------------------------------------------------------------------------
# Server construction + mount wiring
# ---------------------------------------------------------------------------


def _new_gateway_server() -> _GatewayMCPServer:
    """Fresh gateway MCPServer with the two compat tools registered.

    Production calls this exactly once at import (``_mcp`` below). Tests call
    it per test: the SDK's StreamableHTTPSessionManager refuses run() twice
    on one instance and each TestClient lifespan runs it, so a shared
    singleton would make the second HTTP-level test fail.
    """
    server = _GatewayMCPServer(
        "pcai-llm-gateway",
        title="PCAI LLM Gateway MCP",
        # The surface differs by mode, so the SYSTEM PROMPT must too: telling a
        # model to call "<server>__<tool>" names that are not in its tool list is
        # worse than saying nothing (2026-10-28). Two-tool mode states the
        # contract up front: discover with mcp_catalog, invoke with mcp_call.
        instructions=(
            (
                "Federated MCP surface for this gateway key, in TWO-TOOL mode. "
                "Two tools are exposed:\n"
                "  mcp_catalog -- call with NO argument for every MCP server "
                "with every tool name and its description; pass "
                'server="<name>" for one server\'s tools.\n'
                "  mcp_call(server, tool, arguments) -- invoke one tool by "
                "explicit name.\n"
                "FLOW: mcp_catalog() -> pick a tool -> mcp_call(...). Call "
                "mcp_catalog BEFORE concluding a capability is unavailable. "
                "Upstream tools are NOT listed in your tool list directly in "
                "this mode. Every call passes one gate chain: per-key ACL "
                "(default-deny), server tool policy, RPM limit, ledger settle. "
                "Operators: PCAI_LLM_MCP_FLAT_TOOLS=1 restores the flat "
                "per-tool surface."
            )
            if not settings.mcp_flat_tools
            else (
                "Federated MCP surface for this gateway key. tools/list exposes "
                "your granted upstream tools directly as individual "
                "'<server>__<tool>' entries. NAME RESOLUTION: a client harness "
                "may namespace these under its own connection prefix (e.g. "
                "'mcp__<gateway-connection>__<server>__<tool>') — CALL THE NAME "
                "EXACTLY AS YOUR CLIENT'S TOOL LIST SHOWS IT, never the bare "
                "'<server>__<tool>' form learned from docs or memory; if a call "
                "errors 'unknown tool', retry with the client-prefixed form "
                "before anything else. mcp_catalog lists the same inventory "
                "with server URLs and "
                "mcp_call(server, tool, arguments) invokes a tool by explicit "
                "name (compat surface for off-cluster consumers; an explicit "
                "target never silently fails over, while a flat call retries "
                "the next priority-ordered enabled server that also exposes the "
                "tool when the primary is unreachable). EVERY call — flat or "
                "explicit — passes one gate chain: per-key ACL (default-deny), "
                "server tool policy, RPM limit, ledger settle. Operators: "
                "PCAI_LLM_MCP_FLAT_TOOLS=0 reverts to the two-tool surface; "
                "listings are TTL-cached (PCAI_LLM_MCP_CATALOG_CACHE_S) and "
                "invalidated on registry changes."
            )
        ),
    )
    server.add_tool(
        _mcp_catalog,
        name="mcp_catalog",
        title="MCP Catalog",
        description=(
            "List the MCP tools this key may call, per enabled server in fleet "
            "priority order, filtered by the key's per-tool ACL grants "
            "(default-deny). Unreachable servers appear with an error entry "
            "instead of failing the call.\n"
            "Call with NO argument to get every server with every tool name and "
            'its description. Pass server="<name>" to get just that server\'s '
            "tools. Then invoke with mcp_call(server, tool, arguments)."
        ),
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    server.add_tool(
        _mcp_call,
        name="mcp_call",
        title="MCP Call",
        description=(
            "Invoke one tool on one upstream MCP server by explicit name. "
            "Requires an explicit (server, tool) grant for the calling key; "
            "denials come back as tool-error results. An explicit target is "
            "NEVER silently failed over — transport failures are reported "
            "as-is (flat <server>__<tool> calls are the failover surface)."
        ),
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True),
    )
    return server


_mcp = _new_gateway_server()

# Registry-change invalidation (see listing_cache_clear): routes_mcp is
# imported by app.py at factory time, so the hook is registered before any
# request can be served, and every admin registry mutation (which all await
# registry.refresh()) drops the listing cache.
registry.on_mcp_registry_change(listing_cache_clear)


def mount_server(app: FastAPI, server: MCPServer) -> None:
    """Attach one gateway server's authenticated ASGI app to a FastAPI app.

    Stateless, JSON-only streamable-http transport (fleet convention: any
    replica serves any request; no Mcp-Session-Id tracking). DNS-rebinding
    protection is disabled deliberately: this app sits behind the gateway's
    own bearer auth on every path (there is no browser-origin surface to
    protect). Split from mount() so tests can mount a FRESH server instance
    (see _new_gateway_server) while production wiring stays mount().
    """
    http_app = server.streamable_http_app(
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @asynccontextmanager
    async def session_manager_lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """Run the MCP session manager's task group for the app's lifetime.

        Starlette never runs lifespans of MOUNTED apps, and FastAPI's custom
        lifespan replaces (not merges) the default one — so mount merges
        this context into app.router.lifespan_context explicitly.
        """
        async with server.session_manager.run():
            try:
                yield
            finally:
                # Drain the upstream MCP session pool on app shutdown: every
                # idle pooled session's owner task is closed from its own loop.
                await close_pooled_sessions()

    # Auth-first wrapper: every request is authenticated (401) / authorized
    # (403) before the MCP transport sees it.
    app.router.routes.append(Route("/mcp", _McpAuthASGI(http_app), name="mcp"))
    app.router.lifespan_context = _merge_lifespan_context(app.router.lifespan_context, session_manager_lifespan)


def mount(app: FastAPI) -> None:
    """Attach the authenticated /mcp ASGI app to the gateway FastAPI app.

    app.py calls ``routes_mcp.mount(app)`` once at factory time (verified
    signature: ``from pcai_llm.api.routes_mcp import mount as mount_mcp``).
    """
    mount_server(app, _mcp)
