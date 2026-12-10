"""filer-gate — the authenticated reverse proxy in front of the SeaweedFS filer.

One Starlette app factory (:func:`create_app`) wires four layers:

1. :class:`AuthMiddleware` — a pure-ASGI gate in front of every route.  It
   asks :class:`filer_gate.auth.Authenticator` about the request (in a worker
   thread: the key-file read and the OIDC JWKS fetch are blocking I/O) and
   turns a denial into 401/403/302/503 without touching the body stream.
2. :class:`AccessMiddleware` — the identity-policy layer, present only when
   ``GATE_IDENTITY_POLICY_FILE`` is set: it turns the authenticated caller's
   groups into a set of reachable buckets/prefixes (:mod:`filer_gate.access`),
   renders the ``/buckets`` landing page, and refuses everything else with the
   same denial rendering as layer 1.
3. The gate endpoints — ``/healthz``, ``/readyz``, ``/__gate/status``,
   ``/oauth/login``, ``/oauth/oidc/callback``, ``/oauth/logout`` (+ the
   ``/__gate/logout`` alias).
4. :class:`ProxyApp` — the single catch-all route, a RAW ASGI app so both
   directions are streamed: the filer's paths are forwarded unchanged (the
   upstream UI's absolute URLs keep working), the request body is fed to
   httpx chunk by chunk (multi-GB uploads) and the response body is relayed
   chunk by chunk (multi-GB downloads, Range requests) with hop-by-hop and
   credential headers handled explicitly.  The ONLY buffering in the whole
   path is the bounded branding prefix (<= GATE_BRANDING_INJECT_MAX_BYTES,
   and only for an eligible ``text/html`` GET).

Why the filer itself stays unauthenticated: SeaweedFS filer has no user
model on its web port, and every browser request the UI makes (``/``,
``/dir/...``, uploads) must work unchanged.  Terminating auth HERE, on the
only path that reaches port 8888, is what keeps the filer's own port
cluster-internal (NetworkPolicy / Service scoping) while operators get SSO or
the admin key.
"""

from __future__ import annotations

import asyncio
import functools
import html as html_module
import json
import logging
import os
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

import httpx
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from filer_gate import access, branding, identity_policy, oidc_identity, oidc_sso
from filer_gate.auth import (
    ADMIN_KEY_METHODS,
    LOGIN_PATH,
    METHOD_OIDC,
    AuthDecision,
    Authenticator,
    safe_next_path,
    session_token,
)
from filer_gate.config import Settings

logger = logging.getLogger("filer_gate.app")

#: Hop-by-hop headers (RFC 7230 section 6.1) — never forwarded in EITHER direction.
HOP_BY_HOP_HEADERS = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-authenticate",
        b"proxy-authorization",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
    }
)

#: Request headers dropped before forwarding: credentials, the upstream Host,
#: and every identity header a client could forge for a downstream hop.
REQUEST_DROP_EXACT = frozenset(
    {
        b"authorization",
        b"host",
        b"x-real-ip",
        b"x-forwarded-user",
        b"x-forwarded-groups",
    }
)

#: Prefixes dropped from forwarded requests (proxy identity/envelope headers).
REQUEST_DROP_PREFIX = (b"x-auth-request-", b"x-forwarded-", b"proxy-")

#: Prefixes dropped from forwarded responses (``Proxy-*`` hop-by-hop variants).
RESPONSE_DROP_PREFIX = (b"proxy-",)

#: Routes that never require authentication (probes, the SSO round trip and
#: sign-out).  ``/__gate/status`` is deliberately NOT here.
PUBLIC_PATHS = frozenset(
    {
        "/healthz",
        "/readyz",
        "/oauth/login",
        "/oauth/oidc/callback",
        "/oauth/logout",
        "/__gate/logout",
        # The key-entry page: public BY DESIGN — it is the way in.  Its POST is
        # the ONE unauthenticated credential check, so it is throttled per
        # client host (GATE_LOGIN_MAX_ATTEMPTS) and only ever compares against
        # the admin key with the same constant-time path as every other channel.
        "/__gate/login",
    }
)

#: The gate's key-entry page (also where browser navigations are redirected).
KEY_LOGIN_PATH = "/__gate/login"

#: Hard cap on the login form body (it is two short fields; never buffer more).
LOGIN_FORM_MAX_BYTES = 8_192

#: Gate-owned JSON endpoints: a denial here must be JSON, not a browser redirect.
API_PATH_PREFIX = "/__gate/"

#: Short, key-free 502 body (the upstream URL goes to the log, never a key).
UPSTREAM_DOWN_BODY = b'{"error":"upstream_unavailable"}'


class ClientDisconnected(Exception):
    """The browser went away mid-request (nothing left to answer)."""


# ---------------------------------------------------------------------------
# Small ASGI helpers (no Starlette response objects on the streaming path)
# ---------------------------------------------------------------------------


async def _send_bytes(
    send: Callable,
    method: str,
    status: int,
    headers: Sequence[tuple[bytes, bytes]],
    body: bytes,
) -> None:
    """Send a complete in-memory response (gate pages, JSON, denials)."""
    out = [(name.lower(), value) for name, value in headers if name.lower() != b"content-length"]
    out.append((b"content-length", str(len(body)).encode("ascii")))
    await send({"type": "http.response.start", "status": status, "headers": out})
    await send(
        {
            "type": "http.response.body",
            "body": b"" if method.upper() == "HEAD" else body,
            "more_body": False,
        }
    )


async def _send_start(send: Callable, status: int, headers: Sequence[tuple[bytes, bytes]]) -> None:
    await send({"type": "http.response.start", "status": status, "headers": list(headers)})


async def _send_chunk(send: Callable, chunk: bytes) -> None:
    await send({"type": "http.response.body", "body": chunk, "more_body": True})


async def _send_end(send: Callable) -> None:
    await send({"type": "http.response.body", "body": b"", "more_body": False})


async def _run_blocking(function: Callable, *args, **kwargs) -> object:
    """Run blocking I/O (key file, JWKS, code exchange) off the event loop."""
    loop = asyncio.get_running_loop()
    if kwargs:
        function = functools.partial(function, **kwargs)
    return await loop.run_in_executor(None, function, *args)


def _content_length(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _replace_content_length(
    headers: Sequence[tuple[bytes, bytes]],
    length: int,
) -> list[tuple[bytes, bytes]]:
    out = [(name, value) for name, value in headers if name.lower() != b"content-length"]
    out.append((b"content-length", str(length).encode("ascii")))
    return out


def _header_value(headers: Iterable[tuple[bytes, bytes]], wanted: bytes) -> bytes | None:
    for name, value in headers:
        if name.lower() == wanted:
            return value
    return None


def parse_cookies(headers: Iterable[tuple[bytes, bytes]]) -> dict[str, str]:
    """Cookie header(s) → ``{name: value}`` (first occurrence wins).

    Deliberately tiny and total: no exceptions on malformed input, because a
    hostile Cookie header must never be able to 500 the auth middleware.
    """
    cookies: dict[str, str] = {}
    for name, value in headers:
        if name.lower() != b"cookie":
            continue
        for part in value.decode("latin-1").split(";"):
            key, sep, raw = part.strip().partition("=")
            if not sep or not key or key in cookies:
                continue
            cookies[key] = raw.strip().strip('"')
    return cookies


def _filter_cookie_header(value: bytes, drop: frozenset[str]) -> bytes:
    """The Cookie header minus the gate's own cookies (the filer never sees them)."""
    kept: list[str] = []
    for part in value.decode("latin-1").split(";"):
        chunk = part.strip()
        if not chunk:
            continue
        name = chunk.partition("=")[0].strip()
        if name in drop:
            continue
        kept.append(chunk)
    return "; ".join(kept).encode("latin-1")


def _strip_query_key(query_string: bytes) -> bytes:
    """Drop ``?key=`` from the query before it can reach the filer or a log.

    The query-string credential is the legacy automation channel
    (``GATE_ALLOW_QUERY_KEY``, default on, ``key`` mode only); forwarding it
    upstream would put the admin key into the filer's access logs and any
    redirect it returns.  Stripped in BOTH modes and whether or not the
    channel is enabled (defence in depth).
    """
    if not query_string:
        return query_string
    pairs = parse_qsl(query_string.decode("latin-1"), keep_blank_values=True)
    kept = [(key, value) for key, value in pairs if key != "key"]
    if len(kept) == len(pairs):
        return query_string
    if not kept:
        return b""
    return urlencode(kept).encode("latin-1")


def forward_request_headers(
    scope: dict,
    settings: Settings,
) -> list[tuple[bytes, bytes]]:
    """The request headers as the filer should see them.

    Credentials are dropped (``Authorization``, the gate's session/state
    cookies), client-supplied identity headers are dropped
    (``X-Auth-Request-*``, ``X-Forwarded-*``, ``X-Forwarded-User/Groups``) and
    the forwarding headers are then set from the CONNECTION — never from what
    the client claimed.
    """
    # The login cookie's VALUE is a signed session token, and it must never
    # reach the filer either: the gate is the only component allowed to see it.
    gate_cookies = frozenset({oidc_sso.cookie_name(), oidc_sso.state_cookie_name(), settings.key_cookie_name})
    raw_headers = scope.get("headers", [])
    original_host = _header_value(raw_headers, b"host")
    forwarded: list[tuple[bytes, bytes]] = []
    for name, value in raw_headers:
        lowered = name.lower()
        if lowered in HOP_BY_HOP_HEADERS or lowered in REQUEST_DROP_EXACT:
            continue
        if any(lowered.startswith(prefix) for prefix in REQUEST_DROP_PREFIX):
            continue
        if lowered == b"cookie":
            filtered = _filter_cookie_header(value, gate_cookies)
            if filtered:
                forwarded.append((b"cookie", filtered))
            continue
        forwarded.append((name, value))
    client = scope.get("client") or ("unknown", 0)
    forwarded.append((b"x-forwarded-for", str(client[0] or "unknown").encode("latin-1")))
    forwarded.append((b"x-forwarded-proto", str(scope.get("scheme") or "http").encode("latin-1")))
    if original_host:
        forwarded.append((b"x-forwarded-host", original_host))
    return forwarded


def forward_response_headers(raw_headers: Iterable[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    """Upstream response headers minus hop-by-hop ones (``Proxy-*`` included)."""
    out: list[tuple[bytes, bytes]] = []
    for name, value in raw_headers:
        lowered = name.lower()
        if lowered in HOP_BY_HOP_HEADERS:
            continue
        if any(lowered.startswith(prefix) for prefix in RESPONSE_DROP_PREFIX):
            continue
        out.append((lowered, value))
    return out


def _request_has_body(scope: dict) -> bool:
    """True when the request declares a body (so httpx streams instead of chunking a GET)."""
    for name, value in scope.get("headers", []):
        lowered = name.lower()
        if lowered == b"content-length":
            try:
                return int(value) > 0
            except ValueError:
                return True
        if lowered == b"transfer-encoding" and b"chunked" in value.lower():
            return True
    return False


async def _request_body(receive: Callable) -> AsyncIterator[bytes]:
    """Yield the request body chunk by chunk — never materialised in memory."""
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise ClientDisconnected
        body = message.get("body", b"")
        if body:
            yield body
        if not message.get("more_body", False):
            return


# ---------------------------------------------------------------------------
# Denial pages (no secrets, no token material)
# ---------------------------------------------------------------------------


def _wants_json(scope: dict) -> bool:
    path = scope.get("path", "")
    if path.startswith(API_PATH_PREFIX):
        return True
    accept = (_header_value(scope.get("headers", []), b"accept") or b"").decode("latin-1").lower()
    return "application/json" in accept and "text/html" not in accept


_PAGE_STYLE = (
    "body{margin:0;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
    "background:#f6f7f8;color:#1a1a1a;display:flex;align-items:center;justify-content:center;"
    "min-height:100vh}main{max-width:640px;padding:32px;background:#fff;border-top:4px solid #01A982;"
    "border-radius:6px;box-shadow:0 1px 4px rgba(0,0,0,.12)}h1{font-size:20px;margin:0 0 12px}"
    "p{line-height:1.5;margin:8px 0}code{background:#f0f1f2;padding:1px 4px;border-radius:3px}"
    "a{color:#01A982;font-weight:600}"
)


def _page(title: str, paragraphs: Iterable[str], links: Iterable[tuple[str, str]] = ()) -> bytes:
    body = "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
    anchors = " ".join(
        f'<a href="{html_module.escape(href, quote=True)}">{html_module.escape(label)}</a>' for href, label in links
    )
    if anchors:
        body += f"<p>{anchors}</p>"
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"<title>{html_module.escape(title)}</title><style>{_PAGE_STYLE}</style></head>"
        f"<body><main><h1>{html_module.escape(title)}</h1>{body}</main></body></html>"
    ).encode()


#: Denial reasons that come from the identity policy (admission or per-path).
#: They need the policy's explanation, not the ``GATE_OIDC_ADMIN_GROUPS`` one.
POLICY_DENIAL_REASONS = frozenset(
    {
        "no-policy-grant",
        access.REASON_READ_ONLY,
        access.REASON_NO_BUCKETS,
        access.REASON_NO_TARGET,
        access.REASON_BAD_TARGET,
        access.REASON_DENIED,
    }
)

#: One short, non-leaking sentence per policy denial reason.
_POLICY_REASON_TEXT = {
    "no-policy-grant": "None of your groups grants access to any bucket.",
    access.REASON_NO_BUCKETS: "None of your groups grants access to any bucket.",
    access.REASON_READ_ONLY: "Your groups are read-only: this request would change the store.",
    access.REASON_NO_TARGET: "This address does not name a bucket or a path inside one.",
    access.REASON_BAD_TARGET: "This address contains a path that cannot be resolved.",
    access.REASON_DENIED: "This bucket or prefix is not granted to any of your groups.",
}


def _policy_denial_body(settings: Settings, decision: AuthDecision) -> bytes:
    """The 403 page for a policy denial — identity, groups, and the reason."""
    paragraphs = [
        _POLICY_REASON_TEXT.get(decision.reason, "The identity policy does not allow this request."),
    ]
    if decision.identity:
        paragraphs.append(f"Identity: <code>{html_module.escape(decision.identity)}</code>")
    if decision.groups:
        groups = html_module.escape(", ".join(decision.groups))
        paragraphs.append(f"Groups presented: <code>{groups}</code>")
    else:
        paragraphs.append("Groups presented: <code>(none)</code>")
    paragraphs.append(
        "Access is decided by this deployment's identity policy — ask an administrator to grant "
        "one of your groups the bucket or prefix you need."
    )
    return _page(
        "403 — not authorised",
        paragraphs,
        [("/buckets", "Your buckets"), ("/__gate/logout", "Sign out")],
    )


def _denial_body(settings: Settings, decision: AuthDecision) -> bytes:
    if decision.status == 503:
        if decision.reason == "audience-missing":
            return _page(
                "503 — OIDC audience not configured",
                [
                    (
                        "This gate refuses to serve because its OIDC audience is unset: token verification "
                        "would fall back to the SHARED platform client id, so a token minted for ANY "
                        "ua-fronted application would authenticate here."
                    ),
                    (
                        f"An operator must set <code>{html_module.escape(settings.oidc_audience_env)}</code> "
                        "(Helm: <code>filerGate.auth.oidc.audience</code>) to this deployment's own client id."
                    ),
                ],
            )
        if decision.reason == "policy-error":
            return _page(
                "503 — identity policy unavailable",
                [
                    (
                        "This gate refuses to serve because its identity policy could not be read "
                        "or parsed (fail closed — it will never fall back to allowing everything)."
                    ),
                    (
                        "An operator must fix <code>GATE_IDENTITY_POLICY_FILE</code>; the gate "
                        "recovers on the next request once the document is valid."
                    ),
                ],
            )
        return _page(
            "filer-gate is not configured",
            [
                (
                    "This gate refuses to serve because no credential source is configured "
                    "(fail closed — it will never proxy unauthenticated traffic)."
                ),
                (
                    "Set <code>GATE_ADMIN_KEY_FILE</code> (preferred: a mounted Secret) or "
                    "<code>GATE_ADMIN_KEY</code>, or <code>GATE_AUTH_MODE=oidc</code> together with the "
                    "OIDC configuration and <code>GATE_OIDC_ADMIN_GROUPS</code>."
                ),
            ],
        )
    if decision.status == 403:
        if settings.identity_policy_enabled and decision.reason in POLICY_DENIAL_REASONS:
            return _policy_denial_body(settings, decision)
        paragraphs = [
            "You are signed in, but this identity is not allowed to use the filer.",
        ]
        if decision.identity:
            paragraphs.append(f"Identity: <code>{html_module.escape(decision.identity)}</code>")
        if decision.groups:
            groups = html_module.escape(", ".join(decision.groups))
            paragraphs.append(f"Groups presented: <code>{groups}</code>")
        paragraphs.append(
            "Ask an administrator to add one of your groups to "
            "<code>GATE_OIDC_ADMIN_GROUPS</code> on the gate deployment."
        )
        return _page(
            "403 — not authorised",
            paragraphs,
            [("/oauth/logout", "Sign out")] if settings.is_oidc else (),
        )
    if decision.status == 429:
        return _page(
            "429 — too many attempts",
            [
                (
                    "Too many failed admin-key attempts came from this address — the gate is "
                    "refusing further attempts for a short while."
                ),
                f"Try again in about {decision.retry_after or 60} seconds.",
            ],
        )
    return _page(
        "401 — authentication required",
        ["This page is served by filer-gate; it needs a valid credential."],
        # The gate's own sign-in page works in BOTH modes (it shows the SSO
        # button in oidc mode), so it is always the right place to send a human.
        [("/__gate/login", "Sign in")],
    )


async def _send_denial(send: Callable, scope: dict, settings: Settings, decision: AuthDecision) -> None:
    method = scope.get("method", "GET")
    if decision.redirect:
        await send(
            {
                "type": "http.response.start",
                "status": 302,
                "headers": [
                    (b"location", decision.redirect.encode("latin-1")),
                    (b"cache-control", b"no-store"),
                    (b"content-length", b"0"),
                ],
            }
        )
        await _send_end(send)
        return
    headers: list[tuple[bytes, bytes]] = [(b"cache-control", b"no-store")]
    if decision.challenge:
        headers.append((b"www-authenticate", decision.challenge.encode("latin-1")))
    if decision.retry_after:
        headers.append((b"retry-after", str(decision.retry_after).encode("ascii")))
    if _wants_json(scope) and decision.status != 503:
        headers.append((b"content-type", b"application/json"))
        payload = {
            "error": decision.reason or "unauthorized",
            "status": decision.status,
            "identity": decision.identity,
            "groups": list(decision.groups),
        }
        body = json.dumps(payload).encode("utf-8")
    else:
        headers.append((b"content-type", b"text/html; charset=utf-8"))
        body = _denial_body(settings, decision)
    await _send_bytes(send, method, decision.status, headers, body)


# ---------------------------------------------------------------------------
# Layer 1: the authentication middleware (pure ASGI — never buffers a body)
# ---------------------------------------------------------------------------


def _query_key_response_send(send: Callable) -> Callable:
    """Wrap ``send`` so a response authenticated by ``?key=`` cannot leak it.

    The credential was in the URL, so no cache may keep the response
    (``Cache-Control: no-store``) and no outbound link may reveal the URL
    (``Referrer-Policy: no-referrer``).  Upstream's values are REPLACED rather
    than duplicated: two conflicting Cache-Control headers are worse than one.
    """

    async def wrapped(message: dict) -> None:
        if message["type"] == "http.response.start":
            headers = [
                (name, value)
                for name, value in message.get("headers", [])
                if name.lower() not in (b"cache-control", b"referrer-policy")
            ]
            headers.append((b"cache-control", b"no-store"))
            headers.append((b"referrer-policy", b"no-referrer"))
            message = {**message, "headers": headers}
        await send(message)

    return wrapped


class AuthMiddleware:
    """Authenticate every request except the public paths, before routing."""

    def __init__(self, app, *, authenticator: Authenticator) -> None:
        self.app = app
        self.authenticator = authenticator

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "/")
        method = scope.get("method", "GET").upper()
        # Method-aware on purpose: the routes behind these paths are GET-only
        # (except the key-entry form), and a path-only check let a non-GET
        # request skip authentication and fall through to the catch-all proxy.
        if path in PUBLIC_PATHS and (method in ("GET", "HEAD") or path == KEY_LOGIN_PATH):
            await self.app(scope, receive, send)
            return
        query_string = scope.get("query_string", b"")
        next_path = path + (f"?{query_string.decode('latin-1')}" if query_string else "")
        headers = scope.get("headers", [])
        # The peer address from the CONNECTION, never X-Forwarded-For (forgeable):
        # it keys the failed-attempt throttle.
        client = scope.get("client") or ("unknown", 0)
        client_host = str(client[0] or "unknown")
        decision = await _run_blocking(
            self.authenticator.authenticate,
            method=scope.get("method", "GET"),
            path=path,
            headers=headers,
            query_string=query_string,
            cookies=parse_cookies(headers),
            next_path=next_path,
            client_host=client_host,
        )
        if decision.allowed:
            scope.setdefault("state", {})["gate_auth"] = decision
            if decision.via_query_key:
                # The credential travelled in the URL: keep the response out of
                # every cache and stop the URL leaking through a referrer.
                await self.app(scope, receive, _query_key_response_send(send))
            else:
                await self.app(scope, receive, send)
            return
        logger.info(
            "denied %s %s: %s (status %s)",
            scope.get("method", "GET"),
            path,
            decision.reason,
            decision.status,
        )
        await _send_denial(send, scope, self.authenticator.settings, decision)


# ---------------------------------------------------------------------------
# Layer 2: the identity-policy access check (pure ASGI, no body buffering)
# ---------------------------------------------------------------------------


def _log_access(
    decision: AuthDecision,
    result: access.AccessDecision,
    *,
    method: str,
    path: str,
) -> None:
    """One structured line per policy decision (INFO for a deny, DEBUG for an allow).

    Identity, groups, extracted targets and the reason — never a token and never
    a request body.  A deny at INFO is the line an operator greps for after a
    user says "I cannot see my bucket"; an allow at DEBUG keeps the log quiet.
    """
    logger.log(
        logging.INFO if not result.allowed else logging.DEBUG,
        "access identity=%r groups=%s targets=%s reason=%s status=%s method=%s path=%s",
        decision.identity,
        ",".join(decision.groups) or "-",
        ",".join(result.targets) or "-",
        result.reason,
        result.status,
        method,
        path,
    )


class AccessMiddleware:
    """Enforce the identity policy on every AUTHENTICATED request.

    Sits INSIDE :class:`AuthMiddleware`: authentication answers *who* the caller
    is (and whether the policy admits them at all), this layer answers *what*
    they may reach — the landing redirect, the gate's own ``/buckets`` page, the
    static allowlist, and every extracted target path.

    Deliberately inert when ``GATE_IDENTITY_POLICY_FILE`` is empty: a deployment
    without a policy keeps today's behaviour byte for byte.  A policy that cannot
    be loaded answers 503 and never falls back to "allow everything"; the admin
    key bypasses the policy entirely (break-glass, checked before the load so a
    broken document cannot lock the operator out).
    """

    def __init__(self, app, *, settings: Settings, authenticator: Authenticator) -> None:
        self.app = app
        self.settings = settings
        self.authenticator = authenticator
        self.policy_mode = settings.identity_policy_enabled

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http" or not self.policy_mode:
            await self.app(scope, receive, send)
            return
        decision = (scope.get("state") or {}).get("gate_auth")
        if decision is None or not decision.allowed:
            # A public path (probes, sign-in, sign-out): its route owns it.
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET")
        path = scope.get("path", "/")
        if decision.method in ADMIN_KEY_METHODS:
            # Break-glass: the admin key IS the operator, above the policy — and
            # this check runs before the policy is loaded, so a broken policy
            # document can never lock the operator out (IDENTITY.md § 7).
            logger.debug("access identity=%r reason=admin-key method=%s path=%s", decision.identity, method, path)
            await self.app(scope, receive, send)
            return
        try:
            policy = self.authenticator.policy_cache.get()
        except identity_policy.PolicyError as exc:
            logger.error("identity policy is unusable — answering 503 (%s)", exc)
            policy = None
        if policy is None:
            # Fail closed: no policy object means no basis for a decision.  The
            # cache only returns None for a DISABLED policy, which this layer never
            # reaches — this branch is defence in depth, never a fall-through to
            # "allow".
            await _send_denial(
                send,
                scope,
                self.settings,
                AuthDecision(
                    False,
                    status=503,
                    method=decision.method,
                    identity=decision.identity,
                    groups=decision.groups,
                    reason="policy-error",
                ),
            )
            return
        result = access.decide(policy, decision.groups, method, path, scope.get("query_string", b""))
        _log_access(decision, result, method=method, path=path)
        if result.redirect:
            await _send_denial(
                send,
                scope,
                self.settings,
                AuthDecision(
                    False,
                    status=302,
                    method=decision.method,
                    identity=decision.identity,
                    groups=decision.groups,
                    reason=result.reason,
                    redirect=result.redirect,
                ),
            )
            return
        if result.allowed and result.reason == access.REASON_BUCKETS_PAGE:
            body = access.render_buckets_page(
                decision.identity or "",
                decision.groups,
                identity_policy.visible_paths(policy, decision.groups),
            ).encode("utf-8")
            await _send_bytes(
                send,
                method,
                200,
                [(b"content-type", b"text/html; charset=utf-8"), (b"cache-control", b"no-store")],
                body,
            )
            return
        if result.allowed:
            await self.app(scope, receive, send)
            return
        await _send_denial(
            send,
            scope,
            self.settings,
            AuthDecision(
                False,
                status=result.status,
                method=decision.method,
                identity=decision.identity,
                groups=decision.groups,
                reason=result.reason,
            ),
        )


# ---------------------------------------------------------------------------
# Layer 4: the catch-all proxy (raw ASGI, streaming both directions)
# ---------------------------------------------------------------------------


class ProxyApp:
    """Forward every non-gate path to the filer, unchanged, as a stream.

    Raw ASGI on purpose: ``BaseHTTPMiddleware``/``Request.body()`` would
    materialise uploads and downloads in memory, which is exactly what the
    filer UI does (multipart uploads, multi-GB downloads).
    """

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: Callable[[], httpx.AsyncClient],
    ) -> None:
        self.settings = settings
        self._client_factory = client_factory
        self._bar = branding.render_bar(settings, show_logout=settings.is_oidc) if settings.branding_enabled else ""
        # With the identity policy on, the bar names the signed-in user, so it is
        # rendered per request (below) instead of being frozen here.
        self._policy_mode = settings.identity_policy_enabled
        # The fleet data-theme payload ("" when GATE_BRANDING_THEME=off), injected
        # immediately before </head> so its pre-paint resolver wins the race
        # against the filer stylesheet.
        self._theme_head = branding.render_theme_head(settings)

    def _identity_bar(self, scope: dict) -> str:
        """The bar with "Signed in as <identity>" for a policy-mode OIDC caller.

        Only an identity-policy deployment passes an identity, so the bar of a
        policy-off (or break-glass) deployment stays byte-identical to before.
        """
        decision = (scope.get("state") or {}).get("gate_auth")
        if decision is None or decision.method != METHOD_OIDC or not decision.identity:
            return self._bar
        return branding.render_bar(self.settings, show_logout=self.settings.is_oidc, identity=decision.identity)

    # -- request ------------------------------------------------------------

    def _target(self, path: str, query_string: bytes) -> httpx.URL:
        base = httpx.URL(self.settings.upstream_url)
        prefix = base.path.rstrip("/")
        if not path.startswith("/"):
            path = "/" + path
        return base.copy_with(path=prefix + path, query=query_string or None)

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":  # pragma: no cover - the router only routes http
            return
        method = scope.get("method", "GET")
        path = scope.get("path", "/")
        query_string = _strip_query_key(scope.get("query_string", b""))
        target = self._target(path, query_string)
        headers = forward_request_headers(scope, self.settings)
        body = _request_body(receive) if _request_has_body(scope) else None
        client = self._client_factory()
        try:
            request = client.build_request(method, target, headers=headers, content=body)
            upstream = await client.send(request, stream=True)
        except ClientDisconnected:
            logger.info("client disconnected before %s %s reached the filer", method, path)
            return
        except Exception as exc:
            logger.warning(
                "upstream request failed: %s %s -> %s (%s: %s) — answering 502",
                method,
                target,
                self.settings.upstream_url,
                type(exc).__name__,
                exc,
            )
            await _send_bytes(
                send,
                method,
                502,
                [(b"content-type", b"application/json"), (b"cache-control", b"no-store")],
                UPSTREAM_DOWN_BODY,
            )
            return
        try:
            await self._relay(scope, upstream, send)
        except (ClientDisconnected, OSError) as exc:
            # OSError covers uvicorn's own ClientDisconnected (it subclasses
            # OSError): the browser went away mid-stream and there is nobody
            # left to answer, so this is a normal end, not a 500.
            logger.info(
                "client went away while %s %s was streaming (%s)",
                method,
                path,
                type(exc).__name__,
            )
        finally:
            await upstream.aclose()

    # -- response -----------------------------------------------------------

    async def _relay(self, scope: dict, upstream: httpx.Response, send: Callable) -> None:
        method = scope.get("method", "GET")
        status = upstream.status_code
        headers = forward_response_headers(upstream.headers.raw)
        content_type = upstream.headers.get("content-type")
        content_encoding = upstream.headers.get("content-encoding")
        content_length = _content_length(upstream.headers.get("content-length"))
        injectable = bool(self._bar) and branding.is_injectable(
            self.settings,
            method=method,
            status=status,
            content_type=content_type,
            content_encoding=content_encoding,
            content_length=content_length,
        )
        bar = self._bar
        if injectable and self._policy_mode:
            bar = self._identity_bar(scope)
            injectable = bool(bar)
        stream = upstream.aiter_raw()
        if not injectable:
            await _send_start(send, status, headers)
            async for chunk in stream:
                await _send_chunk(send, chunk)
            await _send_end(send)
            return
        # Bounded buffering: at most GATE_BRANDING_INJECT_MAX_BYTES + one chunk.
        budget = self.settings.branding_inject_max_bytes
        buffered = bytearray()
        overflow = False
        async for chunk in stream:
            buffered.extend(chunk)
            if len(buffered) > budget:
                overflow = True
                break
        if not overflow:
            original = bytes(buffered)
            try:
                body = branding.inject(original, bar, self._theme_head)
            except Exception:
                logger.exception("branding injection failed — serving the original body untouched")
                body = original
            await _send_bytes(send, method, status, headers, body)
            return
        logger.info(
            "response exceeded GATE_BRANDING_INJECT_MAX_BYTES (%s) — streaming it unbranded",
            budget,
        )
        await _send_start(send, status, headers)
        if buffered:
            await _send_chunk(send, bytes(buffered))
        async for chunk in stream:
            await _send_chunk(send, chunk)
        await _send_end(send)


# ---------------------------------------------------------------------------
# Cookie helpers (attribute set matched by the clear path — the fleet P3-5 rule)
# ---------------------------------------------------------------------------

_COOKIE_PREFIX_WARNED: set[str] = set()


def _cookie_secure_for(name: str, secure: bool) -> bool:
    """``Secure`` for *name* — forced ON for a ``__Host-`` cookie (browsers reject those otherwise)."""
    if name.startswith("__Host-"):
        return True
    return secure


def _warn_cookie_name_once(settings: Settings) -> None:
    if not settings.is_oidc:
        return
    name = oidc_sso.cookie_name()
    if name.startswith("__Host-") or name in _COOKIE_PREFIX_WARNED:
        return
    _COOKIE_PREFIX_WARNED.add(name)
    logger.warning(
        "SSO session cookie is named %r (no __Host- prefix): a sibling subdomain on a shared "
        "ingress host can shadow it. Set %s=__Host-%s to bind it to this origin.",
        name,
        oidc_sso.COOKIE_NAME_ENV,
        name,
    )


def _state_cookie_header(value: str) -> str:
    name = oidc_sso.state_cookie_name()
    parts = [f"{name}={value}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={oidc_sso.STATE_MAX_AGE}"]
    if _cookie_secure_for(name, oidc_sso.cookie_secure()):
        parts.append("Secure")
    return "; ".join(parts)


def _session_cookie_header(token: str, max_age: int) -> str:
    name = oidc_sso.cookie_name()
    parts = [f"{name}={token}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
    if _cookie_secure_for(name, oidc_sso.cookie_secure()):
        parts.append("Secure")
    return "; ".join(parts)


def _clear_cookie(name: str, *, secure: bool | None = None) -> str:
    """``Set-Cookie`` that deletes *name* with the SAME attributes it was set with.

    ``secure=None`` follows the OIDC-session convention; the key cookie passes
    its own ``GATE_KEY_COOKIE_SECURE`` so the clearing header matches the
    attributes the login form set (a Secure cookie is only deleted by a
    matching Secure header).
    """
    effective = oidc_sso.cookie_secure() if secure is None else secure
    value = f"{name}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
    if _cookie_secure_for(name, effective):
        value += "; Secure"
    return value


def _key_cookie_header(settings: Settings, token: str) -> str:
    """``Set-Cookie`` for the login-form session.

    HttpOnly (page JS never sees the credential), SameSite=Lax, and Secure by
    default.  The VALUE is a SIGNED SESSION TOKEN (``v1.<issued_at>.<mac>``):
    base64url and dots only, so it is always cookie-safe — and it is NOT the
    admin key, so a stolen cookie can never be replayed as one.
    """
    name = settings.key_cookie_name
    parts = [
        f"{name}={token}",
        "Path=/",
        "HttpOnly",
        "SameSite=Lax",
        f"Max-Age={settings.key_cookie_max_age}",
    ]
    if _cookie_secure_for(name, settings.key_cookie_secure):
        parts.append("Secure")
    return "; ".join(parts)


def _clear_key_cookie(settings: Settings) -> str:
    return _clear_cookie(settings.key_cookie_name, secure=settings.key_cookie_secure)


def _idp_end_session_url() -> str | None:
    """The IdP end-session URL, WHEN the vendored ``oidc_sso`` exposes one.

    The audited module currently ends the LOCAL session only (its docstring
    says so; the fleet's apps do the same).  This hook means a future revision
    that adds an end-session helper is used automatically instead of silently
    ignored.
    """
    for attribute in ("build_end_session_url", "end_session_url", "end_session_endpoint"):
        candidate = getattr(oidc_sso, attribute, None)
        if candidate is None:
            continue
        try:
            value = candidate() if callable(candidate) else candidate
        except Exception:
            logger.warning("oidc_sso.%s() failed — falling back to the local sign-out", attribute)
            continue
        if isinstance(value, str) and value.startswith(("http://", "https://", "/")):
            return value
    return None


# ---------------------------------------------------------------------------
# Layer 3: the gate endpoints
# ---------------------------------------------------------------------------


async def healthz(request: Request) -> Response:
    """Liveness — no auth, reveals nothing (for probes)."""
    return JSONResponse({"status": "ok"})


def _make_readyz(
    settings: Settings,
    client_factory: Callable[[], httpx.AsyncClient],
    authenticator: Authenticator,
):
    async def readyz(request: Request) -> Response:
        """Readiness — the gate can serve AND the filer answers (no auth).

        A misconfigured gate reports 503 here on purpose: Kubernetes then keeps
        the pod out of the Service endpoints (liveness stays 200, so it is not
        restart-looped while an operator fixes the configuration).
        """
        if not authenticator.configured():
            return JSONResponse(
                {"status": "unavailable", "reason": "no_auth_configured"},
                status_code=503,
            )
        if authenticator.policy_mode:
            # A policy the gate cannot parse answers 503 to every request, so the
            # pod must not report Ready either (and a rollout of a broken policy
            # stops here instead of taking traffic).  The body stays generic.
            try:
                authenticator.policy_cache.get()
            except identity_policy.PolicyError as exc:
                logger.warning("readiness: the identity policy is unusable (%s)", exc)
                return JSONResponse(
                    {"status": "unavailable", "reason": "identity_policy_unavailable"},
                    status_code=503,
                )
        target = httpx.URL(settings.upstream_url)
        try:
            response = await client_factory().get(target, timeout=settings.ready_timeout_seconds)
        except Exception as exc:
            logger.warning(
                "readiness probe of %s failed (%s: %s)",
                settings.upstream_url,
                type(exc).__name__,
                exc,
            )
            return JSONResponse({"status": "unavailable", "upstream": "unreachable"}, status_code=503)
        if response.status_code >= 500:
            return JSONResponse(
                {"status": "unavailable", "upstream": f"http_{response.status_code}"},
                status_code=503,
            )
        return JSONResponse({"status": "ok"})

    return readyz


def _make_status(settings: Settings):
    async def gate_status(request: Request) -> Response:
        """Authenticated JSON about THIS request's identity — never a secret."""
        decision = request.scope.get("state", {}).get("gate_auth")
        identity = decision.identity if decision else None
        payload = {
            "service": "filer-gate",
            "auth_mode": settings.auth_mode,
            "authenticated": bool(decision and decision.allowed),
            "method": decision.method if decision else None,
            "identity": identity,
            "groups": list(decision.groups) if decision else [],
            "branding": settings.branding_enabled,
            "oidc": {
                "enabled": oidc_identity.oidc_enabled(),
                "login": oidc_sso.sso_enabled(),
                "issuer": oidc_identity.oidc_status().get("issuer"),
                "audience": oidc_identity.oidc_status().get("audience"),
                "groups_claim": settings.oidc_groups_claim,
                "admin_groups": list(settings.oidc_admin_groups),
            },
        }
        return JSONResponse(payload)

    return gate_status


# ---------------------------------------------------------------------------
# The key-entry page (the "no native Basic dialog" pattern)
# ---------------------------------------------------------------------------


def _login_style(accent: str) -> str:
    """Inline CSS for the sign-in page — same accent and bar as the product."""
    return "".join(
        [
            # var(...) with fallbacks: the page follows the theme palette when
            # GATE_BRANDING_THEME injects it, and is byte-for-byte the same look
            # when it does not.
            "body{display:block;min-height:0;background:var(--bg,#f6f7f8);color:var(--fg,#1a1a1a)}",
            "main{margin:8vh auto;max-width:420px;padding:28px 32px;background:var(--panel,#fff);",
            f"border-top:4px solid {accent};border-radius:6px;box-shadow:0 1px 4px rgba(0,0,0,.12)}}",
            "h1{font-size:20px;margin:0 0 8px}",
            "p{line-height:1.5;margin:8px 0}",
            "label{display:block;font-weight:600;margin:18px 0 6px}",
            "input[type=password]{width:100%;box-sizing:border-box;padding:10px 12px;font-size:15px;",
            "border:1px solid var(--border,#c9ccce);border-radius:6px;background:var(--panel,#fff);",
            "color:var(--fg,#1a1a1a)}",
            f"input[type=password]:focus{{outline:2px solid {accent};outline-offset:1px;border-color:{accent}}}",
            (
                "button,a.gate-button{display:inline-block;margin-top:18px;padding:10px 18px;"
                "font-size:15px;font-weight:600;border:0;border-radius:6px;cursor:pointer;"
                "text-decoration:none;"
            ),
            # !important AND the class selector, both load-bearing: the theme
            # payload (branding._THEME_CSS) styles the FILER's markup with
            # "a{color:var(--accent)!important}", which painted this button's
            # label in the accent colour ON the accent background — an unreadable
            # button in BOTH light and dark mode (observed 2026-12-01).  A class
            # selector outranks the bare "a" rule once both are !important.
            "color:#fff!important;",
            f"background:{accent}}}",
            (
                "button:hover,button:focus,a.gate-button:hover,a.gate-button:focus{filter:brightness(.92);"
                "color:#fff!important}"
            ),
            # The second way in (admin key) folds under the SSO button.
            "details{margin-top:22px;border-top:1px solid var(--border,#c9ccce);padding-top:14px}",
            "summary{cursor:pointer;font-weight:600;color:var(--muted,#6b7280)}",
            f"summary:focus-visible{{outline:2px solid {accent};outline-offset:2px}}",
            ".gate-error{color:#b3001b;font-weight:600}",
            "code{background:#f0f1f2;padding:1px 4px;border-radius:3px}",
        ]
    )


def _key_form(target: str, *, autofocus: bool) -> str:
    """The admin-key form (the same markup in both modes)."""
    return (
        '<form method="post" action="/__gate/login">'
        f'<input type="hidden" name="next" value="{html_module.escape(target, quote=True)}">'
        '<label for="gate-key">Admin key</label>'
        '<input id="gate-key" name="key" type="password" autocomplete="current-password" '
        f'autocapitalize="off" spellcheck="false" required{" autofocus" if autofocus else ""}>'
        '<button type="submit">Open the filer</button>'
        "</form>"
    )


def _login_page(
    settings: Settings,
    *,
    next_path: str,
    error: str = "",
    sso_available: bool = False,
    key_available: bool = True,
) -> bytes:
    """The self-contained sign-in page (inline CSS, no external requests).

    ONE page, and up to TWO ways in - a deployment can offer both, and a dead
    SSO round trip must never be a locked door (2026-12-01: the button was the
    only option and every click ended on ``/?sso=error``):

    * ``sso_available``: the "Sign in with SSO" button (platform account);
    * ``key_available``: the admin-key form - the only entry in ``key`` mode,
      and FOLDED under the SSO button when both exist, so SSO stays the obvious
      choice and the break-glass path is one click away instead of missing.

    Both flags come from the authenticator, never from the mode alone: SSO can be
    configured-but-inert (a half-filled ``oidc`` block), and an ``oidc``
    deployment can have no admin key at all.
    """
    target = safe_next_path(next_path)
    bar = branding.render_bar(settings, show_logout=False) if settings.branding_enabled else ""
    theme_head = branding.render_theme_head(settings)
    error_html = f'<p class="gate-error" role="alert">{html_module.escape(error)}</p>' if error else ""
    parts: list[str] = []
    if sso_available:
        sso_href = f"{LOGIN_PATH}?next={quote(target, safe='/')}"
        parts.append("<p>Use your platform account to open the SeaweedFS filer.</p>")
        parts.append(error_html)
        parts.append(f'<a class="gate-button" href="{html_module.escape(sso_href, quote=True)}">Sign in with SSO</a>')
        if key_available:
            parts.append("<details><summary>Use the admin key instead</summary>")
            parts.append(_key_form(target, autofocus=False))
            parts.append("</details>")
    elif key_available:
        parts.append("<p>Enter the admin key to open the SeaweedFS filer.</p>")
        parts.append(error_html)
        parts.append(_key_form(target, autofocus=True))
    else:
        # Fail closed AND say so: neither the IdP nor a key is usable, so the
        # only honest page is the one that names the problem.
        parts.append("<p>This deployment has no usable sign-in method configured.</p>")
        parts.append(error_html)
        parts.append("<p>Ask an administrator to check the gate's authentication settings.</p>")
    body_html = "".join(parts)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Sign in — filer-gate</title>"
        f"<style>{_PAGE_STYLE}{_login_style(settings.branding_accent)}</style>"
        # The theme payload goes last in <head> (it must run before the body is
        # parsed); the bar then carries the Auto/Light/Dark buttons.
        f"{theme_head}</head>"
        f"<body>{bar}<main><h1>Sign in</h1>{body_html}</main></body></html>"
    ).encode()


async def _read_urlencoded_form(
    request: Request,
    *,
    max_bytes: int = LOGIN_FORM_MAX_BYTES,
) -> dict[str, str]:
    """Read a small ``application/x-www-form-urlencoded`` body with a hard cap.

    Deliberately dependency-free (Starlette's ``request.form()`` needs
    python-multipart for the multipart branch) and bounded: the login form is
    two short fields, so anything larger is refused instead of buffered.
    """
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type and content_type != "application/x-www-form-urlencoded":
        return {}
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            logger.warning("login form body exceeded %s bytes — rejected", max_bytes)
            return {}
        chunks.append(chunk)
    try:
        text = b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError:
        return {}
    form: dict[str, str] = {}
    for field_name, value in parse_qsl(text, keep_blank_values=True):
        form[field_name] = value
    return form


def _make_key_login(settings: Settings, authenticator: Authenticator):
    async def key_login(request: Request) -> Response:
        """``GET /__gate/login`` (the page) and ``POST`` (the form submit).

        Public by design: it IS the way in.  The submitted value is compared
        with the SAME constant-time path as every other credential, is never
        logged, and a failure returns the page again with no cookie set.  A
        failed attempt feeds the per-client-host throttle that also guards the
        header channels, and an accepted one mints a signed session TOKEN —
        the cookie never contains the key.
        """
        if not authenticator.configured():
            reason = "audience-missing" if authenticator.oidc_audience_missing else "unconfigured"
            return Response(
                _denial_body(settings, AuthDecision(False, status=503, reason=reason)),
                status_code=503,
                media_type="text/html",
            )
        # BOTH ways in are offered when both work: the page is the only entry
        # point, so a dead IdP must not hide the admin key (and an oidc
        # deployment may legitimately have no key at all).
        sso_available = authenticator.oidc_login_enabled
        key_available = authenticator.admin_keys.configured()
        client_host = request.client.host if request.client else "unknown"
        next_path = safe_next_path(request.query_params.get("next", "/"))
        # A failed round trip comes back here with sso=error (see _sso_failed):
        # say so instead of showing a blank page as if nothing happened.
        sso_failed = request.query_params.get("sso") == "error"
        if sso_failed:
            logger.info("sign-in page reached after a failed SSO attempt")
        sso_error = ""
        if sso_failed:
            sso_error = "Signing in through the platform did not complete."
            sso_error += " Try again, or use the admin key below." if key_available else " Please try again."
        if request.method != "POST":
            return Response(
                _login_page(
                    settings,
                    next_path=next_path,
                    sso_available=sso_available,
                    key_available=key_available,
                    error=sso_error,
                ),
                media_type="text/html",
            )

        # Throttle BEFORE touching the submitted value: five failures from one
        # address refuse the next attempt (429 + Retry-After) with an
        # exponential backoff capped at 5 minutes.  The GET page above stays
        # reachable, so a locked-out human still sees the form and the reason.
        retry_after = authenticator.login_throttle.retry_after(client_host)
        if retry_after:
            logger.warning(
                "admin-key sign-in from %s is throttled — answering 429 (retry after %ss)",
                client_host,
                retry_after,
            )
            return Response(
                _login_page(
                    settings,
                    next_path=next_path,
                    sso_available=sso_available,
                    key_available=key_available,
                    error=f"Too many failed attempts — try again in about {retry_after} seconds.",
                ),
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                media_type="text/html",
            )

        form = await _read_urlencoded_form(request)
        next_path = safe_next_path(form.get("next", next_path))
        if not key_available:
            # No admin key on this deployment, so the form is not offered: a POST
            # here is a stale page or a script.  Fail closed without comparing.
            logger.warning("admin-key sign-in attempted but no admin key is configured")
            return Response(
                _login_page(
                    settings,
                    next_path=next_path,
                    sso_available=sso_available,
                    key_available=False,
                    error="This deployment does not accept an admin key.",
                ),
                status_code=401,
                media_type="text/html",
            )
        # .strip(): a key is 40 alphanumerics, so surrounding whitespace can only be
        # paste noise — and pasting from a terminal almost always carries the newline
        # that ended the command's output. Failing on that reads as "wrong key".
        submitted = form.get("key", "").strip()
        if authenticator.admin_key_matches(submitted):
            authenticator.login_throttle.record_success(client_host)
            # Mint the STATELESS SIGNED SESSION TOKEN for the cookie: the value
            # that just verified is the key, so no second file read is needed.
            token = session_token(submitted, int(time.time()))
            logger.info("admin-key sign-in succeeded — issuing the HttpOnly session cookie")
            response = RedirectResponse(next_path, status_code=303)
            response.headers.append("set-cookie", _key_cookie_header(settings, token))
            return response
        authenticator.login_throttle.record_failure(client_host)
        logger.warning(
            "admin-key sign-in FAILED from %s — the submitted value is never logged",
            client_host,
        )
        return Response(
            _login_page(
                settings,
                next_path=next_path,
                error="That key was not accepted.",
                sso_available=sso_available,
                key_available=True,
            ),
            status_code=401,
            media_type="text/html",
        )

    return key_login


def _make_oauth_login(authenticator: Authenticator):
    async def oauth_login(request: Request) -> Response:
        """Start the SSO round trip (404 when the browser flow is inert)."""
        if not authenticator.oidc_login_enabled:
            return PlainTextResponse("SSO is not enabled on this deployment", status_code=404)
        state = oidc_sso.new_state()
        url = await _run_blocking(oidc_sso.build_authorization_url, state)
        if not url:
            return PlainTextResponse("OIDC provider discovery is unavailable — try again shortly", status_code=503)
        url = oidc_sso.append_pkce_challenge(url, state)
        # The post-login target rides INSIDE the state cookie (percent-encoded),
        # never in the callback query string: an open redirect there would
        # launder the authorization code.
        target = quote(oidc_sso.safe_next_path(request.query_params.get("next", "/")), safe="/")
        response = RedirectResponse(url, status_code=302)
        response.headers.append("set-cookie", _state_cookie_header(f"{state}|{target}"))
        return response

    return oauth_login


def _sso_failed(target: str = "/") -> RedirectResponse:
    """Send a failed SSO attempt to the SIGN-IN PAGE, and say that it failed.

    It used to redirect to ``/?sso=error``, which the auth middleware then
    bounced to ``/__gate/login?next=/%3Fsso%3Derror``: a page that explained
    nothing, carried a junk ``next``, and offered no alternative (the
    2026-12-01 report).  The page now names the failure, keeps the real target,
    and offers both ways in.
    """
    safe = safe_next_path(target)
    return RedirectResponse(
        f"{KEY_LOGIN_PATH}?sso=error&next={quote(safe, safe='/')}",
        status_code=302,
    )


def _make_oauth_callback(authenticator: Authenticator):
    async def oauth_callback(request: Request) -> Response:
        """Finish the SSO round trip; every failure lands on the sign-in page."""
        if not authenticator.oidc_login_enabled:
            return PlainTextResponse("SSO is not enabled on this deployment", status_code=404)
        # The target rides the state cookie; keep it for the failure path too, so
        # a retry still lands where the user was going.
        raw_state = request.cookies.get(oidc_sso.state_cookie_name(), "")
        cookie_state, _, cookie_target = raw_state.partition("|")
        target = oidc_sso.safe_next_path(unquote(cookie_target or "/"))
        code = request.query_params.get("code", "")
        state = request.query_params.get("state", "")
        if not code or not state:
            return _sso_failed(target)
        if not oidc_sso.state_matches(cookie_state, state):
            logger.warning("OIDC callback: state mismatch (CSRF check failed)")
            return _sso_failed(target)
        # PKCE: the verifier is derived from the attempt's own state, so a code
        # intercepted without its attempt is worthless even before the secret.
        token_response = await _run_blocking(oidc_sso.exchange_code, code, oidc_sso.pkce_verifier(cookie_state))
        if not token_response:
            return _sso_failed(target)
        token = str(token_response.get("access_token") or "")
        if not token:
            return _sso_failed(target)
        claims = await _run_blocking(authenticator.verify_session_token, token)
        if not claims:
            logger.warning("OIDC callback: the access token did not verify — no session established")
            return _sso_failed(target)
        max_age = await _run_blocking(oidc_sso.cookie_max_age_for, token)
        response = RedirectResponse(target, status_code=302)
        response.headers.append("set-cookie", _session_cookie_header(token, max_age))
        response.headers.append("set-cookie", _clear_cookie(oidc_sso.state_cookie_name()))
        return response

    return oauth_callback


def _make_logout(settings: Settings):
    async def logout(request: Request) -> Response:
        """Clear EVERY gate cookie and land back on the filer (or the IdP sign-out)."""
        response = RedirectResponse(_idp_end_session_url() or "/", status_code=302)
        response.headers.append("set-cookie", _clear_cookie(oidc_sso.cookie_name()))
        response.headers.append("set-cookie", _clear_cookie(oidc_sso.state_cookie_name()))
        response.headers.append("set-cookie", _clear_key_cookie(settings))
        return response

    return logout


# ---------------------------------------------------------------------------
# The app factory
# ---------------------------------------------------------------------------


def _default_client(settings: Settings) -> httpx.AsyncClient:
    """Production upstream client: no read/write timeout (large streams), no redirects.

    ``trust_env=False`` is deliberate and load-bearing: the filer is an
    IN-CLUSTER service, and PCAI pods inherit ``HTTP_PROXY``/``NO_PROXY``
    fleet-wide (the same hotfix ``oidc_sso._urlopen`` carries).  Routing the
    upstream through the corporate proxy would time out — and a bracketed
    IPv6 entry in ``NO_PROXY`` (``[::1]``) even makes httpx's env-proxy parser
    raise ``InvalidURL`` while CONSTRUCTING the client, which would 500 every
    proxied request.
    """
    return httpx.AsyncClient(
        base_url=settings.upstream_url,
        timeout=httpx.Timeout(
            connect=settings.connect_timeout_seconds,
            read=None,
            write=None,
            pool=settings.connect_timeout_seconds,
        ),
        follow_redirects=False,
        trust_env=False,
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
    )


def _admin_key_source(settings: Settings, authenticator: Authenticator) -> str:
    """WHERE the admin key comes from — a path and a readability flag, never a value."""
    path = authenticator.admin_keys.file_path
    if path:
        try:
            readable = os.path.isfile(path) and os.access(path, os.R_OK)
        except OSError:
            readable = False
        status = "readable" if readable else "UNREADABLE"
        return f"file:{path} ({status})"
    if settings.admin_key:
        return "env:GATE_ADMIN_KEY"
    return "none"


_LOGGER_NAMESPACE = "filer_gate"
_PROBE_PATHS = ("/healthz", "/readyz")


def _configure_logging() -> None:
    """Make this process's own log lines visible, whatever runs the app.

    uvicorn configures ITS loggers and leaves the root logger at WARNING, so a
    module-level logger.info call is silently dropped - which is how the boot line
    an operator actually needs ("which config did I get?") never appeared in the
    first live deployment. Attach a handler to our own namespace rather than
    touching the root logger, so it works under uvicorn, under a test client, or
    under anything else that imports the factory.

    GATE_LOG_LEVEL (default INFO) sets the level.
    """
    level_name = os.environ.get("GATE_LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    package_logger = logging.getLogger(_LOGGER_NAMESPACE)
    if not any(getattr(handler, "_filer_gate", False) for handler in package_logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s"))
        handler._filer_gate = True  # type: ignore[attr-defined]
        package_logger.addHandler(handler)
        package_logger.propagate = False
    package_logger.setLevel(level)


class _ProbeAccessFilter(logging.Filter):
    """Drop kubelet probe requests from uvicorn's access log.

    Two probes every ~10s per replica is ~17k lines a day of noise that buries the
    requests worth reading. GATE_ACCESS_LOG_PROBES=1 keeps them.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            path = str(args[2]).split("?", 1)[0]
            if path in _PROBE_PATHS:
                return False
        return True


def _quiet_probe_access_log() -> None:
    """Attach (or detach) the probe filter according to GATE_ACCESS_LOG_PROBES.

    Idempotent in both directions so the env var is the single source of truth.
    """
    access = logging.getLogger("uvicorn.access")
    attached = [f for f in access.filters if isinstance(f, _ProbeAccessFilter)]
    keep_probes = os.environ.get("GATE_ACCESS_LOG_PROBES", "").strip().lower() in ("1", "true", "yes")
    if keep_probes:
        for existing in attached:
            access.removeFilter(existing)
        return
    if not attached:
        access.addFilter(_ProbeAccessFilter())


def _log_startup(settings: Settings, authenticator: Authenticator) -> None:
    """One banner at boot: what is configured, and every reason it cannot serve."""
    oidc_identity.warn_if_misconfigured("filer-gate")
    oidc_sso.warn_if_misconfigured("filer-gate")
    warnings = authenticator.warnings()
    if warnings:
        banner = "=" * 78
        logger.error(
            "%s\nfiler-gate STARTUP WARNING — this deployment is not fully configured:\n%s\n%s",
            banner,
            "\n".join(f"  - {line}" for line in warnings),
            banner,
        )
    # The single line an operator reads when a deployment is locked out: WHICH
    # sources were found and how many groups are allowed.  Hosts/counts only —
    # never a key, a secret, a token or a group name.
    issuer = oidc_identity.oidc_status().get("issuer")
    issuer_host = urlsplit(issuer).hostname if isinstance(issuer, str) and issuer else "none"
    logger.info(
        "filer-gate config: auth_mode=%s admin_key=%s oidc_enabled=%s oidc_issuer_host=%s "
        "oidc_login=%s oidc_admin_groups=%d groups_claim_env=%s branding=%s upstream_host=%s "
        "identity_policy=%s",
        settings.auth_mode,
        _admin_key_source(settings, authenticator),
        oidc_identity.oidc_enabled(),
        issuer_host,
        oidc_sso.sso_enabled(),
        len(settings.oidc_admin_groups),
        settings.oidc_groups_claim_env,
        settings.branding_enabled,
        urlsplit(settings.upstream_url).hostname or "unknown",
        settings.identity_policy_file or "none",
    )


def create_app(
    settings: Settings | None = None,
    *,
    upstream_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    authenticator: Authenticator | None = None,
) -> Starlette:
    """Build the ASGI app.

    Args:
        settings: configuration; defaults to :meth:`Settings.from_env` (which
            raises when ``UPSTREAM_URL`` is missing — a required knob).
        upstream_client_factory: builds the httpx client used for BOTH the
            proxy and the readiness probe.  Tests inject
            ``lambda: httpx.AsyncClient(transport=httpx.ASGITransport(app=fake_filer))``
            so a real Starlette app plays the filer — no monkeypatching, no
            network.
        authenticator: injectable for tests; defaults to
            :class:`filer_gate.auth.Authenticator`.
    """
    _configure_logging()
    settings = settings or Settings.from_env()
    authenticator = authenticator or Authenticator(settings)
    _log_startup(settings, authenticator)
    _warn_cookie_name_once(settings)

    clients: dict[str, httpx.AsyncClient] = {}
    client_lock = threading.Lock()

    def client_factory() -> httpx.AsyncClient:
        existing = clients.get("client")
        if existing is not None:
            return existing
        with client_lock:
            existing = clients.get("client")
            if existing is None:
                existing = upstream_client_factory() if upstream_client_factory else _default_client(settings)
                clients["client"] = existing
        return existing

    @asynccontextmanager
    async def lifespan(app: Starlette):
        # uvicorn has configured logging by the time the lifespan runs, so the
        # access-log filter cannot be discarded by its dictConfig.
        _quiet_probe_access_log()
        yield
        client = clients.pop("client", None)
        if client is not None:
            await client.aclose()

    proxy = ProxyApp(settings, client_factory=client_factory)
    logout = _make_logout(settings)
    routes = [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/readyz", _make_readyz(settings, client_factory, authenticator), methods=["GET"]),
        Route("/__gate/status", _make_status(settings), methods=["GET"]),
        Route("/__gate/login", _make_key_login(settings, authenticator), methods=["GET", "POST"]),
        Route("/oauth/login", _make_oauth_login(authenticator), methods=["GET"]),
        Route("/oauth/oidc/callback", _make_oauth_callback(authenticator), methods=["GET"]),
        Route("/oauth/logout", logout, methods=["GET"]),
        Route("/__gate/logout", logout, methods=["GET"]),
        # The catch-all: an ASGI instance (not a function) so Starlette routes
        # EVERY method to it — the filer UI uses GET/POST/PUT/DELETE and more.
        Route("/{path:path}", proxy),
    ]
    app = Starlette(
        routes=routes,
        middleware=[
            # Order matters: Starlette applies the FIRST entry outermost, so
            # authentication runs first and the policy layer sees its decision.
            Middleware(AuthMiddleware, authenticator=authenticator),
            Middleware(AccessMiddleware, settings=settings, authenticator=authenticator),
        ],
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.authenticator = authenticator
    return app


def main() -> None:
    """``python -m filer_gate.app`` — local run helper (the image uses uvicorn directly)."""
    import uvicorn

    uvicorn.run(
        "filer_gate.app:create_app",
        factory=True,
        host=os.environ.get("GATE_HOST", "0.0.0.0"),
        port=int(os.environ.get("GATE_PORT", "8080")),
    )


if __name__ == "__main__":  # pragma: no cover
    main()
