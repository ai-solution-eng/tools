"""Shared API-key middleware for the MCP fleet (the K8S-MCP pattern, extracted).

NOT an auth server — a pure-ASGI middleware class each server wraps its own
app with. No extra deployment, no network hop, no central point of failure;
keys stay in each server's own Kubernetes Secret and are re-read PER REQUEST,
so a Secret rotation reaches a running pod without a restart.

One-address wiring (fleet decision, 2026-09):

* ``MCP_API_KEYS`` is the UNIVERSAL env var — every fleet server accepts it.
* Per-server names (``K8S_MCP_API_KEY``, ``APPLYGATE_API_KEYS``,
  ``WORKBENCH_API_KEYS``, ...) keep working: the key sets are UNIONED, all
  comparisons constant-time (``hmac.compare_digest``). Comma-separated keys
  within one var are the rotation mechanism — append the new key, move
  clients over, drop the old one, zero downtime.
* No keys configured → auth is OPEN (local development mode); call
  ``warn_if_open`` in ``main()`` to scream about it once at startup. Whether
  that is acceptable per server is a CHART decision: mandatory servers wire
  the env from an operator-created Secret unconditionally (the pod fails
  loud with CreateContainerConfigError until the Secret exists); optional
  servers wire it only when the chart values point at one.
* That OPEN default is the FLEET contract and is deliberately NOT changed
  here.  A server that classifies itself MANDATORY-auth fails closed PER
  SERVER instead: construct ``ApiKeyAuthMiddleware(..., require_keys=True)``
  (or export ``MCP_REQUIRE_API_KEYS=1``) and call
  ``enforce_required_keys`` before serving, so a missing key means 503 on
  every protected path plus a non-zero exit instead of local development
  mode.  Consumers that do nothing keep today's behaviour byte-for-byte.

Scope per server (fleet decision, 2026-09):

* MANDATORY auth: k8s-mcp, applygate, logsearch, workbench (execution or
  cluster-mutation surfaces).
* OPTIONAL auth: RAG-MCP, SQLhandler, searxng (read/search surfaces fronted
  by the gateway).

Caller attribution (Wave 6, Item A1 — attribution-never-authorization):

* ``capture_caller`` resolves WHO is calling for the audit trail: the
  matched key's sha256 FINGERPRINT (never the key), the ASGI client
  host:port, an optional per-request registry name (``<SERVER>_CLIENTS``),
  and — only when the direct peer is on the trusted-CIDR list — the peer's
  own ``X-MCP-Caller`` claim as ``via``. A trusted peer is infrastructure
  (the gateway); an untrusted peer's header is IGNORED, not honored —
  fail-closed. Attribution never unlocks anything anywhere: it names the
  caller for audit, it is not a credential.
* ``CALLER_CONTEXT`` / ``current_caller`` are the request-scoped slot the
  capture middleware sets and the audit writer reads.

Forwarded-token trust (AEGIS-LLM-007 fix, 2026-12):

* ``X-Auth-Request-Access-Token`` (the oauth2-proxy forwarded OIDC access
  token) is collected as a candidate credential only when the DIRECT peer is
  inside ``MCP_CALLER_TRUSTED_CIDRS`` — the same fail-closed rule
  ``X-MCP-Caller`` attribution already uses.  A client that reaches the pod
  without going through the proxy can therefore no longer present its own
  token in that header and be treated as an SSO caller.
* ``MCP_TRUST_FORWARDED_TOKEN`` overrides the verdict per deployment:
  ``trusted``/unset (default) = trusted-CIDR peers only, ``any`` = the
  pre-fix unconditional behaviour (one loud warning at runtime), ``none`` =
  ignore the header entirely.  An unknown value is treated as ``trusted``
  and warned about once — a typo must never widen trust.

This module is hardlinked into the fleet by pcai_utils machinery; keep it
dependency-free (stdlib only) and import-agnostic (no relative imports, no
sibling-module imports) so every consumer can import it from wherever its
tree places it.

SYNC NOTE (2026-12): this copy carries the AEGIS wave's additive changes
(MCP_REQUIRE_API_KEYS opt-in fail-closed auth; forwarded-token trust gated
on MCP_CALLER_TRUSTED_CIDRS). The pcai_utils canonical copy has NOT been
re-synced yet - promote this copy through the shared-file tooling rather
than overwriting it from the canonical, or the fleet loses both fixes.
"""

import hashlib
import hmac
import ipaddress
import os
import sys
import threading
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mcp.server.transport_security import TransportSecuritySettings  # lazy at runtime

UNIVERSAL_API_KEYS_ENV = "MCP_API_KEYS"

UNAUTHORIZED_BODY = b'{"error": "unauthorized: missing or invalid API key"}'

DEFAULT_PUBLIC_PATHS = ("/health", "/healthz")

DEFAULT_TRUSTED_CIDRS_ENV = "MCP_CALLER_TRUSTED_CIDRS"

#: Per-server opt-in to fail-CLOSED auth: when truthy, "no keys configured" is
#: a misconfiguration (503 on every protected path, and enforce_required_keys
#: refuses to start) instead of the documented local-development OPEN mode.
#: UNSET keeps the fleet contract (OPEN) so no existing consumer changes.
REQUIRE_API_KEYS_ENV = "MCP_REQUIRE_API_KEYS"

#: Trust policy for the auth-proxy forwarded access token
#: (``X-Auth-Request-Access-Token``): unset/``trusted`` = only a direct peer in
#: ``MCP_CALLER_TRUSTED_CIDRS`` may present it (fail-closed), ``any`` = the
#: pre-2026-12 unconditional behaviour (loud one-time warning), ``none`` =
#: ignore the header entirely.
FORWARDED_TOKEN_TRUST_ENV = "MCP_TRUST_FORWARDED_TOKEN"  # secret-scan:allow (env-var NAME, not a credential)

#: 503 body for "mandatory keys are on but nothing configured a key" - a
#: MISCONFIGURATION (a Secret that was never mounted), not a credential error,
#: so it is a 503 and not the fleet 401.
MISCONFIGURED_BODY = (
    b'{"error": "server misconfigured: MCP_REQUIRE_API_KEYS is on but no API keys '
    b'are configured; mount the key Secret (MCP_API_KEYS / MCP_API_KEYS_FILE)"}'
)

#: Maximum accepted length of an ``X-MCP-Caller`` value before sanitization
#: (the cap is applied to the RAW header so a 1 MiB header cannot reach the
#: sanitization step at all).
CALLER_HEADER_MAX_LENGTH = 256

#: Sanitized ``via`` values are capped again AFTER CR/LF stripping — audit
#: JSON must stay one physical line no matter what a peer sends.
CALLER_VIA_MAX_LENGTH = 200


#: Suffix of the env var that names the FILE carrying the same keys as the
#: var it derives from (MCP_API_KEYS -> MCP_API_KEYS_FILE). The chart mounts
#: the key Secret as a directory and points this at one key file; that file is
#: the only key channel kubelet can refresh inside a running pod, and it WINS
#: over the env value whenever the file EXISTS (see configured_keys) — even
#: when it reads ZERO keys: an existing-but-empty file is an
#: authoritative-empty key set (P1-15, audit 2026-11-20), never a reason to
#: fall back to the process-start env snapshot.
KEY_FILE_SUFFIX = "_FILE"

#: path -> (st_mtime_ns, st_size, keys) for the last SUCCESSFUL read — the
#: per-request call re-stats and re-reads only when the stamp moved.
_KEY_FILE_CACHE: dict[str, tuple[int, int, tuple[str, ...]]] = {}

#: Paths whose read failure was already reported (log once per path).
_KEY_FILE_WARNED: set[str] = set()

#: Guards both dicts — request handlers run on many threads.
_KEY_FILE_LOCK = threading.Lock()


#: One-shot warnings already emitted (keyed by what they are about, bounded).
_WARNED: set[str] = set()

#: Guards _WARNED (request handlers run on many threads).
_WARN_LOCK = threading.Lock()

_TRUTHY = ("1", "true", "yes", "on")


def _env_flag(name: str) -> bool:
    """Truthy env var (1/true/yes/on). Unset, empty or anything else is False."""
    return (os.environ.get(name) or "").strip().lower() in _TRUTHY


def _warn_once(key: str, *lines: str) -> None:
    """Print a diagnostic line set to stderr at most once per process.

    Every caller passes its own stable key, so a per-request call site costs a
    lock and a set lookup instead of a log line per request.
    """
    with _WARN_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    for line in lines:
        print(line, file=sys.stderr, flush=True)


def _split_keys(raw: str) -> list[str]:
    """One keys source -> stripped, non-empty keys in order (duplicates
    dropped). Splits on commas AND newlines: a mounted Secret key file is
    newline-separated (often newline-terminated), an env var comma-separated."""
    keys: list[str] = []
    for chunk in raw.replace("\n", ",").split(","):
        chunk = chunk.strip()
        if chunk and chunk not in keys:
            keys.append(chunk)
    return keys


def _file_keys_failure(path: str, exc: BaseException) -> "tuple[str, ...] | None":
    """A failed read is never fatal: keep the last GOOD keys for the path and
    warn once, so a bad mount cannot take authentication down; with nothing
    cached return None — the caller's signal to fall back to the env
    value.
    """
    with _KEY_FILE_LOCK:
        cached = _KEY_FILE_CACHE.get(path)
        first = path not in _KEY_FILE_WARNED
        if first:
            _KEY_FILE_WARNED.add(path)
    if first:
        print(
            f"[mcp_auth] WARNING: cannot read key file {path!r} ({exc}) — keeping "
            f"{len(cached[2]) if cached else 0} previously cached key(s)"
            + ("" if cached else "; falling back to the env value"),
            file=sys.stderr,
            flush=True,
        )
    return cached[2] if cached else None  # None = fall back to env (P1-15)


def _file_keys(path: str) -> "tuple[str, ...] | None":
    """Keys from the file at the given path, cached on (st_mtime_ns, st_size).

    Per-request cost is ONE stat while the file is unchanged; the read happens
    only when the stamp moved — exactly what a rotated Secret looks like under
    a mounted volume. A GONE file (FileNotFoundError) is not a failure: it
    returns no keys so the caller falls back to env, and drops the cached
    entry so a re-created file is re-read. Any other failure never raises
    either: see _file_keys_failure.

    P1-15 (audit 2026-11-20): the return is tri-state — a tuple of keys when
    the file EXISTS and reads (authoritative, even when EMPTY: zero keys is
    the operator's revocation verdict), or None when there are NO
    authoritative file keys and the caller must fall back to the env value
    (a gone file, or a failed read with nothing previously cached).
    """
    try:
        st = os.stat(path)
    except FileNotFoundError:
        with _KEY_FILE_LOCK:
            _KEY_FILE_CACHE.pop(path, None)  # removed: no last-good to keep
        return None
    except OSError as exc:
        return _file_keys_failure(path, exc)
    with _KEY_FILE_LOCK:
        cached = _KEY_FILE_CACHE.get(path)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
    try:
        with open(path, "rb") as fh:
            stamp = os.fstat(fh.fileno())  # stamp the content we actually read
            keys = tuple(_split_keys(fh.read().decode("utf-8")))
    except (OSError, UnicodeDecodeError) as exc:
        return _file_keys_failure(path, exc)
    with _KEY_FILE_LOCK:
        _KEY_FILE_CACHE[path] = (stamp.st_mtime_ns, stamp.st_size, keys)
    return keys


def _file_channel_authoritative_empty(env_names: Iterable[str]) -> bool:
    """True when any configured *_FILE channel's file EXISTS and reads ZERO
    keys — the authoritative-empty state of P1-15 (audit 2026-11-20): the
    file wins over the env snapshot, so "no keys" there is the operator's
    revocation verdict, NOT the "no keys configured" dev-mode state.  A GONE
    or failed read is never this state — the documented env-fallback /
    last-good-keys semantics apply to those.
    """
    for name in env_names:
        path = (os.environ.get(name + KEY_FILE_SUFFIX) or "").strip()
        if not path:
            continue
        keys = _file_keys(path)
        if keys is not None and not keys:
            return True
    return False


def configured_keys(env_names: Iterable[str] = ("MCP_API_KEYS",)) -> list[str]:
    """Union of the API keys configured for the given env names (order kept,
    duplicates dropped).

    Each name X resolves to ONE source, in this order:

    * the file named by X + "_FILE", when that var is set and the file
      EXISTS — THE LIVE SOURCE OF TRUTH, even when it reads ZERO keys
      (P1-15, audit 2026-11-20): kubelet refreshes a mounted Secret in
      place, so an added key is accepted, a REMOVED key stops working on the
      next request, and emptying the file revokes EVERY key in it — with no
      pod restart;
    * otherwise the value of X (comma-separated) — the bootstrap/fallback
      for local dev, a chart without the mount, the window before the file
      exists, and a file that VANISHED (the documented gone-file fallback).

    The file is never UNIONED with the env value: os.environ does NOT change
    when a Kubernetes Secret is rotated (it is a snapshot taken at process
    start), so a key deleted from the Secret would keep authenticating from
    that snapshot until the pod restarted — the revocation hole this
    precedence closes. Sets from DIFFERENT env names are still unioned. File
    reads are cached per path on (st_mtime_ns, st_size), so a per-request call
    costs one stat and no read until the file moves. A missing, unreadable or
    corrupt file never raises: a gone file falls back to env, any other
    failure keeps the last good keys for that path (logged once) and falls
    back to env only when nothing was ever cached.
    """
    keys: list[str] = []
    for name in env_names:
        file_path = (os.environ.get(name + KEY_FILE_SUFFIX) or "").strip()
        # P1-15: only a MISSING (or failed-with-nothing-cached) file falls
        # back to the env snapshot; a file that exists and reads — even to
        # zero keys — is authoritative (the env value is a process-start
        # copy a rotation can never revoke through).
        from_file = _file_keys(file_path) if file_path else None
        source = from_file if from_file is not None else _split_keys(os.environ.get(name, ""))
        for k in source:
            if k and k not in keys:
                keys.append(k)
    return keys


def require_keys_enabled(require_keys: bool | None = None) -> bool:
    """Whether "no keys configured" is a MISCONFIGURATION instead of dev mode.

    ``require_keys`` (the middleware constructor argument) wins when it is an
    explicit bool; ``None`` defers to ``MCP_REQUIRE_API_KEYS``.  The shared
    default is OFF on purpose - the fleet contract above is "no keys => OPEN"
    - so only a server that classifies itself MANDATORY-auth turns this on, by
    passing ``require_keys=True`` (see also enforce_required_keys).
    """
    if require_keys is not None:
        return bool(require_keys)
    return _env_flag(REQUIRE_API_KEYS_ENV)


def enforce_required_keys(
    server_label: str,
    env_names: Iterable[str] = ("MCP_API_KEYS",),
    require_keys: bool | None = None,
) -> None:
    """Refuse to start when mandatory keys are on and NO key is configured.

    Call this from a server's HTTP entry point BEFORE serving (both the CLI
    ``main()`` and the uvicorn ``--factory``): with require-keys on, an empty
    key set is a missing Secret mount, not local development mode, and a pod
    that starts anyway would serve every tool OPEN.  Raises ``SystemExit(2)``
    with ONE line naming the variables to set.

    An existing-but-empty key FILE is NOT this state: that is an operator's
    revocation (P1-15), which the request path answers with 401 - so emptying
    a key file cannot crash-loop the pod.
    """
    if not require_keys_enabled(require_keys):
        return
    if configured_keys(env_names) or _file_channel_authoritative_empty(env_names):
        return
    names = ", ".join(env_names)
    print(
        f"[mcp_auth] ERROR: {server_label} refuses to start: {REQUIRE_API_KEYS_ENV} is on "
        f"but none of [{names}] is set (is the API-key Secret mounted?). "
        "Configure the Secret, or unset MCP_REQUIRE_API_KEYS for local development.",
        file=sys.stderr,
        flush=True,
    )
    raise SystemExit(2)


def _report_require_keys_misconfiguration(env_names: Iterable[str]) -> None:
    """Say ONCE why protected requests are being 503'd (no key material in it)."""
    names = ", ".join(env_names)
    _warn_once(
        "require-keys:" + names,
        "=" * 72,
        f"[mcp_auth] ERROR: {REQUIRE_API_KEYS_ENV} is on but none of [{names}] is set -",
        "refusing every protected request with 503 instead of serving OPEN.",
        "Mount the API-key Secret, or unset MCP_REQUIRE_API_KEYS for local development.",
        "=" * 72,
    )


def presented_keys(
    scope: MutableMapping[str, Any],
    trusted_cidrs_env: str = DEFAULT_TRUSTED_CIDRS_ENV,
) -> list[str]:
    """Candidate keys from raw ASGI headers (names must already be lowercase).

    Accepts ``Authorization: Bearer <key>`` and ``X-API-Key: <key>``; both are
    collected so clients can use whichever header their MCP client exposes.

    D21: also accepts ``X-Auth-Request-Access-Token`` — the auth-proxy
    (oauth2-proxy) forwarded OIDC access token.  The header is an ENVELOPE,
    not a trust grant: whatever arrives in it is still fully verified
    (RS256 signature, iss/aud/exp) by the OIDC resolver before it can
    resolve any identity, so spoofing it gains nothing.  An optional
    ``Bearer `` prefix is tolerated (some proxies set it).

    AEGIS-LLM-007 (2026-12): spoofing it only "gains nothing" for a caller
    that actually TRAVERSES the proxy.  A client that can reach the pod
    directly could supply its own token, so the header is collected only
    when the direct peer is inside ``trusted_cidrs_env`` (default
    ``MCP_CALLER_TRUSTED_CIDRS``), fail-closed when that is unset — the same
    rule ``X-MCP-Caller`` attribution uses.  ``MCP_TRUST_FORWARDED_TOKEN`` is
    the per-deployment override resolved by :func:`_forwarded_token_allowed`
    (``any`` restores the old unconditional behaviour with a loud warning;
    ``none`` ignores the header entirely).
    """
    candidates: list[str] = []
    forwarded: bool | None = None
    for name, value in scope.get("headers", []):
        lowered = name.lower()
        if lowered == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                candidates.append(token.strip())
        elif lowered == b"x-api-key":
            candidates.append(value.decode("latin-1").strip())
        elif lowered == b"x-auth-request-access-token":
            if forwarded is None:
                forwarded = _forwarded_token_allowed(scope, trusted_cidrs_env)
            if not forwarded:
                continue  # untrusted peer: the header is not a credential here
            token = value.decode("latin-1").strip()
            if token[:7].lower() == "bearer ":
                token = token[7:].strip()
            if token:
                candidates.append(token)
    return candidates


def presented_keys_with_source(
    scope: MutableMapping[str, Any],
    trusted_cidrs_env: str = DEFAULT_TRUSTED_CIDRS_ENV,
) -> list[tuple[str, str]]:
    """``[(key, header_name), …]`` — the :func:`presented_keys` candidates
    paired with the lowercased header that presented each one.

    The pairing drives the D19 delegation precedence in
    ``clients_registry.resolve_presented``: a key presented via
    ``X-API-Key`` outranks a co-forwarded ``Authorization: Bearer`` token
    (a gateway's own platform/admin token), so per-key delegation to a
    registry identity is possible at all.  Only ``Bearer`` Authorization
    headers count; Basic/Negotiate are ignored.

    D21: ``X-Auth-Request-Access-Token`` candidates carry the source label
    ``"forwarded"`` — NOT ``"x-api-key"`` — so a proxy-forwarded JWT can
    never outrank an explicit delegated ``X-API-Key`` (D19 unchanged); with
    no ``X-API-Key`` candidate present it resolves through the normal
    fall-through (that is exactly the browser SSO case).  The forwarded
    candidate is subject to the SAME trusted-peer gate as
    :func:`presented_keys` (AEGIS-LLM-007): from an untrusted direct peer
    the header is ignored, so it cannot select a registry identity either.
    """
    pairs: list[tuple[str, str]] = []
    forwarded: bool | None = None
    for name, value in scope.get("headers", []):
        lowered = name.lower()
        if lowered == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                pairs.append((token.strip(), "authorization"))
        elif lowered == b"x-api-key":
            token = value.decode("latin-1").strip()
            if token:
                pairs.append((token, "x-api-key"))
        elif lowered == b"x-auth-request-access-token":
            if forwarded is None:
                forwarded = _forwarded_token_allowed(scope, trusted_cidrs_env)
            if not forwarded:
                continue  # untrusted peer: never a credential source
            token = value.decode("latin-1").strip()
            if token[:7].lower() == "bearer ":
                token = token[7:].strip()
            if token:
                pairs.append((token, "forwarded"))
    return pairs


@dataclass(frozen=True)
class Caller:
    """Resolved identity of one request's caller — audit-grade, non-secret.

    ``key_fp`` is ``sha256:<12 hex>`` of the MATCHED configured key (or None
    when anonymous/unmatched — never a would-be intruder's fingerprint);
    ``client`` is the ASGI client host:port when known.

    ``name`` is the per-request registry name (``<SERVER>_CLIENTS`` ->
    ``name:key``) for the matched key — the human/service identity an
    operator assigned. ``via`` is the caller-claim relayed by a TRUSTED
    proxy peer in ``X-MCP-Caller`` (e.g. ``<subject>@gateway``) — None for
    every direct/untrusted caller. ``via`` is metadata about WHO a trusted
    intermediary says is on the other end; it is never consulted for any
    authorization decision (attribution-never-authorization).

    ``as_dict`` includes ``name``/``via`` ONLY when set, so audit lines for
    deployments that do not configure the registry (or relay nothing)
    serialize BYTE-IDENTICAL to the pre-attribution 2-key shape
    ``{"key_fp": ..., "client": ...}`` — every existing reader keeps working.
    """

    key_fp: str | None
    client: str | None
    name: str | None = None
    via: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key_fp": self.key_fp, "client": self.client}
        if self.name:
            out["name"] = self.name
        if self.via:
            out["via"] = self.via
        return out


#: The request-scoped caller slot — set by each server's outermost capture
#: middleware per request; read by the audit writer (``current_caller``).
CALLER_CONTEXT: ContextVar[Caller | None] = ContextVar("mcp_caller", default=None)


def current_caller() -> Caller | None:
    """The caller captured for the CURRENT request (None outside one)."""
    return CALLER_CONTEXT.get()


def _client_str(scope: MutableMapping[str, Any]) -> str | None:
    client = scope.get("client")
    return f"{client[0]}:{client[1]}" if client else None


def _sanitize_via(raw: str) -> str | None:
    """Make a caller-claim safe for single-line JSONL audit: strip CR/LF and
    control characters (header injection / log-forgery), then cap the
    length. An empty result sanitizes to None."""
    cleaned = "".join(ch for ch in raw if ch.isprintable() and ch not in "\r\n")
    cleaned = cleaned.strip()
    return cleaned[:CALLER_VIA_MAX_LENGTH] or None


def _trusted_peer(scope: MutableMapping[str, Any], trusted_cidrs_env: str) -> bool:
    """True only when the DIRECT peer address falls inside one of the
    trusted CIDRs. An unset/empty env is fail-CLOSED: no peer is trusted,
    so ``via`` is never honored (CIDRs are a deployment-tuned trust claim —
    behind an Istio sidecar scope["client"] is the sidecar, so tune the list
    per deployment; the default posture ignores the header everywhere)."""
    raw = (os.environ.get(trusted_cidrs_env) or "").strip()
    if not raw:
        return False
    client = scope.get("client")
    if not client or not client[0]:
        return False
    try:
        peer = ipaddress.ip_address(client[0])
    except ValueError:
        return False
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            if peer in ipaddress.ip_network(chunk, strict=False):
                return True
        except ValueError:
            continue  # a malformed CIDR in operator config is skipped, never trusted
    return False


def _forwarded_token_allowed(
    scope: MutableMapping[str, Any],
    trusted_cidrs_env: str = DEFAULT_TRUSTED_CIDRS_ENV,
) -> bool:
    """Whether THIS request may present ``X-Auth-Request-Access-Token``.

    AEGIS-LLM-007: the header is a credential envelope, so it may only arrive
    THROUGH the auth proxy.  The direct peer must therefore be inside
    ``trusted_cidrs_env`` (fail-closed: unset/empty CIDRs trust nobody),
    unless the operator explicitly opts out with MCP_TRUST_FORWARDED_TOKEN.

    * ``trusted`` / unset -> trusted-CIDR peers only (the safe default);
    * ``any``            -> pre-fix unconditional behaviour + a loud warning;
    * ``none``           -> ignore the header entirely;
    * anything else      -> treated as ``trusted`` (a typo must not widen
      trust) + a warning.
    """
    raw = (os.environ.get(FORWARDED_TOKEN_TRUST_ENV) or "").strip().lower()
    if raw in ("none", "never", "off", "0", "false", "no"):
        return False
    if raw in ("any", "always", "all", *_TRUTHY):
        _warn_once(
            "forwarded-token:any",
            "=" * 72,
            f"[mcp_auth] WARNING: {FORWARDED_TOKEN_TRUST_ENV}=any - the forwarded token header "
            "(X-Auth-Request-Access-Token) is honoured from ANY peer. A client that can reach "
            "this server directly, bypassing the auth proxy, can present it; set "
            "MCP_CALLER_TRUSTED_CIDRS instead and drop this override.",
            "=" * 72,
        )
        return True
    if raw and raw not in ("trusted", "cidrs", "cidr"):
        _warn_once(
            "forwarded-token:unknown:" + raw,
            f"[mcp_auth] WARNING: unknown {FORWARDED_TOKEN_TRUST_ENV}={raw!r} - treating it as "
            "'trusted': the forwarded token is only honoured from MCP_CALLER_TRUSTED_CIDRS "
            "(use trusted / any / none).",
        )
    return _trusted_peer(scope, trusted_cidrs_env)


def _key_fingerprint(key: str) -> str:
    """sha256 of the MATCHED configured key, first 12 hex chars — the fleet
    caller-fingerprint convention (defined here so every consumer hashes
    IDENTICALLY; the raw key never enters the result)."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _registry_names(clients_env: str | None) -> dict[str, str]:
    """Parse ``<clients_env>`` (``name:key;name:key;...``) into {key: name},
    re-read PER REQUEST. That reaches a running pod only through the mounted
    *FILE* channel: os.environ is fixed at process start, so an env-only
    registry (or key set) changes only when the pod is replaced. Malformed
    entries are refused loudly and skipped — the registry can never widen
    authentication (it only NAMES keys that configured_keys already matched;
    an unparseable registry degrades attribution to fp-only, never auth)."""
    names: dict[str, str] = {}
    if not clients_env:
        return names
    raw = (os.environ.get(clients_env) or "").strip()
    if not raw:
        return names
    for chunk in raw.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split(":")
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            import sys

            print(
                f"[mcp_auth] WARNING: invalid client entry {chunk!r} in {clients_env} "
                "(expected name:key) — entry skipped (registry only NAMES callers, "
                "it never authenticates them)",
                file=sys.stderr,
                flush=True,
            )
            continue
        name, key = parts[0].strip(), parts[1].strip()
        if key not in names:
            names[key] = name
    return names


def capture_caller(
    scope: MutableMapping[str, Any],
    env_names: Iterable[str] = ("MCP_API_KEYS",),
    clients_env: str | None = None,
    trusted_cidrs_env: str = DEFAULT_TRUSTED_CIDRS_ENV,
) -> Caller:
    """Resolve WHO is calling — the one resolver servers' capture middlewares
    call. Same inputs the auth middleware sees; attribution only, never a
    gate (keep capture OUT of ApiKeyAuthMiddleware.__call__: the middleware
    short-circuits non-protected paths, which would silently change
    console-path audit shapes; each server keeps its thin outermost wrapper).

    - ``key_fp``: constant-time match of the presented keys against
      ``configured_keys(env_names)`` -> ``sha256:<12 hex>`` of the MATCHED
      configured key. Unmatched/anonymous callers get None (never a
      would-be intruder's fingerprint).
    - ``client``: ASGI client host:port when known.
    - ``name``: registry name from ``clients_env`` (``name:key;...``) for the
      matched key — only when ``clients_env`` is configured AND the key is
      registered. ``hmac.compare_digest`` semantics over the registry keys.
    - ``via``: the peer's ``X-MCP-Caller`` claim, sanitized (CR/LF stripped,
      ≤200 chars), ONLY when the direct peer IP is inside
      ``trusted_cidrs_env`` (default ``MCP_CALLER_TRUSTED_CIDRS``). Empty or
      unset CIDRs ⇒ ``via`` is ALWAYS None — fail-closed. http scopes only.

    The same ``trusted_cidrs_env`` gates the auth-proxy forwarded token when
    the presented candidates are collected (AEGIS-LLM-007), so attribution and
    credential trust cannot disagree about who a trusted peer is.
    """
    if scope.get("type") != "http":
        return Caller(key_fp=None, client=_client_str(scope))
    matched: str | None = None
    keys = configured_keys(env_names)
    if keys:
        for candidate in presented_keys(scope, trusted_cidrs_env):
            for valid in keys:
                if hmac.compare_digest(candidate.encode("utf-8"), valid.encode("utf-8")):
                    matched = valid
                    break
            if matched:
                break
    key_fp = ("sha256:" + _key_fingerprint(matched)) if matched else None
    name = None
    if matched and clients_env:
        registry = _registry_names(clients_env)
        for reg_key, reg_name in registry.items():
            if hmac.compare_digest(matched.encode("utf-8"), reg_key.encode("utf-8")):
                name = reg_name
                break
    via = None
    if _trusted_peer(scope, trusted_cidrs_env):
        for hname, hvalue in scope.get("headers", []):
            if hname.lower() == b"x-mcp-caller":
                via = _sanitize_via(hvalue.decode("latin-1")[:CALLER_HEADER_MAX_LENGTH])
                break
    return Caller(key_fp=key_fp, client=_client_str(scope), name=name, via=via)


async def _send_unauthorized(send: Callable[[MutableMapping[str, Any]], Awaitable[None]]) -> None:
    """The 401 response every protected-path refusal sends (one definition,
    so the P1-15 deny branch and the no-key-matched branch stay identical)."""
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(UNAUTHORIZED_BODY)).encode("ascii")),
        (b"www-authenticate", b"Bearer"),
    ]
    await send({"type": "http.response.start", "status": 401, "headers": headers})
    await send({"type": "http.response.body", "body": UNAUTHORIZED_BODY})


async def _send_misconfigured(send: Callable[[MutableMapping[str, Any]], Awaitable[None]]) -> None:
    """The 503 a protected path gets while REQUIRED keys are missing.

    503, not 401: no credential the client can supply fixes a deployment
    whose key Secret was never mounted, and a 401 would send clients hunting
    for a bad key. The body names the misconfiguration (it carries nothing
    secret — there is no key to leak).
    """
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(MISCONFIGURED_BODY)).encode("ascii")),
    ]
    await send({"type": "http.response.start", "status": 503, "headers": headers})
    await send({"type": "http.response.body", "body": MISCONFIGURED_BODY})


class ApiKeyAuthMiddleware:
    """Pure-ASGI middleware enforcing an API key on the protected paths.

    Parameters
    ----------
    app:
        The ASGI app to wrap (usually the server's assembled Starlette app —
        wrapping in the builder, not in ``main()``, so every consumer of the
        builder gets the authenticated app).
    env_names:
        Env vars holding comma-separated valid keys. ALWAYS include
        ``UNIVERSAL_API_KEYS_ENV`` first; per-server names are aliases.
    protected:
        Optional ``callable(path) -> bool`` naming the paths that REQUIRE a
        key. When given it wins over ``public_paths`` (use it for
        allowlist-style servers like applygate, where ONLY /mcp is
        protected and everything else is public).
    public_paths:
        Paths that never require a key (default: the k8s probes). Used when
        ``protected`` is not given (denylist-style servers like workbench:
        everything except the probes is protected).
    require_keys:
        ``True`` = fail closed when NO key is configured: every protected
        request gets 503 (see :func:`_send_misconfigured`) and
        :func:`enforce_required_keys` refuses to start, instead of the
        documented OPEN local-development mode. ``False`` = force OPEN.
        ``None`` (default) = read ``MCP_REQUIRE_API_KEYS``, whose unset
        default is ``False`` so the FLEET behaviour is unchanged.
    """

    def __init__(
        self,
        app: Any,
        env_names: Iterable[str] = ("MCP_API_KEYS",),
        protected: Callable[[str], bool] | None = None,
        public_paths: Iterable[str] | None = None,
        require_keys: bool | None = None,
    ) -> None:
        self.app = app
        self._env_names = tuple(env_names) or (UNIVERSAL_API_KEYS_ENV,)
        self._protected = protected
        self._public = frozenset(public_paths if public_paths is not None else DEFAULT_PUBLIC_PATHS)
        self._require_keys = require_keys

    @property
    def routes(self) -> Any:
        """Pass-through so callers/tests can introspect the wrapped app."""
        return self.app.routes

    def _needs_auth(self, path: str) -> bool:
        if self._protected is not None:
            return self._protected(path)
        return path not in self._public

    async def __call__(
        self,
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[MutableMapping[str, Any]]],
        send: Callable[[MutableMapping[str, Any]], Awaitable[None]],
    ) -> None:
        if scope["type"] != "http" or not self._needs_auth(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        keys = configured_keys(self._env_names)
        if not keys:
            if _file_channel_authoritative_empty(self._env_names):
                # P1-15 (audit 2026-11-20): a key file that EXISTS and reads
                # ZERO keys is an authoritative revocation, not "auth
                # disabled" — without this branch the configured_keys fix
                # alone would turn emptying the file into an OPEN server.
                # Checked BEFORE require-keys so a deliberate revocation stays
                # a 401 (and cannot crash-loop a pod) instead of becoming 503.
                await _send_unauthorized(send)
                return
            if require_keys_enabled(self._require_keys):
                # MANDATORY-auth server with no key configured at all: a
                # missing Secret mount. Fail CLOSED (503) — never serve OPEN.
                _report_require_keys_misconfiguration(self._env_names)
                await _send_misconfigured(send)
                return
            await self.app(scope, receive, send)  # auth disabled (dev mode)
            return
        for candidate in presented_keys(scope):
            for valid in keys:
                if hmac.compare_digest(candidate.encode("utf-8"), valid.encode("utf-8")):
                    await self.app(scope, receive, send)
                    return
        await _send_unauthorized(send)


def warn_if_open(server_label: str, env_names: Iterable[str] = ("MCP_API_KEYS",)) -> bool:
    """Loud one-time startup warning when no keys are configured.

    Returns True when auth is OPEN — call it in the server's HTTP-mode
    ``main()`` only (stdio dev use never needed auth).  A MANDATORY-auth
    server should use :func:`enforce_required_keys` (with ``require_keys=True``)
    as well: a warning is the right signal for the fleet default, but a
    mandatory surface must refuse to start rather than serve OPEN.
    """
    if configured_keys(env_names):
        return False
    names = ", ".join(env_names)
    line = "=" * 72
    print(line)
    print(f"WARNING: none of [{names}] is set — {server_label}'s HTTP endpoints are OPEN")
    print("(local development mode). Configure keys from a Secret before any")
    print("shared or gateway-exposed deployment.")
    print(line)
    return True


# ---------------------------------------------------------------------------
# Transport security (DNS-rebinding Host allowlist) — the K8S-MCP fleet
# reference semantics, extracted 2026-10 so every streamable-HTTP server
# shares one implementation instead of five hand-rolled
# `TransportSecuritySettings(enable_dns_rebinding_protection=False)` lines.
# ---------------------------------------------------------------------------

HOSTNAME_ENV = "MCP_HOSTNAME"  # pinned public FQDN clients use to reach us

EXTRA_ALLOWED_HOSTS_ENV = "MCP_EXTRA_ALLOWED_HOSTS"  # in-cluster svc-DNS Host allowlist additions


def parse_extra_allowed_hosts(raw: str) -> list[str]:
    """Parse ``MCP_EXTRA_ALLOWED_HOSTS`` into Host-header allowlist additions.

    Comma-separated entries for in-cluster callers that address the server by
    its service DNS name instead of the public FQDN (e.g.
    ``http://<name>-service.<ns>.svc.cluster.local:9090/mcp``). The SDK's
    transport security matches entries verbatim, or the ``host:*`` form to
    accept any port. Order kept, surrounding whitespace and empties dropped,
    duplicates deduplicated.
    """
    hosts: list[str] = []
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if entry and entry not in hosts:
            hosts.append(entry)
    return hosts


def transport_security_from_env() -> "TransportSecuritySettings | None":
    """TransportSecuritySettings for the streamable-HTTP MCP app, or None.

    K8S-MCP's fleet-reference semantics:

    * With NEITHER ``MCP_HOSTNAME`` nor ``MCP_EXTRA_ALLOWED_HOSTS`` set
      (local dev), returns None — the SDK's implicit loopback-only
      protection applies untouched.
    * With either set, protection is explicitly ON and the Host allowlist
      is: the pinned public FQDN (when set) + the extra in-cluster hosts +
      loopback. ``allowed_origins`` stays the https-only browser form of
      the pinned FQDN (in-cluster callers send no Origin header).

    CHART CONTRACT: a server adopting this helper must wire both env vars
    from its chart (``mcpHostname`` / ``extraAllowedHosts`` values) in the
    SAME change, or in-cluster service-DNS callers start getting 421s.

    Lazy SDK import on purpose — this module stays stdlib-only at import
    time (see the module docstring); every consumer is an MCP server and
    already has the SDK.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    mcp_hostname = os.environ.get(HOSTNAME_ENV, "").strip()
    extra_hosts = parse_extra_allowed_hosts(os.environ.get(EXTRA_ALLOWED_HOSTS_ENV, ""))
    if not mcp_hostname and not extra_hosts:
        return None
    allowed_hosts = ([mcp_hostname] if mcp_hostname else []) + extra_hosts
    allowed_hosts += ["localhost:*", "127.0.0.1:*"]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=([f"https://{mcp_hostname}"] if mcp_hostname else []),
    )
