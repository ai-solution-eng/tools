"""Browser SSO — the OIDC authorization-code flow (fleet decision D22, 2026-10).

Mirrors the Open WebUI deployment's SSO shape (``configure_oidc.sh`` +
``security.oidc`` chart wiring in the frameworks repo): the app is an OIDC
CLIENT.  ``GET /oauth/login`` redirects the browser to the realm's
authorization endpoint; ``GET /oauth/oidc/callback`` exchanges the code for
tokens (form POST to the token endpoint), verifies the access token with the
EXACT D21 machinery (RS256/JWKS, iss/aud/exp — no new trust), and sets an
HttpOnly cookie carrying the access token.  The auth middleware then treats
that cookie as ONE MORE presented credential — the lowest-priority envelope —
so SSO sessions flow through the identical fail-closed registry resolution
(same identity as the user's minted key, same zero-dataset default, never
admin).

Env-var prefix: the canonical names are app-agnostic (``OIDC_SSO_*``).
A deployment may prefix them with ``PCAI_OIDC_ENV_PREFIX`` (read at import
time — the SAME switch ``oidc_identity`` honours), so
``PCAI_OIDC_ENV_PREFIX=SQLHANDLER`` gives ``SQLHANDLER_OIDC_SSO_*`` and
``SQLHANDLER_OIDC_ISSUER``.  The pre-rename ``RAG_OIDC_SSO_*`` names are
still read as a deprecated alias (one warning per name).

Design notes:

* **Stateless across replicas**: the CSRF ``state`` rides a short-lived
  HttpOnly cookie (no server-side session store), and the session itself is
  the token cookie — any pod can serve any request (the streamable-http
  house rule).
* **In-cluster provider**: like OWUI, the chart points the OIDC discovery
  URL at the in-cluster Keycloak service (plain HTTP) — the external https
  issuer URL is CLAIM-COMPARED only, never fetched, so the platform-CA TLS
  gap cannot break sign-in.
* **Discovery, minimally**: the authorization/token endpoints come from the
  provider's ``.well-known/openid-configuration`` document (cached with a
  TTL, negative-cached on failure); explicit env overrides win when an IdP
  is not Keycloak-shaped.
* **Outbound URL guard** (SSRF hardening, audit 2026-12-10): every URL the
  SERVER fetches (discovery, token exchange) passes a fail-closed scheme
  guard (https, or plain http only to loopback / RFC 1918 / fc00::/7 /
  in-cluster name suffixes — link-local 169.254/16 refused) and, when
  ``{PREFIX}OIDC_URL_HOST_ALLOWLIST`` is set, a host allowlist check
  (set-but-blank refuses every fetch).  A violation is a refused fetch
  (inert SSO), never a dialed URL, and redirects are never followed.  The
  browser-facing authorization URL is never fetched by this process and is
  not guarded.
* **No token material in logs or pages**: the cookie is HttpOnly (page JS
  never sees it), errors are reason-coded, and the whoami endpoint reports
  identity/datasets only.
* **Inert by default**: without ``{PREFIX}_OIDC_SSO_ENABLED`` + client secret +
  the D21 issuer (``{PREFIX}_OIDC_ISSUER``), every route 404s and no cookie is
  ever accepted — the deployment is byte-identical to pre-D22.

Canonical copy: pcai_utils/oidc_sso.py — this tree is a delivery copy.
The 2026-12 AEGIS hardening in this file is LOCAL and not yet promoted:
promote upstream, then relink (the hardlink is currently detached, so this
file is no longer byte-identical to the canonical copy).  stdlib-only; it
never logs token material.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)


# The only pcai_utils siblings this module may import by name: a fixed
# internal list, NOT env/user input.  A name outside it raises ImportError
# (fail closed) before any import is attempted — every call site in this
# module passes a literal from this list (non-literal-import hardening,
# audit 2026-12-10).  "oidc_sso" is this module itself: importing it back
# is idempotent (the same sys.modules entry) and the fleet's own test file
# does exactly that.
_SIBLING_ALLOWLIST = frozenset({"oidc_identity", "oidc_sso"})


def _sibling(mod_name: str):
    """Import a pcai_utils sibling module from wherever THIS file was imported.

    The hardlink mesh plants this file at ``<consumer>/src/<pkg>/utils/``; in
    the RAG-native checkout it lives at ``src/multimodal_rag/utils/``; in
    pcai_utils itself there is no package at all.  Resolve against
    ``__package__`` first (both packaged cases), then fall back to a bare
    import from this file's own directory.

    Only names in :data:`_SIBLING_ALLOWLIST` are importable: anything else
    raises ImportError (fail closed) before any import is attempted — the
    module name is a fixed internal constant in every call site, never
    env/user input (non-literal-import hardening, audit 2026-12-10).
    """
    import importlib as _importlib
    import sys as _sys
    from pathlib import Path as _Path

    if mod_name not in _SIBLING_ALLOWLIST:
        raise ImportError(f"refusing to import {mod_name!r}: not an allowed pcai_utils sibling")
    if __package__:
        try:
            return _importlib.import_module(f"{__package__}.{mod_name}")
        except ImportError:
            pass
    here = str(_Path(__file__).resolve().parent)
    if here not in _sys.path:
        _sys.path.insert(0, here)
    return _importlib.import_module(mod_name)


# Env-var prefix — the SAME import-time switch as oidc_identity.  EMPTY by
# default: the names are app-agnostic (OIDC_SSO_ENABLED, ...), and the
# pre-rename RAG_OIDC_SSO_* names stay readable as a deprecated alias (see
# _env_str) so an old chart keeps working.  An app that wants its own
# namespace sets PCAI_OIDC_ENV_PREFIX (SQLHANDLER gives
# SQLHANDLER_OIDC_SSO_* and SQLHANDLER_OIDC_ISSUER).
_ENV_PREFIX = os.environ.get("PCAI_OIDC_ENV_PREFIX", "").strip().upper()
if _ENV_PREFIX:
    _ENV_PREFIX += "_"


def _env_name(suffix: str) -> str:
    """Canonical env-var name: OIDC_X, or PREFIX_OIDC_X when a prefix is set."""
    return f"{_ENV_PREFIX}{suffix}"


ENABLED_ENV = _env_name("OIDC_SSO_ENABLED")
CLIENT_ID_ENV = _env_name("OIDC_SSO_CLIENT_ID")
CLIENT_SECRET_ENV = _env_name("OIDC_SSO_CLIENT_SECRET")  # env-var NAME (not a credential) #secret-scan:allow
REDIRECT_URI_ENV = _env_name("OIDC_SSO_REDIRECT_URI")
PROVIDER_URL_ENV = _env_name("OIDC_SSO_PROVIDER_URL")
AUTHZ_ENDPOINT_ENV = _env_name("OIDC_SSO_AUTHORIZATION_ENDPOINT")
TOKEN_ENDPOINT_ENV = _env_name("OIDC_SSO_TOKEN_ENDPOINT")  # env-var NAME (not a credential) #secret-scan:allow
SCOPES_ENV = _env_name("OIDC_SSO_SCOPES")
COOKIE_NAME_ENV = _env_name("OIDC_SSO_COOKIE_NAME")
COOKIE_MAX_AGE_ENV = _env_name("OIDC_SSO_COOKIE_MAX_AGE")
COOKIE_SECURE_ENV = _env_name("OIDC_SSO_COOKIE_SECURE")
FETCH_TIMEOUT_ENV = _env_name("OIDC_SSO_FETCH_TIMEOUT_SECONDS")
# The D21 resolver's issuer name (oidc_identity owns the variable; this is
# the discovery default's read of it, kept in sync by the same prefix).
ISSUER_ENV = _env_name("OIDC_ISSUER")
# Optional host allowlist for the discovery/token fetches (SSRF hardening,
# audit 2026-12-10): comma-separated full hostnames or dot-prefixed
# suffixes; see assert_fetch_url_allowed.
URL_HOST_ALLOWLIST_ENV = _env_name("OIDC_URL_HOST_ALLOWLIST")

DEFAULT_CLIENT_ID = "ua"
DEFAULT_SCOPES = "openid profile email"
DEFAULT_COOKIE_NAME = "pcai-sso"
DEFAULT_COOKIE_MAX_AGE = 43200  # 12 h — capped by the token's own exp anyway
STATE_COOKIE_SUFFIX = "-state"
STATE_MAX_AGE = 600  # 10 min to complete the round trip

_TRUE = ("1", "true", "yes")

# Well-known discovery cache (per URL): stamp → endpoints, plus a negative
# cache so a down IdP is not hammered per request (the D21 JWKS pattern).
_discovery_lock = threading.Lock()
_discovery_cache: dict[str, tuple[float, dict]] = {}
_discovery_negative: dict[str, float] = {}
_DISCOVERY_TTL = 3600.0
_DISCOVERY_NEGATIVE_TTL = 60.0
_DISCOVERY_MAX_BYTES = 1_048_576

# ---------------------------------------------------------------------------
# PKCE S256 (P2-3, audit 2026-11-20): the authorization-code flow carried no
# Proof Key for Code Exchange, so an authorization code intercepted in flight
# (referrer, log, browser history on a shared machine) could be exchanged by
# anyone — the client secret is a public-client-grade credential here.
# OAuth 2.1 requires PKCE for EVERY code flow.  The verifier is bound to
# the login attempt (see pkce_verifier below for the derivation and why it
# cannot ride the state cookie or the authorization URL), and is consumed
# exactly once at the callback.
# ---------------------------------------------------------------------------


def new_code_verifier() -> str:
    """A fresh random PKCE code_verifier: 43-char base64url of 32 random
    bytes — RFC 7636 §4.1 unreserved characters, within the 43..128
    length rule.  (The RAG flow itself derives the verifier per attempt
    with pkce_verifier — see there for why.)"""
    import secrets

    return secrets.token_urlsafe(32)


def pkce_verifier(state: str) -> str:
    """The PKCE verifier BOUND to one login attempt's CSRF state (P2-3).

    Design constraint: the login response's Set-Cookie shape (ONE cookie,
    value state|target) is pinned by the 2026-11-10 P1-3 remediation and
    its regression tests, so the verifier can neither ride the state
    cookie as an extra segment nor a second cookie — and it must NEVER
    ride the authorization URL (the state's own redirect is exactly the
    channel a code-interception attacker sees, so a verifier there would
    defeat PKCE).

    The verifier is therefore DERIVED per attempt: HMAC-SHA256 over the
    attempt's single-use state, keyed by the confidential client secret,
    base64url (43 chars).  It is high-entropy (RFC 7636's requirement),
    it is not derivable from anything an interceptor of the code + state
    redirect holds, and it needs no server-side store — the module stays
    stateless across replicas.

    Accepted residual (2026-12-10 audit, AEGIS-LLM-001): the derivation is
    reproducible by anyone who ALREADY holds the client secret — verifier
    compromise is client-secret compromise, and the secret must be
    protected anyway (it is shared across replicas).  A fresh random
    per-attempt verifier would need server-side state the fleet's
    stateless design does not have; the derivation is deliberately
    unchanged.
    """
    import hmac as _hmac

    key = _env_str(CLIENT_SECRET_ENV).encode("utf-8")
    digest = _hmac.new(key, ("pkce:" + state).encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def pkce_challenge(state: str) -> str:
    """The S256 code_challenge for the attempt bound to *state*."""
    return code_challenge(pkce_verifier(state))


def append_pkce_challenge(url: str, state: str) -> str:
    """Append the S256 code_challenge parameters to an authorization URL
    (P2-3).  Applied BY THE CALLER — not inside build_authorization_url —
    so a deployment (or test) that stubs the URL builder keeps working."""
    if not url or not state:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}code_challenge={pkce_challenge(state)}&code_challenge_method=S256"


def code_challenge(verifier: str) -> str:
    """The RFC 7636 S256 code_challenge for *verifier* (BASE64URL-ENCODE of
    SHA256(ASCII(verifier)), no padding)."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


# Pre-rename env namespace: READ-ONLY aliases, never written or advertised.
_LEGACY_PREFIX = "RAG_"
_legacy_warned: set[str] = set()
_legacy_lock = threading.Lock()


def _warn_legacy(name: str) -> None:
    """One-shot deprecation notice per legacy env name (never per request)."""
    with _legacy_lock:
        if name in _legacy_warned:
            return
        _legacy_warned.add(name)
    logger.warning(
        "OIDC env %s is deprecated — use %s (the fleet-wide name); the RAG_ alias is transitional",
        name,
        name[len(_LEGACY_PREFIX) :],
    )


def _env_str(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if not _ENV_PREFIX:
        legacy = _LEGACY_PREFIX + name
        value = os.environ.get(legacy, "").strip()
        if value:
            _warn_legacy(legacy)
            return value
    return ""


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name)
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _flag_set() -> bool:
    return _env_str(ENABLED_ENV).lower() in _TRUE


def client_id() -> str:
    return _env_str(CLIENT_ID_ENV) or DEFAULT_CLIENT_ID


def scopes() -> str:
    return _env_str(SCOPES_ENV) or DEFAULT_SCOPES


def cookie_name() -> str:
    return _env_str(COOKIE_NAME_ENV) or DEFAULT_COOKIE_NAME


def state_cookie_name() -> str:
    return cookie_name() + STATE_COOKIE_SUFFIX


# One-shot record of the Secure-flag opt-out warning (never per request;
# the same set idiom as _legacy_warned above).
_cookie_secure_warned: set[str] = set()
_cookie_secure_warn_lock = threading.Lock()


def cookie_secure() -> bool:
    """The SSO cookie's Secure flag: ON by default.

    The ``{PREFIX}OIDC_SSO_COOKIE_SECURE`` opt-out exists for plain-HTTP
    local development only.  When it is in effect the bearer-token cookie
    rides cleartext HTTP, so the module warns ONCE per process (accepted
    residual, audit 2026-12-10) instead of failing closed — a local
    dev deployment must keep working.
    """
    secure = _env_str(COOKIE_SECURE_ENV).lower() not in ("0", "false", "no")
    if not secure:
        with _cookie_secure_warn_lock:
            first = "cookie-secure-opt-out" not in _cookie_secure_warned
            _cookie_secure_warned.add("cookie-secure-opt-out")
        if first:
            logger.warning(
                "%s disabled the Secure flag on the SSO cookie — the bearer-token cookie "
                "will be sent over plain HTTP and can be captured on the network; "
                "reserve this opt-out for local development",
                COOKIE_SECURE_ENV,
            )
    return secure


def cookie_max_age() -> int:
    raw = _env_str(COOKIE_MAX_AGE_ENV)
    try:
        val = int(raw) if raw else DEFAULT_COOKIE_MAX_AGE
    except ValueError:
        return DEFAULT_COOKIE_MAX_AGE
    return val if val > 0 else DEFAULT_COOKIE_MAX_AGE


def redirect_uri() -> str:
    return _env_str(REDIRECT_URI_ENV)


def sso_enabled() -> bool:
    """True when the SSO flow is fully configured and usable.

    Requires: the flag, a client secret, a redirect URI, AND the D21 OIDC
    resolver (issuer) — the callback verifies the token with that machinery,
    so SSO without it is meaningless.  Read per request; a config change
    needs no restart.
    """
    if not _flag_set():
        return False
    oidc_identity = _sibling("oidc_identity")

    return bool(_env_str(CLIENT_SECRET_ENV)) and bool(redirect_uri()) and oidc_identity.oidc_enabled()


def warn_if_misconfigured(server_label: str) -> bool:
    """Loud one-shot startup warning: the flag is set but SSO is unusable.

    Returns True when ``OIDC_SSO_ENABLED`` is set without the rest of
    the configuration (mirrors ``oidc_identity.warn_if_misconfigured``).
    """
    if not _flag_set() or sso_enabled():
        return False
    oidc_identity = _sibling("oidc_identity")

    missing = []
    if not _env_str(CLIENT_SECRET_ENV):
        missing.append(CLIENT_SECRET_ENV)
    if not redirect_uri():
        missing.append(REDIRECT_URI_ENV)
    if not oidc_identity.oidc_enabled():
        missing.append(f"{ISSUER_ENV} (the D21 resolver verifies the tokens)")
    line = "=" * 72
    print(line)
    print(f"WARNING: {ENABLED_ENV} is set but SSO is INERT — missing: {', '.join(missing)}")
    print(f"  {server_label} will NOT serve /oauth/* and no SSO cookie is accepted.")
    print("  Complete the values (see README § Browser SSO) or clear the flag.")
    print(line)
    return True


# ---------------------------------------------------------------------------
# Provider endpoints (well-known discovery, cached)
# ---------------------------------------------------------------------------


def _provider_url() -> str:
    explicit = _env_str(PROVIDER_URL_ENV)
    if explicit:
        return explicit

    issuer = _env_str(ISSUER_ENV)
    return f"{issuer.rstrip('/')}/.well-known/openid-configuration" if issuer else ""


def _fetch_discovery(url: str, timeout: float) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "multimodal-rag"})
    with _urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read(_DISCOVERY_MAX_BYTES).decode("utf-8"))
    if not isinstance(payload, dict):
        raise TypeError("discovery document is not a JSON object")
    if not payload.get("authorization_endpoint") or not payload.get("token_endpoint"):
        raise ValueError("discovery document lacks the authorization/token endpoints")
    return payload


# ---------------------------------------------------------------------------
# Ambient-proxy isolation (D22 hotfix, 2026-10): PCAI pods routinely inherit
# HTTP_PROXY/HTTPS_PROXY (the platform sets them fleet-wide — the DSH pod's
# env proves it), and urllib honours them for http:// URLs — routing
# IN-CLUSTER IdP calls through the corporate proxy, which times out (the
# observed "code exchange failed (URLError: <urlopen error timed out>)"
# loop).  Fix: for private/loopback targets, bypass proxies entirely via a
# no-proxy opener.  Public hosts keep the default behavior (their proxy may
# be REQUIRED for egress).
def _is_private_target(host: str) -> bool:
    import ipaddress
    import socket

    host = (host or "").strip().lower()
    if not host:
        return False
    if host == "localhost" or host.endswith((".svc", ".svc.cluster.local", ".local")):
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if addr.is_private or addr.is_loopback:
            return True
    return False


#: The EXACT address ranges plain http may reach (outbound-guard only — the
#: D22 proxy-isolation check above keeps its broader ipaddress semantics on
#: purpose): loopback + RFC 1918 + IPv6 ULA.  Deliberately EXCLUDES
#: link-local (169.254.0.0/16 — the cloud metadata address), CGNAT
#: (100.64.0.0/10) and 0.0.0.0/8, which ipaddress.is_private also accepts
#: (cross-validation, 2026-12-10).
_HTTP_ALLOWED_NETS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")


def _http_allowed_target(host: str) -> bool:
    """Whether plain http to *host* is acceptable for the OUTBOUND GUARD.

    Narrower than :func:`_is_private_target` on purpose (see
    :data:`_HTTP_ALLOWED_NETS`): the guard must never hand a fetch to a
    link-local/CGNAT/0.0.0.0/8 address, even though the proxy-isolation
    decision may treat those as private.
    """
    import ipaddress
    import socket

    host = (host or "").strip().lower()
    if not host:
        return False
    if host == "localhost" or host.endswith((".svc", ".svc.cluster.local", ".local")):
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    nets = tuple(ipaddress.ip_network(net) for net in _HTTP_ALLOWED_NETS)
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if addr.is_loopback or any(addr in net for net in nets):
            return True
    return False


def _no_redirect_handler():
    """A urllib opener handler that refuses EVERY redirect (cross-validation,
    2026-12-10): the guard validates only the FIRST URL, and urllib would
    follow a 30x to whatever host the IdP names — dialing public or
    link-local targets the guard just refused.  JWKS/discovery/token never
    need a redirect, so one is always a misdirection; raising ValueError
    keeps the refusal in the module's existing fail-closed error paths.
    """
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise ValueError(f"OIDC URL rejected: HTTP {code} redirect is never followed")

    return _NoRedirect()


#: One-shot record of the set-but-blank allowlist warning (never per request;
#: the same set idiom as _legacy_warned).
_blank_allowlist_warned: set[str] = set()
_blank_allowlist_warn_lock = threading.Lock()


def _warn_blank_allowlist_once() -> None:
    with _blank_allowlist_warn_lock:
        first = "blank-allowlist" not in _blank_allowlist_warned
        _blank_allowlist_warned.add("blank-allowlist")
    if first:
        logger.warning(
            "%s is SET but names no hosts — every OIDC fetch is refused until it is "
            "fixed (or cleared to re-enable the scheme-guard-only default)",
            URL_HOST_ALLOWLIST_ENV,
        )


# ---------------------------------------------------------------------------
# Outbound URL guard (SSRF hardening, audit 2026-12-10): the discovery and
# token URLs are env-derived, and urllib speaks file:// / ftp:// / gopher://
# in addition to http(s).  Every fetch in this module (discovery, token
# exchange) passes assert_fetch_url_allowed BEFORE any network work; a
# violation raises ValueError and the module's existing fail-closed error
# paths (the negative cache + warning in provider_config / exchange_code)
# turn it into inert SSO — never a fetched URL.
# ---------------------------------------------------------------------------


def _url_host_allowlist() -> list[str] | None:
    """The parsed ``OIDC_URL_HOST_ALLOWLIST``.

    None = unset (no host narrowing).  A list = set — possibly EMPTY, which
    is a misconfiguration: a set-but-blank value must refuse every fetch
    (fail closed), never silently mean "no allowlist".
    """
    raw = _env_str(URL_HOST_ALLOWLIST_ENV)
    if not raw:
        return None
    return [entry.strip().lower() for entry in raw.split(",") if entry.strip()]


def _host_matches_allowlist(host: str, allowlist: list[str]) -> bool:
    """True when *host* equals or is a subdomain of an allowlist entry.

    An entry is a full hostname (``idp.example.com`` matches itself and
    ``*.idp.example.com``) or a dot-prefixed suffix (``.corp.internal``).
    """
    host = (host or "").lower()
    for entry in allowlist:
        if entry.startswith("."):
            if host.endswith(entry):
                return True
        elif host == entry or host.endswith("." + entry):
            return True
    return False


def assert_fetch_url_allowed(url: str) -> None:
    """Fail-closed scheme + host guard for every outbound fetch in this
    module (SSRF hardening, audit 2026-12-10).  Raises ValueError on any
    violation — the caller's existing error path then fails closed.

    * scheme: ``https`` always; ``http`` ONLY for loopback, RFC 1918,
      IPv6 ULA (fc00::/7) or in-cluster name suffixes (localhost / .svc /
      .svc.cluster.local / .local — the D22 in-cluster IdP convention).
      Link-local (169.254.0.0/16, the cloud metadata address), CGNAT and
      0.0.0.0/8 are REFUSED although ipaddress.is_private accepts them.
      ``file://`` / ``ftp://`` / anything else is refused.
    * host: when ``{PREFIX}OIDC_URL_HOST_ALLOWLIST`` is set, the host must
      match one of its entries (a full hostname or a dot-prefixed suffix) —
      the allowlist NARROWS, it never relaxes the scheme rule.  Set-but-blank
      (e.g. ",,") is a misconfiguration: it REFUSES every fetch and warns
      once, instead of silently disabling the narrowing.
    * redirects are never followed (the fetch openers install
      :func:`_no_redirect_handler`), so the guard cannot be bypassed by a
      30x to a host this function never saw.
    """
    import urllib.parse

    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"OIDC URL rejected: scheme {scheme!r} (https only, or http to a private target)")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("OIDC URL rejected: URL carries no host")
    allowlist = _url_host_allowlist()
    if allowlist is not None:
        if not allowlist:
            _warn_blank_allowlist_once()
            raise ValueError(f"OIDC URL rejected: {URL_HOST_ALLOWLIST_ENV} is set but names no hosts")
        if not _host_matches_allowlist(host, allowlist):
            raise ValueError(f"OIDC URL rejected: host {host!r} not in {URL_HOST_ALLOWLIST_ENV}")
    if scheme == "http" and not _http_allowed_target(host):
        # wording kept aligned with gate/tests/test_oidc_url_guard.py (integrated
        # from the zone-C scratch suite): 'private/in-cluster only' here means
        # loopback / RFC 1918 / fc00::/7 / in-cluster name suffixes — see the
        # guard docstring above for the exact set.
        raise ValueError(f"OIDC URL rejected: host {host!r} not allowed for plain http (private/in-cluster only)")


def _urlopen(req, timeout: float):
    """urllib.urlopen with ambient-proxy isolation for private targets AND
    platform-CA trust for https (the D22 hotfix + the 2026-10 external-IdP
    option).

    Two layers:

    * **Private targets** (in-cluster .svc / RFC1918 / loopback): bypass any
      ambient proxy (a fleet-wide HTTP_PROXY must never carry in-cluster
      calls) and, for https, optionally trust ``REMOTE_CA_BUNDLE`` — the
      platform's private CA — via a dedicated SSL context (verified
      handshake, still verified: no verification relaxation).
    * **Public targets**: the default opener (ambient proxy allowed — egress
      may require it), same REMOTE_CA_BUNDLE trust when configured.

    Every opener installs the guard's no-redirect handler: a 30x would let
    the IdP dial any host the URL guard never saw, so redirects are refused
    (cross-validation, 2026-12-10).
    """
    assert_fetch_url_allowed(req.full_url)  # SSRF guard: scheme + optional host allowlist
    import ssl

    target = urllib.parse.urlparse(req.full_url).hostname or ""
    ca_bundle = _env_str("REMOTE_CA_BUNDLE")
    ssl_ctx = None
    if req.full_url.lower().startswith("https://") and ca_bundle and os.path.exists(ca_bundle):
        try:
            ssl_ctx = ssl.create_default_context(cafile=ca_bundle)
        except Exception:
            ssl_ctx = None
    if _is_private_target(target):
        handlers: list[urllib.request.BaseHandler] = [
            urllib.request.ProxyHandler({}),
            _no_redirect_handler(),
        ]
        if ssl_ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ssl_ctx))
        opener = urllib.request.build_opener(*handlers)
        return opener.open(req, timeout=timeout)
    if ssl_ctx is not None:
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl_ctx),
            _no_redirect_handler(),
        )
        return opener.open(req, timeout=timeout)
    return urllib.request.build_opener(_no_redirect_handler()).open(req, timeout=timeout)


#: One-shot record of the endpoints the pin rewrote (never per request).
_pinned_warned: set[str] = set()
_pinned_lock = threading.Lock()


def _origin_of(url: str) -> str:
    """``scheme://host[:port]`` of *url* — for log lines, never a secret."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme else ""


def _pin_to_provider_origin(endpoint: str, provider_url: str) -> str:
    """Point a SERVER-SIDE endpoint at the origin discovery was fetched from.

    The module's contract (see the design notes at the top of this file) is
    that the EXTERNAL issuer URL is claim-compared only and never fetched, so
    the platform-CA TLS gap cannot break sign-in.  A Keycloak started with
    ``--hostname=<external host>`` breaks that contract by itself: the
    well-known document served over the IN-CLUSTER URL still advertises the
    PUBLIC origin for every endpoint, so the gate would dial the ingress host
    from inside the pod — which is how the observed

        OIDC SSO code exchange failed (URLError: <urlopen error timed out>)

    loop happens (2026-12-01: the token POST never reached the ingress
    gateway at all; the browser-facing authorization URL was fine).

    So: when discovery came from a PRIVATE/in-cluster provider URL, the
    endpoints the SERVER calls are rewritten onto that URL's origin, path
    preserved.  The authorization endpoint is deliberately NOT rewritten — it
    is a browser redirect target and must stay on the public origin.  A public
    provider URL is left untouched (its advertised origin is the only way in).
    """
    if not endpoint or not provider_url:
        return endpoint
    provider = urllib.parse.urlsplit(provider_url)
    target = urllib.parse.urlsplit(endpoint)
    if not provider.hostname or not target.hostname:
        return endpoint
    if (target.scheme, target.netloc) == (provider.scheme, provider.netloc):
        return endpoint
    if not _is_private_target(provider.hostname):
        return endpoint
    pinned = urllib.parse.urlunsplit(target._replace(scheme=provider.scheme, netloc=provider.netloc))
    with _pinned_lock:
        first = pinned not in _pinned_warned
        _pinned_warned.add(pinned)
    if first:
        logger.info(
            "OIDC SSO: calling %s instead of the advertised %s (discovery came from the in-cluster "
            "provider URL, so the public origin is never dialed from the pod)",
            _origin_of(pinned),
            _origin_of(endpoint),
        )
    return pinned


def provider_config() -> tuple[str, str] | None:
    """``(authorization_endpoint, token_endpoint)`` — env overrides win, then
    the cached well-known document.  ``None`` = unavailable (fail closed).

    The token endpoint is what THIS PROCESS calls, so it is pinned to the
    discovery origin when that origin is in-cluster (see
    :func:`_pin_to_provider_origin`); an explicit
    ``{P}_OIDC_SSO_TOKEN_ENDPOINT`` always wins.

    Network/parse failures arm a short negative cache so a down IdP sees at
    most one attempt per window per replica.

    P1-17 (audit 2026-11-20): the network fetch runs OUTSIDE the lock — the
    lock guards the cache reads/writes only.  It used to be held ACROSS the
    fetch, so concurrent logins queued on a threading.Lock (serialising even
    worker threads, and freezing every async frame that touched this from
    the event loop) behind one slow IdP.
    """
    authz_env, token_env = _env_str(AUTHZ_ENDPOINT_ENV), _env_str(TOKEN_ENDPOINT_ENV)
    if authz_env and token_env:
        return authz_env, token_env
    url = _provider_url()
    if not url:
        return None
    now = time.time()
    with _discovery_lock:
        cached = _discovery_cache.get(url)
        if cached and (now - cached[0]) < _DISCOVERY_TTL:
            doc = cached[1]
            return (
                authz_env or str(doc["authorization_endpoint"]),
                token_env or _pin_to_provider_origin(str(doc["token_endpoint"]), url),
            )
        negative_until = _discovery_negative.get(url)
        if negative_until and now < negative_until:
            return None
    # P1-17: the fetch itself happens OUTSIDE _discovery_lock — concurrent
    # cold logins may each fetch (bounded by the threadpool, not serialised)
    # and the first writer wins the cache; a slow IdP can no longer queue
    # every other login behind a lock while the network call runs.
    try:
        doc = _fetch_discovery(url, _env_float(FETCH_TIMEOUT_ENV, 3.0))
    except Exception as exc:
        with _discovery_lock:
            _discovery_negative[url] = time.time() + _DISCOVERY_NEGATIVE_TTL
        logger.warning(
            "OIDC SSO discovery fetch failed (%s: %s) — /oauth/* briefly unavailable",
            type(exc).__name__,
            exc,
        )
        return None
    with _discovery_lock:
        _discovery_negative.pop(url, None)
        _discovery_cache[url] = (time.time(), doc)
    return (
        authz_env or str(doc["authorization_endpoint"]),
        token_env or _pin_to_provider_origin(str(doc["token_endpoint"]), url),
    )


# ---------------------------------------------------------------------------
# Flow helpers (URL building, code exchange, cookie attributes)
# ---------------------------------------------------------------------------


def build_authorization_url(state: str, code_verifier: str | None = None) -> str | None:
    """The realm authorization URL for one login attempt (None = inert).

    P2-3 (audit 2026-11-20): when code_verifier is provided the request
    carries the S256 code_challenge + code_challenge_method (RFC 7636) —
    OAuth 2.1 requires PKCE on every authorization-code flow.  The
    verifier itself NEVER appears in the URL; it is presented at the token
    exchange only.
    """
    cfg = provider_config()
    if not cfg:
        return None
    params: dict[str, str] = {
        "client_id": client_id(),
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": scopes(),
        "state": state,
    }
    if code_verifier:
        params["code_challenge"] = code_challenge(code_verifier)
        params["code_challenge_method"] = "S256"
    return f"{cfg[0]}?{urllib.parse.urlencode(params)}"


def exchange_code(code: str, code_verifier: str | None = None) -> dict | None:
    """Exchange one authorization code at the token endpoint (form POST).

    P2-3: code_verifier is the PKCE proof for the attempt that minted the
    code — sent verbatim per RFC 7636 section 4.6 (the IdP re-derives the
    S256 challenge).  With no verifier the exchange proceeds exactly as
    before (only possible for callers that never requested a challenge).

    Returns the parsed token response (access_token / expires_in /
    id_token) or None on ANY failure (fail closed).  The response is
    never logged.
    """
    cfg = provider_config()
    if not cfg or not code:
        return None
    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri(),
        "client_id": client_id(),
        "client_secret": _env_str(CLIENT_SECRET_ENV),
    }
    if code_verifier:
        form["code_verifier"] = code_verifier
    data = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        cfg[1],
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "multimodal-rag",
        },
        method="POST",
    )
    try:
        with _urlopen(req, timeout=_env_float(FETCH_TIMEOUT_ENV, 8.0)) as resp:
            payload = json.loads(resp.read(_DISCOVERY_MAX_BYTES).decode("utf-8"))
    except Exception as exc:
        logger.warning("OIDC SSO code exchange failed (%s: %s)", type(exc).__name__, exc)
        return None
    if not isinstance(payload, dict) or not payload.get("access_token"):
        logger.warning("OIDC SSO code exchange returned no access_token")
        return None
    return payload


def cookie_max_age_for(token: str) -> int:
    """The session cookie's max-age: the token's own remaining life, capped
    by the configured ceiling (a cookie outliving its token is useless)."""
    oidc_identity = _sibling("oidc_identity")

    cap = cookie_max_age()
    try:
        claims = oidc_identity.verify_and_decode(token)
    except Exception:
        return cap
    if not claims:
        return cap
    exp = claims.get("exp")
    if isinstance(exp, (int, float)):
        return max(60, min(cap, int(exp - time.time())))
    return cap


def new_state() -> str:
    import secrets

    return secrets.token_urlsafe(24)


def state_matches(cookie_state: str, query_state: str) -> bool:
    """Constant-time CSRF check: the callback's ``state`` must equal the one
    the login attempt planted.  Both empty → no match (fail closed)."""
    if not cookie_state or not query_state:
        return False
    import hmac

    return hmac.compare_digest(
        hashlib.sha256(cookie_state.encode()).hexdigest(),
        hashlib.sha256(query_state.encode()).hexdigest(),
    )


def safe_next_path(raw: str) -> str:
    """Only same-site absolute paths may be a post-login redirect target
    (an open redirect would launder the auth code).  Everything else → /."""
    if not raw or not raw.isprintable():
        return "/"
    if raw.startswith("/") and not raw.startswith("//") and "\\" not in raw:
        return raw
    return "/"
