"""Admin control-plane API: tenants, users, keys, budgets, endpoint pools, MCP registry.

ADMIN AUTH DESIGN
-----------------
Admin keys are operator-provisioned via a K8s Secret (the chart injects
``PCAI_LLM_admin_api_keys``); they are NEVER DB rows, so a database
compromise cannot escalate into admin access. Auth compares in HASH
space: the incoming bearer is SHA-256'd and checked against the SHA-256
set of the configured keys. Reasons:

- the same Secret mechanism / rotation convention as data-plane keys
  applies (hash-compare keeps the admin path identical in shape);
- comparing digests avoids accidentally logging or echoing a live
  plaintext admin key through exception messages or debug dumps;
- digest comparison over a fixed-size set sidesteps the timing-signal
  pitfalls of comparing variable-length secret strings directly.

Fail closed: an EMPTY ``admin_api_keys`` config disables the whole admin
surface with 503 (the applygate lesson — a missing secret must never
look like "allow all").
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import socket
import time
import uuid
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

import asyncpg
import httpx2
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config import settings
from ..core import agents as agents_mod
from ..core import (
    console_cache,
    costs,
    mcp_weights,
    model_fallbacks,
    registry,
    secretbox,
    teams,
    tool_pin,
    url_guard,
)
from ..core import guardrails as _guardrails_mod
from ..core import metrics as _metrics
from ..core.audit import audit_action, stable_actor_label
from ..core.budgets import (
    _COSTED_SQL,
    MAX_LIMIT_TOKENS,
    MAX_LIMIT_USD,
    _budget_token_expr,
    _budget_token_value,
    budget_status,
    budget_status_many,
    split_preset_budgets,
)
from ..core.cascade import invalidate_profile_order_cache
from ..core.guardrails import GUARDRAIL_ENGINES as _GUARDRAIL_ENGINES
from ..core.identity import (
    IDP_ADMIN_ASSERTED,
    VIA_ADMIN_CONSOLE,
    bind_key_subject,
    browser_identity_from_headers,
    normalize_subject,
)
from ..core.keys import generate_key, hash_key, invalidate_auth_cache, list_keys, revoke_key
from ..db import db
from ..mcpf.federation import (
    MCP_SERVER_CLASSES,
    load_live_profile_grants,
    preset_catalog_pairs,
    preset_pairs,
)
from ..routing.router import Endpoint, upstream_client
from ..routing.router import router as model_router

log = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])

# "admin" REMOVED (audit 2026-12-21 P3): no route ever required it (the
# scope gates only ever ask "proxy"/"mcp"), so a key carrying it gained zero
# authority — a misleading posture for reviewers. Historical rows that stored
# it stay inert; new/edited keys cannot carry it (the console never offered a
# admin checkbox anyway).
VALID_SCOPES = {"proxy", "mcp"}
VALID_PERIODS = {"day", "week", "month", "quarter", "year"}
MAX_LIST_LEN = 100  # reject absurd payloads early, before they hit the DB
# Bounded registration-time DNS lookup for the SSRF gate (see _check_url):
# a wedged resolver must not hang an admin request. A lookup that does not
# finish in time is a resolution FAILURE, which warns and skips the
# resolved-address check (nothing was SHOWN dangerous) rather than refusing.
_URL_RESOLVE_TIMEOUT_S = 5.0


# ---------------------------------------------------------------------------
# admin auth dependency
# ---------------------------------------------------------------------------


@lru_cache(maxsize=4)
def _admin_key_hashes_cached(raw: str) -> frozenset[str]:
    """Memoized parse of the comma-separated admin keys (keyed on the raw
    settings value, so a changed value re-derives instead of serving stale
    digests)."""
    return frozenset(hash_key(k.strip()) for k in raw.split(",") if k.strip())


@lru_cache(maxsize=4)
def _admin_group_set_cached(raw: str) -> frozenset[str]:
    """Memoized parse of the admin groups env (same keyed-on-raw-value contract)."""
    return frozenset(g.strip() for g in raw.split(",") if g.strip())


def _admin_key_hashes() -> frozenset[str]:
    """Parse the comma-separated operator-provisioned admin keys into a hash set."""
    return _admin_key_hashes_cached(settings.admin_api_keys)


def _admin_group_set() -> frozenset[str]:
    """The configured admin groups (comma-separated env) as a set."""
    return _admin_group_set_cached(settings.admin_groups)


def _browser_admin_identity(request: Request) -> list[str] | None:
    """The browser identity's groups when the request carries a TRUSTED
    browser identity (rung 1: PCAI_LLM_TRUST_PROXY_IDENTITY + identity
    headers present), else None. Pure helper for require_admin's second
    path; the group match itself happens at the call site."""
    from ..core.identity import settings_trust_proxy_identity

    if not settings_trust_proxy_identity():
        return None
    browser = browser_identity_from_headers(dict(request.headers))
    if browser is None:
        return None
    return browser[1]


async def require_admin(request: Request) -> None:
    """Dependency: 503 when the admin API is disabled, else hash-set bearer check.

    WHY hash-compare: admin keys arrive via K8s Secret as plaintext config;
    hashing the presented key and comparing against precomputed digests means
    plaintext never participates in a comparison path that could be timed or
    leaked, and mirrors the data-plane key storage convention exactly.

    Phase B — the SECOND path (review §1.5): a TRUSTED browser identity
    (PCAI_LLM_TRUST_PROXY_IDENTITY=true + the oauth2-proxy headers) whose
    X-Forwarded-Groups intersects PCAI_LLM_ADMIN_GROUPS also authenticates.
    DEFAULT OFF (empty admin_groups): the gate is then byte-for-byte
    today's bearer-only check. The group path rides the SAME deployment
    precondition as every browser-rung feature (enforcing proxy + Istio
    AuthorizationPolicy — the core/identity.py docstring), and the DIRECT
    CALLER PATH (bearer admin key) is untouched and still works first:
    a request carrying a valid bearer admin key never reaches the group
    check.
    """
    if not settings.admin_api_keys.strip():
        raise HTTPException(503, "admin API disabled")
    hashes = _admin_key_hashes()
    auth = request.headers.get("authorization", "")
    bearer_present = auth.lower().startswith("bearer ")
    bearer_key = auth[7:].strip() if bearer_present else ""
    bearer_valid = bearer_present and hash_key(bearer_key) in hashes
    # (a) a VALID bearer authenticates — today's path, untouched.
    if bearer_valid:
        # ADMIN-1: stash the winning credential once so the audit trail
        # attributes the mutation to THIS envelope (not to a co-forwarded
        # proxy Bearer or a bare browser claim).
        request.state.admin_actor = ("admin-key", stable_actor_label(bearer_key))
        return
    # (b) the SECOND envelope (audit W6 follow-up F4): X-API-Key, hash-
    # compared exactly like the Bearer, consulted whenever the bearer did
    # not already authenticate — ABSENT or INVALID. The replace-header SSO
    # chain (the proxy swaps its id_token in for the console's Bearer) is
    # exactly the posture ui/admin.html ships this envelope for: a caller
    # holding a VALID admin envelope is an admin, and there is no privilege
    # gained by accepting it.
    envelope = request.headers.get("x-api-key", "").strip()
    if envelope and hash_key(envelope) in hashes:
        request.state.admin_actor = ("admin-key", stable_actor_label(envelope))
        return
    # (c) a credential was presented and NEITHER envelope validated: hard
    # 401 with the same detail as today. THE INVARIANT: a bad credential is
    # a hard 401; it is never a downgrade to a weaker rung.
    if bearer_present or envelope:
        log.warning("admin auth failed: invalid admin key on %s", request.url.path)
        _metrics.admin_auth_failure("invalid-key")
        raise HTTPException(401, "invalid admin key")
    # (d) NO credential envelope was presented at all: the browser-identity
    # group path (when CONFIGURED — empty admin_groups = the path does not
    # exist, the request is the same missing-bearer 401 it has always been).
    # A present-but-invalid bearer, or an invalid X-API-Key, can never reach
    # this rung — group trust must not launder a rejected credential (and
    # header assertions are the proxy's to make, never the caller's).
    admin_groups = _admin_group_set()
    if admin_groups:
        groups = _browser_admin_identity(request)
        if groups is not None:
            if admin_groups.intersection(groups):
                request.state.admin_actor = ("proxy-identity", groups[0])
                return
            log.warning(
                "admin auth failed: browser identity groups %s not in admin_groups on %s",
                groups,
                request.url.path,
            )
            _metrics.admin_auth_failure("group-denied")
            raise HTTPException(403, "identity is not in an admin group")
    # no key material in the log — just the fact + path (brute-force
    # telemetry deferred to an in-process counter; this is the visible
    # minimum the audit asked for)
    log.warning("admin auth failed: missing bearer key on %s", request.url.path)
    _metrics.admin_auth_failure("missing-key")
    raise HTTPException(401, "missing admin bearer key")


def warn_short_admin_keys() -> None:
    """Startup telemetry (deferred-item minimum): flag configured admin keys
    shorter than 32 chars — a brute-force surface. Counts/lengths only,
    never key material; does NOT refuse boot (breaking change)."""
    keys = [k.strip() for k in settings.admin_api_keys.split(",") if k.strip()]
    short = [len(k) for k in keys if len(k) < 32]
    if short:
        log.warning(
            "%d configured admin key(s) are shorter than 32 chars (lengths: %s) "
            "— a brute-force surface; provision longer keys",
            len(short),
            short,
        )


AdminDep = Annotated[None, Depends(require_admin)]


# ---------------------------------------------------------------------------
# admin audit trail — actor/context resolution + the instrumented-write helper
# ---------------------------------------------------------------------------

# The admin-plane audit vocabulary (regenerated 2026-11-10 against the actual
# _audit(...) call sites in routes_admin.py + routes_enroll.py's admin_router,
# after the doc drifted from the emitted actions — 9 actions were undocumented:
# tenant.sso_default_profile.set, tenant.sso_users.bind, key.self_mint_eligibility,
# agent.upsert, agent.delete, profile.grants.propagate, distiller.config,
# routing.config, enroll.delete). tests/test_audit_20261110_admin.py asserts the
# doc stays a superset of the emitted literals. NOT listed here: the self-service
# vocabulary (mcp.creds.self, mcp.creds.self.delete, mcp.grants.self —
# routes_mcp_self.py, the /v1/self surface, never an admin actor).
AUDIT_ACTIONS_DOC = (
    "key.create key.patch key.revoke key.rotate key.self_mint_eligibility key.profile.apply "
    "budget.set costs.set costs.delete costs.defaults.set costs.defaults.delete "
    "model.upsert model.delete model.fallbacks.set "
    "model_group.create model_group.update model_group.delete "
    "mcp.server.upsert mcp.server.patch mcp.acl.set mcp.acl.server.set mcp.acl.copy "
    "mcp.creds.set mcp.creds.delete mcp.invoke tool_pin.clear "
    "profile.upsert profile.delete profile.limits.propagate profile.grants.propagate "
    "user.profile.set tenant.create tenant.sso_default_profile.set tenant.sso_users.bind "
    "user.create agent.upsert agent.delete "
    "guardrail.create guardrail.patch guardrail.delete guardrail.models.set offpeak.set "
    "distiller.config routing.config "
    "model.probe model.detect registry.refresh "
    "enroll.code.mint enroll.code.revoke enroll.redeem enroll.sso_mint enroll.delete enroll.envelope.patch "
    "team.key.create team.key.patch team.key.revoke team.key.rotate team.budget.set "
    "team.settings.set team.topup.request "
    "enroll.topup.approve enroll.topup.deny"
)


def _request_id_of(request: Request) -> str | None:
    """The request's correlation id, resolved the same chain app.py's error
    handlers use: request.state.request_id (set by middleware when present),
    else the raw X-Request-Id header, else None. There is deliberately no
    id INVENTION here — the trail records what actually correlated the
    request; absent one, the ts+actor+action columns carry the query."""
    rid = getattr(request.state, "request_id", None)
    if rid:
        return str(rid)
    return request.headers.get("x-request-id") or None


def _source_ip_of(request: Request) -> str | None:
    """Best-effort client address for the audit row, XFF-aware (the same
    first-entry convention routes_enroll._client_ip uses for the redeem
    throttle: behind Istio the mesh-observed client is the first XFF
    entry; direct/dev traffic falls back to the TCP peer)."""
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip() or None
    return request.client.host if request.client else None


def _actor_source_of(request: Request) -> str:
    """WHICH credential kind authenticated this admin request (the
    actor_source vocabulary, mirroring require_admin's three paths):
    'admin-key' for the Secret-configured bearer (or X-API-Key envelope),
    'proxy-identity' for the trusted browser-group path, 'token' reserved
    for the Phase B Keycloak rung (require_admin does not accept bare
    tokens today; the value is part of the contract so a future rung
    audits without a vocabulary change). Enrollment redemption audits with
    'enroll' at its call site, never here.

    Consumes the winning credential require_admin stashed on
    request.state (ADMIN-1: the X-API-Key envelope path and the co-forwarded
    proxy Bearer resolve correctly there); the header sniff is kept only as
    a fallback for requests that never went through require_admin."""
    stashed = getattr(request.state, "admin_actor", None)
    if stashed is not None:
        return stashed[0]
    if request.headers.get("authorization", "").lower().startswith("bearer "):
        return "admin-key"
    envelope = request.headers.get("x-api-key", "").strip()
    if envelope:
        # X-API-Key presented but require_admin never stashed (or its
        # hash check did not run): treat the envelope as the credential
        # kind rather than falling through to token.
        return "admin-key"
    if _browser_admin_identity(request) is not None:
        return "proxy-identity"
    return "token"


def _actor_subject_of(request: Request) -> str:
    """Stable actor identity for the audit row. Admin bearers are Secret
    material (no DB row): recorded as a short digest label via
    stable_actor_label — stable per key, never reversible, never the full
    hash. The proxy-identity path records the actual subject claim.

    Consumes the winning credential require_admin stashed on request.state
    (ADMIN-1); the header sniff is kept only as a fallback."""
    stashed = getattr(request.state, "admin_actor", None)
    if stashed is not None:
        return stashed[1]
    if request.headers.get("authorization", "").lower().startswith("bearer "):
        return stable_actor_label(request.headers.get("authorization", "")[7:].strip())
    envelope = request.headers.get("x-api-key", "").strip()
    if envelope:
        return stable_actor_label(envelope)
    browser = _browser_admin_identity(request)
    if browser is not None:
        return browser[0]
    return ""


async def _audit(
    request: Request,
    *,
    action: str,
    resource_type: str,
    resource_id: str,
    details: dict[str, Any] | None = None,
    actor_key_id: int | None = None,
    actor_source: str | None = None,
    actor_subject: str | None = None,
) -> None:
    """The one call every mutating admin route makes after its write
    commits. Best-effort (core.audit.audit_action): a failed audit row is
    logged loudly and NEVER fails the route — the mutation already
    succeeded; see the module docstring tradeoff.

    The actor's credential kind / subject / request id / source ip resolve
    HERE from the FastAPI request, so each route stays a one-liner.
    ``details`` is redacted at the single writer; passing raw payloads is
    safe (and intended — redaction-at-the-writer is the enforceable point).

    conn is deliberately OMITTED (audit_action's own ``audit.db`` seam):
    the trail must never be an operation-fake's concern — tests fake the
    operation seams, the trail rides its own.

    actor_source / actor_subject OVERRIDES (team-leader wave): a surface
    that authenticates with a NON-admin credential (the /team_leader router
    — its bearer is a team leader key, whose actor vocabulary is
    'team-leader' + the ENROLLMENT LABEL, never key material) calls this
    same writer and passes its actor explicitly. The defaults are exactly
    today's resolution, so every admin call site stays byte-identical.
    """
    await audit_action(
        None,
        actor_key_id=actor_key_id,
        actor_subject=actor_subject if actor_subject is not None else _actor_subject_of(request),
        actor_source=actor_source if actor_source is not None else _actor_source_of(request),
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        details=details,
        request_id=_request_id_of(request),
        source_ip=_source_ip_of(request),
    )


# ---------------------------------------------------------------------------
# request / response models
# ---------------------------------------------------------------------------


# THE NAME CHARSET (audit W6 FIX 7 — the admin twins of the teams zone's
# pattern). A key name is a DISPLAY value rendered by the console, the traces
# explorer and the CSV exports; the sinks escape (admin.html), so the STORED
# value is closed at the edge with the SAME rule TeamKeyMint/TeamKeyPatch and
# the public enroll door enforce — all three doors must agree. THIS module is
# the ONE definition: routes_team_leader imports it (its "from .routes_admin
# import ..." block already existed for _audit/BudgetSpec) and routes_enroll
# imports it too, so there is no second copy left to drift. (An earlier
# revision believed a cycle forbade the import and replicated the constant;
# that was wrong — routes_admin imports neither module — and the copy is gone.)
# pydantic-core compiles pattern= with Rust's regex engine
# (no \A/\Z; "$" is strict end-of-text). Conservative on purpose — spaces,
# unicode and . - _ / : ( ) all pass; only HTML metacharacters and control
# characters are refused, as a clean 422.
_NAME_PATTERN = r"""^[^<>"'&\x00-\x1f]+$"""


class TenantCreate(BaseModel):
    # THE NAME CHARSET (audit W6 follow-up F1): tenant names render in the
    # console dropdowns and the CSV exports — the same rule every other name
    # surface enforces (keys here, routes_team_leader mint, the public enroll
    # door since FIX 8). INVARIANT: a lower-privileged writer must never gain
    # this field without the same rule.
    name: str = Field(min_length=1, max_length=200, pattern=_NAME_PATTERN)


class UserCreate(BaseModel):
    # THE NAME CHARSET (audit W6 follow-up F1): user names render in the
    # console's Keys/Usage/Traces tables and the CSV exports. INVARIANT: a
    # lower-privileged writer must never gain this field without the same
    # rule. WRITER INVENTORY for users.name: the enroll door (EnrollRequest.
    # name — pattern'd since FIX 8), the team-leader mint (TeamKeyMint.name —
    # pattern'd by the teams zone), and shadow-key provisioning (email/
    # subject-derived display_name written by direct SQL in core.identity —
    # it bypasses pydantic, so this constraint cannot 422 it, and it cannot
    # legitimately carry markup: it is an IdP email or subject claim).
    name: str = Field(min_length=1, max_length=200, pattern=_NAME_PATTERN)


class KeyCreate(BaseModel):
    user_id: uuid.UUID
    name: str = Field(min_length=1, max_length=200, pattern=_NAME_PATTERN)
    scopes: list[str] = ["proxy"]
    allowed_models: list[str] = []
    # gt=0 (audit finding 20 — KeyPatch parity): rpm/tpm of 0 or negative
    # brick the key fail-closed (check_rate_limit refuses only when the
    # counter EXCEEDS the limit, so 0 still admits ~60/min) — a typo'd 0
    # must be a 400, not a mysteriously-leaky credential. The fields also
    # feed schema CHECK-free columns, so the API is the only gate.
    rate_limit_rpm: int = Field(60, gt=0)
    rate_limit_tpm: int = Field(100_000, gt=0)
    expires_at: datetime | None = None
    # TRUE = tool relay engages without the client header (per-key default)
    relay_default: bool = False
    # TRUE = relayed streams carry the in-stream {"pcai": …} telemetry events
    # (RFC-PER-KEY-STREAM-EVENTS). DEFAULT-FLIP (consumer inventory
    # 2026-09-24): new keys default FALSE (spec-clean for unknown
    # OpenAI-compatible clients); the console form posts true explicitly,
    # enrollment (DSH path) opts in at create_key. Existing keys unchanged.
    stream_pcai_events: bool = False
    # MCP-surface admin opt-in (P0-3, 2026-10-26). DEFAULT FALSE is the
    # control: sqlhandler's admin_* verbs are refused on the MCP surface for
    # every key that does not carry this explicit flag, so no routine key
    # mint (console OR enrollment/self-mint path — core.keys.create_key does
    # not even accept the field) can ever hold credential-minting verbs.
    # Flip deliberately, for an operator tooling key only, never a
    # model-driven one.
    mcp_admin: bool = False
    # When set: attaches the profile to the user AND stamps the key with the
    # profile's preset budgets + MCP grants ("profiles as defaults").
    profile_id: uuid.UUID | None = None
    # OPTIONAL identity binding (Phase A): the admin asserts the caller's
    # stable subject ("who this key is for") — bound with idp='admin-
    # asserted', bound_via='admin-console'. Admin-asserted = verified
    # provenance (the console is an authenticated admin moment), but still a
    # human claim about the callee, so the UI marks it distinctly from SSO
    # bindings. Empty/whitespace after normalization refuses with 400.
    subject: str | None = Field(default=None, max_length=200)


class KeyCreated(BaseModel):
    id: uuid.UUID
    key: str
    key_prefix: str


class KeyRotated(BaseModel):
    """Rotate response: the NEW key's plaintext (shown ONCE — the only copy
    that will ever exist) plus both ids — the new key to hand out and the old
    (now revoked) one for audit trails. ``grants_copied`` counts the MCP tool
    ACL rows carried onto the new key in the same flow (federation grants are
    part of a key's identity and survive rotation). ``creds_copied`` counts
    the per-server MCP credential-override rows carried the same way (the
    memory-MCP dataset/password identity is also part of a key's identity —
    losing it on rotation forced users to re-enter dataset + password after
    every rotation, which the release-iteration workflow hit every tag
    bump). ``budgets_copied`` counts the budget LIMIT rows (token + USD)
    carried onto the new key server-side — before this a raw-API rotate
    left the fresh key with no budget rows at all (unlimited). The new key
    ALSO inherits the old key's spend_ancestors lineage (+ the old id), so
    in-window budget SPEND carries across rotation and rotation cannot
    reset a period budget. ``subject_id``/``bound_via`` echo the identity
    binding carried onto the new key (Phase A; NULL/'' for an unbound key)."""

    id: uuid.UUID
    key: str
    key_prefix: str
    old_key_id: uuid.UUID
    old_revoked: bool
    grants_copied: int = 0
    creds_copied: int = 0
    budgets_copied: int = 0
    subject_id: uuid.UUID | None = None
    bound_via: str = ""


class BudgetSpec(BaseModel):
    model: str = "*"
    period: str
    # exactly ONE of the two limits per entry (validated below)
    limit_tokens: int | None = None
    # allow_inf_nan=False is load-bearing, not cosmetic: a NaN survives the
    # routes' `<= 0` guard (every comparison with NaN is False), silently SKIPS
    # the team envelope check for the same reason, and then persists — Postgres
    # NUMERIC accepts NaN and `CHECK (limit_usd > 0)` passes because NaN sorts
    # above every number. The key's gate would then refuse forever ("non-finite
    # limit") and every JSON projection of the row would 500 (Starlette's
    # JSONResponse is allow_nan=False). Rejected at the model instead.
    limit_usd: float | None = Field(None, allow_inf_nan=False)


class BudgetsReplace(BaseModel):
    budgets: list[BudgetSpec]


class EndpointSpec(BaseModel):
    base_url: str
    priority: int = 0
    weight: int = 1
    api_key_secret: str | None = None
    # Panel-managed key: None = keep existing, "" = clear, "..." = set/replace.
    # Stored Fernet-encrypted (master key); NEVER returned by any endpoint.
    api_key: str | None = None
    # Credential carry-over across a base_url EDIT (2026-11-18 operator report).
    # A pool's upsert identity is (model_name, base_url), so re-pointing an
    # endpoint at a new address INSERTs a new row — "api_key: null = keep" then
    # has no row to keep, and the REPLACE-prune deletes the old row that held the
    # only copy of the ciphertext: the credential was silently destroyed while
    # the console still rendered "(unchanged)". The console therefore names the
    # row's PREVIOUS base_url here and the stored ciphertext is COPIED onto the
    # new row. Consulted only when api_key is null; a typed api_key wins.
    api_key_from: str | None = None


MODEL_TYPES = {"chat", "embedding", "reranker", "voice", "decision"}
# "decision" (2026-10-23) is the vLLM-SR System One family (d3-turbo): a
# model that answers typed questions with calibrated probabilities and
# NEVER generates text (no /v1/chat/completions, no /v1/responses). It is a
# distinct type rather than "chat" for two load-bearing reasons: a chat
# request naming it must 400 with an honest message instead of failing
# upstream, and _routing_chat_models() must never offer it to the ladder as
# a candidate -- the router picks a model to SERVE the request, and a
# decision model cannot serve one.


class ModelUpsert(BaseModel):
    model_name: str = Field(min_length=1, max_length=200)
    endpoints: list[EndpointSpec]
    # Routing type — /v1/chat only serves 'chat' pools, /v1/embeddings only
    # 'embedding' pools (a chat request must never hit an embedding endpoint).
    #
    # None = DETECT (2026-10-26). This used to default to "chat", so a caller
    # that simply omitted the field silently registered an embedder or a
    # reranker as a chat pool — the console showed "chat" for every model, and a
    # chat request could be routed to an endpoint that can only 500 on it. An
    # omitted type now means "ask the endpoint", and only a failed detection
    # falls back to "chat" (the historical behaviour, now the last resort
    # instead of the silent default).
    model_type: str | None = None


# THE MCP SERVER NAME IS A URL PATH SEGMENT (owner-approved fix, audit W6):
# PATCH /admin/mcp-servers/{name} and GET /admin/mcp-servers/{name}/tools
# address rows by it — and FastAPI path params do not match "/", so a row
# registered as "foo/bar" could never be edited or inspected again. Refused:
# "/", "?", "#", "%" and control characters (the "%" also blocks the encoded
# form: "foo%2Fbar" DECODES to a slash after routing). Kept per the key-name
# rule's permissive spirit: spaces, unicode, ".", "-", "_", ":", "(", ")".
# CARVE-OUT — legacy rows must not be frozen: a name that already exists AS
# STORED is accepted as-is (the console re-saves the whole row through the
# upsert), so the rule applies to a NEW or CHANGED name only — hence the
# check lives in the handler (which can compare against the stored row), NOT
# on the pydantic model.
_MCP_SERVER_NAME_PATTERN = r"""^[^/?#%\x00-\x1f]+$"""


class McpServerUpsert(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    # Length caps (audit 2026-12-21 P3): the url and the panel token are
    # stored Fernet-encrypted and replayed per call (the token as an
    # Authorization header) — a megabyte-scale value is an upstream 431/400
    # generator and an encrypted-blob bloat. 2048/4096 are the conventional
    # URL/token ceilings; over-long is refused at the pydantic layer (422).
    url: str = Field(max_length=2048)
    headers: dict[str, str] = {}
    # K8s Secret NAME (by-ref) whose `password`/`api-key` content is the
    # server's Bearer token — the fleet MCP servers all require one.
    auth_secret: str | None = None
    # Panel-managed token: None = keep, "" = clear, "..." = set/replace.
    # Stored Fernet-encrypted; NEVER returned by any endpoint.
    auth_token: str | None = Field(None, max_length=4096)
    # Tool policy: 'all' = every exposed tool grantable (the right default —
    # registering a server means its tools are grantable); 'allowlist' =
    # opt-in restriction for sensitive servers.
    tool_policy: str = "all"
    allowed_tools: list[str] = Field(default_factory=list, max_length=200)
    enabled: bool = True
    # What this server is FOR, in one line (2026-10-28). Shown to the model in
    # the hybrid tool surface's server directory, which is what lets it pick a
    # server without a discovery round trip. Empty is fine (the directory then
    # shows name + tool count). Treat it as PROMPT TEXT: it reaches the model
    # verbatim (whitespace-collapsed, capped at _CATALOG_SUMMARY_CHARS = 120).
    description: str = Field(default="", max_length=200)
    # Fleet priority (lower = preferred — the model_endpoints convention):
    # orders the registry snapshot, hence mcp_catalog / tools/list output
    # and the flattened-call failover chain.
    priority: int = 0
    # What ONE call to this server charges the relay's per-turn BUDGET, in
    # fractional units (2026-11-03). FRACTIONAL on purpose: 0.1 prices a
    # cheap server at a tenth of a neutral call, which is what makes the
    # budget express COST instead of call count. 1.0 = neutral (the column
    # default, so an unweighted fleet keeps today's bound). Floor 0.01: a 0
    # weight would make the server free and let a loop on it run until the
    # wall-clock guard alone. Ceiling 100 keeps a single typo from spending
    # a whole turn's budget on one call.
    # THREE-STATE on purpose — the same destructive-by-omission hazard
    # ProfileCreate.agents documents above. None = the caller did not speak, so
    # an upsert that does not mention the weight must NOT reset it: an older
    # console (or any API client) re-posting a server would otherwise silently
    # reprice an expensive server back to neutral, a config wipe that looks
    # like a successful save. The SQL applies COALESCE on both branches.
    tool_weight: float | None = Field(None, ge=0.01, le=100)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _check_list_len(items: Collection[Any], what: str) -> None:
    """Reject oversized collections: a 10k-element upsert is a config error, not data.

    Collection, not list: the same bound guards the {model: [...]} and
    {model: {description}} maps (model_modalities, model_cards), and typing it
    as list was a lie the checker had flagged since the modalities map landed.
    """
    if len(items) > MAX_LIST_LEN:
        raise HTTPException(400, f"{what} exceeds maximum length of {MAX_LIST_LEN}")


def _check_json_size(value: Any, what: str, max_bytes: int = 8192) -> None:
    """Reject oversized JSON payloads (audit finding 20): an unbounded
    headers dict or guardrail config blob round-trips into the registry
    snapshot, every admin GET, the audit details, and the CSV export —
    an MB-scale blob is amplification available to admin-key holders only,
    but it is free to refuse."""
    size = len(json.dumps(value, default=str).encode("utf-8", "replace"))
    if size > max_bytes:
        raise HTTPException(400, f"{what} serializes to {size} bytes — exceeds the {max_bytes}-byte cap")


async def _refresh_registry_best_effort() -> None:
    """registry.refresh() AFTER a committed mutation (audit finding 20).

    Unguarded, a refresh exception 500s a mutation that DURABLY HAPPENED and
    skips its audit row — the operator retries (doubling the mutation), and
    the trail loses the original action: the two worst inconsistencies at
    once. Degrade instead: the registry stays on its previous in-memory
    snapshot until the next successful refresh (startup, next admin write,
    or POST /admin/registry/refresh), which the log line states."""
    try:
        await registry.refresh()
    except Exception:
        log.exception(
            "registry refresh failed after a COMMITTED admin mutation — the in-memory "
            "registry keeps its previous snapshot until the next refresh "
            "(POST /admin/registry/refresh or the next registry write)"
        )


def _redact_server_headers(servers: list[dict]) -> list[dict]:
    """Redact credential-valued headers on MCP server dicts bound for ANY
    admin response (audit P2-1 + review FLAG-2: the vocabulary lives in
    core.audit._SECRET_KEY_RE and both response paths must use it — the
    /registry/refresh response previously echoed the same cleartext the
    /mcp-servers fix had removed).
    """
    from ..core.audit import _SECRET_KEY_RE

    out = []
    for sv in servers:
        sv = dict(sv)
        sv["auth_configured"] = bool(sv.pop("auth_token_enc", None))
        headers = sv.get("headers") or {}
        sv["headers"] = {
            name: ("<redacted>" if _SECRET_KEY_RE.search(name) else value) for name, value in headers.items()
        }
        out.append(sv)
    return out


async def _check_url_async(urls: list[str], what: str) -> None:
    """Async offload of _check_url for route bodies (audit P1-3):
    getaddrinfo is a BLOCKING syscall - a slow or blackholed resolver
    stalled the event loop (and on a single-worker deployment, every
    data-plane request) for up to 5 s per call, x100 endpoints per
    upsert. Offloaded to a worker thread.

    Dedupe is by EXACT URL, not by host: two endpoints on one host with
    different paths still each run the check (they are distinct URLs).
    Host-level memoisation would need a cache keyed on the parsed host -
    a bigger change than this offload, and the redundant resolve is
    bounded by the endpoint count of ONE upsert."""
    distinct = list(dict.fromkeys(urls))  # order-preserving URL dedupe
    for u in distinct:
        await asyncio.to_thread(_check_url, u, what)


def _resolve_host_addresses(host: str) -> list[str]:
    """Thin wrapper over core.url_guard.resolve_host_addresses (2026-10-26
    hardening plan P0-1 moved the deny-list predicates into a shared module so
    the MCP argument stage reuses ONE implementation).

    Kept as a module-level function on purpose: tests monkeypatch
    routes_admin._URL_RESOLVE_TIMEOUT_S and expect this call site to honour it,
    so the timeout is read HERE, at call time.
    """
    return url_guard.resolve_host_addresses(host, timeout_s=_URL_RESOLVE_TIMEOUT_S)


def _check_url(url: str, what: str) -> None:
    """Validate an admin-registered upstream URL (model endpoint base_url,
    MCP server url) — the SSRF gate.

    Posture AMENDED for in-cluster reality (security audit): this gateway's
    legitimate upstreams ARE private — RFC1918 services and
    *.svc.cluster.local names — so private ranges stay ALLOWED. Hard-denied:
    non-http(s) schemes, loopback (127.0.0.0/8, ::1), and the link-local /
    metadata ranges (169.254.0.0/16 incl. 169.254.169.254, fe80::/10), plus
    any operator-added CIDRs (PCAI_LLM_URL_DENY_CIDRS, JSON list). Every
    refusal is logged with the reason.

    HARDENING (audit finding: trailing-dot / inet_aton bypasses):
    (a) a trailing dot is stripped EXACTLY once and the stripped host re-runs
        the full gate (`127.0.0.1.`, `localhost.`, `169.254.169.254.` are the
        same endpoint as their dotless forms); a host still ending in "."
        after that strip (`localhost..`) is refused outright;
    (b) the inet_aton short-form decoder is now COMPLETE (1-, 2-, 3- and
        4-part forms) so `127.0.65535` (= 127.0.255.255) decodes and hits the
        literal check instead of falling through as a "hostname";
    (c) a host that is SHAPED like a literal (a `0x` prefix, or digits and
        dots only) but still fails to decode is REJECTED — a decode failure
        is never a licence to treat a malformed literal as a hostname. The
        shape test is deliberately narrow so genuine hex-letter hostnames
        (`x`, `beef`, `beef.example.com`) keep taking the hostname path;
    (d) hostnames reaching the hostname path are RESOLVED at registration
        (bounded by _URL_RESOLVE_TIMEOUT_S) and every returned address runs
        the SAME denied-CIDR check, so a name that maps into
        loopback/link-local/metadata is refused up front. A resolution
        FAILURE — transient (EAI_AGAIN, or the lookup exceeding the timeout)
        or authoritative (EAI_NONAME/EAI_NODATA) — degrades to the
        pre-hardening posture with a loud warning: a resolver that cannot
        answer says nothing about the name's danger, and refusing would
        reject the legitimate in-cluster *.svc.cluster.local upstreams this
        gateway exists to serve whenever DNS is unavailable.

    Residual: DNS rebinding AFTER registration — a name that resolves to a
    public address here (or that could not be resolved here at all) and is
    re-pointed at loopback before the call — is still out of scope
    (follow_redirects=False + origin pinning remain the call-time controls).
    Registration-time resolution is now enforced for every name that DOES
    resolve, so the documented residual SHRINKS to that
    rebinding-after-registration window.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        log.warning("refused %s registration %r: non-http(s) scheme %r", what, url, parsed.scheme)
        raise HTTPException(400, f"{what} must start with http:// or https://")
    host = parsed.hostname
    if not host:
        log.warning("refused %s registration %r: no host", what, url)
        raise HTTPException(400, f"{what} must include a host")
    # (a) trailing-dot FQDN forms: strip EXACTLY one trailing dot, then re-run
    # the whole gate on the stripped form. `localhost.` resolves exactly like
    # `localhost`, so the dot must not be a bypass.
    if host.endswith("."):
        stripped = host[:-1]
        if stripped.endswith("."):
            log.warning("refused %s registration %r: trailing-dot host form", what, url)
            raise HTTPException(400, f"{what} host is refused: trailing-dot host form")
        host = stripped
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        log.warning("refused %s registration %r: loopback host", what, url)
        raise HTTPException(400, f"{what} host is refused: loopback")
    denied_reason = _denied_ip_reason(host)
    if denied_reason:
        log.warning("refused %s registration %r: %s", what, url, denied_reason)
        raise HTTPException(400, f"{what} host is refused: {denied_reason}")
    # (c)/(d) hostname path. A host that decodes to a valid address is a
    # literal: it already ran the denied-range check above, so an ALLOWED
    # literal (e.g. the RFC1918 upstreams this gateway legitimately uses)
    # returns here without a pointless DNS round-trip.
    decoded = _decode_ip_literal(host)
    if decoded is not None:
        return
    # An IP-LOOKING host that failed to decode is a malformed literal, never a
    # hostname: refuse instead of letting it fall through.
    if _looks_like_ip_literal(host):
        log.warning("refused %s registration %r: IP-literal form failed validation", what, url)
        raise HTTPException(400, f"{what} host is refused: IP-literal form failed validation")
    # Resolve NOW (registration time) and check every returned address against
    # the same denied ranges.
    try:
        addresses = _resolve_host_addresses(host)
    except (socket.gaierror, OSError, UnicodeError) as exc:
        # ALL resolution failures degrade to the pre-hardening posture with a
        # loud warning (COORDINATOR RULING — supersedes the transient-vs-
        # authoritative split): a resolver that cannot answer says NOTHING
        # about the name's danger. Refusing would break the gateway's
        # documented legitimate case — registering in-cluster
        # *.svc.cluster.local upstreams — whenever DNS is unavailable, and
        # also rejects names this environment simply cannot resolve
        # (baseline tests register such names for OTHER validation paths:
        # `https://x` webhook configs, api.example.com). The security-
        # critical hardening above (complete inet_aton decode, trailing-dot
        # strip, malformed-literal rejection) is unaffected, and names that
        # DO resolve into denied ranges are still refused below; a name
        # re-pointed after registration is the documented
        # rebinding-after-registration residual (call-time controls apply).
        log.warning(
            "could not resolve %s registration %r (%s) — resolution check SKIPPED "
            "(rebinding-after-registration residual applies)",
            what,
            url,
            exc,
        )
        return
    for address in addresses:
        resolved_reason = _denied_ip_reason(address)
        if resolved_reason:
            log.warning("refused %s registration %r: host resolves to %s", what, url, resolved_reason)
            raise HTTPException(400, f"{what} host is refused: resolves to {resolved_reason}")
    if not addresses:
        # Resolver answered but returned nothing usable — same policy as any
        # other resolution failure: warn + skip (nothing was SHOWN dangerous).
        log.warning(
            "resolution of %s registration %r returned no addresses — resolution check SKIPPED",
            what,
            url,
        )


# --- shared SSRF deny-list (2026-10-26 hardening plan P0-1) ---------------
# The predicates live in core.url_guard now so the MCP argument-level policy
# stage reuses the SAME implementation instead of growing a second one. These
# module-level aliases keep every existing call site and test (which reach for
# routes_admin._decode_ip_literal / ._looks_like_ip_literal) working unchanged.
_looks_like_ip_literal = url_guard.looks_like_ip_literal
_decode_ip_literal = url_guard.decode_ip_literal


def _denied_ip_reason(host: str) -> str:
    """Registration-time deny check - delegates to the shared predicate,
    passing this gateway's operator-configured extra CIDRs
    (PCAI_LLM_URL_DENY_CIDRS) exactly as before."""
    return url_guard.denied_ip_reason(host, extra_cidrs=settings.url_deny_cidrs)


def _check_scopes(scopes: list[str]) -> None:
    _check_list_len(scopes, "scopes")
    bad = set(scopes) - VALID_SCOPES
    if bad:
        raise HTTPException(400, f"invalid scope(s): {sorted(bad)}; allowed: {sorted(VALID_SCOPES)}")


async def _exists(table: str, row_id: uuid.UUID) -> bool:
    """Existence check up front — clearer 404s than relying on FK violations."""
    return await db.fetchval(f"SELECT 1 FROM {table} WHERE id = $1", row_id) is not None


def _invalidate_key_caches() -> None:
    """Drop the per-process auth + profile-order caches after an admin write.

    Called AFTER a write that can change a key's KeyRecord or its ordering
    (key create/patch/revoke/rotate/apply-profile, MCP-grant and budget
    writes, profile upsert/delete, user profile assignment) commits. Both
    caches are per-process: this pod serves the fresh state immediately; other
    pods converge within their TTLs (``auth_cache_ttl_s`` = 2 s,
    ``profile_order_cache_ttl_s`` = 30 s).
    """
    invalidate_auth_cache()
    invalidate_profile_order_cache()


# ---------------------------------------------------------------------------
# tenants + users
# ---------------------------------------------------------------------------


@router.get("/help", include_in_schema=False)
async def admin_index(_: AdminDep) -> dict[str, Any]:
    """JSON discovery index (curl-friendly). The human console lives at
    GET /admin (HTML, served by app.py).

    ADMIN-GATED (security audit): this index enumerated the full admin
    surface — including the Secret name and an extraction recipe — to
    ANYONE on the public hostname. The auth scheme stays (the console
    needs it); the kubectl recipe is gone (an authenticated admin already
    holds the key, and the Secret name is chart-level knowledge).
    """
    return {
        "service": "PCAI LLM Gateway admin API",
        "console": "GET /admin (browser UI, unlocked with the admin key)",
        "auth": "Authorization: Bearer <admin key> — operator-provisioned "
        "via the pcai-llm-gateway-admin Secret (see documentation/DEPLOYMENT.md)",
        "docs": "documentation/changelogs/VERIFICATION.md §3 (bootstrap flow)",
        "endpoints": [
            "GET    /admin/keys",
            "POST   /admin/keys",
            "PATCH  /admin/keys/{key_id}",
            "DELETE /admin/keys/{key_id}",
            "POST   /admin/keys/{key_id}/rotate",
            "POST   /admin/keys/{key_id}/budgets",
            "POST   /admin/keys/{key_id}/apply-profile",
            "GET    /admin/keys/{key_id}/usage",
            "GET    /admin/audit/chain",
            "GET    /admin/keys/{key_id}/mcp-grants",
            "PUT    /admin/keys/{key_id}/mcp-grants",
            "PATCH  /admin/keys/{key_id}/mcp-grants/{server}",
            "POST   /admin/keys/{key_id}/mcp-grants/copy-from",
            "GET    /admin/usage",
            "GET    /admin/usage/summary",
            "GET    /admin/audit",
            "GET    /admin/endpoints",
            "POST   /admin/tenants",
            "GET    /admin/tenants",
            "GET    /admin/tenants/{tenant_id}/users",
            "POST   /admin/tenants/{tenant_id}/users",
            "POST   /admin/models",
            "GET    /admin/models",
            "GET    /admin/models/{model_name}/pool",
            "DELETE /admin/models/{model_name}",
            "POST   /admin/models/{model_name}/probe",
            "POST   /admin/models/{model_name}/detect-type",
            "POST   /admin/mcp-servers",
            "GET    /admin/mcp-servers",
            "PATCH  /admin/mcp-servers/{name}",
            "GET    /admin/mcp-servers/{name}/tools",
            "GET    /admin/tool-pins",
            "POST   /admin/tool-pins/clear",
            "POST   /admin/costs",
            "GET    /admin/costs",
            "DELETE /admin/costs/{model_name}",
            "GET    /admin/costs/defaults",
            "POST   /admin/costs/defaults",
            "DELETE /admin/costs/defaults/{model_type}",
            "POST   /admin/profiles",
            "GET    /admin/profiles",
            "DELETE /admin/profiles/{profile_id}",
            "PUT    /admin/users/{user_id}/profile",
            "POST   /admin/registry/refresh",
            "GET    /admin/traces",
            "GET    /admin/traces/{request_id}",
            "GET    /admin/offpeak",
            "GET    /admin/offpeak/history",
            "PUT    /admin/offpeak/models/{model}/fraction",
            "GET    /admin/guardrails",
            "POST   /admin/guardrails",
            "GET    /admin/guardrails/models",
            "PUT    /admin/guardrails/{guardrail_id}/models",
            "PATCH  /admin/guardrails/{guardrail_id}",
            "DELETE /admin/guardrails/{guardrail_id}",
            "GET    /admin/routing/config",
            "GET    /admin/routing/stats",
            "PUT    /admin/routing/config",
            "POST   /admin/routing/prompt-preview",
            "GET    /admin/endpoint-metrics",
            "GET    /admin/presented-models",
            "GET    /admin/model-groups",
            "PUT    /admin/model-groups/{name}",
            "DELETE /admin/model-groups/{name}",
            "POST   /admin/model-groups/{name}/preview",
            "GET    /admin/readiness",
        ],
    }


@router.get("/readiness")
async def admin_readiness(_: AdminDep) -> dict[str, Any]:
    """Deployment posture for the console's help panels: the BOOT-TIME flags
    no other admin GET exposes.

    WHY this exists: the three features the console can configure (off-peak
    billing, the session distiller, SSO self-mint) are each gated by an env
    flag a running pod cannot change, and their own endpoints report only the
    RUNTIME half (DB overrides, evaluator state). An operator who saves a
    profile, a fraction or a threshold therefore sees "saved" and then nothing
    happens — because PCAI_LLM_OFFPEAK_ENABLED (or ..._DISTILLER_ENABLED, or
    ..._SSO_KEY_CREATE_ENABLED) is false, a state nothing in the console
    showed. The help panels render these as required-config rows; this
    endpoint is their only honest source.

    CONTRACT: read the SAME settings attributes the enforcement paths read —
    routes_enroll's mint gate, core.identity's ladder, core.offpeak's
    evaluator, routes_distill's mount — so the panel cannot drift from what
    actually gates the feature. Booleans and tool names only: never a
    credential, never a URL.

    NOT a health check: enabled=false is a POSTURE, not a fault. Nothing here
    reads the DB, so it answers even while Postgres is down — which is exactly
    when an operator is reading these panels.
    """
    from ..core.identity import settings_trust_proxy_identity

    tenant_id = (settings.token_shadow_tenant_id or "").strip()
    try:
        uuid.UUID(tenant_id)
        tenant_id_valid = True
    except (AttributeError, TypeError, ValueError):
        # Unset and malformed are DIFFERENT fixes that block the mint with the
        # SAME 503 (routes_enroll's mint gate) — reported separately so the
        # help row can name which one it is.
        tenant_id_valid = False
    return {
        "sso": {
            "trust_proxy_identity": settings_trust_proxy_identity(),
            "trust_forwarded_groups": bool(settings.trust_forwarded_groups),
            "sso_key_create_enabled": bool(settings.sso_key_create_enabled),
            "token_shadow_tenant_id_set": bool(tenant_id),
            "token_shadow_tenant_id_valid": tenant_id_valid,
        },
        "memory": {
            "distiller_enabled": bool(settings.distiller_enabled),
            "memory_server": settings.distiller_memory_server,
            "probe_tool": settings.distiller_memory_probe_tool,
            "write_tool": settings.distiller_memory_tool,
            "enroll_memory_default": bool(settings.enroll_memory_default),
        },
        "offpeak": {
            "enabled": bool(settings.offpeak_enabled),
            "mcp_server": settings.offpeak_mcp_server,
            "tool": settings.offpeak_tool,
            "per_model_queries": len(settings.offpeak_model_promql or {}),
            "enter_pct": settings.offpeak_enter_pct,
            "exit_pct": settings.offpeak_exit_pct,
            "fraction": settings.offpeak_fraction,
        },
    }


@router.post("/tenants", status_code=201)
async def create_tenant(body: TenantCreate, request: Request, _: AdminDep) -> dict[str, Any]:
    """Create a tenant (top-level isolation boundary for users and keys)."""
    try:
        row = await db.fetchrow("INSERT INTO tenants (name) VALUES ($1) RETURNING id, name, created_at", body.name)
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, f"tenant '{body.name}' already exists") from None
    assert row is not None
    await _audit(
        request, action="tenant.create", resource_type="tenant", resource_id=str(row["id"]), details={"name": body.name}
    )
    return dict(row)


@router.get("/tenants")
async def list_tenants(_: AdminDep) -> list[dict[str, Any]]:
    """All tenants (console dropdown) + each tenant's SSO self-mint profiles
    (the Enroll tab's dropdowns write them; the mint stamps them).

    The tier pair (2026-11-08) rides the SAME read: an operator has to see the
    admin profile + its groups wherever the default profile is editable, or the
    tier split is configurable-but-invisible. Both joins are LEFT — a tenant
    with neither profile configured (the default) must still list.
    """
    return [
        dict(r)
        for r in await db.fetch(
            "SELECT t.id, t.name, t.created_at, t.sso_default_profile_id, p.name AS sso_default_profile_name, "
            "t.sso_admin_profile_id, ap.name AS sso_admin_profile_name, t.sso_admin_groups "
            "FROM tenants t "
            "LEFT JOIN profiles p ON p.id = t.sso_default_profile_id "
            "LEFT JOIN profiles ap ON ap.id = t.sso_admin_profile_id "
            "ORDER BY t.name"
        )
    ]


class TenantSsoDefaultProfile(BaseModel):
    """PUT body for the SSO self-mint profiles. profile_id null = clear
    (mints fall back to the bare fixed grant).

    EVERY FIELD (2026-11-08) is applied only when PRESENT in the body
    (model_fields_set), never on the default None. A tier-only body such as
    {"admin_groups": "admin"} must not clear the default profile, and a body
    carrying only profile_id must not clear the admin tier. The console always
    sends all three; an empty body is a 400 rather than a no-op UPDATE.

    admin_groups is comma-separated, case-sensitive, whitespace-trimmed; ''
    (the column default) DISABLES the split.
    """

    profile_id: uuid.UUID | None = None
    admin_profile_id: uuid.UUID | None = None
    admin_groups: str | None = None


async def _validated_sso_profile(profile_id: uuid.UUID, role: str) -> None:
    """404 when the profile is absent; 400 when its budget presets are invalid.

    WHY at WIRE time, not at first use: the profile is stamped onto every
    self-mint and every rotation for the tenant, so a bad preset here would
    brick both — surfacing as an opaque 500 long after the operator left this
    screen. 'role' names the SLOT in the 400 ("default" / "admin profile")
    so the message points at the field the operator must fix.
    """
    if not await _exists("profiles", profile_id):
        raise HTTPException(404, f"profile {profile_id} not found")
    prow = await db.fetchrow("SELECT name, defaults_json FROM profiles WHERE id = $1", profile_id)
    try:
        defaults = json.loads((prow["defaults_json"] if prow else None) or "{}")
    except (json.JSONDecodeError, TypeError):
        defaults = {}
    try:
        split_preset_budgets(defaults.get("budgets") or [])
    except ValueError as exc:
        pname = prow["name"] if prow else str(profile_id)
        raise HTTPException(
            400,
            f"profile {pname!r} cannot be the SSO {role}: it has an invalid budget preset ({exc})",
        ) from None


# One IdP group name: the claim is a group path, not a sentence. The cap keeps
# the column (and the mint's per-request parse) bounded; the control-char
# refusal keeps a newline/CR out of the comma-joined value the mint splits —
# the same edge discipline every other name surface applies.
_ADMIN_GROUP_MAX_LEN = 64


def _normalize_admin_groups(raw: str | None) -> str:
    """Normalize the tier-split group list: comma-separated, trimmed, empties
    dropped, duplicates collapsed (order-preserving), rejoined with ','.

    '' (the column default) is the documented "tier split OFF" sentinel, so a
    cleared list is stored as the empty string — never as a string of commas,
    which would leave the column out of its sentinel meaning without ever
    matching a real IdP group.
    """
    out: list[str] = []
    for part in (raw or "").split(","):
        group = part.strip()
        if not group:
            continue
        if len(group) > _ADMIN_GROUP_MAX_LEN:
            raise HTTPException(
                400,
                f"admin group {group[:_ADMIN_GROUP_MAX_LEN]!r}... exceeds {_ADMIN_GROUP_MAX_LEN} characters",
            )
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in group):
            raise HTTPException(400, f"admin group {group!r} contains a control character")
        if group not in out:
            out.append(group)
    _check_list_len(out, "admin_groups")
    return ",".join(out)


@router.put("/tenants/{tenant_id}/sso-default-profile", status_code=200)
async def set_sso_default_profile(
    tenant_id: uuid.UUID, body: TenantSsoDefaultProfile, request: Request, _: AdminDep
) -> dict[str, Any]:
    """Configure which profile every SSO self-mint of THIS tenant receives.

    The mint (and every rotate — a rotate issues a NEW key row, so the
    stamping must repeat or grants would die at first rotation) stamps the
    profile's budgets, limit presets, and MCP grants onto the fresh key;
    scopes stay the mint's fixed least-privilege grant. Clearing (null)
    returns mints to the bare grant. Live immediately: the mint reads the
    columns per request.

    THE TIER SPLIT: when sso_admin_groups is non-empty AND the caller's IdP
    groups intersect it, the mint stamps sso_admin_profile_id instead of
    sso_default_profile_id. Both slots are validated the same way here (404
    unknown / 400 bad preset) so the operator cannot wire a profile that only
    breaks for one tier.
    """
    if not await _exists("tenants", tenant_id):
        raise HTTPException(404, f"tenant {tenant_id} not found")
    fields = body.model_fields_set
    if not fields:
        raise HTTPException(400, "no SSO profile fields to update")
    # ALL THREE FIELDS ARE APPLY-ONLY-WHEN-PRESENT (review F1-2): a tier-only
    # body such as {"admin_groups": "admin"} must NOT silently NULL the
    # tenant's default profile. profile_id's historical always-applied
    # semantics changed here on purpose — the console always sends all three,
    # and a partial script update is a data-loss footgun, not a compat case.
    sets: list[str] = []
    args: list[Any] = [tenant_id]
    if "profile_id" in fields:
        if body.profile_id is not None:
            await _validated_sso_profile(body.profile_id, "default")
        args.append(body.profile_id)
        sets.append(f"sso_default_profile_id = ${len(args)}")
    if "admin_profile_id" in fields:
        if body.admin_profile_id is not None:
            await _validated_sso_profile(body.admin_profile_id, "admin profile")
        args.append(body.admin_profile_id)
        sets.append(f"sso_admin_profile_id = ${len(args)}")
    if "admin_groups" in fields:
        args.append(_normalize_admin_groups(body.admin_groups))
        sets.append(f"sso_admin_groups = ${len(args)}")
    row = await db.fetchrow(
        f"UPDATE tenants SET {', '.join(sets)} WHERE id = $1 "
        "RETURNING id, name, sso_default_profile_id, sso_admin_profile_id, sso_admin_groups",
        *args,
    )
    assert row is not None
    # dict(row): an asyncpg Record and the test fakes' plain dicts both answer
    # .get(), and the details record the STORED state (what the mint will read)
    # rather than the request — the audit trail's job is the resulting config.
    stored = dict(row)
    await _audit(
        request,
        action="tenant.sso_default_profile.set",
        resource_type="tenant",
        resource_id=str(tenant_id),
        details={
            "profile_id": str(stored["sso_default_profile_id"]) if stored.get("sso_default_profile_id") else None,
            "admin_profile_id": (str(stored["sso_admin_profile_id"]) if stored.get("sso_admin_profile_id") else None),
            "admin_groups": stored.get("sso_admin_groups") or "",
        },
    )
    return stored


@router.post("/tenants/{tenant_id}/bind-sso-users")
async def bind_sso_users(tenant_id: uuid.UUID, request: Request, _: AdminDep) -> dict[str, Any]:
    """Bind every UNPROFILED user of this tenant to its SSO default profile.

    WHY (2026-10-29): the tenant default only reaches users created AFTER it was
    set — and, before this change, it only reached the KEY as stamped presets,
    never the user row. A fleet that already signed in keeps profile_id NULL, so
    every profile-scoped feature (cascade ordering, routing policy, off-peak
    fraction, the agents menu) keeps ignoring them, and propagate-grants — which
    selects users.profile_id — matches nothing. This is the explicit backfill.

    EXPLICIT, like propagate-limits: it rewrites user rows, so it is the
    operator saying "apply now", never a side effect of saving the setting.

    ONLY NULL: a user an operator placed by hand is never re-scoped. Re-run it
    after adding people; it is idempotent (already-bound users are untouched).
    """
    row = await db.fetchrow("SELECT sso_default_profile_id FROM tenants WHERE id = $1", tenant_id)
    if row is None:
        raise HTTPException(404, f"tenant {tenant_id} not found")
    profile_id = row["sso_default_profile_id"]
    if profile_id is None:
        raise HTTPException(
            400,
            "tenant has no SSO default profile — set one (PUT /admin/tenants/{id}/sso-default-profile)"
            " before binding users to it",
        )
    pending = await db.fetchval("SELECT count(*) FROM users WHERE tenant_id = $1 AND profile_id IS NULL", tenant_id)
    tag = await db.execute(
        "UPDATE users SET profile_id = $2 WHERE tenant_id = $1 AND profile_id IS NULL",
        tenant_id,
        profile_id,
    )
    _invalidate_key_caches()
    await _audit(
        request,
        action="tenant.sso_users.bind",
        resource_type="tenant",
        resource_id=str(tenant_id),
        details={"bound": int(pending or 0), "profile_id": str(profile_id), "tag": tag},
    )
    return {"bound": int(pending or 0), "profile_id": str(profile_id), "tag": tag}


@router.get("/tenants/{tenant_id}/users")
async def list_users(tenant_id: uuid.UUID, _: AdminDep) -> list[dict[str, Any]]:
    """Users of one tenant (console dropdown)."""
    if not await _exists("tenants", tenant_id):
        raise HTTPException(404, f"tenant {tenant_id} not found")
    return [
        dict(r)
        for r in await db.fetch(
            "SELECT id, tenant_id, name, profile_id, created_at FROM users WHERE tenant_id = $1 ORDER BY name",
            tenant_id,
        )
    ]


@router.post("/tenants/{tenant_id}/users", status_code=201)
async def create_user(tenant_id: uuid.UUID, body: UserCreate, request: Request, _: AdminDep) -> dict[str, Any]:
    """Create a user under a tenant; the tenant must exist (checked, not FK-driven)."""
    if not await _exists("tenants", tenant_id):
        raise HTTPException(404, f"tenant {tenant_id} not found")
    try:
        row = await db.fetchrow(
            "INSERT INTO users (tenant_id, name) VALUES ($1, $2) RETURNING id, tenant_id, name, created_at",
            tenant_id,
            body.name,
        )
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, f"user '{body.name}' already exists in tenant") from None
    assert row is not None
    await _audit(
        request,
        action="user.create",
        resource_type="user",
        resource_id=str(row["id"]),
        details={"name": body.name, "tenant_id": str(tenant_id)},
    )
    return dict(row)


# ---------------------------------------------------------------------------
# keys
# ---------------------------------------------------------------------------


@router.post("/keys", status_code=201)
async def create_key_endpoint(body: KeyCreate, request: Request, _: AdminDep) -> KeyCreated:
    """Create a virtual API key.

    The PLAINTEXT key is returned here exactly once — it is stored only as a
    SHA-256 hash (core.keys convention). Rotation is create-new / revoke-old;
    there is no key-recovery path by design.

    Identity binding (Phase A, additive): an optional `subject` on the
    request binds the key to that subject (upsert on UNIQUE (idp, subject),
    idp='admin-asserted', bound_via='admin-console') INSIDE the create
    transaction — a failed bind rolls the whole create back, so a key never
    exists half-bound (bind-before-plaintext-exists ordering; the redemption
    flow uses the opposite best-effort posture because its plaintext is
    already irreplaceable when binding runs). The user row supplies the
    tenant for the subject; an unknown user is a 404 above.
    """
    _check_scopes(body.scopes)
    _check_list_len(body.allowed_models, "allowed_models")
    subject = normalize_subject(body.subject) if body.subject is not None else ""
    if body.subject is not None and not subject:
        raise HTTPException(400, "subject must not be blank when provided")
    if not await _exists("users", body.user_id):
        raise HTTPException(404, f"user {body.user_id} not found")

    profile: dict[str, Any] | None = None
    if body.profile_id is not None:
        prow = await db.fetchrow(
            "SELECT id, name, model_order, defaults_json FROM profiles WHERE id = $1",
            body.profile_id,
        )
        if prow is None:
            raise HTTPException(404, f"profile {body.profile_id} not found")
        try:
            defaults = json.loads(prow["defaults_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            defaults = {}
        profile = {
            "id": prow["id"],
            "name": prow["name"],
            "budgets": defaults.get("budgets", []),
            "mcp_grants": defaults.get("mcp_grants", []),
            # limit presets OVERRIDE the request's values when present —
            # the profile is the operator's declared baseline for this
            # population ("profiles as defaults" extends to rate limits)
            "limits": defaults.get("limits", {}) or {},
        }

    if profile is not None:
        # Validate the stored presets BEFORE opening the transaction:
        # defaults_json is raw JSON that an older build (or a hand edit)
        # may have written in a shape this build refuses, and a ValueError
        # raised inside the transaction would surface as a 500 on a route
        # whose contract is 400 for a bad preset.
        try:
            split_preset_budgets(profile["budgets"])
        except ValueError as exc:
            raise HTTPException(400, f"profile {profile['name']!r} has an invalid budget preset: {exc}") from None
    # profile keys: create + seed budgets/grants + attach profile to the
    # user in ONE transaction (a half-seeded key is worse than a failed one)
    plaintext, key_hash = generate_key()
    lim = (profile or {}).get("limits", {}) if profile else {}
    rpm = int(lim.get("rate_limit_rpm") or body.rate_limit_rpm)
    tpm = int(lim.get("rate_limit_tpm") or body.rate_limit_tpm)
    mc = int(lim["max_concurrent"]) if lim.get("max_concurrent") is not None else 0
    async with db.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "INSERT INTO api_keys (user_id, name, key_hash, key_prefix, scopes, "
            "allowed_models, rate_limit_rpm, rate_limit_tpm, expires_at, relay_default, "
            "stream_pcai_events, max_concurrent, mcp_admin) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13) RETURNING id",
            body.user_id,
            body.name,
            key_hash,
            plaintext[:10],
            body.scopes,
            body.allowed_models or [],
            rpm,
            tpm,
            body.expires_at,
            body.relay_default,
            body.stream_pcai_events,
            mc,
            body.mcp_admin,
        )
        assert row is not None
        key_id = row["id"]
        if subject:
            # Phase A binding inside the SAME transaction (see docstring):
            # tenant from the target user row (the subject rides the tenant
            # dimension), display name = the key name.
            urow = await conn.fetchrow("SELECT tenant_id FROM users WHERE id = $1", body.user_id)
            assert urow is not None  # user existence was checked above
            await bind_key_subject(
                key_id,
                subject=subject,
                idp=IDP_ADMIN_ASSERTED,
                bound_via=VIA_ADMIN_CONSOLE,
                tenant_id=urow["tenant_id"],
                display_name=body.name,
                conn=conn,
            )
        if profile is not None:
            await conn.execute("UPDATE users SET profile_id = $2 WHERE id = $1", body.user_id, profile["id"])
            # Presets split by KIND (core.budgets.split_preset_budgets): token
            # presets -> budgets, dollar presets -> cost_budgets. Before the
            # split existed the seeding was token-only, so a profile could
            # never hand a key a dollar budget.
            token_rows, usd_rows = split_preset_budgets(profile["budgets"])
            if token_rows:
                await conn.executemany(
                    "INSERT INTO budgets (key_id, model, period, limit_tokens) VALUES ($1,$2,$3,$4)",
                    [(key_id, m, p, lim) for m, p, lim in token_rows],
                )
            if usd_rows:
                await conn.executemany(
                    "INSERT INTO cost_budgets (key_id, model, period, limit_usd) VALUES ($1,$2,$3,$4)",
                    [(key_id, m, p, lim) for m, p, lim in usd_rows],
                )
            if profile["mcp_grants"]:
                await conn.executemany(
                    "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
                    "VALUES ($1,$2,$3,TRUE) ON CONFLICT (key_id, server, tool) DO UPDATE SET allowed = TRUE",
                    [(key_id, g[0], g[1]) for g in profile["mcp_grants"]],
                )
    # New key row (+ the owner's profile assignment when profile_id was
    # passed) is committed: drop this pod's auth + ordering caches.
    _invalidate_key_caches()
    # Audit AFTER the create commits (best-effort; core.audit tradeoff).
    # details: scopes/limits/profile preset COUNTS — never key material (the
    # plaintext exists only in this response; the hash lives in api_keys).
    await _audit(
        request,
        action="key.create",
        resource_type="key",
        resource_id=str(key_id),
        details={
            "name": body.name,
            "user_id": str(body.user_id),
            "scopes": body.scopes,
            "allowed_models": body.allowed_models,
            "rate_limit_rpm": rpm,
            "rate_limit_tpm": tpm,
            "relay_default": body.relay_default,
            "stream_pcai_events": body.stream_pcai_events,
            "mcp_admin": body.mcp_admin,
            "profile_id": str(body.profile_id) if body.profile_id else None,
            "subject": subject or None,
            "seeded_budgets": len((profile or {}).get("budgets") or []),
            "seeded_grants": len((profile or {}).get("mcp_grants") or []),
        },
    )
    return KeyCreated(id=key_id, key=plaintext, key_prefix=plaintext[:10])


@router.delete("/keys/{key_id}")
async def revoke_key_endpoint(key_id: uuid.UUID, request: Request, _: AdminDep) -> dict[str, Any]:
    """Revoke a key. Existence is checked first (404), revocation is idempotent."""
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    revoked = await revoke_key(key_id)
    _invalidate_key_caches()
    await _audit(
        request, action="key.revoke", resource_type="key", resource_id=str(key_id), details={"revoked": revoked}
    )
    return {"revoked": revoked}


def _like_literal_escape(needle: str) -> str:
    """Escape the LIKE/ILIKE metacharacters so the enrollment filter matches
    the needle LITERALLY (audit 2026-11-10 P3). The query is parameterised
    (core.keys.list_keys), but a needle carrying % or _ still silently
    broadened the match — searching "100%" matched every label containing
    "100". Postgres's default LIKE escape character is the backslash, so the
    pattern side needs no ESCAPE clause; the backslash itself is escaped
    first so an existing one is never read as an escape."""
    return needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/keys")
async def list_keys_endpoint(
    _: AdminDep,
    include_revoked: bool = False,
    enrollment_id: uuid.UUID | None = None,
    enrollment: str | None = None,
) -> list[dict[str, Any]]:
    """List keys across all users. Hashes are never included in projections.
    Revoked keys are hidden unless include_revoked=true (their ledger rows
    remain — history stays attributable).

    Each row carries its `budget_status` (token + USD budgets with current
    spend) — ONE grouped query per budget kind for the whole page
    (budget_status_many; audit finding 6: the per-key loop ran 2 ledger
    aggregates per key — ~401 sequential queries at 200 keys — against the
    pool the data plane shares).

    Enrollment filters (team-leader wave, both optional and AND-ed):
    `enrollment_id` narrows to the keys minted from one enrollment;
    `enrollment` is a case-insensitive SUBSTRING match on the enrollment
    label ("show me everything minted from the *station* codes"). Forwarded
    to core.keys.list_keys — the JOIN and the ILIKE live there; this route
    trims the needle so an all-whitespace search is a no-filter call, and
    escapes the LIKE wildcards so a label metacharacter in the needle is
    matched literally (audit 2026-11-10 P3), not read as a pattern.
    """
    needle = enrollment.strip() if enrollment else ""
    # Wildcards escaped (audit 2026-11-10 P3) and trimmed to 50 BEFORE the
    # escape: each metacharacter at most doubles when escaped, so the escaped
    # needle stays within the 100-char cap core.keys.list_keys re-applies —
    # trimming AFTER escaping could cut a "\%" pair in half and leave a lone
    # trailing backslash that eats the pattern's closing "%".
    rows = await list_keys(
        include_revoked=include_revoked,
        enrollment_id=enrollment_id,
        enrollment_search=_like_literal_escape(needle[:50]) or None,
    )
    statuses = await budget_status_many([r["id"] for r in rows])
    for row in rows:
        row["budget_status"] = statuses.get(row["id"], [])
    return rows


class KeyPatch(BaseModel):
    """Partial key update — all fields optional; only provided ones change.

    Identity material is deliberately ABSENT: key_hash / key_prefix never
    appear in the UPDATE or the response (rotate = reissue, fleet
    convention; editing a hash would be a self-inflicted outage).
    """

    name: str | None = Field(None, min_length=1, max_length=200, pattern=_NAME_PATTERN)
    scopes: list[str] | None = None
    allowed_models: list[str] | None = None
    rate_limit_rpm: int | None = Field(None, gt=0)
    rate_limit_tpm: int | None = Field(None, gt=0)
    max_concurrent: int | None = Field(None, ge=0)
    # Explicit null (in the JSON body) clears the expiry; omitted = untouched
    # (distinguished via model_fields_set below).
    expires_at: datetime | None = None
    # TRUE = the tool relay engages without the X-PCAI-Execute-Tools header
    # (for off-cluster consumers like sproket); the header still overrides.
    relay_default: bool | None = None
    # TRUE = relayed streams carry the in-stream {"pcai": …} telemetry
    # events (RFC-PER-KEY-STREAM-EVENTS); flipping OFF serves strict
    # validating clients a byte-clean OpenAI-spec stream. Live immediately
    # (keys are read per request).
    stream_pcai_events: bool | None = None
    # MCP-surface admin opt-in (P0-3): the admin_* hard stop reads this flag
    # per request (keys authenticate from Postgres on every call), so a
    # PATCH is live immediately — same as every other column here. The
    # default-False control is preserved: omitted = untouched, and False
    # (explicit) is always accepted so an operator can strip the flag.
    mcp_admin: bool | None = None


@router.patch("/keys/{key_id}")
async def patch_key(key_id: uuid.UUID, body: KeyPatch, request: Request, _: AdminDep) -> dict[str, Any]:
    """Edit a key's limits/scopes/expiry IN PLACE (gaps P4).

    Keys are read from Postgres per request (core.keys.authenticate), so
    edits are live immediately — no reissue, no client migration, no
    gateway restart. The plaintext key and its hash/prefix are untouched.
    """
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    if body.scopes is not None:
        _check_scopes(body.scopes)
    if body.allowed_models is not None:
        _check_list_len(body.allowed_models, "allowed_models")
    sets: list[str] = []
    args: list[Any] = []
    for col in (
        "name",
        "scopes",
        "allowed_models",
        "rate_limit_rpm",
        "rate_limit_tpm",
        "max_concurrent",
        "relay_default",
        "stream_pcai_events",
        "mcp_admin",
    ):
        val = getattr(body, col)
        if val is not None:
            args.append(val)
            sets.append(f"{col} = ${len(args)}")
    if "expires_at" in body.model_fields_set:
        args.append(body.expires_at)
        sets.append(f"expires_at = ${len(args)}")
    if not sets:
        raise HTTPException(400, "no editable fields provided")
    # column names above are a fixed tuple, never user input
    row = await db.fetchrow(
        f"UPDATE api_keys SET {', '.join(sets)} WHERE id = ${len(args) + 1} "
        "RETURNING id, user_id, name, scopes, allowed_models, rate_limit_rpm, "
        "rate_limit_tpm, max_concurrent, expires_at, relay_default, stream_pcai_events, "
        "mcp_admin",
        *args,
        key_id,
    )
    assert row is not None
    _invalidate_key_caches()
    # details: ONLY the fields the PATCH actually set (body.model_fields_set
    # is the diff — the trail records the change, not the row).
    await _audit(
        request,
        action="key.patch",
        resource_type="key",
        resource_id=str(key_id),
        details={field: getattr(body, field) for field in sorted(body.model_fields_set)},
    )
    return dict(row)


@router.post("/keys/{key_id}/rotate", status_code=201)
async def rotate_key(key_id: uuid.UUID, _: AdminDep, request: Request) -> KeyRotated:
    """Rotate a key: mint a NEW key with the SAME name and attributes, then
    revoke the old one. The new plaintext is returned HERE exactly once —
    the only copy that will ever exist (the DB keeps only the SHA-256 hash;
    there is no recovery path, same convention as POST /keys).

    Attributes carried over verbatim from the old row: name, scopes,
    allowed_models, rate_limit_rpm/tpm, max_concurrent, expires_at,
    relay_default — AND the mcp_tool_acls grant rows (allow AND deny) AND
    the mcp_server_creds per-server credential-override rows (the memory
    dataset/password identity) AND the identity binding (subject_id /
    bound_via / bound_at, Phase A).

    WHY the grants carry-over (2026-09-18 incident): a rotated key dropped
    from ~102 federated tools to 2. The mcp_tool_acls rows are keyed by
    key_id, and rotation mints a NEW key_id — so without a copy, the fresh
    id started with ZERO grants and the fleet's default-deny federation
    policy left every tool refused; live sessions broke. Federation grants
    are part of a key's IDENTITY (like scopes), not a per-rotation choice,
    so the server now carries them over itself. The console's post-rotate
    client-side grant copy becomes a harmless idempotent no-op: it re-PUTs
    the same (server, tool) pairs it reads off the old id, and a replace-all
    PUT with an identical pair set lands the same end state. Budgets stay
    console-copied (ledger-anchored, per the original contract).

    The copy is ONE statement between create and revoke
    (`INSERT ... SELECT`), so it preserves allowed=FALSE rows verbatim —
    a deny row documents a deliberate exception and losing it would
    resurrect the grant the operator had turned off. Response
    `grants_copied` reports how many rows landed on the new key.

    WHY create-first-then-revoke, as two writes rather than one transaction:
    the ordering guarantees every partial failure OVER-provisions, never
    under-provisions.
      - a crash between the two writes leaves the new key active alongside
        the old — harmless duplication the operator closes by revoking the
        old id (DELETE /admin/keys/{key_id}) immediately after;
      - the reverse order (revoke-then-create) is strictly worse: a crash
        there strands every client of the old key on 401s with no
        replacement in hand, and since the plaintext only ever exists in
        the response of the successful create, a revoked old key plus a
        failed create is unrecoverable for that credential.
    Never leave the old key revoked while the new one failed to create.

    Fail closed: unknown id → 404; an already-REVOKED key refuses to rotate
    (409) — a revoked row is audit history the usage ledger points at, not
    a live credential to re-issue from.
    """
    old = await db.fetchrow(
        "SELECT user_id, name, scopes, allowed_models, rate_limit_rpm, "
        "rate_limit_tpm, max_concurrent, expires_at, relay_default, "
        "stream_pcai_events, mcp_admin, revoked_at, spend_ancestors, "
        "subject_id, bound_via, bound_at, enrollment_id, key_group "
        "FROM api_keys WHERE id = $1",
        key_id,
    )
    if old is None:
        raise HTTPException(404, f"key {key_id} not found")
    if old["revoked_at"] is not None:
        raise HTTPException(409, f"key {key_id} is already revoked — rotating a revoked key is refused")
    plaintext, key_hash = generate_key()
    # Same INSERT shape as POST /keys, but the values come from the OLD row,
    # not the request and not the profile's current defaults — a profile
    # edit since the key was created must not silently re-limit this key
    # under the cover of a rotation. subject_id/bound_via/bound_at join the
    # explicit column list (Phase A): rotation enumerates columns, so a
    # binding NOT named here would be silently stripped — the exact
    # grants-carry-over bug class (2026-09-18), this time for identity. An
    # unbound key carries NULL/'' /NULL verbatim (no behavior change).
    #
    # ONE TRANSACTION (audit finding 5): create → grants → creds → revoke
    # used to be four separate module-pool writes with a check-then-act gap
    # on the revoked_at read above — a crash mid-flow left duplicate live
    # keys with half-copied grants, and two concurrent rotates could both
    # pass the revoked check and mint two live keys from one credential.
    # The transaction closes both: any failure rolls EVERYTHING back (the
    # caller retries clean), and the revoke below is now conditional
    # (WHERE revoked_at IS NULL) so the second concurrent rotate's revoke
    # no-ops against the already-revoked row and its INSERT of a second
    # live key is the only remaining (and detectable — old_revoked=False)
    # window, narrowed from "any interleaving" to "both passed the same
    # pre-check race", which the conditional revoke + audit row surfaces.
    async with db.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "INSERT INTO api_keys (user_id, name, key_hash, key_prefix, scopes, "
            "allowed_models, rate_limit_rpm, rate_limit_tpm, expires_at, relay_default, "
            "stream_pcai_events, max_concurrent, spend_ancestors, subject_id, bound_via, "
            "bound_at, mcp_admin, enrollment_id, key_group) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19) RETURNING id",
            old["user_id"],
            old["name"],
            key_hash,
            plaintext[:10],
            list(old["scopes"]),
            list(old["allowed_models"]),
            old["rate_limit_rpm"],
            old["rate_limit_tpm"],
            old["expires_at"],
            old["relay_default"],
            old["stream_pcai_events"],
            old["max_concurrent"],
            # Spend lineage: the new key INHERITS the old key's ancestors and
            # APPENDS the old key itself — the budget gates sum the whole
            # chain, so in-window spend survives rotation (the budget-reset
            # bypass fix). Rotation enumerates INSERT columns explicitly; a
            # lineage NOT named here would be silently stripped — the exact
            # grants-carry-over bug class (2026-09-18), this time for spend.
            list(old["spend_ancestors"] or []) + [key_id],
            old["subject_id"],
            old["bound_via"],
            old["bound_at"],
            # mcp_admin carries over like relay_default: an identity attribute
            # of the credential the admin rotated deliberately — silently
            # stripping it would be the grants-carry-over bug class again
            # (2026-09-18), this time for the admin flag.
            # .get (not [..]): the row is an asyncpg Record in production but a
            # plain dict in the test fakes, and a MISSING column must degrade to
            # the fail-closed default rather than raise mid-rotation.
            old.get("mcp_admin", False),
            # Team membership (team leader tier) carries over like every other
            # identity attribute — and here it is not cosmetic: a rotated key
            # that loses enrollment_id silently LEAVES its team. Its ledger
            # rows stop counting in teams.team_spend (which matches on
            # k.enrollment_id, so the enrollment's HARD cap under-counts and
            # the team can overspend), it vanishes from the leader's console
            # (list_keys' enrollment filter), and its budget rows are still
            # copied — an allocation the envelope can no longer see. Exactly
            # the "rotation enumerates columns" bug class the docstring above
            # warns about, this time for team membership.
            # .get: production rows are asyncpg Records, test fakes are dicts,
            # and a missing column must degrade to "no team" (None), never
            # raise mid-rotation.
            old.get("enrollment_id"),
            # KEY GROUP (2026-11-03): the new credential joins the OLD one's
            # group, so saved conversations (and anything else group-scoped)
            # survive the rotation. Rotation enumerates INSERT columns — a
            # group NOT named here would silently orphan the user's history,
            # the exact "rotation enumerates columns" bug class documented
            # above (2026-09-18 grants, 2026-10-09 spend, this time history).
            # .get + the old id fallback: a fake/pre-column row degrades to
            # "its own group", which is still a valid group of one.
            old.get("key_group") or key_id,
        )
        assert row is not None  # INSERT ... RETURNING always yields a row
        new_id: uuid.UUID = row["id"]
        # Grant carry-over: copy EVERY mcp_tool_acls row (allow AND deny) onto
        # the new key_id in one INSERT..SELECT — after the new key exists (FK)
        # and before the revoke. Default-deny federation means missing grants =
        # every tool refused, so the copy must land before the old key
        # disappears. (Everything below runs INSIDE the transaction opened
        # above — the whole rotation is atomic now; the historical
        # over-provision-on-crash rationale is superseded by all-or-nothing.)
        grant_tag = await conn.execute(
            "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
            "SELECT $1, server, tool, allowed FROM mcp_tool_acls WHERE key_id = $2",
            new_id,
            key_id,
        )
        # asyncpg's execute returns the command tag ("INSERT 0 <n>"): n = rows
        # copied (0 = the old key held no grant rows). fetchval would NOT work
        # here — an INSERT..SELECT without RETURNING yields no result set, so
        # it returns None regardless of rows written; the tag is the count.
        try:
            grants_copied = int(grant_tag.split()[-1])
        except (AttributeError, ValueError):
            grants_copied = 0
        # Credential-override carry-over: same identity argument as the grants
        # above (mcp_server_creds = the memory-MCP dataset/password identity,
        # Fernet ciphertext keyed by (key_id, server_name), key-INDEPENDENT —
        # a straight INSERT..SELECT preserves it verbatim). One statement;
        # UNIQUE (key_id, server_name) cannot collide on a fresh id.
        creds_tag = await conn.execute(
            "INSERT INTO mcp_server_creds (key_id, server_name, headers_enc) "
            "SELECT $1, server_name, headers_enc FROM mcp_server_creds WHERE key_id = $2",
            new_id,
            key_id,
        )
        try:
            creds_copied = int(creds_tag.split()[-1])
        except (AttributeError, ValueError):
            creds_copied = 0
        # Budget LIMIT carry-over (the budget-reset bypass fix): copy BOTH
        # budget families' limit rows onto the new key_id in the same
        # transaction. Before this, the SERVER never copied budgets — the
        # console re-applied them client-side and a raw-API rotate left the
        # new key with ZERO budget rows (unlimited) even ignoring the spend
        # reset. The console's post-rotate re-POST stays an idempotent
        # no-op: a replace-all PUT with the identical (model, period, limit)
        # set lands the same end state. Spend itself is carried by
        # spend_ancestors above — the limits define the ceiling, the
        # lineage carries the consumption.
        budgets_copied = 0
        for btable, bcols, bselect in (
            ("budgets", "model, period, limit_tokens", "model, period, limit_tokens"),
            ("cost_budgets", "model, period, limit_usd", "model, period, limit_usd"),
        ):
            b_tag = await conn.execute(
                f"INSERT INTO {btable} (key_id, {bcols}) "
                f"SELECT $1, {bselect} FROM {btable} WHERE key_id = $2 "
                "ON CONFLICT (key_id, model, period) DO NOTHING",
                new_id,
                key_id,
            )
            try:
                budgets_copied += int(b_tag.split()[-1])
            except (AttributeError, ValueError):
                pass
        # Conditional revoke (audit finding 5 — closes the concurrent-rotate
        # race as far as a single statement can): only a still-live row is
        # revoked; a concurrent rotate that already revoked it no-ops here.
        revoke_row = await conn.fetchrow(
            "UPDATE api_keys SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL RETURNING id",
            key_id,
        )
        revoked = revoke_row is not None
    if not revoked:
        log.warning("rotate: old key %s was already revoked when the revoke ran (new key %s live)", key_id, new_id)
    # Both the new key row and the old key's revocation are committed: drop
    # this pod's auth + ordering caches.
    _invalidate_key_caches()
    # One audit row for the rotation as a WHOLE (old→new linkage in details);
    # key.revoke for the old id is implied by old_key_id — two rows would
    # double-count one operator action.
    await _audit(
        request,
        action="key.rotate",
        resource_type="key",
        resource_id=str(key_id),
        details={
            "new_key_id": str(new_id),
            "old_revoked": revoked,
            "grants_copied": grants_copied,
            "creds_copied": creds_copied,
            "budgets_copied": budgets_copied,
        },
    )
    return KeyRotated(
        id=new_id,
        key=plaintext,
        key_prefix=plaintext[:10],
        old_key_id=key_id,
        old_revoked=revoked,
        grants_copied=int(grants_copied),
        creds_copied=int(creds_copied),
        budgets_copied=int(budgets_copied),
        subject_id=old["subject_id"],
        bound_via=old["bound_via"] or "",
    )


# ---------------------------------------------------------------------------
# self-mint eligibility (SSO self-mint, admin-governed)
# ---------------------------------------------------------------------------


class SelfMintEligibility(BaseModel):
    """The PUT /keys/self-mint-eligibility body. EXACTLY ONE selector —
    user_id (the console's row anchor) OR subject (the browser identity
    string the for-me flow presents) — a request carrying both (or
    neither) is a 400, never an ambiguous write."""

    user_id: uuid.UUID | None = None
    subject: str | None = Field(default=None, min_length=1, max_length=200)
    allowed: bool

    @field_validator("subject")
    @classmethod
    def _clean_subject(cls, v: str | None) -> str | None:
        # the same hygiene every caller-supplied subject gets (trim, drop
        # control chars, cap 200) — a blocked-subject write must target
        # the SAME string the mint lookup will read
        return normalize_subject(v) or None if v is not None else None


@router.get("/keys/self-mint-eligibility")
async def list_self_mint_eligibility(_: AdminDep) -> list[dict[str, Any]]:
    """List every user's self-mint eligibility (the console's column).

    Joined with the users' bound subjects (a user may hold several subject
    bindings over its key set — the LIST carries them all so an operator
    can see exactly which browser identities each row governs). Rows sort
    by user name (the console's stable scan order).

    WRITE-SIDE NOTE: this endpoint and PUT
    below are the flag's only writers; the ENFORCEMENT read is
    routes_identity._self_mint_allowed_for_subject — LIVE, reading
    users.self_mint_enabled through the SAME selector this write targets
    (the newest non-revoked sso-create key of the oauth2-proxy subject;
    audit P1-2 — the selectors were aligned after the original
    divergence let a block land on a user row the mint never consulted)."""
    rows = await db.fetch(
        """
        SELECT u.id AS user_id, u.name AS user_name, u.self_mint_enabled,
               COALESCE(array_agg(s.subject) FILTER (WHERE s.subject IS NOT NULL), '{}') AS subjects
        FROM users u
        LEFT JOIN api_keys k ON k.user_id = u.id
        LEFT JOIN subjects s ON s.id = k.subject_id
        GROUP BY u.id, u.name, u.self_mint_enabled
        ORDER BY u.name, u.id
        """
    )
    return [
        {
            "user_id": str(r["user_id"]),
            "user_name": r["user_name"],
            "self_mint_enabled": bool(r["self_mint_enabled"]),
            "subjects": list(r["subjects"]),
        }
        for r in rows
    ]


@router.put("/keys/self-mint-eligibility")
async def set_self_mint_eligibility(body: SelfMintEligibility, request: Request, _: AdminDep) -> dict[str, Any]:
    """Allow/block ONE user's SSO self-mint (the admin-governance half of
    the browser self-service door).

    The write targets the USER row (self_mint_enabled); a subject selector
    resolves to its user THROUGH the binding (subject → newest key →
    user) so the operator can block by the browser identity they see in
    audit lines. 404 when the selector matches nothing. The enforcement
    read lives in routes_identity._self_mint_allowed_for_subject (z2's
    function, the ONE lookup both the probe and the mint consult — an
    audit line and a blocked mint can never disagree about who's blocked).

    ENFORCEMENT STATUS: the read-side lookup is LIVE (routes_identity
    reads users.self_mint_enabled through the same selector this write
    targets — see the aligned UPDATE below, audit P1-2). This endpoint
    PERSISTS the flag; the GET list and the console toggle report it
    faithfully, and the mint/probe consult it. test_admin_selfmint.py
    pins the end-to-end data flow."""
    if body.user_id is not None and body.subject is not None:
        raise HTTPException(400, "pass either user_id or subject, not both")
    if body.user_id is None and body.subject is None:
        raise HTTPException(400, "pass user_id or subject")
    if body.user_id is not None:
        row = await db.fetchrow(
            "UPDATE users SET self_mint_enabled = $2 WHERE id = $1 RETURNING id, name, self_mint_enabled",
            body.user_id,
            body.allowed,
        )
    else:
        assert body.subject is not None
        # subject → its user: through the binding the mint flow itself
        # reads (subjects UNIQUE (idp, subject); the binding's user is the
        # key holder — an SSO-created key's user IS the per-subject user).
        row = await db.fetchrow(
            """
            UPDATE users SET self_mint_enabled = $2 WHERE id = (
                -- Selector MUST mirror routes_identity._SELF_MINT_ELIGIBILITY_SQL
                -- (audit P1-2): the read gates the mint through the newest
                -- non-revoked sso-create key of the oauth2-proxy subject; a write
                -- through any other key (enrollment/self-asserted, revoked) would
                -- flag a user row the mint never consults — a control that
                -- reports success and does nothing.
                SELECT k.user_id FROM api_keys k
                JOIN subjects s ON s.id = k.subject_id
                WHERE s.subject = $1
                  AND s.idp = 'oauth2-proxy'
                  AND k.bound_via = 'sso-create'
                  AND k.revoked_at IS NULL
                ORDER BY k.created_at DESC, k.id DESC
                LIMIT 1
            ) RETURNING id, name, self_mint_enabled
            """,
            body.subject,
            body.allowed,
        )
    if row is None:
        raise HTTPException(404, "user not found for the given selector")
    _invalidate_key_caches()
    await _audit(
        request,
        action="key.self_mint_eligibility",
        resource_type="user",
        resource_id=str(row["id"]),
        details={
            "user": row["name"],
            "allowed": body.allowed,
            "by_subject": body.subject is not None,
        },
    )
    return {
        "user_id": str(row["id"]),
        "user_name": row["name"],
        "self_mint_enabled": bool(row["self_mint_enabled"]),
    }


@router.post("/keys/{key_id}/budgets")
async def replace_budgets(key_id: uuid.UUID, body: BudgetsReplace, request: Request, _: AdminDep) -> dict[str, Any]:
    """Replace ALL budgets on a key in one transaction.

    WHY replace-all: budgets are DECLARATIVE state (the operator's desired
    limit set), not an event log — partial updates would leave stale limits
    interleaved with new ones. One transaction (delete + executemany) makes
    the swap atomic: a reader either sees the old set or the new one, never
    a half-applied mix.
    """
    _check_list_len(body.budgets, "budgets")
    if not body.budgets:
        raise HTTPException(400, "budgets list must not be empty (DELETE not supported here)")
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    for b in body.budgets:
        if b.period not in VALID_PERIODS:
            raise HTTPException(400, f"period must be one of {sorted(VALID_PERIODS)}")
        has_tokens = b.limit_tokens is not None
        has_usd = b.limit_usd is not None
        if has_tokens == has_usd:  # exactly one limit per entry
            raise HTTPException(400, "each budget needs exactly one of limit_tokens / limit_usd")
        if has_tokens and b.limit_tokens is not None and b.limit_tokens <= 0:
            raise HTTPException(400, "limit_tokens must be > 0")
        if has_usd and b.limit_usd is not None and b.limit_usd <= 0:
            raise HTTPException(400, "limit_usd must be > 0")
        # Column bounds (the same limits core.budgets.split_preset_budgets
        # enforces for profile presets): past these the INSERT itself fails, so
        # the operator gets a named 400 instead of a 500 from asyncpg.
        if has_tokens and b.limit_tokens is not None and b.limit_tokens > MAX_LIMIT_TOKENS:
            raise HTTPException(400, f"limit_tokens exceeds the column maximum {MAX_LIMIT_TOKENS}")
        if has_usd and b.limit_usd is not None and b.limit_usd > MAX_LIMIT_USD:
            raise HTTPException(400, f"limit_usd exceeds the column maximum {MAX_LIMIT_USD}")
    token_rows = [(key_id, b.model, b.period, b.limit_tokens) for b in body.budgets if b.limit_tokens is not None]
    usd_rows = [(key_id, b.model, b.period, b.limit_usd) for b in body.budgets if b.limit_usd is not None]
    async with db.acquire() as conn, conn.transaction():
        # REPLACE-ALL across BOTH kinds (declarative state)
        await conn.execute("DELETE FROM budgets WHERE key_id = $1", key_id)
        await conn.execute("DELETE FROM cost_budgets WHERE key_id = $1", key_id)
        if token_rows:
            await conn.executemany(
                "INSERT INTO budgets (key_id, model, period, limit_tokens) "
                "VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (key_id, model, period) DO UPDATE SET limit_tokens = $4",
                token_rows,
            )
        if usd_rows:
            await conn.executemany(
                "INSERT INTO cost_budgets (key_id, model, period, limit_usd) "
                "VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (key_id, model, period) DO UPDATE SET limit_usd = $4",
                usd_rows,
            )
    _invalidate_key_caches()
    await _audit(
        request,
        action="budget.set",
        resource_type="key",
        resource_id=str(key_id),
        # the SPEC (model/period/kind), not the parsed rows — the budgets
        # table itself is the durable state; the trail records the request.
        details={"budgets": [b.model_dump() for b in body.budgets]},
    )
    return {"key_id": str(key_id), "budgets": await budget_status(key_id)}


# ---------------------------------------------------------------------------
# usage
# ---------------------------------------------------------------------------


@router.get("/keys/{key_id}/usage")
async def key_usage(key_id: uuid.UUID, _: AdminDep) -> dict[str, Any]:
    """Per-key view: current budget windows plus the 50 most recent ledger rows."""
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    # P10 unit-aware billing: billable_units/unit_kind ride the projection —
    # the quantity the row billed and its unit name (NULL on legacy token
    # rows: 'measured as always').
    recent = await db.fetch(
        "SELECT id, model, endpoint, prompt_tokens, completion_tokens, total_tokens, "
        "status, latency_ms, request_id, ts, billable_units, unit_kind FROM usage_ledger "
        "WHERE key_id = $1 ORDER BY ts DESC LIMIT 50",
        key_id,
    )
    return {"budgets": await budget_status(key_id), "recent": [dict(r) for r in recent]}


USAGE_GROUP_BYS = {"key", "model", "tenant", "day", "subject"}


def _billable_tokens_sql(alias: str) -> str:
    """The BUDGET expression for token spend (2026-10-30).

    The usage tables' "Billed tokens" column means "what period budgets
    consumed" — so it must use the gate's OWN expression: cached tokens at the
    configured exemption (0.9 = 10% weight) times the off-peak billing fraction.
    Imported rather than re-spelled, so the console, the team bar and the gate can
    never tell two different stories about one number.
    """
    return _budget_token_expr(alias)


def _usage_filter_sql(
    since_dt: datetime,
    until_dt: datetime,
    *,
    key_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    model: str | None = None,
    status: str | None = None,
) -> tuple[str, list[Any]]:
    """Build the WHERE clause + bind args shared by the /usage ledger queries.

    The time bounds are ALWAYS bound ($N::timestamptz) and come after the
    optional filters, so the positional placeholders keep matching the arg
    list for every filter combination. Callers append the LIMIT arg next.
    """
    conds: list[str] = []
    args: list[Any] = []
    if key_id is not None:
        args.append(key_id)
        conds.append(f"l.key_id = ${len(args)}")
    if user_id is not None:
        args.append(user_id)
        conds.append(f"k.user_id = ${len(args)}")
    if model is not None:
        args.append(model)
        conds.append(f"l.model = ${len(args)}")
    if status is not None:
        args.append(status)
        conds.append(f"l.status = ${len(args)}")
    args.append(since_dt)
    conds.append(f"l.ts >= ${len(args)}::timestamptz")
    args.append(until_dt)
    conds.append(f"l.ts <= ${len(args)}::timestamptz")
    where = f"WHERE {' AND '.join(conds)}" if conds else ""
    return where, args


async def _usage_ledger_payload(
    since_dt: datetime,
    until_dt: datetime,
    *,
    capped: int,
    key_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    model: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """The plain (ungrouped) ledger row list for one window.

    Live /usage and the console-cache loader share this query (the endpoint
    wraps it with CSV rendering and the cache around it); the per-row
    projection is the wire contract the console renders, so it stays identical
    on both paths.
    """
    where, args = _usage_filter_sql(since_dt, until_dt, key_id=key_id, user_id=user_id, model=model, status=status)
    args.append(capped)
    rows = await db.fetch(
        f"""
        SELECT l.id, l.key_id, l.model, l.endpoint, l.prompt_tokens,
               l.completion_tokens, l.total_tokens, l.status, l.latency_ms,
               l.request_id, l.ts,
               -- cached_tokens / cost_usd / billing_fraction were MISSING from
               -- this projection while the console rendered all three: every row
               -- showed a hard 0 for cached and a bare dash for cost, which reads
               -- as "the upstream never caches and nothing is priced" — the
               -- opposite of the truth (98.4% of input tokens are cache-served
               -- fleet-wide). The rollups above always summed these columns; only
               -- the per-row view dropped them, so the two halves of the same tab
               -- disagreed with each other.
               l.cached_tokens, l.cost_usd, l.billing_fraction,
               -- P10: the unit the row billed in (NULL on legacy measured-
               -- token rows) and the quantity, so a 'second'/'char_estimate'
               -- row reads as what it is instead of as a token count.
               l.billable_units, l.unit_kind,
               k.name AS key_name, k.key_prefix AS key_prefix,
               u.name AS user_name, t.name AS tenant_name,
               k.bound_via AS bound_via, s.subject AS subject, s.idp AS subject_idp
        FROM usage_ledger l
        LEFT JOIN api_keys k ON k.id = l.key_id
        LEFT JOIN users u ON u.id = k.user_id
        LEFT JOIN tenants t ON t.id = u.tenant_id
        LEFT JOIN subjects s ON s.id = k.subject_id
        {where}
        ORDER BY l.ts DESC LIMIT ${len(args)}
        """,
        *args,
    )
    return [dict(r) for r in rows]


@router.get("/usage")
async def usage(
    _: AdminDep,
    response: Response,
    limit: int = 100,
    key_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    model: str | None = None,
    status: str | None = None,
    since: str | None = None,
    until: str | None = None,
    group_by: str | None = None,
    format: str = "json",
    level: str | None = None,
    refresh: bool = False,
) -> Any:
    """Ledger explorer (gaps P2 backend): last N rows across all keys with
    optional filters (key_id/model/status/since/until), an ACTOR join
    (key_name/key_prefix/user_name/tenant_name — "who called what when"),
    GROUP BY rollups (key|model|tenant|day), and CSV export
    (format=csv -> text/csv + Content-Disposition attachment).

    Window (audit ADMIN-13): the same _bounded_window the summary/timeseries
    siblings enforce — 30-day default, 366-day cap, naive datetimes rejected
    — applies to EVERY path incl. group_by (the ledger is never pruned; an
    unbounded aggregate stalls tenant traffic on every console refresh).

    The 1000-row cap from the original handler is kept as the export bound.

    Console cache (2026-12-16): with level=24h|7d|max (or a legacy since-only
    window that lands on a main level), the plain JSON list is served from /
    refreshed into the shared Postgres console_cache (core/console_cache.py);
    refresh=1 bypasses the read and recomputes live. CSV exports and group_by
    rollups are one-off shapes and stay live; X-PCAI-Cache* response headers
    report hit/miss/refresh/disabled/bypass.
    """
    if group_by is not None and group_by not in USAGE_GROUP_BYS:
        raise HTTPException(400, f"group_by must be one of {sorted(USAGE_GROUP_BYS)}")
    if format not in ("json", "csv"):
        raise HTTPException(400, "format must be 'json' or 'csv'")
    # An empty filter string is "no filter", never a literal l.model = '' / l.status = ''
    # (which would 400 or, worse, share the unfiltered cache key while returning
    # filtered rows on a miss -> cache poisoning). Normalize BEFORE key+SQL.
    model = model or None
    status = status or None
    resolved_level, since_dt, until_dt = _resolve_console_window(level, since, until)
    capped = max(1, min(limit, 1000))

    if resolved_level is not None and format == "json" and group_by is None:
        key = console_cache.make_key(
            "usage_ledger",
            resolved_level,
            limit=capped,
            user_id=str(user_id or ""),
            key_id=str(key_id or ""),
            model=model or "",
            status=status or "",
        )
        body, meta = await console_cache.get_or_compute(
            key,
            lambda: _usage_ledger_payload(
                since_dt,
                until_dt,
                capped=capped,
                key_id=key_id,
                user_id=user_id,
                model=model,
                status=status,
            ),
            refresh=refresh,
            level=resolved_level,
        )
        _set_cache_headers(response, meta, resolved_level, refresh=refresh)
        return body
    # CSV exports and grouped rollups are never cached: the response is a
    # one-off shape, so it stays live (on the resolved level window when
    # level= was given). Say so explicitly in the cache diagnostic header.
    response.headers["X-PCAI-Cache"] = "bypass"

    if group_by is not None:
        where, args = _usage_filter_sql(since_dt, until_dt, key_id=key_id, user_id=user_id, model=model, status=status)
        # SELECT and GROUP BY carry SEPARATE expressions (audit 2026-11-10
        # P1-1): four of the five dimensions alias in the projection
        # ("expr AS alias"), and PostgreSQL's group_by_item accepts only
        # a_expr — GROUP BY "x AS y" is a syntax error, which made 4 of the
        # 5 group_by modes 500. One dict of (select_dims, group_dims) pairs;
        # the bare group expressions are exactly the aliased ones.
        dims_by_group: dict[str, tuple[str, str]] = {
            "key": (
                "l.key_id, k.name AS key_name, k.key_prefix AS key_prefix",
                "l.key_id, k.name, k.key_prefix",
            ),
            "model": ("l.model", "l.model"),
            "tenant": ("t.id AS tenant_id, t.name AS tenant_name", "t.id, t.name"),
            "day": ("date_trunc('day', l.ts) AS day", "date_trunc('day', l.ts)"),
            # Phase A identity: subject projection via the key→subject FK
            # (read-time LEFT JOIN — the binding is immutable after
            # issuance, so the join is faithful; unbound keys group under a
            # NULL subject — "no subject" is an honest bucket, not an error).
            "subject": (
                "k.subject_id, s.subject AS subject, s.idp AS subject_idp, s.kind AS subject_kind",
                "k.subject_id, s.subject, s.idp, s.kind",
            ),
        }
        select_dims, group_dims = dims_by_group[group_by]
        args.append(capped)
        lim = f"${len(args)}"
        rows = await db.fetch(
            f"""
            SELECT {select_dims},
                   count(*)                                      AS requests,
                   COALESCE(SUM(l.prompt_tokens), 0)             AS input_tokens,
                   COALESCE(SUM(l.completion_tokens), 0)         AS output_tokens,
                   COALESCE(SUM(l.cached_tokens), 0)             AS cached_tokens,
                   count(*) FILTER (WHERE l.status = 'cache_hit') AS cache_hits,
                   COALESCE(SUM(l.cost_usd), 0)::float           AS cost_usd,
                   -- P10 unit-aware billing: summed units + the distinct unit
                   -- kinds behind them (all-NULL kinds aggregate to NULL — the
                   -- legacy measured-token shape, shown as such).
                   COALESCE(SUM(l.billable_units), 0)::float     AS billable_units,
                   string_agg(DISTINCT l.unit_kind, ',')         AS unit_kinds
            FROM usage_ledger l
            LEFT JOIN api_keys k ON k.id = l.key_id
            LEFT JOIN users u ON u.id = k.user_id
            LEFT JOIN tenants t ON t.id = u.tenant_id
            LEFT JOIN subjects s ON s.id = k.subject_id
            {where}
            GROUP BY {group_dims}
            ORDER BY requests DESC
            LIMIT {lim}
            """,
            *args,
        )
        out = [dict(r) for r in rows]
        if format == "csv":
            # _csv_response builds a fresh Response, so the bypass header set on
            # the injected `response` above would be lost — stamp it here.
            csv_resp = _csv_response(out, f"usage-by-{group_by}.csv")
            csv_resp.headers["X-PCAI-Cache"] = "bypass"
            return csv_resp
        return out

    out = await _usage_ledger_payload(
        since_dt, until_dt, capped=capped, key_id=key_id, user_id=user_id, model=model, status=status
    )
    if format == "csv":
        csv_resp = _csv_response(out, "usage.csv")
        csv_resp.headers["X-PCAI-Cache"] = "bypass"
        return csv_resp
    return out


def _csv_response(rows: list[dict[str, Any]], filename: str) -> Response:
    """CSV rendering of ledger rows: same columns as the JSON projection."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    if rows:
        writer.writerow(rows[0].keys())
        for r in rows:
            writer.writerow([_csv_cell(r[k]) for k in rows[0]])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(v: Any) -> Any:
    """UUIDs/datetimes render via str(); dicts/lists serialize as JSON.

    STRINGS are guarded against spreadsheet formula injection (audit
    finding 10b): a cell starting with =, +, -, @, TAB or CR executes as a
    formula when an admin opens the export in Excel/LibreOffice (data exfil
    via HYPERLINK, DDE in permissive configs). Reachable attacker-influenced
    values include tenant/user/key names and self-asserted enrollment
    subjects — the OWASP escape (prefix a ') neutralizes all of them. The
    prefixed cell displays the original text in every spreadsheet app.
    """
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    if isinstance(v, str) and v.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + v
    return v


# ---------------------------------------------------------------------------
# admin audit trail — read surface (the writes happen at every mutating route)
# ---------------------------------------------------------------------------

AUDIT_LIMIT_CAP = 500  # hard page bound (default 100) — same discipline as /admin/usage


@router.get("/audit/chain")
async def audit_chain_status(_: AdminDep) -> dict[str, Any]:
    """Verify BOTH hash-chained audit trails (2026-10-26 hardening plan P2-2).

    The executable form of "is my trail still trustworthy?" — the gateway-side
    counterpart of applygate's verify_audit_chain. Walks each table by id ASC
    and re-derives every row_hash from (prev_hash, row fields):

      * ok=false + kind="break"          -> a row's content or row_hash was
                                            edited (TAMPER).
      * ok=false + kind="fork-or-legacy" -> a row is internally consistent but
                                            does not follow its predecessor:
                                            a concurrent-writer fork, or a row
                                            written before chaining existed.
      * first_bad_id names the first offending row, so an auditor can page
        straight to it with GET /admin/audit.
      * anchored=false + anchor_status="anchor-mismatch" -> the HMAC tail
        anchor does not vouch for the walked tail: a full-recompute tamper
        (an edit that re-derives every row_hash consistently) is INVISIBLE
        to the hash walk alone — the anchor is what catches it.

    Read-only; NOT cheap — the verifier walks each never-pruned trail (now
    keyset-paged, but still a FULL pass) on the pool the data plane shares,
    so do not poll this on a loop; call it once per incident or after a
    tamper suspicion (audit 2026-11-10 P2-29). It reports the anchor status
    so a full-recompute tamper is visible, not just a chain break. The
    top-level anchored/anchor_status are the WORST of the two trails; the
    per-trail detail stays in admin_audit / mcp_call_audit. Registered
    ABOVE /audit so the literal path is not shadowed by the /audit
    handler's sibling routes.
    """
    from ..core.chain_audit import verify_admin_audit_chain, verify_mcp_call_chain

    admin_chain = await verify_admin_audit_chain()
    mcp_chain = await verify_mcp_call_chain()
    # Anchor roll-up (worst-of): a mismatch anywhere is a mismatch; an
    # unavailable verifier must not read as a verified anchor. Rank dict, not
    # tuple.index — CORE-3: statuses the old tuple lacked (empty-trail,
    # trail-wiped, anchor-missing, anchor-invalid) made min() raise
    # ValueError and the whole endpoint 500, swallowing the tamper verdict.
    # UNKNOWN statuses rank as the MOST severe so a state this build has
    # never seen fails closed and surfaces, never 500s.
    _ANCHOR_RANK = {
        "anchor-mismatch": 0,
        "trail-wiped": 1,
        "anchor-invalid": 2,
        "anchor-missing": 3,
        "unavailable": 4,
        "no-master-key": 5,
        "empty-trail": 6,
        "unanchored": 7,
        "stale": 8,
        "anchored": 9,
    }
    statuses = [str(c.get("anchor_status") or "unanchored") for c in (admin_chain, mcp_chain)]
    anchor_status = min(statuses, key=lambda s: _ANCHOR_RANK.get(s, -1)) if statuses else "unanchored"
    return {
        "ok": bool(admin_chain.get("ok")) and bool(mcp_chain.get("ok")),
        "anchored": bool(admin_chain.get("anchored")) and bool(mcp_chain.get("anchored")),
        "anchor_status": anchor_status,
        "admin_audit": admin_chain,
        "mcp_call_audit": mcp_chain,
    }


@router.get("/audit")
async def list_audit(
    _: AdminDep,
    limit: int = 100,
    offset: int = 0,
    since: datetime | None = None,
    until: datetime | None = None,
    actor_key_id: int | None = None,
    action: str | None = None,
    resource_type: str | None = None,
    format: str = "json",
) -> Any:
    """The admin mutation audit trail, newest-first (admin-gated like every
    sibling). Filters AND-ed: since/until (ISO timestamps), actor_key_id,
    action (exact match, e.g. 'key.create'), resource_type. Paging via
    LIMIT/OFFSET — default 100 rows, capped at 500; ``offset`` walks deeper
    (the trail is append-only, so deep pages are stable under reads).

    format=csv exports the SAME filtered projection (the /admin/usage CSV
    pattern: text/csv + Content-Disposition attachment) — the artifact an
    auditor takes away.

    APPEND-ONLY note for consumers: rows are immutable and never pruned;
    ts DESC ordering plus the (ts), (actor_key_id, ts), (resource_type,
    resource_id, ts) indexes make the common queries index-only walks.
    """
    if format not in ("json", "csv"):
        raise HTTPException(400, "format must be 'json' or 'csv'")
    capped = max(1, min(limit, AUDIT_LIMIT_CAP))
    offset = max(0, offset)

    conds: list[str] = []
    args: list[Any] = []
    if since is not None:
        args.append(since)
        conds.append(f"ts >= ${len(args)}::timestamptz")
    if until is not None:
        args.append(until)
        conds.append(f"ts <= ${len(args)}::timestamptz")
    if actor_key_id is not None:
        args.append(actor_key_id)
        conds.append(f"actor_key_id = ${len(args)}")
    if action is not None:
        args.append(action)
        conds.append(f"action = ${len(args)}")
    if resource_type is not None:
        args.append(resource_type)
        conds.append(f"resource_type = ${len(args)}")
    where = f"WHERE {' AND '.join(conds)}" if conds else ""

    args.append(capped)
    lim = f"${len(args)}"
    args.append(offset)
    off = f"${len(args)}"
    rows = await db.fetch(
        f"""
        SELECT id, ts, actor_key_id, actor_subject, actor_source, action,
               resource_type, resource_id, details, request_id, source_ip
        FROM admin_audit
        {where}
        ORDER BY ts DESC, id DESC
        LIMIT {lim} OFFSET {off}
        """,
        *args,
    )
    out = []
    for r in rows:
        d = dict(r)
        # details arrives as an asyncpg-decoded JSONB (dict); a legacy/odd
        # TEXT value degrades to {} rather than 500ing the whole page.
        if not isinstance(d.get("details"), dict):
            try:
                d["details"] = json.loads(d.get("details") or "{}")
            except (json.JSONDecodeError, TypeError):
                d["details"] = {}
        out.append(d)
    if format == "csv":
        return _csv_response(out, "admin-audit.csv")
    return out


# ---------------------------------------------------------------------------
# model endpoint pools
# ---------------------------------------------------------------------------


@router.post("/models")
async def upsert_model(body: ModelUpsert, request: Request, _: AdminDep) -> list[str]:
    """Upsert endpoint pool for a virtual model, then resync the router.

    ON CONFLICT (model_name, base_url) keeps (model, endpoint) pairs stable —
    re-submitting a pool updates priority/weight/secret in place instead of
    duplicating rows. The registry refresh makes the change live immediately
    so the operator can verify with the returned model list.
    """
    _check_list_len(body.endpoints, "endpoints")
    if not body.endpoints:
        raise HTTPException(400, "endpoints list must not be empty")
    # model_type validation (audit finding 20 — MODEL_TYPES was dead code):
    # a typo'd type ("embeding") created a pool that advertises in /v1/models
    # but 400s on every request. model_type is PER-MODEL (one pool, one
    # type — the proxy's per-endpoint[0] gate made mixed pools route chat at
    # embedding endpoints); it lives on ModelUpsert, so the check is here.
    if body.model_type is not None and body.model_type not in MODEL_TYPES:
        raise HTTPException(
            400,
            f"model_type {body.model_type!r} is invalid — must be one of {sorted(MODEL_TYPES)}",
        )
    # SSRF GATE FIRST (audit 2026-11-10 P2-9): _check_url_async must refuse
    # loopback/link-local/metadata targets BEFORE any outbound request —
    # _probe_endpoint_type below issues a real GET /models plus up to four
    # POST probes with a 20 s timeout, and the old order let it fire at a
    # not-yet-validated URL.
    await _check_url_async([ep.base_url for ep in body.endpoints], "base_url")
    if body.model_type is None:
        # DETECT (2026-10-26): probe the pool's first endpoint and use the
        # verdict. Detection is best-effort by design — an unreachable endpoint
        # must not block registration, so an unknown verdict falls back to
        # "chat" (the old default) and the reason is surfaced to the operator.
        detected_type = "chat"
        detected_reason = "model_type omitted; detection returned unknown — defaulted to chat"
        try:
            _found = await _probe_endpoint_type(
                body.endpoints[0].base_url,
                body.endpoints[0].api_key_secret,
                None,
            )
            if _found.type:
                detected_type = _found.type
                detected_reason = f"detected: {_found.reason}"
        except Exception:
            log.exception("model_type detection failed for %r — defaulting to chat", body.model_name)
        body = body.model_copy(update={"model_type": detected_type})
        log.info("model_type not supplied for %r — %s (%s)", body.model_name, detected_type, detected_reason)
    # MODEL-GROUP SHADOW GUARD (review F3-2): a group name is a callable model
    # id, and the data plane resolves it as a group BEFORE any pool lookup. A
    # pool registered under an existing group's name would therefore be
    # silently unaddressable — refuse at the write path, the mirror of the
    # group-create check that refuses a name equal to a registered model.
    # GATED on settings.model_groups_enabled (audit 2026-11-10 P2-10): with
    # the flag off (the default) the data plane never resolves a group, so
    # consulting the table here would refuse config for a feature that is
    # inert — the same gate the profile-ordering check below applies.
    if settings.model_groups_enabled:
        try:
            from ..core import model_groups as _model_groups_mod

            await _model_groups_mod.load()
            if _model_groups_mod.group_for(body.model_name) is not None:
                raise HTTPException(
                    400,
                    f"model {body.model_name!r} is already a model group — a pool may not shadow a group",
                )
        except HTTPException:
            raise
        except Exception:
            log.warning("model upsert: model-group shadow check failed (fail-open)", exc_info=True)
    # Panel credentials: resolve each endpoint's api_key to ciphertext (or a
    # clear/set marker) BEFORE the write; plaintext never leaves this block.
    # A MOVED endpoint (base_url edited): its credential lives on the row it
    # moved FROM, so "keep" cannot mean "leave this row's column alone" — this
    # row does not exist yet. The ciphertext is carried over below. ONE predicate,
    # consumed by the write, the source lookup and the audit row, so the three
    # can never disagree about which endpoints are moving.
    moved = [
        ep.api_key_from if ep.api_key is None and ep.api_key_from and ep.api_key_from != ep.base_url else None
        for ep in body.endpoints
    ]
    enc_rows = []
    for ep, moved_from in zip(body.endpoints, moved, strict=True):
        if ep.api_key is None:
            enc = None  # marker: leave existing column untouched
        elif ep.api_key == "":
            enc = ""  # marker: explicit clear
        else:
            if not secretbox.enabled():
                raise HTTPException(
                    503,
                    "credential storage disabled: PCAI_LLM_SECRETS_MASTER_KEY "
                    "is not set (deploy the Secret, or use api_key_secret by-ref)",
                )
            enc = secretbox.encrypt(ep.api_key)
        enc_rows.append((body.model_name, ep.base_url, ep.priority, ep.weight, ep.api_key_secret, enc, moved_from))
    async with db.acquire() as conn, conn.transaction():
        # CREDENTIAL CARRY-OVER (2026-11-18). Resolved INSIDE the write's own
        # transaction: the source row is about to be pruned by the REPLACE
        # semantics below, and a read taken outside would let a concurrent prune
        # turn a promised carry-over into the same silent no-op this fixes.
        # The CIPHERTEXT is copied verbatim — never decrypted, never re-encrypted
        # — so the carry-over cannot leak a plaintext and does not depend on the
        # master key that produced it still being loaded.
        sources = sorted({m for m in moved if m})
        carried: dict[str, str] = {}
        if sources:
            src_rows = await conn.fetch(
                "SELECT base_url, auth_token_enc FROM model_endpoints WHERE model_name = $1 AND base_url = ANY($2)",
                body.model_name,
                sources,
            )
            carried = {r["base_url"]: r["auth_token_enc"] for r in src_rows if r["auth_token_enc"]}
            missing = [s for s in sources if s not in carried]
            if missing:
                # FAIL LOUD: silently writing a credential-less row is exactly
                # the bug this parameter exists to close.
                raise HTTPException(
                    400,
                    f"api_key_from {missing!r} names no stored credential in pool "
                    f"{body.model_name!r} — paste the key instead of carrying it",
                )
        for model_name, base_url, priority, weight, secret_name, enc, moved_from in enc_rows:
            if enc is None and moved_from:
                # validated above: a carried ciphertext is always present here
                enc = carried[moved_from]
            if enc is None:
                # keep the stored credential as-is
                await conn.execute(
                    "INSERT INTO model_endpoints "
                    "(model_name, base_url, priority, weight, api_key_secret, model_type) "
                    "VALUES ($1, $2, $3, $4, $5, $6) "
                    "ON CONFLICT (model_name, base_url) DO UPDATE SET "
                    "priority = $3, weight = $4, api_key_secret = $5, model_type = $6",
                    model_name,
                    base_url,
                    priority,
                    weight,
                    secret_name,
                    body.model_type,
                )
            else:
                await conn.execute(
                    "INSERT INTO model_endpoints "
                    "(model_name, base_url, priority, weight, api_key_secret, auth_token_enc, model_type) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7) "
                    "ON CONFLICT (model_name, base_url) DO UPDATE SET "
                    "priority = $3, weight = $4, api_key_secret = $5, "
                    "auth_token_enc = $6, model_type = $7",
                    model_name,
                    base_url,
                    priority,
                    weight,
                    secret_name,
                    enc if enc != "" else None,
                    body.model_type,
                )
        # REPLACE semantics for this model's pool: rows NOT in the payload are
        # pruned — without this there is no API path to shrink a pool (the
        # old rows would linger and keep serving until pod restart).
        await conn.execute(
            "DELETE FROM model_endpoints WHERE model_name = $1 AND NOT (base_url = ANY($2))",
            body.model_name,
            [ep.base_url for ep in body.endpoints],
        )
        # ADMIN-8: read back the credential OUTCOME (never the values) so the
        # audit row can state what the DB actually holds — the request intent
        # alone lied in both directions ("clear" recorded set:true via
        # ``ep.api_key is not None``; "keep" recorded false while the stored
        # credential survived). One extra SELECT inside the write's own
        # transaction; admin-path cadence.
        stored_creds = {
            r["base_url"]: bool(r["auth_configured"])
            for r in await conn.fetch(
                "SELECT base_url, (auth_token_enc IS NOT NULL) AS auth_configured "
                "FROM model_endpoints WHERE model_name = $1",
                body.model_name,
            )
        }
    await _refresh_registry_best_effort()
    # details: pool shape + WHICH endpoints carry panel credentials — the
    # api_key VALUES are gone (encrypted into the rows); names/count only.
    await _audit(
        request,
        action="model.upsert",
        resource_type="model",
        resource_id=body.model_name,
        details={
            "model_type": body.model_type,
            "endpoints": [
                {
                    "base_url": ep.base_url,
                    "priority": ep.priority,
                    "weight": ep.weight,
                    "api_key_secret": ep.api_key_secret,
                    # panel_credential_set keeps its historical meaning (a
                    # credential was TYPED in this request) but the clear
                    # path no longer reports set:true (ADMIN-8). The DB
                    # OUTCOME is panel_credential_stored; state is the
                    # tri-state: set = typed this request, cleared = explicit
                    # clear typed, kept = field omitted (stored credential,
                    # if any, untouched — see panel_credential_stored).
                    "panel_credential_set": ep.api_key not in (None, ""),
                    "panel_credential_stored": stored_creds.get(ep.base_url, False),
                    "panel_credential_state": (
                        "set" if ep.api_key not in (None, "") else ("cleared" if ep.api_key == "" else "kept")
                    ),
                    "panel_credential_cleared": ep.api_key == "" and not stored_creds.get(ep.base_url, False),
                    # A base_url edit that carried the stored ciphertext over
                    # names the row it came FROM (never the value). Without
                    # this the trail read "panel_credential_set: false" and
                    # looked like the operator had cleared the key.
                    "panel_credential_carried_from": moved_from,
                }
                for ep, moved_from in zip(body.endpoints, moved, strict=True)
            ],
        },
    )
    return model_router.models()


@router.get("/models")
async def list_models(_: AdminDep) -> list[str]:
    """Current live router pool names (post-refresh state, not raw DB rows)."""
    return model_router.models()


@router.get("/models/{model_name:path}/pool")
async def get_model_pool(model_name: str, _: AdminDep) -> dict[str, Any]:
    """Full registration for ONE pool — the console's edit surface.

    GET /admin/models returns live NAMES only, and the endpoint-health surface
    carries no credential state, so the register form's edit mode needs this
    read. Credential VALUES are never here: `api_key_secret` is the
    by-reference K8s Secret NAME (the same pointer GET /admin/mcp-servers
    exposes as `auth_secret`), and `auth_configured` is the boolean "a
    panel-managed token is stored" — the console uses it only to render
    "(unchanged)" and can never receive the token itself.

    `{model_name:path}` because pool names legitimately contain "/"
    ("Qwen/Qwen3.8-27B-FP8"); a plain path param 404s those.
    """
    rows = await db.fetch(
        "SELECT base_url, priority, weight, api_key_secret, "
        "(auth_token_enc IS NOT NULL) AS auth_configured, model_type "
        "FROM model_endpoints WHERE model_name = $1 "
        "ORDER BY priority, base_url",
        model_name,
    )
    if not rows:
        raise HTTPException(404, f"model {model_name!r} has no registered endpoints")
    types = {r["model_type"] for r in rows if r["model_type"]}
    return {
        "model_name": model_name,
        # One pool, one type. None = the rows disagree (legacy/hand-edited
        # data) or carry no type; the console then leaves auto-detect on and
        # says so rather than silently pinning one endpoint's type.
        "model_type": next(iter(types)) if len(types) == 1 else None,
        "endpoints": [
            {
                "base_url": r["base_url"],
                "priority": r["priority"],
                "weight": r["weight"],
                "api_key_secret": r["api_key_secret"],
                "auth_configured": bool(r["auth_configured"]),
                "model_type": r["model_type"],
            }
            for r in rows
        ],
    }


def _iso_epoch(ts: float) -> str | None:
    """Epoch (wall clock) -> ISO-8601 UTC, or None when never stamped."""
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


@router.get("/endpoints")
async def list_endpoints(_: AdminDep) -> list[dict[str, Any]]:
    """Endpoint health surface (gaps P5, passive v1): DB registry rows merged
    with the live in-memory breaker state by endpoint id — the breaker was
    previously invisible, so a dead replica was discovered by END USERS."""
    now_mono = time.monotonic()
    live: dict[str, Endpoint] = {e.id: e for e in model_router.all_endpoints()}
    out = []
    for r in await db.fetch(
        "SELECT id, model_name, base_url, priority, weight, model_type, enabled "
        "FROM model_endpoints ORDER BY model_name, priority, base_url"
    ):
        row = dict(r)
        ep = live.get(str(row["id"]))
        if ep is None:
            # not in the live router (disabled, or a refresh hasn't run):
            # no breaker state to show.
            out.append(
                {
                    **row,
                    "state": "healthy" if row["enabled"] else "disabled",
                    "consecutive_failures": 0,
                    "cooldown_remaining_s": 0,
                    "last_error": None,
                    "last_ok_at": None,
                    "last_fail_at": None,
                }
            )
            continue
        cooling = ep.cooldown_until > now_mono
        out.append(
            {
                **row,
                "state": "cooling" if cooling else "healthy",
                "consecutive_failures": ep.consecutive_failures,
                "cooldown_remaining_s": max(0, int(ep.cooldown_until - now_mono)) if cooling else 0,
                "last_error": ep.last_error or None,
                "last_ok_at": _iso_epoch(ep.last_ok_at),
                "last_fail_at": _iso_epoch(ep.last_fail_at),
            }
        )
    return out


@router.post("/models/{model_name:path}/probe")
async def probe_model(model_name: str, request: Request, _: AdminDep) -> dict[str, Any]:
    """On-demand upstream probe: GET {base_url}/models (both vLLM and SGLang
    implement it) with a hard 5s timeout. Metadata discipline: NO ledger row.

    Probes the endpoint the router would pick right now (or the first
    registered endpoint when everything is cooling — cooldowns can be stale
    and the operator is explicitly asking). Errors are opaque type names.
    """
    pool = model_router.pool(model_name)
    if pool is None:
        raise HTTPException(404, f"model {model_name!r} is not registered")
    ep = pool.pick() or (pool.endpoints[0] if pool.endpoints else None)
    if ep is None:
        raise HTTPException(404, f"model {model_name!r} has no endpoints")
    started = time.monotonic()
    try:
        # Probe with the SAME headers routing would use: the stored endpoint
        # credential. A bare unauthenticated GET reads as HTTP 403 on authed
        # upstreams (MLIS/KServe front) — a false "fail" for a healthy pool.
        from .routes_proxy import _upstream_headers  # deferred: no import cycle

        # L-1: the shared factory pins trust_env=False — the probe is an
        # in-cluster call and must ignore ambient proxy env (upstream TLS
        # contract comment moved to routing.router.upstream_client).
        async with upstream_client(
            timeout=httpx2.Timeout(5.0, connect=5.0),
            follow_redirects=False,
            verify=settings.upstream_ca_bundle or True,
        ) as client:
            resp = await client.get(
                f"{ep.base_url}/models", headers=_upstream_headers(ep, f"probe-{uuid.uuid4().hex[:12]}")
            )
    except httpx2.HTTPError as exc:
        out = {
            "ok": False,
            "status_code": 0,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "endpoint": ep.base_url,
            "error": type(exc).__name__,
        }
    else:
        out = {
            "ok": 200 <= resp.status_code < 300,
            "status_code": resp.status_code,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "endpoint": ep.base_url,
        }
    # ADMIN-15: the probe issued real upstream traffic — it leaves an audit row
    # like every other admin action (no secrets: endpoint + outcome only).
    await _audit(
        request,
        action="model.probe",
        resource_type="model",
        resource_id=model_name,
        details={
            "endpoint": ep.base_url,
            "ok": out["ok"],
            "status_code": out["status_code"],
            "latency_ms": out["latency_ms"],
        },
    )
    return out


async def _probe_endpoint_type(
    base_url: str,
    api_key_secret: str | None = None,
    auth_token_enc: str | None = None,
) -> Any:
    """Probe ONE base_url and classify what it serves. NEVER raises.

    Shared by the explicit /detect-type admin action AND by registration
    (2026-10-26): the register form used to send no `model_type` at all, so
    every endpoint silently took the ModelUpsert default "chat" — an embedder
    and a reranker both showed up as `chat` in the console and, worse, a chat
    request could be routed to them. Detection at register time makes that
    default unreachable.

    Cost: one small request per surface. Registration is an explicit admin
    action, so this is the same budget the operator already accepted by
    clicking Save; the probe emits no ledger row (metadata, not spend).
    """
    from ..core import model_type_detect
    from .routes_proxy import _upstream_headers  # deferred: no import cycle

    class _Ep:  # the minimal shape _upstream_headers needs
        # Declared so the type checker sees the attributes the stub sets below;
        # _upstream_headers only reads these three fields off its Endpoint.
        base_url: str
        api_key_secret: str | None
        auth_token_enc: str | None

    ep_stub = _Ep()
    ep_stub.base_url = base_url
    ep_stub.api_key_secret = api_key_secret
    ep_stub.auth_token_enc = auth_token_enc

    base = (base_url or "").rstrip("/")
    # Duck-typed stub, not an Endpoint: _upstream_headers reads only the three
    # fields declared above (the alternative is constructing a registry row).
    headers = _upstream_headers(ep_stub, f"detect-{uuid.uuid4().hex[:12]}")  # type: ignore[arg-type]
    headers["Content-Type"] = "application/json"

    async with upstream_client(
        timeout=httpx2.Timeout(20.0, connect=5.0),
        follow_redirects=False,
        verify=settings.upstream_ca_bundle or True,
    ) as client:

        async def _get_card() -> dict[str, Any]:
            try:
                r = await client.get(f"{base}/models", headers=headers)
                return r.json() if r.status_code < 400 else {}
            except Exception:
                return {}

        card = await _get_card()
        served = ""
        data = card.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            served = str(data[0].get("id") or "")

        async def _probe(path: str, payload: dict[str, Any]) -> Any:
            body = dict(payload)
            # The REAL served id, not the virtual pool name: a vLLM/SGLang
            # server 404s a model it does not serve, and that 404 would read
            # as "surface absent" when the truth is "wrong name".
            if served:
                body["model"] = served
            r = await client.post(f"{base}{path}", headers=headers, json=body)
            return r.status_code

        found = await model_type_detect.detect(card, _probe)

    if not found.served_id:
        found.served_id = served
    return found


@router.post("/models/{model_name:path}/detect-type")
async def detect_model_type(model_name: str, request: Request, _: AdminDep) -> dict[str, Any]:
    """Probe an endpoint and report what TYPE it serves, with the evidence.

    WHY: registering a pool meant knowing the taxonomy by hand, and a mis-typed
    pool fails silently in BOTH directions — a chat pool typed `decision`
    vanishes from /v1/models and the ladder, while a decision pool typed `chat`
    accepts a request it can only 500 on. This asks the endpoint instead.

    COST DISCIPLINE: each probed surface is a real upstream request (a 1-token
    chat, a short embedding, two tiny documents, a yes/no decision). That is
    GPU work, so this is an EXPLICIT admin action — it never runs on a registry
    refresh and writes nothing. It also emits NO ledger row: detection is
    metadata, and polluting spend with probe traffic would be dishonest.

    Returns the detected type PLUS every probed status, so an operator can see
    why the verdict came out as it did. `type: ""` means "could not tell" — an
    honest unknown rather than a guess, because a wrong guess is the exact
    failure this exists to prevent.
    """
    pool = model_router.pool(model_name)
    if pool is None:
        raise HTTPException(404, f"model {model_name!r} is not registered")
    ep = pool.pick() or (pool.endpoints[0] if pool.endpoints else None)
    if ep is None:
        raise HTTPException(404, f"model {model_name!r} has no endpoints")

    found = await _probe_endpoint_type(ep.base_url, ep.api_key_secret, ep.auth_token_enc)

    # ADMIN-15: the detection issued real upstream requests (GPU work) — it
    # leaves an audit row like every other admin action (metadata, no secrets).
    await _audit(
        request,
        action="model.detect",
        resource_type="model",
        resource_id=model_name,
        details={
            "endpoint": ep.base_url,
            "type": found.type,
            "current_type": ep.model_type,
            "served_id": found.served_id,
        },
    )
    return {
        "model": model_name,
        "endpoint": ep.base_url,
        "served_id": found.served_id,
        "type": found.type,
        "current_type": ep.model_type,
        "reason": found.reason,
        "evidence": found.evidence,
        # A one-click apply: the operator still calls PUT /admin/models.
        "suggested_model_type": found.type or None,
    }


@router.delete("/models/{model_name:path}")
async def delete_model(model_name: str, request: Request, _: AdminDep) -> dict[str, Any]:
    """Remove a virtual model entirely: every endpoint row for the name is
    deleted and the pool vanishes from routing on refresh.

    `{model_name:path}` — model names may contain slashes ("Qwen/
    Qwen3.8-27B-FP8"): a plain path param matches a single segment only, and
    even a %2F-encoded URL is decoded back into the path before routing, so
    the plain form 404'd on every slash-named pool (console "remove" bug).

    Graceful degradation for references: profile cascade entries skip
    not-registered models (the cascade attempt list reports them); keys'
    allowed_models entries simply never match. No data loss either way.
    """
    row = await db.fetchrow("SELECT count(*) AS n FROM model_endpoints WHERE model_name = $1", model_name)
    n = int(row["n"]) if row else 0
    if n == 0:
        raise HTTPException(404, f"model {model_name!r} is not registered")
    async with db.acquire() as conn, conn.transaction():
        # conn.fetch (NOT fetchval): fetchval returns the FIRST ROW's first
        # COLUMN — a scalar id — and len(scalar) raised TypeError -> 500 on
        # every successful-path delete (the fake-DB test returned a list and
        # masked exactly this). fetch returns the deleted rows.
        deleted = await conn.fetch("DELETE FROM model_endpoints WHERE model_name = $1 RETURNING id", model_name)
        removed = len(deleted)
    # Fallback ROWS are deliberately left inert (schema.py model_fallbacks
    # note: a row naming a since-deleted model is skipped at walk time), so
    # no other model's cached chain changes meaning. Drop only this model's
    # cached chain so a re-created model starts from a fresh read within the
    # TTL window instead of a stale pre-delete entry.
    model_fallbacks.invalidate_cache(model_name)
    await _refresh_registry_best_effort()
    await _audit(
        request,
        action="model.delete",
        resource_type="model",
        resource_id=model_name,
        details={"endpoints_removed": removed},
    )
    return {"deleted": True, "model": model_name, "endpoints_removed": removed, "live_models": model_router.models()}


# ---------------------------------------------------------------------------
# per-model fallback chains (router extras, review §4a) — admin-curated
# failover independent of the profile ordering. The WALK lives in
# core.model_fallbacks + routes_proxy; these endpoints only curate the
# chain rows. The table shape is the contract between the halves (same
# split as guardrails): the admin plane cannot grow a dependency on the
# hot path.
# ---------------------------------------------------------------------------


class FallbackChainReplace(BaseModel):
    """Body of PUT /admin/models/{model_name}/fallbacks — the full desired
    chain, in walk order. Replace-all semantics (same rationale as budgets /
    mcp-grants / guardrail attachments): a diff would leave stale candidates
    routing live traffic to a model the operator believes is detached."""

    fallbacks: list[str] = Field(default_factory=list)


async def _validate_fallback_chain(model_name: str, fallbacks: list[str]) -> list[str]:
    """Validate a chain payload; return the deduped, order-preserving list.

    Validation happens HERE, at save time, against the LIVE registry
    snapshot — dead config must fail loudly, never silently (the guardrail
    attachment lesson). Every name must be a registered model; self-fallback
    is refused (the primary IS the first attempt); duplicates collapse
    (set semantics: a double-ticked model is one candidate). The cap is
    applied last so an over-long chain is rejected, not silently truncated.
    """
    _check_list_len(fallbacks, "fallbacks")
    known = {r["model_name"] for r in await db.fetch("SELECT DISTINCT model_name FROM model_endpoints")}
    # MODEL GROUPS (2026-11-08): a chain entry may name a group — the data
    # plane's fallback walker resolves it to an eligible member
    # (routes_proxy._next_fallback_candidate). Accept it at save time too, or
    # the feature is unreachable through the admin API. Chat groups only: the
    # walker would skip a non-chat one, so saving it would be dead config.
    # GATED on settings.model_groups_enabled (audit 2026-11-10 P2-10), the
    # sibling of the profile-ordering gate: with the flag off the walker
    # never resolves a group, so accepting a group name would save inert
    # config and a group-named entry must read as the unknown name it is.
    if settings.model_groups_enabled:
        try:
            from ..core import model_groups as _model_groups_mod

            await _model_groups_mod.load()
            for _gname, _group in _model_groups_mod.snapshot().items():
                if getattr(_group, "model_type", "chat") == "chat":
                    known.add(_gname)
        except Exception:
            log.warning("fallbacks: model-group names unavailable (fail-open to models only)", exc_info=True)
    if model_name not in known:
        raise HTTPException(404, f"model {model_name!r} is not registered")
    unknown = [n for n in fallbacks if n not in known]
    if unknown:
        raise HTTPException(
            400,
            f"unknown fallback name(s): {unknown} — register them under POST /admin/models "
            "or create a chat model group under PUT /admin/model-groups/{name}",
        )
    deduped: list[str] = []
    for n in fallbacks:
        if n == model_name:
            raise HTTPException(400, f"model {model_name!r} cannot fall back to itself")
        if n not in deduped:
            deduped.append(n)
    if len(deduped) > max(0, settings.model_fallback_max):
        raise HTTPException(
            400,
            f"chain length {len(deduped)} exceeds PCAI_LLM_MODEL_FALLBACK_MAX={settings.model_fallback_max}",
        )
    return deduped


@router.get("/models/{model_name:path}/fallbacks")
async def get_fallbacks(model_name: str, _: AdminDep) -> dict[str, Any]:
    """A model's fallback chain (rank-ordered; `{model: [], max: N}`)."""
    rows = await db.fetch(
        "SELECT fallback_model, rank FROM model_fallbacks WHERE model_name = $1 ORDER BY rank ASC, fallback_model ASC",
        model_name,
    )
    return {
        "model": model_name,
        "fallbacks": [r["fallback_model"] for r in rows],
        "max": settings.model_fallback_max,
    }


@router.put("/models/{model_name:path}/fallbacks")
async def put_fallbacks(model_name: str, body: FallbackChainReplace, request: Request, _: AdminDep) -> dict[str, Any]:
    """Replace a model's whole fallback chain atomically (DELETE all + INSERT
    the list in ONE transaction; declarative state). Ranks are assigned by
    list position — the array order IS the walk order, no separate rank
    field to drift out of sync.

    `{model_name:path}` — model names contain slashes ("Qwen/Qwen3.8-27B-
    FP8"); a plain path param matches one segment only (the DELETE /models
    lesson, verbatim).
    """
    deduped = await _validate_fallback_chain(model_name, body.fallbacks)
    async with db.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM model_fallbacks WHERE model_name = $1", model_name)
        if deduped:
            await conn.executemany(
                "INSERT INTO model_fallbacks (model_name, rank, fallback_model) VALUES ($1, $2, $3)",
                [(model_name, rank, name) for rank, name in enumerate(deduped)],
            )
    # Chain rows just changed under a committed transaction: drop THIS pod's
    # TTL cache entry so the new chain is visible on the very next request
    # (core.model_fallbacks.invalidate_cache docstring: other gateway pods
    # converge within settings.model_fallback_cache_ttl_s).
    model_fallbacks.invalidate_cache(model_name)
    await _audit(
        request,
        action="model.fallbacks.set",
        resource_type="model",
        resource_id=model_name,
        details={"fallbacks": deduped},
    )
    return {"model": model_name, "fallbacks": deduped}


@router.get("/keys/{key_id}/mcp-grants")
async def get_mcp_grants(key_id: uuid.UUID, _: AdminDep) -> list[dict[str, Any]]:
    """The key's EFFECTIVE MCP grant state (console ACL editor): the key's
    own TRUE grants AND allowed=FALSE deny rows — each flagged with `allowed`
    so the console can render held-deny state (struck-through pairs) instead
    of pretending a documented deny is invisible — UNIONed with the owner
    profile's LIVE grant presets.

    The profile rows matter for the console's deny math (D-F1): under a
    live-grants profile those pairs are callable without an mcp_tool_acls
    row of their own, so a tree built from `mcp_tool_acls` alone renders
    them unticked — and unticking them could never write a deny, because
    the save computes denies from "what was held before". They are returned
    with `allowed=true` and `"source": "profile"` (the field is absent on
    per-key rows, so the pre-existing shape of those rows is unchanged).
    A key-level FALSE row still wins over the preset — `load_grants`
    subtracts it, and it is returned as the pair's single (denied) row, so
    the union never contradicts the enforcement path.
    """
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    rows = await db.fetch(
        "SELECT server, tool, allowed FROM mcp_tool_acls WHERE key_id = $1 ORDER BY server, tool",
        key_id,
    )
    out = [{"server": r["server"], "tool": r["tool"], "allowed": bool(r["allowed"])} for r in rows]
    known = {(r["server"], r["tool"]) for r in rows}
    # FAIL-OPEN GUARD (same posture as federation.load_grants): the console
    # must still render the key's own rows when the profile layer faults.
    try:
        live = await load_live_profile_grants(key_id)
    except Exception:
        log.exception("mcp grants GET: profile grants lookup failed (key %s) — key rows only", key_id)
        live = None
    if live is not None:
        profile_pairs, key_denies = live
        # (profile_pairs - key_denies): a documented deny is not resurrected
        # by the profile layer; - known: an existing row (either polarity)
        # is authoritative and already in `out`.
        for server, tool in sorted(profile_pairs - key_denies - known):
            out.append({"server": server, "tool": tool, "allowed": True, "source": "profile"})
    return out


@router.put("/keys/{key_id}/mcp-grants")
async def put_mcp_grants(key_id: uuid.UUID, body: McpGrantsReplace, request: Request, _: AdminDep) -> dict[str, Any]:
    """Replace-all the key's MCP ACL rows in one transaction (declarative
    state, same rationale as budgets).

    Deny rows (D-F1, the operator's #1 ask): `denies` writes allowed=FALSE
    rows for pairs the operator explicitly unticked-but-was-offered. The
    replace DELETE is scoped to the TRUE rows only — a grants-only PUT (the
    old console body shape) must NOT silently erase existing documented
    denies, because under the DEFAULT tool_relay_grant_mode="scope" the
    relay merge re-adds the whole policy-admitted catalog AFTER the grant
    filter and those FALSE rows are the only thing holding a pair back
    (load-bearing policy, not bookkeeping). A pair listed in BOTH `grants`
    and `denies` resolves to the grant: the deny is dropped from the write
    set (the TRUE row is what the relay checks — storing its opposite
    would be contradictory bookkeeping), and BOTH inserts are
    ON CONFLICT-protected against the (key_id, server, tool) PK.

    That protection is what makes the re-enable gesture work: `PATCH
    mode="off"` converts held TRUE rows to FALSE rows (… DO UPDATE SET
    allowed = FALSE), so the console's per-tool re-enable — tick the
    struck-through pair, Save → it arrives in `grants` while its FALSE row
    still exists — would otherwise die on the PK with a 500 and leave the
    deny in force. Grant beats deny on explicit re-state: the TRUE insert
    upserts `allowed = TRUE` over the surviving FALSE row.
    """
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    granted = {(g.server, g.tool) for g in body.grants}
    deny_pairs = [(d.server, d.tool) for d in body.denies if (d.server, d.tool) not in granted]
    async with db.acquire() as conn, conn.transaction():
        # replace semantics apply to the GRANT set only; deny rows survive
        # unless the body's `denies` explicitly re-states them.
        await conn.execute("DELETE FROM mcp_tool_acls WHERE key_id = $1 AND allowed", key_id)
        if body.grants:
            await conn.executemany(
                # ON CONFLICT DO UPDATE (not DO NOTHING): re-granting a pair
                # that holds a deny row is the PRIMARY re-enable workflow
                # (PATCH mode="off" turned it FALSE; ticking it in the
                # console + Save sends it here) — the grant must flip the
                # surviving row TRUE, not 500 on the PK and not stay denied.
                "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
                "VALUES ($1,$2,$3,TRUE) ON CONFLICT (key_id, server, tool) DO UPDATE SET allowed = TRUE",
                [(key_id, g.server, g.tool) for g in body.grants],
            )
        if deny_pairs:
            await conn.executemany(
                # ON CONFLICT DO NOTHING: a pair already holding a FALSE row
                # must not fail the whole replace on the PK.
                "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
                "VALUES ($1,$2,$3,FALSE) ON CONFLICT DO NOTHING",
                [(key_id, server, tool) for server, tool in deny_pairs],
            )
    _invalidate_key_caches()
    await _audit(
        request,
        action="mcp.acl.set",
        resource_type="key",
        resource_id=str(key_id),
        details={
            "grants": [[g.server, g.tool] for g in body.grants],
            "denies": [[server, tool] for server, tool in deny_pairs],
        },
    )
    return {"key_id": str(key_id), "grants": len(body.grants), "denies": len(deny_pairs)}


MCP_ACL_SERVER_MODES = ("off", "on", "catalog")


class McpAclServerSet(BaseModel):
    """Body for PATCH /keys/{key_id}/mcp-grants/{server} (the one-press
    per-server deny op): off = deny the whole collection (the key's held
    pairs ∪ the server's live catalog), on = clear the server's denies,
    catalog = restore the server's deny rows exactly as they stand
    (capture → delete → re-insert; grants are never touched)."""

    mode: Literal["off", "on", "catalog"]


# CAP (D-F1): the "off" write set is bounded — a server offering thousands
# of tools must not turn one console click into an unbounded executemany.
MCP_ACL_SERVER_MAX_PAIRS = 500


@router.patch("/keys/{key_id}/mcp-grants/{server}")
async def patch_mcp_grants_server(
    key_id: uuid.UUID, server: str, body: McpAclServerSet, request: Request, _: AdminDep
) -> dict[str, Any]:
    """Per-server deny control for one key — the live one-press op behind
    the console's ✕ disable-all / enable-all buttons (no Save detour).

    Modes (audit D-F1 / fused-audit §H.3):
      "off"     → write allowed=FALSE rows for the UNION of the pairs the
                  key currently holds on this server (TRUE rows + the
                  profile's live-grant presets) and the server's live
                  catalog. This is what makes "disable all" actually hold
                  under tool_relay_grant_mode="scope" (the legacy opt-in — the
                  default is "explicit"): the
                  scope merge re-adds the whole policy-admitted catalog
                  AFTER the grant filter, so a deny row per offered tool is
                  the only thing that holds it back. Bounded: the write set
                  is capped at MCP_ACL_SERVER_MAX_PAIRS total pairs — a
                  larger server is a 400 (nothing is written).
      "on"      → delete this server's FALSE rows for the key (re-enable;
                  grants themselves are untouched).
      "catalog" → restore this server's deny rows exactly as they stand: the
                  pre-op FALSE set is captured in the transaction, the
                  server's FALSE rows are cleared, and that exact set is
                  re-written. Grants are never touched — no held TRUE row is
                  converted into a deny, and no deny that was documented is
                  lost (D-F1 blocker 2: the old re-insert wrote FALSE for the
                  HELD pairs, i.e. for pairs whose TRUE rows the DELETE had
                  left alone, and died on the (key_id, server, tool) PK with
                  a 500 whenever the key held anything on the server).
    Unknown key/server → 404; unknown mode is a 422 (Literal).
    """
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    servers = {sv["name"]: sv for sv in await registry.mcp_servers()}
    target = servers.get(server)
    if target is None:
        raise HTTPException(404, f"MCP server {server!r} is not in the enabled registry")

    # The key's currently-held pairs on THIS server: per-key TRUE rows plus
    # the profile's live-grant presets when the owner profile runs them
    # (load_live_profile_grants returns None for stamps-only/no profile —
    # the stamp rows are already in the TRUE set).
    rows = await db.fetch(
        "SELECT server, tool FROM mcp_tool_acls WHERE key_id = $1 AND allowed",
        key_id,
    )
    held_true = {(r["server"], r["tool"]) for r in rows if r["server"] == server}
    profile_pairs: set[tuple[str, str]] = set()
    try:
        live = await load_live_profile_grants(key_id)
    except Exception:
        log.exception("mcp acl server patch: profile grants lookup failed (key %s) — key rows only", key_id)
        live = None
    if live is not None:
        profile_pairs = {pair for pair in live[0] if pair[0] == server}
    held = held_true | profile_pairs

    false_rows: list[tuple[str, str]] = []
    catalog_ok = True
    if body.mode == "off":
        # live catalog of this server (the same bounded probe the console
        # "load tools" uses): deny the offered tools too, not just the held
        # ones — otherwise a scope-merged pair the key never held survives.
        try:
            from .routes_mcp import _fetch_tools, build_mcp_headers  # deferred: no import cycle

            tools = await _fetch_tools(
                target["url"],
                build_mcp_headers(
                    target.get("headers", {}),
                    target.get("auth_secret"),
                    target.get("auth_token_enc"),
                ),
                timeout_s=15.0,  # metadata call — bounded (console "load tools")
            )
        except Exception:
            # Catalog fetch failed (upstream down / timeout): degrade to the
            # HELD pairs only — a partial disable beats a 502, and the
            # operator can retry (same posture as renderGrantTree's
            # "not offered live" block). The degradation is REPORTED, not
            # silent: `catalog_ok: false` rides the response AND the audit
            # row, because a partial disable that reads as a complete one
            # would leave un-fetched catalog pairs callable under scope mode.
            log.warning("mcp acl server patch: catalog fetch for %r failed — denying held pairs only", server)
            catalog_ok = False
            tools = []
        catalog_pairs = {(server, t["tool"]) for t in tools if t.get("tool")}
        pairs = held | catalog_pairs
        if len(pairs) > MCP_ACL_SERVER_MAX_PAIRS:
            raise HTTPException(
                400,
                f"server {server!r} holds/offers {len(pairs)} tools — "
                f"the per-server deny cap is {MCP_ACL_SERVER_MAX_PAIRS}; "
                "narrow the server's allowlist first",
            )
        false_rows = sorted(pairs)
    catalog_restore: list[tuple[str, str]] = []
    async with db.acquire() as conn, conn.transaction():
        if body.mode == "off":
            if false_rows:
                await conn.executemany(
                    "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
                    "VALUES ($1,$2,$3,FALSE) ON CONFLICT (key_id, server, tool) DO UPDATE SET allowed = FALSE",
                    [(key_id, srv, tool) for srv, tool in false_rows],
                )
        else:
            if body.mode == "catalog":
                # CAPTURE the pre-DELETE deny set IN the transaction (D-F1
                # blocker 2, option b): "restore prior deny state" means
                # exactly these rows come back, so the mode cannot surprise
                # anyone by converting a held TRUE row into a deny — the old
                # code re-inserted FALSE for the HELD pairs (pairs that hold
                # a TRUE row, since that is what "held" means) and died on
                # the (key_id, server, tool) PK with a 500 on any key that
                # held anything on this server.
                pre = await conn.fetch(
                    "SELECT server, tool FROM mcp_tool_acls WHERE key_id = $1 AND NOT allowed AND server = $2",
                    key_id,
                    server,
                )
                catalog_restore = sorted({(r["server"], r["tool"]) for r in pre})
            # "on" clears every FALSE row of the server; "catalog" clears
            # them all too and then re-states the captured ones below — one
            # DELETE, one re-INSERT, in-transaction, no TRUE interaction.
            await conn.execute(
                "DELETE FROM mcp_tool_acls WHERE key_id = $1 AND NOT allowed AND server = $2",
                key_id,
                server,
            )
            if catalog_restore:
                await conn.executemany(
                    # ON CONFLICT DO NOTHING is belt-and-braces: every
                    # captured row was FALSE and the DELETE just removed it,
                    # so a collision would mean the capture and the delete
                    # disagreed — refuse to clobber a TRUE row either way.
                    "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
                    "VALUES ($1,$2,$3,FALSE) ON CONFLICT DO NOTHING",
                    [(key_id, srv, tool) for srv, tool in catalog_restore],
                )
    pairs_written = len(false_rows) if body.mode == "off" else len(catalog_restore)
    _invalidate_key_caches()
    details: dict[str, Any] = {
        "server": server,
        "mode": body.mode,
        "pairs_written": pairs_written,
    }
    if body.mode == "off":
        # Truthfulness (review §1.4): a degraded "disable all" must not read
        # as a complete one in the audit trail either.
        details["catalog_ok"] = catalog_ok
    await _audit(
        request,
        action="mcp.acl.server.set",
        resource_type="key",
        resource_id=str(key_id),
        details=details,
    )
    response: dict[str, Any] = {
        "key_id": str(key_id),
        "server": server,
        "mode": body.mode,
        "pairs_written": pairs_written,
    }
    if body.mode == "off":
        response["catalog_ok"] = catalog_ok
    return response


class McpGrantsCopyFrom(BaseModel):
    """Body for the copy-from endpoint: the key whose mcp_tool_acls rows
    become the target's new grant set."""

    source_key_id: uuid.UUID


@router.post("/keys/{key_id}/mcp-grants/copy-from")
async def copy_mcp_grants_from(
    key_id: uuid.UUID, body: McpGrantsCopyFrom, request: Request, _: AdminDep
) -> dict[str, Any]:
    """Replace-all the target key's MCP grants with ANOTHER key's grant rows.

    The general repair tool behind rotate's grant carry-over (2026-09-18
    incident: a rotated key lost its federation grants and dropped from
    ~102 tools to 2 under default-deny). This endpoint lets an operator
    re-grant ANY key from any donor key — or from a reference key holding
    the fleet catalog — without clicking every pair back in the console.

    Same replace-all semantics as PUT /keys/{key_id}/mcp-grants (the target
    is deleted-then-refilled in ONE transaction — declarative state, no
    duplicates), but the refill copies the SOURCE's rows verbatim with a
    single INSERT..SELECT, so allow AND allowed=FALSE deny rows both
    survive (the PUT hardcodes allowed=TRUE and would erase documented
    denies).

    Self-copy is a no-op, NOT a delete-then-refill: the DELETE would empty
    the target before the SELECT could read it (they are the same key), so
    the shortcut returns the current count untouched.

    Fail closed: unknown target OR unknown source → 404.
    """
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    if body.source_key_id == key_id:
        n = await db.fetchval("SELECT count(*) FROM mcp_tool_acls WHERE key_id = $1", key_id)
        await _audit(
            request,
            action="mcp.acl.copy",
            resource_type="key",
            resource_id=str(key_id),
            details={"source_key_id": str(body.source_key_id), "grants": int(n or 0), "self_copy": True},
        )
        return {"key_id": str(key_id), "source_key_id": str(key_id), "grants": int(n or 0)}
    if not await _exists("api_keys", body.source_key_id):
        raise HTTPException(404, f"source key {body.source_key_id} not found")
    async with db.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM mcp_tool_acls WHERE key_id = $1", key_id)
        # execute returns the command tag ("INSERT 0 <n>"); n = rows copied
        # — an INSERT..SELECT without RETURNING yields no result set, so
        # fetchval would return None regardless of rows written.
        tag = await conn.execute(
            "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
            "SELECT $1, server, tool, allowed FROM mcp_tool_acls WHERE key_id = $2",
            key_id,
            body.source_key_id,
        )
        try:
            copied = int(tag.split()[-1])
        except (AttributeError, ValueError):
            copied = 0
    _invalidate_key_caches()
    await _audit(
        request,
        action="mcp.acl.copy",
        resource_type="key",
        resource_id=str(key_id),
        details={"source_key_id": str(body.source_key_id), "grants": copied},
    )
    return {
        "key_id": str(key_id),
        "source_key_id": str(body.source_key_id),
        "grants": copied,
    }


class KeyApplyProfile(BaseModel):
    """Body for POST /keys/{key_id}/apply-profile.

    `profile_id` is attached to the key's OWNER (profiles are user-scoped).
    The two apply flags default TRUE so the console's one click — pick a
    profile in Edit key, save — does what an operator means by "give this key
    the admin profile's budgets and grants". Either can be turned off to
    assign the profile without touching the key's current preset rows.
    """

    profile_id: uuid.UUID
    apply_budgets: bool = True
    apply_grants: bool = True


@router.post("/keys/{key_id}/apply-profile")
async def apply_profile_to_key(
    key_id: uuid.UUID, body: KeyApplyProfile, request: Request, _: AdminDep
) -> dict[str, Any]:
    """Attach a user profile AND re-stamp its presets onto THIS key.

    THE GAP THIS CLOSES (console Edit key): assigning a profile only moved
    `users.profile_id`. Budgets and MCP grants are CREATION presets, so an
    existing key kept whatever it was born with — "give Tanguy the admin
    profile" silently changed his model ordering and nothing else. This is
    the one-key bridge: assign the profile to the owner (user-scoped, exactly
    like PUT /users/{user_id}/profile) and replace this key's budget rows and
    MCP grant rows with the profile's presets.

    ATOMIC: one transaction. A key can never end up with the new profile but
    a half-applied preset set. Validation happens BEFORE the transaction, so
    a refused apply (empty preset list, malformed stored preset) writes
    nothing at all.

    REFUSE-EMPTY (same posture as propagate-grants): a profile that declares
    NO budgets (or no grants) is a 400, never a silent clear. Replacing a
    live key's limits with nothing is the destructive-by-omission hazard the
    propagate endpoints already refuse; clearing stays an explicit per-key
    action.

    LIVE GRANTS: when the profile runs `live_grants`, the profile layer
    already decides every call (mcpf.federation.load_live_profile_grants), so
    the grant write is skipped — materialising the pairs as key rows would
    pin the preset to this key. The response reports `live_grants: true`
    and `grants: 0`.

    GRANT SEMANTICS: replace-all of the GRANT set — the same per-key contract
    as PUT /keys/{key_id}/mcp-grants. The key's TRUE rows are deleted and the
    profile's pairs inserted TRUE (ON CONFLICT flips a surviving deny row for
    a granted pair). Deny rows for pairs the profile does NOT grant are left
    in place: under the legacy scope grant mode those rows are the only thing
    holding a policy-admitted pair back, so erasing them would WIDEN the key
    instead of applying the profile.

    Audit `key.profile.apply` carries the profile id + applied counts, never
    the pair list (the profile's own upsert row already records it).
    """
    key_row = await db.fetchrow("SELECT user_id FROM api_keys WHERE id = $1", key_id)
    if key_row is None:
        raise HTTPException(404, f"key {key_id} not found")
    if not await _exists("profiles", body.profile_id):
        raise HTTPException(404, f"profile {body.profile_id} not found")
    prow = await db.fetchrow("SELECT defaults_json FROM profiles WHERE id = $1", body.profile_id)
    if prow is None:
        raise HTTPException(404, f"profile {body.profile_id} not found")
    try:
        parsed = json.loads(prow["defaults_json"] or "{}")
    except (json.JSONDecodeError, TypeError):
        parsed = {}
    defaults: dict[str, Any] = parsed if isinstance(parsed, dict) else {}

    token_rows: list[tuple[str, str, int]] = []
    usd_rows: list[tuple[str, str, float]] = []
    if body.apply_budgets:
        presets = defaults.get("budgets") or []
        if not presets:
            raise HTTPException(400, "profile has no budget presets to apply")
        try:
            token_rows, usd_rows = split_preset_budgets(presets)
        except (ValueError, AttributeError, TypeError) as exc:
            # A hand-edited/older defaults_json can carry a non-list or a
            # non-mapping entry; the splitter raises on those shapes too. A
            # 400 naming the preset beats a bare 500 from an admin action.
            raise HTTPException(400, f"profile budget preset invalid: {exc}") from None

    live_grants = bool(defaults.get("live_grants"))
    grant_pairs: list[tuple[str, str]] = []
    if body.apply_grants and not live_grants:
        grant_pairs = sorted(
            {
                (str(g[0]), str(g[1]))
                for g in (defaults.get("mcp_grants") or [])
                if isinstance(g, (list, tuple)) and len(g) == 2
            }
        )
        if not grant_pairs:
            raise HTTPException(400, "profile has no mcp_grants to apply")

    user_id = key_row["user_id"]
    async with db.acquire() as conn, conn.transaction():
        # Profile attach first: a later statement failing rolls this back with
        # the rest, so the owner is never left pointing at a profile whose
        # presets the key did not receive.
        await conn.execute("UPDATE users SET profile_id = $2 WHERE id = $1", user_id, body.profile_id)
        if body.apply_budgets:
            # REPLACE-ALL across BOTH kinds: the key's budget state is the
            # profile's list, not a merge with whatever it had before.
            await conn.execute("DELETE FROM budgets WHERE key_id = $1", key_id)
            await conn.execute("DELETE FROM cost_budgets WHERE key_id = $1", key_id)
            if token_rows:
                await conn.executemany(
                    "INSERT INTO budgets (key_id, model, period, limit_tokens) VALUES ($1,$2,$3,$4)",
                    [(key_id, m, p, lim) for m, p, lim in token_rows],
                )
            if usd_rows:
                await conn.executemany(
                    "INSERT INTO cost_budgets (key_id, model, period, limit_usd) VALUES ($1,$2,$3,$4)",
                    [(key_id, m, p, lim) for m, p, lim in usd_rows],
                )
        if body.apply_grants and not live_grants:
            # Replace the GRANT set only. Deny rows survive (they are
            # load-bearing under the legacy scope grant mode); a deny for a
            # pair the profile now grants is flipped TRUE by the upsert —
            # exactly the PUT /mcp-grants contract.
            await conn.execute("DELETE FROM mcp_tool_acls WHERE key_id = $1 AND allowed", key_id)
            if grant_pairs:
                await conn.executemany(
                    "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
                    "VALUES ($1,$2,$3,TRUE) ON CONFLICT (key_id, server, tool) DO UPDATE SET allowed = TRUE",
                    [(key_id, s, t) for s, t in grant_pairs],
                )
    _invalidate_key_caches()
    applied_budgets = len(token_rows) + len(usd_rows)
    applied_grants = len(grant_pairs)
    await _audit(
        request,
        action="key.profile.apply",
        resource_type="key",
        resource_id=str(key_id),
        details={
            "profile_id": str(body.profile_id),
            "budgets": applied_budgets,
            "grants": applied_grants,
            "live_grants": live_grants,
        },
    )
    return {
        "key_id": str(key_id),
        "user_id": str(user_id),
        "profile_id": str(body.profile_id),
        "budgets": applied_budgets,
        "grants": applied_grants,
        "live_grants": live_grants,
    }


@router.post("/mcp-servers")
async def upsert_mcp_server(body: McpServerUpsert, request: Request, _: AdminDep) -> dict[str, Any]:
    """Upsert an MCP server registration, then resync the registry."""
    # PATH-SAFE NAME (owner-approved fix, audit W6) — see the pattern's
    # comment above for the WHY. Handler-side, not model-side, so the
    # carve-out can compare against the stored row: a name that already
    # exists AS STORED is accepted as-is (the console re-save of a legacy
    # row must keep working); a NEW or CHANGED name must match the rule.
    # First thing in the handler: a refused registration writes nothing and
    # pays no DNS resolution.
    if not re.fullmatch(_MCP_SERVER_NAME_PATTERN, body.name) and (
        await db.fetchval("SELECT 1 FROM mcp_servers WHERE name = $1", body.name) is None
    ):
        raise HTTPException(
            422,
            f"MCP server name {body.name!r} must be a URL path segment — it cannot "
            "contain '/', '?', '#', '%' or control characters "
            "(PATCH /admin/mcp-servers/{name} addresses rows by it)",
        )
    await _check_url_async([body.url], "url")
    if body.tool_policy not in ("all", "allowlist"):
        raise HTTPException(400, "tool_policy must be 'all' or 'allowlist'")
    _check_json_size(body.headers, "headers")
    # auth_token tri-state (audit finding 10c — the clear marker used to be a
    # no-op that the audit trail recorded as a successful clear):
    #   None (omitted)  -> keep any existing stored token (COALESCE below)
    #   ""              -> EXPLICIT CLEAR (writes NULL — the COALESCE is skipped)
    #   non-empty       -> encrypt + store the new token
    if body.auth_token:
        if not secretbox.enabled():
            raise HTTPException(
                503,
                "credential storage disabled: PCAI_LLM_SECRETS_MASTER_KEY is "
                "not set (deploy the Secret, or use auth_secret by-ref)",
            )
        enc: str | None = secretbox.encrypt(body.auth_token)
        token_write: bool = True
    elif body.auth_token == "":
        enc = None
        token_write = True  # explicit clear — write NULL, skip the COALESCE
    else:
        enc = None
        token_write = False  # omitted — keep existing (COALESCE)
    row = await db.fetchrow(
        "INSERT INTO mcp_servers (name, url, headers_json, auth_secret, auth_token_enc, "
        "tool_policy, allowed_tools_json, enabled, priority, description, tool_weight) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) "
        "ON CONFLICT (name) DO UPDATE SET url = $2, headers_json = $3, "
        "auth_secret = $4, "
        + (
            # explicit set-or-clear: write the resolved value, never keep the old one
            "auth_token_enc = $5, "
            if token_write
            # omitted: keep the existing stored token
            else "auth_token_enc = COALESCE($5, mcp_servers.auth_token_enc), "
        )
        + "tool_policy = $6, allowed_tools_json = $7, enabled = $8, priority = $9, "
        "description = $10, "
        # THREE-STATE, expressed as SQL-text branching (the same idiom the
        # auth_token_enc arm above uses) rather than COALESCE($11, ...): the
        # static SQL<->schema gate counts expressions by splitting VALUES on
        # commas, so a comma-bearing expression reads as an extra column and
        # the arity check fails. Behaviour is identical — an omitted weight
        # keeps the stored value, an explicit one is written.
        + ("tool_weight = $11 " if body.tool_weight is not None else "tool_weight = mcp_servers.tool_weight ")
        + "RETURNING id, name, url, auth_secret, "
        "(auth_token_enc IS NOT NULL) AS auth_configured, "
        "tool_policy, allowed_tools_json, enabled, priority, description, tool_weight",
        body.name,
        body.url,
        # headers_json is a TEXT column — serialize explicitly. (asyncpg has
        # no asyncpg.Json wrapper in 0.31; passing one 500'd every call.)
        json.dumps(body.headers),
        body.auth_secret,
        enc,
        body.tool_policy,
        json.dumps(body.allowed_tools),
        body.enabled,
        body.priority,
        body.description or "",
        # INSERT arm needs a concrete value (the column is NOT NULL); the
        # UPDATE arm ignores it when the caller omitted the weight, so a
        # resolved 1.0 here can never reset an existing row.
        body.tool_weight if body.tool_weight is not None else 1.0,
    )
    assert row is not None
    # The relay reads weights through a TTL cache (core.mcp_weights): drop it
    # so this write is live on the NEXT relay turn instead of up to 60s later.
    mcp_weights.invalidate()
    await _refresh_registry_best_effort()
    # details: registration shape + credential PRESENCE markers. auth_token
    # and header VALUES never appear — the audit records the DB OUTCOME
    # (auth_configured from RETURNING), not the request intent (audit fix
    # 10c: a "cleared" marker on a token that survived was a lying trail).
    # The keys() guard keeps hand-built fakes (no auth_configured column)
    # from 500ing the audit read — real asyncpg always has it.
    _configured = bool(row["auth_configured"]) if "auth_configured" in row else bool(body.auth_token)
    await _audit(
        request,
        action="mcp.server.upsert",
        resource_type="mcp_server",
        resource_id=body.name,
        details={
            "url": body.url,
            "auth_secret": body.auth_secret,
            "auth_token_set": _configured,
            "auth_token_cleared": body.auth_token == "" and not _configured,
            "tool_policy": body.tool_policy,
            "allowed_tools": body.allowed_tools,
            "enabled": body.enabled,
            "priority": body.priority,
            "tool_weight": body.tool_weight,
            "header_names": sorted(body.headers),
        },
    )
    return dict(row)


@router.get("/mcp-servers")
async def list_mcp_servers(_: AdminDep) -> list[dict[str, Any]]:
    """Current registry MCP server state (from the registry cache).

    auth_token_enc ciphertext is stripped — the console only needs to know
    WHETHER a panel credential is configured.
    """
    # CREDENTIAL-ISH header redaction (audit finding 20): operators who
    # park an Authorization/Cookie/api-key header in `headers` instead of
    # auth_secret/auth_token got its CLEARTEXT value echoed on every console
    # refresh — inconsistent with the file's own "never returned by any
    # endpoint" posture for panel credentials. Values are now redacted to a
    # presence marker; innocent header names/values (X-Memory-Dataset,
    # X-MCP-Timeout...) pass through untouched.
    # SAME vocabulary as core.audit._SECRET_KEY_RE (audit P2-1: the lists
    # drifted once - X-Dataset-Password was redacted in the audit trail but
    # echoed in cleartext here). Imported, not copied, so they cannot drift.
    #
    # Cross-replica freshness (2026-10-30): the snapshot is per-process, so a
    # server registered on ANOTHER replica used to be missing from this list
    # (and from the "test" button below) until this pod restarted. Re-check the
    # DB watermark on read — rate-limited to registry_admin_fresh_s, fail-open.
    await registry.ensure_fresh()
    servers = _redact_server_headers(await registry.mcp_servers())
    # tool_weight is a RELAY-GOVERNANCE knob, not part of the data-plane
    # registry snapshot (the snapshot is what the federation needs to CALL a
    # server), so it is read here — one small control-plane query, and NOT
    # the enabled-only TTL cache: the console must show the weight an
    # operator stored on a disabled row too. A read failure degrades to the
    # neutral 1.0 rather than 500ing the whole MCP page.
    try:
        weight_rows = await db.fetch("SELECT name, tool_weight FROM mcp_servers")
    except Exception:
        log.warning("mcp-servers: tool_weight lookup failed — reporting the neutral 1.0", exc_info=True)
        weight_rows = []
    stored: dict[str, float] = {}
    for wr in weight_rows or []:
        raw = wr.get("tool_weight")
        stored[str(wr["name"])] = 1.0 if raw is None else float(raw)
    for sv in servers:
        sv["tool_weight"] = stored.get(str(sv.get("name")), 1.0)
    return servers


class McpInvokeBody(BaseModel):
    """Arguments for one operator-driven tool invocation (the console's MCP
    inspector).

    A dict[str, Any], so FastAPI answers a non-object `arguments` with its own
    422 — that IS the contract. Hand-rolling a 400 here would give this one
    route a different error shape from every other admin POST for no gain.
    """

    arguments: dict[str, Any] = Field(default_factory=dict)


class McpServerPatch(BaseModel):
    """Partial update — only provided fields change (console toggles)."""

    enabled: bool | None = None
    tool_policy: str | None = None
    allowed_tools: list[str] | None = Field(default=None, max_length=200)
    # Fleet priority (lower = preferred): None = keep the row's current
    # value — same preservation rule as `enabled` (omitting a field must
    # never silently reset it; 0 is a legal explicit value despite being
    # falsy, hence the is-None check, not truthiness).
    priority: int | None = None


@router.patch("/mcp-servers/{name}")
async def patch_mcp_server(name: str, body: McpServerPatch, request: Request, _: AdminDep) -> dict[str, Any]:
    """Toggle/adjust one server WITHOUT resubmitting the whole row — the
    console's inline checklist and policy dropdown hit this."""
    row = await db.fetchrow(
        "SELECT url, headers_json, auth_secret, tool_policy, allowed_tools_json, enabled, priority "
        "FROM mcp_servers WHERE name = $1",
        name,
    )
    if row is None:
        raise HTTPException(404, f"MCP server {name!r} not found")
    tool_policy = body.tool_policy if body.tool_policy is not None else row["tool_policy"]
    if tool_policy not in ("all", "allowlist"):
        raise HTTPException(400, "tool_policy must be 'all' or 'allowlist'")
    allowed = body.allowed_tools if body.allowed_tools is not None else json.loads(row["allowed_tools_json"] or "[]")
    # enabled preservation (security audit): omitting `enabled` must keep the
    # row's CURRENT value — defaulting to True silently RE-ENABLED a
    # kill-switched server when the console sent a policy-only edit.
    enabled = body.enabled if body.enabled is not None else bool(row["enabled"])
    # priority preservation: same rule as `enabled` — omitted = keep; an
    # explicit 0 must survive (falsy-trap lesson, checked via is-None).
    # row.get (asyncpg Record supports it) keeps older rows without the
    # column readable during the migration window.
    priority = body.priority if body.priority is not None else int(row.get("priority") or 0)
    updated = await db.fetchrow(
        "UPDATE mcp_servers SET enabled = $2, tool_policy = $3, allowed_tools_json = $4, priority = $5 "
        "WHERE name = $1 "
        "RETURNING id, name, url, auth_secret, tool_policy, allowed_tools_json, enabled, priority",
        name,
        enabled,
        tool_policy,
        json.dumps(allowed),
        priority,
    )
    assert updated is not None
    # A PATCH can FLIP `enabled`, which changes the enabled-only weights map
    # the relay caches — invalidate unconditionally (cheap, and a stale map
    # would keep charging a disabled server for up to 60s).
    mcp_weights.invalidate()
    await _refresh_registry_best_effort()
    # details: only the fields the PATCH actually changed (body.model_fields_set).
    await _audit(
        request,
        action="mcp.server.patch",
        resource_type="mcp_server",
        resource_id=name,
        details={field: getattr(body, field) for field in sorted(body.model_fields_set)},
    )
    out = dict(updated)
    out["allowed_tools"] = json.loads(out.pop("allowed_tools_json") or "[]")
    return out


class ModelCost(BaseModel):
    model_name: str = Field(min_length=1, max_length=200)
    # ge + allow_inf_nan=False (audit P1-1): NaN passes every `< 0` comparison,
    # so the old guard was a no-op for it — and a stored NaN poisons
    # SUM(cost_usd) forever (the ledger is append-only) plus 500s the console
    # rollups and the USD budget gate. Upper bound = the NUMERIC(12,8) column max (9999.99999999) — anything larger is rejected by Postgres at write time (asyncpg numeric overflow -> 500);
    # quantize() raises InvalidOperation for any rate >= ~1e26.
    input_per_m: float = Field(0.0, ge=0, allow_inf_nan=False, le=9999.99999999)
    output_per_m: float = Field(0.0, ge=0, allow_inf_nan=False, le=9999.99999999)
    cached_per_m: float = Field(0.0, ge=0, allow_inf_nan=False, le=9999.99999999)
    # P10 billing unit — the CHECK vocabulary model_costs carries. Default
    # 'token': a client that never heard of units writes exactly what every
    # pre-P10 row stores, so existing console/API callers are byte-compatible.
    # Literal (not a free str) makes an out-of-vocabulary unit a 422, never a
    # Postgres CHECK violation 500.
    unit: Literal["token", "char", "second", "image", "request"] = "token"


@router.post("/costs")
async def set_model_cost(body: ModelCost, request: Request, _: AdminDep) -> dict[str, Any]:
    """Price a model: USD per 1M UNITS (input / output / cached).

    Costs are computed AND STORED on each ledger row at request time —
    repricing later never rewrites history. Unpriced models ledger NULL.
    P10: `unit` names what a "1M" of the rates IS — 'token' (default, every
    pre-P10 row), or 'char' | 'second' | 'image' | 'request' for the
    unit-aware routes. The routes that bill a REAL unit price through
    costs.compute_units and REFUSE a mismatched row (guard-reported), so a
    wrong unit here is a named misconfiguration, not a wrong-rate bill.
    """
    for v in (body.input_per_m, body.output_per_m, body.cached_per_m):
        if v < 0:
            raise HTTPException(400, "rates must be >= 0")
    await costs.set_cost(body.model_name, body.input_per_m, body.output_per_m, body.cached_per_m, unit=body.unit)
    await _audit(
        request,
        action="costs.set",
        resource_type="model",
        resource_id=body.model_name,
        details={
            "input_per_m": body.input_per_m,
            "output_per_m": body.output_per_m,
            "cached_per_m": body.cached_per_m,
            "unit": body.unit,
        },
    )
    return {"model_name": body.model_name, "priced": True, "unit": body.unit}


@router.get("/costs")
async def list_model_costs(_: AdminDep) -> dict[str, Any]:
    """All configured model prices, plus the pricing-COVERAGE blind spot
    (audit 2026-11-10 §7): an unpriced model ledgers cost_usd NULL and the
    USD-budget SUM ignores NULL, so a tenant with only a USD budget can burn
    unbounded GPU time on it — this read surface NAMES the gap instead of
    leaving it invisible.

    Shape: {"costs": [<price rows, exactly the projection this endpoint
    always returned>], "unpriced": [<registered model names with no
    model_costs row, sorted>], "unit_mismatch": [{model, unit, expected,
    model_type}]}.

    unpriced uses costs.unpriced (NOT warn_unpriced): the console refreshes
    this endpoint on every Costs-tab visit, and the WARNING line belongs to
    startup/the operator, not to a per-refresh log. The model list is the
    registered POOLS (model_router.models()), deliberately not
    _routing_chat_models(): a MODEL GROUP never needs a price row (the
    selected member bills its own price), so groups would be permanent false
    positives there — and chat-only scoping would hide the same blind spot
    on embedding/voice pools, which bill just as real.

    unit_mismatch (P10): a PRICED model whose model_costs.unit cannot match
    what its route bills is reported here instead of silently billing at the
    wrong rate. The expected units keep the provisional PLURAL spellings the
    2026-11-10 read shape pinned ('tokens'/'seconds'); model_costs.unit stores
    the CHECK vocabulary's singular ('token'/'second'), so a singular stored
    unit is normalized onto its plural expected form for the COMPARISON only —
    a correctly configured token row must not read as a false mismatch.
    """
    rows = await costs.list_costs()
    models = model_router.models()
    unpriced_models = await costs.unpriced(models)
    # The check reads the LIST_COSTS rows (not the _load cache): the rows are
    # this endpoint's own projection and the only place a pre-P10-shaped row
    # (unit absent -> legacy token behaviour, never a mismatch) is visible.
    # Expected-unit map by registry model_type — the provisional plural wire
    # vocabulary (chat/embedding/reranker/decision bill per TOKEN; voice per
    # SECOND of audio). Unknown types are skipped, not guessed.
    _EXPECTED_UNIT = {
        "chat": "tokens",
        "embedding": "tokens",
        "reranker": "tokens",
        "decision": "tokens",
        "voice": "seconds",
    }
    _SINGULAR_TO_PLURAL = {
        "token": "tokens",
        "char": "chars",
        "second": "seconds",
        "image": "images",
        "request": "requests",
    }
    unit_mismatch: list[dict[str, str]] = []
    priced = {str(r.get("model_name")): r for r in rows}
    for name in models:
        row = priced.get(name)
        if row is None:
            continue  # unpriced — already reported above
        unit = row.get("unit")
        if not isinstance(unit, str) or not unit:
            continue  # a pre-P10 row (column absent/empty) — legacy, not a mismatch
        pool = model_router.pool(name)
        types = {str(ep.model_type) for ep in pool.endpoints} if pool is not None and pool.endpoints else set()
        # A MIXED pool may bill more than one unit (per-endpoint routes); the
        # stored unit must match at least one of them.
        expected_units = {_EXPECTED_UNIT[t] for t in types if t in _EXPECTED_UNIT}
        stored = _SINGULAR_TO_PLURAL.get(unit, unit)  # singular CHECK vocab -> provisional plural
        if expected_units and stored not in expected_units:
            unit_mismatch.append(
                {
                    "model": name,
                    "unit": unit,
                    "expected": "/".join(sorted(expected_units)),
                    "model_type": ",".join(sorted(types)),
                }
            )
    return {"costs": rows, "unpriced": unpriced_models, "unit_mismatch": unit_mismatch}


# --- per-model-TYPE default prices (cost_defaults_enabled) ------------------


class ModelCostDefault(BaseModel):
    """Body of POST /costs/defaults — one model TYPE's default rate.

    Same numeric bounds as ModelCost: NaN passes every comparison, and a stored
    NaN would poison every row it priced (the ledger is append-only). The upper
    bound is the NUMERIC(12,8) column max, so an out-of-range value is a 422
    here rather than a Postgres overflow 500 at write time.
    """

    model_type: Literal["chat", "embedding", "reranker", "decision", "voice"]
    input_per_m: float = Field(0.0, ge=0, allow_inf_nan=False, le=9999.99999999)
    output_per_m: float = Field(0.0, ge=0, allow_inf_nan=False, le=9999.99999999)
    cached_per_m: float = Field(0.0, ge=0, allow_inf_nan=False, le=9999.99999999)
    unit: Literal["token", "char", "second", "image", "request"] = "token"


@router.get("/costs/defaults")
async def list_cost_defaults(_: AdminDep) -> dict[str, Any]:
    """The effective per-type default rates, the knob state, and coverage.

    WHY a separate endpoint from GET /costs: that shape ({costs, unpriced,
    unit_mismatch}) is pinned by the console and by tests, and the defaults
    table is a DIFFERENT question ("what does a forgotten price bill at?") from
    the price list. One endpoint per question also means the console can render
    the defaults block on its own without re-reading every price row.

    "covered" is the answer to the operator's actual worry — WHICH models are
    billing at a default right now. It is empty when the knob is off, because
    then nothing is covered and the unpriced list is the whole truth.
    """
    rows = await costs.default_rates()
    return {
        "enabled": costs.defaults_enabled(),
        "defaults": rows,
        "covered": await costs.covered_by_default(model_router.models()),
    }


@router.post("/costs/defaults")
async def set_cost_default(body: ModelCostDefault, request: Request, _: AdminDep) -> dict[str, Any]:
    """Upsert one model TYPE's default rate (an override of the shipped rate).

    Deliberately does NOT flip the master switch: whether a default bills at all
    is a deployment decision (PCAI_LLM_COST_DEFAULTS_ENABLED), and a console
    write silently starting to consume tenants' USD budgets would be the kind of
    remote-control billing change this gateway refuses everywhere else.
    """
    await costs.set_default_rate(
        body.model_type, body.input_per_m, body.output_per_m, body.cached_per_m, unit=body.unit
    )
    await _audit(
        request,
        action="costs.defaults.set",
        resource_type="model_type",
        resource_id=body.model_type,
        details={
            "input_per_m": body.input_per_m,
            "output_per_m": body.output_per_m,
            "cached_per_m": body.cached_per_m,
            "unit": body.unit,
        },
    )
    return {"model_type": body.model_type, "saved": True, "unit": body.unit}


@router.delete("/costs/defaults/{model_type}")
async def delete_cost_default(model_type: str, request: Request, _: AdminDep) -> dict[str, Any]:
    """Clear one type's OVERRIDE — the shipped rate applies again.

    A 404 means "there was no override", not "the type is now unpriced": the
    shipped rate is code, so this endpoint can only ever remove an edit.
    """
    if model_type not in costs.DEFAULT_RATES_BY_TYPE:
        raise HTTPException(404, f"unknown model type {model_type!r}")
    if not await costs.delete_default_rate(model_type):
        raise HTTPException(404, f"model type {model_type!r} has no default-rate override")
    await _audit(
        request,
        action="costs.defaults.delete",
        resource_type="model_type",
        resource_id=model_type,
    )
    return {"deleted": True, "model_type": model_type}


# ORDERING IS LOAD-BEARING: this route is declared AFTER /costs/defaults/*
# because {model_name:path} matches ANY suffix — a defaults DELETE declared
# below it would never be reached (it would be parsed as a model name with a
# slash). Any future /costs/<something> DELETE route must go ABOVE this one.
@router.delete("/costs/{model_name:path}")
async def delete_model_cost(model_name: str, request: Request, _: AdminDep) -> dict[str, Any]:
    """Remove a model's price row — a renamed/decommissioned model leaves the
    old name's price behind forever, and the console had no way to drop it.

    `{model_name:path}` — model names may contain slashes ("Qwen/
    Qwen3.8-27B-FP8"): a plain path param matches a single segment only, and
    even a %2F-encoded URL is decoded back into the path before routing
    (same reason DELETE /models uses it).

    Ledger history is untouched — costs were computed AND STORED per row at
    request time; deletion only affects future requests (they ledger NULL).
    """
    if not await costs.delete_cost(model_name):
        raise HTTPException(404, f"model {model_name!r} is not priced")
    await _audit(request, action="costs.delete", resource_type="model", resource_id=model_name)
    return {"deleted": True, "model": model_name}


@router.get("/mcp-servers/{name}/tools")
async def list_server_tools(name: str, _: AdminDep) -> dict[str, Any]:
    """LIVE list_tools from one registered server — the admin sees the FULL
    catalog (unfiltered; tenant filtering only ever happens on /mcp)."""
    from .routes_mcp import _fetch_tools

    # Cross-replica freshness (2026-10-30): without this, a server registered
    # on the SIBLING replica 404s here ("not in the enabled registry") even
    # though the console just rendered its row from that same cache. The
    # watermark check makes the console converge in ~registry_admin_fresh_s
    # instead of waiting for a pod restart; it is fail-open and rate-limited.
    await registry.ensure_fresh()
    servers = {sv["name"]: sv for sv in await registry.mcp_servers()}
    target = servers.get(name)
    if target is None:
        raise HTTPException(404, f"MCP server {name!r} is not in the enabled registry")
    from .routes_mcp import build_mcp_headers

    try:
        tools = await _fetch_tools(
            target["url"],
            build_mcp_headers(
                target.get("headers", {}),
                target.get("auth_secret"),
                target.get("auth_token_enc"),
            ),
            timeout_s=15.0,  # metadata call — bounded (console "load tools")
        )
    except Exception:
        raise HTTPException(502, f"server {name!r} did not answer list_tools") from None
    # full catalog + which tools the server's own policy admits (admin edits
    # the allowlist HERE; key/profile grant pickers see only allowed ones)
    allowed = set(target.get("allowed_tools") or [])
    policy = target.get("tool_policy", "allowlist")
    return {
        "server": name,
        "policy": policy,
        "allowed_tools": sorted(allowed),
        "tools": [{**t, "allowed": policy == "all" or t["tool"] in allowed} for t in tools],
    }


# The console's inspector drill-in is INTERACTIVE: the operator is watching a
# spinner, so it is bounded well below the 600 s model-paced upstream timeout
# (a wedged server must not park a browser tab for ten minutes) and well above
# the 15 s metadata bound (a real query legitimately takes a while).
_INSPECT_TIMEOUT_S = 120.0


def _audit_arguments_preview(arguments: dict[str, Any], cap: int = 2000) -> str:
    """JSON preview of operator-supplied tool arguments for the audit row,
    truncated to `cap` chars.

    details_redact() at the audit writer already collapses credential-shaped
    keys, so passing raw arguments is safe — but nothing there bounds SIZE, and
    admin_audit is append-only (never pruned): one call carrying a 10 MB
    document argument would add 10 MB to the trail forever, per invocation.
    """
    text = json.dumps(arguments, default=str, ensure_ascii=False)
    if len(text) <= cap:
        return text
    return text[:cap] + "...[truncated]"


@router.post("/mcp-servers/{name}/tools/{tool}/invoke")
async def invoke_server_tool(
    name: str, tool: str, body: McpInvokeBody, request: Request, _: AdminDep
) -> dict[str, Any]:
    """Execute ONE tool on a registered MCP server with operator-supplied
    arguments, and return the raw result — the console inspector's drill-in.

    SECURITY POSTURE (this is a NEW privileged capability, so the reasoning is
    part of the contract):

    - Admin-only (AdminDep) with NO API-key grant path. A tenant key cannot
      reach this route, and it deliberately does not consult
      federation.load_grants: grants exist to bound what a TENANT may call,
      while this is an operator inspecting a server the deployment itself
      registered. Gating it on a tenant's grant set would make the registry
      un-inspectable by the people who own it.
    - NOT screened with _screen_mcp_result. That screen exists because a tool
      result re-enters a MODEL on the /mcp path (prompt-injection defence).
      Here the bytes go to the operator's browser, which escapes them for
      display, and screening would CORRUPT the very output an operator is
      debugging — the whole point of the panel.
    - Every call writes an admin_audit row naming server, tool, outcome and
      the (redacted-at-the-writer, size-capped) arguments: an inspector that
      can fire a destructive tool must leave a trail.

    The tool must be OFFERED by the server (live list_tools) before the call
    is attempted — otherwise this endpoint is an arbitrary-name proxy into an
    in-cluster upstream. That gate is NOT a grant check: a tool outside the
    server's own allowlist still executes (the operator surface is above the
    tenant policy) and the response reports admitted=false so the console can
    say so.

    An upstream result with is_error is a 200 with ok=false: the tool RAN and
    refused/failed, which is a real answer, not a transport fault (routes_mcp
    settles the same way). Only a transport/protocol failure is a 502.
    """
    from .routes_mcp import _fetch_tools, _upstream_session, build_mcp_headers

    # Same cross-replica freshness call list_server_tools makes: a server
    # registered on the SIBLING replica must not 404 here right after the
    # console rendered its row from the shared cache.
    await registry.ensure_fresh()
    servers = {sv["name"]: sv for sv in await registry.mcp_servers()}
    target = servers.get(name)
    if target is None:
        raise HTTPException(404, f"MCP server {name!r} is not in the enabled registry")
    headers = build_mcp_headers(
        target.get("headers", {}),
        target.get("auth_secret"),
        target.get("auth_token_enc"),
    )
    try:
        tools = await _fetch_tools(target["url"], headers, timeout_s=15.0)
    except Exception:
        raise HTTPException(502, f"server {name!r} did not answer list_tools") from None
    if not any(t.get("tool") == tool for t in tools):
        raise HTTPException(404, f"tool {tool!r} is not offered by {name!r}")

    async def do(session: Any) -> Any:
        return await session.call_tool(tool, body.arguments)

    started = time.perf_counter()
    try:
        result = await _upstream_session(target["url"], headers, do, timeout_s=_INSPECT_TIMEOUT_S)
    except Exception as exc:
        # The exception TEXT can carry upstream-controlled material (a URL, a
        # response body); the TYPE is the operator-facing fact and the log
        # keeps the detail.
        log.warning("mcp inspector: upstream %r/%r failed: %s", name, tool, exc)
        raise HTTPException(502, f"upstream call to {name!r}/{tool!r} failed: {type(exc).__name__}") from None
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    is_error = bool(result.is_error)
    # Attribute spelling depends on the installed SDK generation (the same trap
    # _fetch_tools documents for inputSchema): the current mcp_types carries
    # snake_case with a camelCase alias on the wire only.
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    # AUDIT BEFORE THE RESPONSE, not after: the operator sees the result only
    # once the trail exists, so an inspector call can never be observed
    # without its row.
    await _audit(
        request,
        action="mcp.invoke",
        resource_type="mcp_server",
        resource_id=name,
        details={
            "server": name,
            "tool": tool,
            "ok": not is_error,
            "elapsed_ms": elapsed_ms,
            "arguments": _audit_arguments_preview(body.arguments),
        },
    )
    return {
        "ok": not is_error,
        "is_error": is_error,
        "server": name,
        "tool": tool,
        "elapsed_ms": elapsed_ms,
        "admitted": target.get("tool_policy") == "all" or tool in (target.get("allowed_tools") or []),
        "content": [block.model_dump(mode="json", exclude_none=True) for block in result.content],
        "structured": structured,
    }


# ---------------------------------------------------------------------------
# Tool-definition pins (operator re-approval from the console)
# ---------------------------------------------------------------------------
# WHY (2026-12-18): tool_pin_mode=block is durable by design, and so is the
# trap: a server that legitimately ships a new description keeps its tool
# withheld until an operator re-approves it. The CLI (scripts/tool_pin_admin.py)
# is not in the gateway image and needs a Postgres DSN, so it is the wrong
# lever for "the console says 12 tools are withheld". These routes are that
# lever from the admin panel: LIST what is pinned (durable rows merged with the
# live in-process store, optionally checked against the live tool listings),
# and RE-APPROVE one pin or all of them.
#
# RE-APPROVAL SEMANTICS: clear = delete the durable row AND forget the
# in-memory pin. The next observation of the tool is FIRST_SEEN and records the
# definition being served as the new approval. Nothing here ever re-approves a
# definition on its own: only an authenticated operator action removes the pin.
# Sibling replicas still hold the retired digest in memory; core.tool_pin's
# refusal-path re-read (PinStore._refresh_approvals) drops it on their next
# changed-definition observation, so no restart is required.
#
# The store is the relay's process-wide singleton (core.toolrelay._PIN_STORE),
# the same one routes_mcp pins with; importing it lazily here avoids an
# import-cycle and keeps one source of truth.


class ToolPinClearBody(BaseModel):
    """The two shapes one clear can take (mirrors the CLI's target rules)."""

    model_config = ConfigDict(extra="forbid")

    server: str | None = None
    tool: str | None = None
    all: bool = False
    confirm: bool = False


def _iso_ts(value: Any) -> str | None:
    """A TIMESTAMPTZ as a readable ISO-8601 string (None when null)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        try:
            return value.isoformat(timespec="seconds")
        except (ValueError, OverflowError):  # pragma: no cover - a hostile datetime
            return str(value)
    return str(value)


def _tool_pin_state(*, in_db: bool, in_memory: bool, db_fp: str | None, mem_fp: str | None) -> str:
    """One pin's cross-source state label (pure; see list_tool_pins)."""
    if in_db and in_memory:
        return "synced" if db_fp == mem_fp else "diverged"
    return "db_only" if in_db else "memory_only"


def _pin_clear_target(body: ToolPinClearBody) -> tuple[bool, str, str]:
    """Validate a clear ask: (all, server, tool), or 400.

    Names are matched EXACTLY as pinned (only empty/whitespace-only is refused):
    a server or tool name may legitimately carry surrounding padding, and
    stripping before the DELETE would make that pin impossible to clear from the
    console. There is deliberately NO length cap either: the table stores
    whatever the server declared (tool names are not bounded by the gateway's
    schema; server rows have a 200-char create cap but legacy rows may predate
    it), so the clear must be able to address every pinned key. NUL is refused
    because PostgreSQL text cannot contain it, so it can never be a pinned name.
    """
    server = body.server or ""
    tool = body.tool or ""
    if body.all:
        if body.server is not None or body.tool is not None:
            raise HTTPException(400, "all clears every pin; do not also pass server/tool")
        if not body.confirm:
            raise HTTPException(
                400,
                "all deletes EVERY tool-definition pin, so the whole fleet re-approves on its "
                "next observation; pass confirm=true if that is what you mean",
            )
        return True, "", ""
    if not server.strip() or not tool.strip():
        raise HTTPException(
            400,
            "clear needs a target: server + tool for one pin, or all=true with confirm=true for every pin",
        )
    if "\x00" in server or "\x00" in tool:
        raise HTTPException(400, "server and tool names cannot contain NUL characters")
    return False, server, tool


# Overall budget for the optional live-definition check (GET ?check_live=1).
# Per-server: 10 s fetch (metadata bound); at most 6 servers in flight; the
# whole fan-out is capped at 45 s so the console's 60 s request budget holds.
_CHECK_LIVE_TIMEOUT_S = 10.0
_CHECK_LIVE_CONCURRENCY = 6
_CHECK_LIVE_DEADLINE_S = 45.0


async def _live_pin_fingerprints(
    servers: set[str],
) -> dict[str, tuple[dict[str, str] | None, str | None, str | None]]:
    """Live tool definitions for the servers that have pins: server -> (fps, state, error).

    fps maps tool -> current fingerprint; state is None when fps is present, else
    "unregistered" or "unavailable". One bounded list_tools per server (10 s
    per-server timeout, at most 6 in flight, 45 s overall deadline); a dead or
    slow server never breaks the pin list -- it reads unavailable and the rest
    of the servers still report. The overall deadline keeps the call inside the
    console's 60 s request budget even with more pinned servers than one wave.
    """
    from .routes_mcp import _fetch_tools, build_mcp_headers

    out: dict[str, tuple[dict[str, str] | None, str | None, str | None]] = {}
    if not servers:
        return out
    await registry.ensure_fresh()
    registered = {sv["name"]: sv for sv in await registry.mcp_servers()}
    sem = asyncio.Semaphore(_CHECK_LIVE_CONCURRENCY)

    async def one(name: str) -> tuple[str, dict[str, str] | None, str | None, str | None]:
        target = registered.get(name)
        if target is None:
            return name, None, "unregistered", None
        try:
            async with sem:
                tools = await _fetch_tools(
                    target["url"],
                    build_mcp_headers(
                        target.get("headers", {}),
                        target.get("auth_secret"),
                        target.get("auth_token_enc"),
                    ),
                    timeout_s=_CHECK_LIVE_TIMEOUT_S,
                )
        except Exception as exc:
            return name, None, "unavailable", f"list_tools failed: {type(exc).__name__}"
        fps: dict[str, str] = {}
        for entry in tools:
            tool_name = str(entry.get("tool") or "")
            if not tool_name:
                continue
            fps[tool_name] = tool_pin.fingerprint(
                tool_name, entry.get("description"), entry.get("inputSchema"), entry.get("annotations")
            )
        return name, fps, None, None

    tasks = {asyncio.create_task(one(name)): name for name in sorted(servers)}
    done, pending = await asyncio.wait(tasks, timeout=_CHECK_LIVE_DEADLINE_S)
    for task in pending:
        task.cancel()
    if pending:
        # Let cancellation unwind before returning; cancelled fetches never
        # publish anything (and their results are discarded here).
        await asyncio.gather(*pending, return_exceptions=True)
    for task in done:
        try:
            name, fps, state, error = task.result()
        except Exception:
            out[tasks[task]] = (None, "unavailable", "live check failed")
            continue
        out[name] = (fps, state, error)
    for task in pending:
        out[tasks[task]] = (None, "unavailable", "live check deadline exceeded")
    return out


@router.get("/tool-pins")
async def list_tool_pins(_: AdminDep, check_live: bool = False) -> dict[str, Any]:
    """List tool-definition pins: durable rows merged with this process's live store.

    Read-only. check_live=1 additionally fetches each pinned server's live tool
    listing and reports whether the currently served definition matches the
    approved digest (current_state: match | changed | vanished | unavailable |
    unregistered). One dead MCP server never fails the list.

    state per pin: synced | memory_only | db_only | diverged. durable /
    persistence_ok expose whether the store is DB-backed / degraded. A DB read
    fault is reported as db_ok=false plus db_error instead of hiding whatever
    the live store still holds.
    """
    from ..core import toolrelay

    store = toolrelay._PIN_STORE
    mode = tool_pin.resolve_mode(getattr(settings, "tool_pin_mode", tool_pin.DEFAULT_MODE))
    ttl_s = float(getattr(settings, "tool_pin_ttl_s", 0.0) or 0.0)
    store.ttl_s = ttl_s

    db_rows: list[Any] = []
    db_ok = True
    db_error: str | None = None
    try:
        db_rows = await db.fetch(tool_pin._LIST_SQL)
    except asyncpg.UndefinedTableError:
        db_ok = False
        db_error = "the tool_pins table does not exist (this database never created the schema)"
    except Exception as exc:
        db_ok = False
        db_error = f"the database rejected the listing query: {exc}"

    memory = store.live_pins()
    rows_by_key = {(str(row["server"]), str(row["tool"])): row for row in db_rows}
    keys = sorted(set(rows_by_key) | set(memory))
    live: dict[str, tuple[dict[str, str] | None, str | None, str | None]] = {}
    if check_live:
        try:
            live = await _live_pin_fingerprints({server for server, _ in keys})
        except Exception:
            # A registry/refresh fault must not take the list down; every
            # pinned server simply reads as unavailable below.
            log.warning("tool pins: live definition check failed", exc_info=True)
            live = {}

    pins: list[dict[str, Any]] = []
    for server, tool in keys:
        row = rows_by_key.get((server, tool))
        db_fp = str(row["fingerprint"]) if row is not None else None
        mem_fp = memory.get((server, tool))
        approved = db_fp if db_fp is not None else (mem_fp or "")
        item: dict[str, Any] = {
            "server": server,
            "tool": tool,
            "approved_fingerprint": approved,
            "first_seen": _iso_ts(row["first_seen"]) if row is not None else None,
            "last_seen": _iso_ts(row["last_seen"]) if row is not None else None,
            "in_db": row is not None,
            "db_fingerprint": db_fp,
            "in_memory": mem_fp is not None,
            "memory_fingerprint": mem_fp,
            "state": _tool_pin_state(
                in_db=row is not None,
                in_memory=mem_fp is not None,
                db_fp=db_fp,
                mem_fp=mem_fp,
            ),
            "current_fingerprint": None,
            "current_state": None,
            "current_error": None,
        }
        if check_live:
            fps, state, error = live.get(server, (None, "unavailable", "live check did not run"))
            if state is not None:
                item["current_state"] = state
                item["current_error"] = error
            elif fps is None:
                item["current_state"] = "unavailable"
            elif tool not in fps:
                item["current_state"] = "vanished"
            else:
                current_fp = fps[tool]
                item["current_fingerprint"] = current_fp
                item["current_state"] = "match" if current_fp == approved else "changed"
        pins.append(item)

    return {
        "mode": mode,
        "ttl_s": ttl_s,
        "count": len(pins),
        "pins": pins,
        "durable": store.durable,
        "persistence_ok": store.persistence_ok,
        "db_ok": db_ok,
        "db_error": db_error,
    }


def _tool_pin_caches_clear() -> None:
    """Drop this replica's cached upstream listings after a pin clear.

    WHY: clear forgets the in-memory pin. If this replica's TTL catalog cache
    still holds the OLD definition, the very next offer can re-record the old
    digest as FIRST_SEEN, and the fresh (changed) definition is then CHANGED and
    withheld again -- the operator would have to clear twice. Dropping the
    caches makes the next observation read the definition actually served.
    Sibling replicas keep their in-memory pin until their own CHANGED refusal
    triggers the DB re-read, where a stale cached OLD definition is a MATCH (not
    a re-pin); invalidation is only needed on the replica whose memory was
    cleared. Best-effort: a cache fault must never fail the clear.
    """
    try:
        from .routes_proxy import catalog_cache_clear

        catalog_cache_clear()
    except Exception:
        log.debug("tool pins: relay catalog cache clear failed", exc_info=True)
    try:
        from .routes_mcp import listing_cache_clear

        listing_cache_clear()
    except Exception:
        log.debug("tool pins: /mcp listing cache clear failed", exc_info=True)


@router.post("/tool-pins/clear")
async def clear_tool_pins(body: ToolPinClearBody, request: Request, _: AdminDep) -> dict[str, Any]:
    """Re-approve one tool definition (or every pin) by clearing its durable pin.

    Deletes the tool_pins row(s) on the gateway's own pool, then forgets the
    matching key(s) in the live store. The next observation of each cleared
    tool is FIRST_SEEN, so the definition being served is recorded as the new
    approval; sibling replicas drop the retired digest on their next
    changed-definition observation via the store's refusal-path re-read. No
    restart. all=true requires confirm=true (the CLI's --all --yes).

    An absent pin is not an error (cleared=false): re-approving something
    already cleared is idempotent. A DB fault (other than a missing table) is
    a 503 and the live store is NOT touched, so memory and durable state cannot
    disagree in the failure direction.
    """
    from ..core import toolrelay

    all_pins, server, tool = _pin_clear_target(body)
    target = "all" if all_pins else f"{server}__{tool}"
    store = toolrelay._PIN_STORE
    mode = tool_pin.resolve_mode(getattr(settings, "tool_pin_mode", tool_pin.DEFAULT_MODE))

    db_error: str | None = None
    db_rows_deleted = 0
    try:
        if all_pins:
            tag = await db.execute(tool_pin._CLEAR_SQL)
        else:
            tag = await db.execute(tool_pin._DELETE_ONE_SQL, server, tool)
        db_rows_deleted = tool_pin.rows_affected(tag)
    except asyncpg.UndefinedTableError:
        db_error = "the tool_pins table does not exist; only in-memory pins were cleared"
    except Exception as exc:
        # A failed durable delete is an operator-visible outcome too: leave a
        # trail row BEFORE returning 503 (memory was not touched, so nothing
        # half-cleared). The exception detail is redacted/bounded at the writer.
        fail_detail = f"the database rejected the clear: {exc}"
        await _audit(
            request,
            action="tool_pin.clear",
            resource_type="tool_pin",
            resource_id=target,
            details={
                "server": server or None,
                "tool": tool or None,
                "all": all_pins,
                "mode": mode,
                "ok": False,
                "db_rows_deleted": 0,
                "memory_removed": 0,
                "db_error": fail_detail,
            },
        )
        raise HTTPException(503, fail_detail) from None

    if all_pins:
        memory_removed = store.forget_all()
    else:
        memory_removed = 1 if store.forget(server, tool) else 0
    cleared = bool(db_rows_deleted or memory_removed)
    if cleared:
        # The serving replica's memory is now empty for the cleared key(s): drop
        # its cached listings so the next observation cannot re-pin a stale OLD
        # definition as FIRST_SEEN (which would leave the fresh definition CHANGED).
        _tool_pin_caches_clear()

    await _audit(
        request,
        action="tool_pin.clear",
        resource_type="tool_pin",
        resource_id=target,
        details={
            "server": server or None,
            "tool": tool or None,
            "all": all_pins,
            "mode": mode,
            "ok": True,
            "db_rows_deleted": db_rows_deleted,
            "memory_removed": memory_removed,
            "db_error": db_error,
        },
    )

    if cleared:
        note = (
            f"cleared {db_rows_deleted} durable pin(s) and {memory_removed} in-memory pin(s) "
            f"for {target}; the next observation records the served definition as approved "
            "(no restart needed on current builds; restart an older replica that lacks the "
            "refusal-path re-read)"
        )
    elif all_pins:
        note = "no pins recorded: nothing was deleted"
    else:
        note = f"no pin matched {target}: nothing was deleted; its next observation is already FIRST_SEEN"
    return {
        "ok": True,
        "cleared": cleared,
        "target": target,
        "db_rows_deleted": db_rows_deleted,
        "memory_removed": memory_removed,
        "db_error": db_error,
        "note": note,
    }


@router.post("/registry/refresh")
async def refresh_registry(request: Request, _: AdminDep) -> dict[str, Any]:
    """Manual resync of router/registry caches from the DB.

    Needed after out-of-band changes (a K8s Secret for an upstream key was
    rotated, an endpoint was toggled by tooling) that bypass the admin API.
    Also drops the relay's tool-catalog TTL cache: an operator forcing a
    refresh wants FRESH catalogs, not up-to-120s-stale ones.
    """
    # The MANUAL refresh surfaces the error (the operator asked for a resync
    # — silently keeping a stale snapshot would defeat the endpoint's whole
    # purpose); the post-mutation wrapper is the one that degrades quietly.
    await registry.refresh()
    from .routes_proxy import catalog_cache_clear  # deferred: no import cycle

    catalog_cache_clear()
    _guardrail_spec_cache_clear()  # the operator's resync-everything button clears both data-plane caches
    models = model_router.models()
    servers = _redact_server_headers(await registry.mcp_servers())
    # ADMIN-15: the resync mutates in-process caches — it leaves an audit row
    # like every other admin action (counts only, no secrets).
    await _audit(
        request,
        action="registry.refresh",
        resource_type="registry",
        resource_id="refresh",
        details={"models": len(models), "mcp_servers": len(servers)},
    )
    return {"models": models, "mcp_servers": servers}


# ---------------------------------------------------------------------------
# profiles (budget-driven model cascade, 0.2)
# ---------------------------------------------------------------------------


class BudgetPreset(BaseModel):
    """One key-creation budget preset (a template, not live state).

    Exactly ONE limit per entry, the same contract the live-key route
    (POST /admin/keys/{id}/budgets) enforces:
      limit_tokens -> a row in budgets (token budget)
      limit_usd    -> a row in cost_budgets (dollar budget)
    Both kinds are stamped onto a key created with the profile. The
    exactly-one rule is validated in the ROUTE (not here) so the
    enrollment path, which reads raw defaults_json written by an older
    build, gets the identical refusal from core.budgets.split_preset_budgets.
    """

    model: str = "*"
    period: str  # day|week|month (validated below)
    # Bounds mirror the COLUMNS (core.budgets.MAX_LIMIT_*), not a round
    # number: a preset above the column maximum would otherwise pass this
    # model, be saved, and 500 at the INSERT on every later stamp.
    limit_tokens: int | None = Field(None, gt=0, le=MAX_LIMIT_TOKENS)
    limit_usd: float | None = Field(None, gt=0, le=MAX_LIMIT_USD)


class McpGrant(BaseModel):
    server: str = Field(min_length=1, max_length=200)
    tool: str = Field(min_length=1, max_length=200)


class LimitPresets(BaseModel):
    """Optional rate/concurrency presets a profile stamps onto keys.

    Any field left null is ignored (the key keeps whatever the create
    request or API default specified). Propagated to EXISTING attached keys
    only via the explicit propagate-limits action — never as a silent
    side effect of saving the profile.
    """

    rate_limit_rpm: int | None = Field(None, gt=0)
    rate_limit_tpm: int | None = Field(None, gt=0)
    max_concurrent: int | None = Field(None, ge=0)


class MemoryPreset(BaseModel):
    """Enrollment-memory preset (review §2): `provision: true` opts every
    redeem under this profile into per-user memory datasets (the redeemer's
    explicit `memory_opt_in: false` still declines — the human at the
    keyboard beats the preset)."""

    provision: bool


class ProfileCreate(BaseModel):
    # THE NAME CHARSET (audit 2026-11-10): profile names render in the console
    # dropdowns and the CSV exports — the INVARIANT's own comment requires the
    # same rule every other name surface enforces (tenants/users/keys above,
    # the team-leader mint, the enroll door).
    name: str = Field(min_length=1, max_length=200, pattern=_NAME_PATTERN)
    model_order: list[str] = Field(default_factory=list, max_length=100)
    # Key-creation presets: budgets + MCP tool grants stamped onto every key
    # created with this profile ("profiles as defaults").
    budgets: list[BudgetPreset] = Field(default_factory=list, max_length=100)
    mcp_grants: list[McpGrant] = Field(default_factory=list, max_length=200)
    # Agents this profile OFFERS (agent_profiles names). THREE-STATE on purpose:
    # None = the caller did not speak (an older console) -> leave the existing
    # selection untouched; [] = clear it. A plain default-empty list would make
    # every older POST silently wipe the profile's agents — the same
    # destructive-by-omission hazard the separate profile_agents table exists
    # to avoid (db/schema.py).
    # SCOPE: only `agents` is protected this way. The OTHER preset fields below
    # (model_order, budgets, mcp_grants, live_grants, limits, memory) are still
    # rebuilt from the body into defaults_json on every upsert, so a partial POST
    # from an older console DOES reset them — a pre-existing hazard this change
    # did not take on (tracked in the changelog as a residual).
    agents: list[str] | None = Field(None, max_length=100)
    # §3a live grants: mcp_grants evaluate AT CALL TIME for every key of
    # this profile (per-key rows stay exceptions) instead of stamping once
    # at creation. Editing this profile re-scopes running keys on their
    # NEXT call — the explicit trust-model decision the roadmap named.
    live_grants: bool = False
    # Named grant-profile preset (P0-3, 2026-10-26): when set, the named
    # preset (observe | egress | mutate | admin — mcpf.federation
    # MCP_PROFILE_PRESETS, resolved from the ONE server-class constant) is
    # expanded against the live per-server tool catalogs and UNIONED into
    # the profile's mcp_grants. Absent (the default) leaves the stored
    # defaults_json byte-identical in shape — no preset is implied, and no
    # existing profile/key grant set changes unless an operator stamps one.
    mcp_grant_preset: Literal["observe", "egress", "mutate", "admin"] | None = None
    limits: LimitPresets | None = None
    # Off-peak billing fraction for keys under this profile (null = inherit
    # the gateway default PCAI_LLM_OFFPEAK_FRACTION during low-demand).
    offpeak_fraction: float | None = Field(None, gt=0.0, le=1.0)
    # Per-profile tool-relay BUDGET, in fractional UNITS (2026-11-03) — NOT a
    # count of model rounds. Every tool call charges its MCP server's
    # tool_weight (0.1 = a cheap call), so 8.0 is "eight neutral calls".
    # null = INHERIT the site default (settings.tool_relay_max_iterations,
    # read as the same unit budget), which is the pre-feature bound. ge=1: a
    # sub-1 budget would refuse the turn's first call, which reads as an
    # outage rather than a limit; le=4096 matches the iteration cap's scale.
    tool_relay_budget: int | None = Field(None, ge=1, le=4096)
    # Per-profile model-routing rollout (consumed by the proxy through
    # core.model_routing.profile_routing_config, TTL-cached ~60s per user —
    # console edits take effect within a minute, no restart). 'off' keeps
    # today's byte-for-byte behavior; routing_min_model is the ladder FLOOR
    # and must name a model IN model_order (validated fail-closed below) —
    # a floor off the ladder is silently unusable downstream.
    routing_policy: Literal["off", "shadow", "active"] = "off"
    routing_min_model: str = ""
    # Enrollment-time memory preset (review §2): keys created through codes
    # bound to this profile provision a private RAG dataset unless the
    # redeemer explicitly declines. Stored in defaults_json under "memory";
    # null = the profile declares nothing (the request's answer, else the
    # deployment default, applies).
    memory: MemoryPreset | None = None


class McpGrantsReplace(BaseModel):
    grants: list[McpGrant] = Field(default_factory=list, max_length=200)
    # allowed=FALSE deny rows written alongside the grants (D-F1): the
    # console sends pairs it unticked-that-were-held so an mcp-scoped key
    # under the default "scope" grant mode keeps them OFF the relay
    # catalog. Optional + defaulted empty so every existing caller body
    # (PUTs without the field) stays valid.
    denies: list[McpGrant] = Field(default_factory=list, max_length=500)


class ProfileCreated(BaseModel):
    id: uuid.UUID
    name: str
    model_order: list[str]


class UserAssignProfile(BaseModel):
    profile_id: uuid.UUID | None  # null clears the profile


# Stamp-time catalog resolution cap (P0-3): one live list_tools per classified
# server, bounded like the console's "load tools" metadata probe. A wedged
# server burns at most this long before it is reported unavailable.
_PRESET_STAMP_TIMEOUT_S = 15.0


async def _preset_stamp_catalogs() -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Live per-server tool catalogs for EVERY classified server
    (mcpf.federation.MCP_SERVER_CLASSES) — the input preset_pairs resolves a
    named preset against. Returns (catalogs, unavailable): a server that is
    unregistered, unreachable, or times out lands in 'unavailable' and
    contributes NO pairs (fail-safe under-provision for a grant stamp — the
    caller must surface the gap, see create_profile). Live list_tools per
    server (same bounded shape as GET /mcp-servers/{name}/tools), NOT the
    per-key ACL rows: a preset stamps what the server OFFERS, not what some
    key happens to hold.
    """
    from .routes_mcp import _fetch_tools, build_mcp_headers  # deferred: no import cycle

    servers = {sv["name"]: sv for sv in await registry.mcp_servers()}
    catalogs: dict[str, list[dict[str, Any]]] = {}
    unavailable: list[str] = []
    for name in sorted(MCP_SERVER_CLASSES):
        target = servers.get(name)
        if target is None:
            unavailable.append(name)
            continue
        try:
            catalogs[name] = await _fetch_tools(
                target["url"],
                build_mcp_headers(
                    target.get("headers", {}),
                    target.get("auth_secret"),
                    target.get("auth_token_enc"),
                ),
                timeout_s=_PRESET_STAMP_TIMEOUT_S,
            )
        except Exception:
            log.warning("profile preset stamp: catalog fetch for %r failed — server reported unavailable", name)
            unavailable.append(name)
    return catalogs, unavailable


# ============================================================================
# Agent profiles (2026-10-29) — named tool surfaces exposed as model endpoints.
# ============================================================================
# An agent is a bundle of MCP servers — optionally narrowed to specific TOOLS on
# each server — that a request can select by naming it as its MODEL
# (core.agents is the resolver; GET /v1/models advertises them with
# pcai.type="agent"). The tool surface a request then sees is the INTERSECTION
# of the key's grants and the agent's (server, tool) selection — the profile
# narrows the agent, the agent narrows the profile, and the key stays the hard
# boundary.
#
# WHY A SEPARATE TABLE and not a profiles.defaults_json key: create_profile
# rebuilds defaults_json from the request body, so anything stored there is
# silently deleted by any older console POST (the destructive-by-omission
# hazard live_grants already carries). See db/schema.py for the full rationale,
# including why server-level selection is safe HERE (an agent only ever HIDES
# grants) but not for a table that creates them.


class AgentUpsert(BaseModel):
    # THE NAME CHARSET (audit 2026-11-10): an agent name IS a callable model id
    # (/v1/models advertises it; it renders in the console and the CSV exports)
    # — the same rule every other name surface enforces, per the invariant.
    name: str = Field(min_length=1, max_length=200, pattern=_NAME_PATTERN)
    description: str = Field("", max_length=400)
    servers: list[str] = Field(default_factory=list, max_length=100)
    # Per-server TOOL narrowing: {server: [tool, ...]}. A server OMITTED here is
    # WHOLE-SERVER (every tool it exposes) — the pre-2026-11-04 meaning, so an
    # older console that never sends this field keeps saving whole-server
    # agents. A key in this map that is not in 'servers' is refused (dead
    # config would silently narrow nothing).
    tools: dict[str, list[str]] = Field(default_factory=dict)
    # '' = let the profile chat cascade pick the serving model (the agent then
    # chooses TOOLS + prompt, not the model). A pinned name must be a
    # registered CHAT model and is still bounded by the key's allowed_models at
    # request time — an agent is never an ACL bypass.
    model: str = Field("", max_length=200)
    system_prompt: str = Field("", max_length=8000)
    enabled: bool = True


def _validate_agent_name(name: str, registered: set[str]) -> str:
    """Refuse a name the resolver would never reach. Returns the cleaned name."""
    clean = name.strip()
    if not clean:
        raise HTTPException(400, "agent name must not be blank")
    if clean != name:
        raise HTTPException(400, f"agent name {name!r} has surrounding whitespace — model ids are exact")
    if clean in agents_mod.RESERVED_NAMES:
        raise HTTPException(
            400,
            f"agent name {clean!r} is reserved (the resolver handles it before any agent lookup:"
            f" {sorted(agents_mod.RESERVED_NAMES)}) — pick another name",
        )
    if clean.startswith("routing"):
        # routing / routing__<model> are the complexity-router pseudo-models.
        raise HTTPException(400, f"agent name {clean!r} collides with the routing pseudo-model namespace")
    if clean in registered:
        # A registered model of that name wins every resolution (classify_request
        # says 'pinned'), so the agent would be advertised and unreachable.
        raise HTTPException(400, f"agent name {clean!r} is already a registered model — pick another name")
    return clean


async def _validate_agent_servers(servers: list[str]) -> list[str]:
    """Every named server must exist in the live registry. Returns the deduped list."""
    wanted = list(dict.fromkeys(str(s) for s in servers))
    if not wanted:
        return []
    live = {str(sv["name"]) for sv in await registry.mcp_servers()}
    unknown = [s for s in wanted if s not in live]
    if unknown:
        # FAIL LOUD: an agent naming a server that does not exist would resolve
        # to a narrower surface than the operator wrote, silently.
        raise HTTPException(400, f"agent servers not registered: {unknown} — registered: {sorted(live)}")
    return wanted


# Bound on the total number of narrowed tool names an agent may carry. Well
# above any real fleet surface (the reference deployment exposes ~111 tools);
# the cap exists so a bad script cannot store an unbounded blob.
_MAX_AGENT_TOOLS = 2000


def _validate_agent_tools(tools: dict[str, list[str]], servers: list[str]) -> dict[str, list[str]]:
    """Validate per-server tool narrowing. Returns a deduped, stripped map.

    Tool names are NOT checked against a live catalog: that would make a save
    depend on an MCP server being up, and a stale/unknown name is SAFE here —
    narrowing can only hide, so a name the server does not expose simply
    matches nothing. Server names ARE checked against 'servers', because that
    one is pure config (nothing to probe).
    """
    if not tools:
        return {}
    allowed = set(servers)
    unknown = sorted(set(tools) - allowed)
    if unknown:
        raise HTTPException(
            400,
            f"agent tools name server(s) not in servers: {unknown} — servers: {servers}",
        )
    out: dict[str, list[str]] = {}
    total = 0
    for server, names in tools.items():
        picked = list(dict.fromkeys(str(n).strip() for n in names if str(n).strip()))
        if not picked:
            raise HTTPException(
                400,
                f"agent tools for {server!r} is empty — remove the server from 'servers' instead",
            )
        long_names = [n for n in picked if len(n) > 200]
        if long_names:
            raise HTTPException(400, f"agent tool names must be ≤200 chars: {long_names[:3]}")
        total += len(picked)
        if total > _MAX_AGENT_TOOLS:
            raise HTTPException(400, f"an agent may narrow at most {_MAX_AGENT_TOOLS} tools")
        out[server] = picked
    return out


def _validate_agent_model(model: str) -> str:
    """'' (cascade) or a registered CHAT model. Anything else is dead config."""
    name = model.strip()
    if not name:
        return ""
    if name not in model_router.models():
        raise HTTPException(400, f"agent model {name!r} is not a registered model")
    from ..core.cascade import pool_serves_chat  # local: keeps this module import-light

    pool = model_router.pool(name)
    # serves_chat's any() predicate — the ONE chat-type rule (same as the data
    # plane's admission gates). The old endpoints[0] test REFUSED a mixed pool
    # whose first-registered endpoint happened to be non-chat even when another
    # member serves chat, so a legitimate agent save was rejected purely for
    # registration order (cross-review 2026-11-03).
    if pool is not None and not pool_serves_chat(pool):
        raise HTTPException(
            400,
            f"agent model {name!r} is a {pool.endpoints[0].model_type} endpoint, not chat —"
            " an agent serves /v1/chat/completions (leave empty to use the profile cascade)",
        )
    return name


@router.post("/agents", status_code=201)
async def upsert_agent(body: AgentUpsert, request: Request, _: AdminDep) -> dict[str, Any]:
    """Create or update an agent by name (upsert — the console saves one form).

    Validates against the LIVE registry rather than trusting the body: a name
    that shadows a model or a reserved alias, a server that does not exist, or
    a pinned model that cannot serve chat are all refused here, where the
    operator can see why — never stored as config that silently does nothing.
    """
    name = _validate_agent_name(body.name, set(model_router.models()))
    servers = await _validate_agent_servers(body.servers)
    tools = _validate_agent_tools(body.tools, servers)
    model = _validate_agent_model(body.model)
    row = await db.fetchrow(
        "INSERT INTO agent_profiles (name, description, servers, tools, model, system_prompt, enabled) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7) "
        "ON CONFLICT (name) DO UPDATE SET description = $2, servers = $3, tools = $4, model = $5, "
        "system_prompt = $6, enabled = $7, updated_at = now() "
        "RETURNING id, name, description, servers, tools, model, system_prompt, enabled",
        name,
        body.description,
        servers,
        json.dumps(tools, sort_keys=True),
        model,
        body.system_prompt,
        body.enabled,
    )
    assert row is not None
    out = dict(row)
    out["servers"] = list(out.get("servers") or [])
    out["tools"] = {s: list(t) for s, t in agents_mod.parse_tools(out.get("tools")).items()}
    # The prompt is operator prose up to 8 000 chars: audit its LENGTH, never
    # its body (the append-only trail must not carry prompt text — same
    # discipline as the routing-prompt audit row).
    await _audit(
        request,
        action="agent.upsert",
        resource_type="agent",
        resource_id=name,
        details={
            "description": body.description,
            "servers": servers,
            # tool NAMES are config, not secrets, but the trail wants the shape
            # (how much narrower than the servers), not a second copy of it.
            "tools": {s: len(t) for s, t in tools.items()},
            "model": model,
            "enabled": body.enabled,
            "system_prompt_chars": len(body.system_prompt),
        },
    )
    return out


@router.get("/agents")
async def list_agents(_: AdminDep) -> list[dict[str, Any]]:
    """Every agent, with the profiles that OFFER it.

    The reverse index is the question an operator actually asks ("who can use
    this agent?"), and it is one join away — so it ships with the listing
    instead of leaving the console to N+1 it.
    """
    out = []
    offered: dict[str, list[str]] = {}
    try:
        for link in await db.fetch(
            "SELECT pa.agent_id, p.name FROM profile_agents pa JOIN profiles p ON p.id = pa.profile_id"
        ):
            offered.setdefault(str(link["agent_id"]), []).append(str(link["name"]))
    except Exception:
        log.warning("agents: profile join failed — listing agents without profile attribution", exc_info=True)
    for agent in await agents_mod.list_all():
        entry = {
            "id": str(agent.id),
            "name": agent.name,
            "description": agent.description,
            "servers": list(agent.servers),
            "tools": {s: list(t) for s, t in agent.tools.items()},
            "model": agent.model,
            "system_prompt": agent.system_prompt,
            "system_prompt_chars": len(agent.system_prompt),
            "enabled": agent.enabled,
            "profiles": sorted(offered.get(str(agent.id), [])),
        }
        out.append(entry)
    return out


@router.delete("/agents/{name}", status_code=204)
async def delete_agent(name: str, request: Request, _: AdminDep) -> Response:
    """Delete an agent. profile_agents rows cascade; keys are untouched.

    A key that named this agent as its model starts 404ing on that name
    immediately (it is an unregistered alias again, and an unprofiled ordering
    makes it a 404) — which is the honest outcome: the agent is gone.
    """
    deleted = await db.fetchrow("DELETE FROM agent_profiles WHERE name = $1 RETURNING id", name)
    if deleted is None:
        raise HTTPException(404, f"agent {name!r} does not exist")
    await _audit(request, action="agent.delete", resource_type="agent", resource_id=name, details={})
    return Response(status_code=204)


@router.post("/profiles", status_code=201)
async def create_profile(body: ProfileCreate, request: Request, _: AdminDep) -> dict[str, Any]:
    """Create/update a profile: named key-creation defaults.

    model_order = budget-cascade preference (first model with headroom
    serves). budgets + mcp_grants are PRESETS stamped onto every key created
    with this profile. routing_policy/routing_min_model opt the profile into
    model routing (core.model_routing) — the proxy picks the pair up via its
    TTL-cached profile_routing_config (~60s per user), so a save goes live
    within a minute. Upsert by name.
    """
    # Preset validation goes through the SAME splitter the enrollment path
    # and the seeding use (core.budgets.split_preset_budgets): exactly one
    # of limit_tokens / limit_usd per entry, period in day|week|month,
    # positive value. One validator, so a profile saved here can never be
    # a preset the redeem or the create-key seeding would refuse.
    if "budgets" in body.model_fields_set:
        try:
            presets = [b.model_dump() for b in body.budgets]
            split_preset_budgets(presets)
            # CROSS-ENTRY check (audit W6 follow-up F6): two presets for the
            # SAME (model, period) KIND pass the per-entry validator and then
            # PK-collide at every stamp (the seeding INSERT carries no ON
            # CONFLICT) — a permanent 500 for every key this profile mints or
            # redeems. Refused HERE, naming the duplicate. Same (model,
            # period) with DIFFERENT kinds is legitimate: a token cap and a
            # USD cap are different tables and different limits.
            seen: set[tuple[str, str, str]] = set()
            for preset in presets:
                kind = "tokens" if preset.get("limit_tokens") is not None else "usd"
                mpp = (str(preset.get("model") or "*"), str(preset.get("period")), kind)
                if mpp in seen:
                    raise ValueError(
                        f"duplicate budget preset for model {mpp[0]!r} period {mpp[1]!r} ({mpp[2]}) — "
                        "every key minted from this profile would fail to stamp"
                    )
                seen.add(mpp)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
    # --- MERGE, NOT REPLACE (2026-10-29) -------------------------------------
    # This endpoint is an upsert and used to rebuild EVERY preset from the body,
    # so a partial POST — `{"name":"poweruser","agents":["Admin-Agent"]}` — silently
    # wiped model_order, budgets, mcp_grants and live_grants. The console always
    # sends the whole form, so only curl/scripts were exposed; that is exactly
    # the path an operator takes to add one agent, which makes the hazard a
    # trap rather than a theoretical one.
    #
    # RULE: a field the caller did NOT send keeps its stored value. Sending an
    # explicit value — including [] or null — still REPLACES or CLEARS it, so
    # the operator can always say "empty this" on purpose.
    #
    # model_fields_set is the discriminator, NOT a None check: `offpeak_fraction`
    # and `limits` use null as a REAL value ("inherit" / "clear"), so an absent
    # field and an explicit null must not collapse into the same thing.
    #
    # Read-modify-write, not one statement: the JSON document needs a merge that
    # COALESCE cannot express per-key, and this is an admin endpoint (a
    # concurrent double-save is an operator double-click, not a data plane
    # concern). The upsert below stays the single writer.
    provided = set(body.model_fields_set)
    prev = await db.fetchrow(
        "SELECT id, model_order, defaults_json, offpeak_fraction, routing_policy, "
        "routing_min_model, tool_relay_budget FROM profiles WHERE name = $1",
        body.name,
    )
    # .get, not [] — asyncpg Records and the test fakes both implement it, and a
    # row that omits an optional column must degrade to the control default
    # rather than 500 (the same discipline as core.keys.key_record_from_row).
    prev_defaults: dict[str, Any] = {}
    if prev is not None:
        try:
            prev_defaults = json.loads(prev.get("defaults_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            prev_defaults = {}
    # Start from the STORED document so keys this build does not know about
    # survive a save (a future field, or a hand edit) — the same reason the
    # three-state agents list lives in its own table.
    defaults: dict[str, Any] = dict(prev_defaults)
    model_order = (
        list(body.model_order)
        if "model_order" in provided
        else (list(prev.get("model_order") or []) if prev is not None else [])
    )
    routing_policy = (
        body.routing_policy
        if "routing_policy" in provided
        else (str(prev.get("routing_policy") or "off") if prev is not None else "off")
    )
    routing_min_model = (
        body.routing_min_model
        if "routing_min_model" in provided
        else (str(prev.get("routing_min_model") or "") if prev is not None else "")
    )
    offpeak_fraction = (
        body.offpeak_fraction
        if "offpeak_fraction" in provided
        else (prev.get("offpeak_fraction") if prev is not None else None)
    )
    # Tool-relay budget: same MERGE rule as every other scalar here — a
    # partial save (say, agents only) must not clear a stored budget, while an
    # explicit null DOES clear it (= back to inheriting the site default).
    tool_relay_budget = (
        body.tool_relay_budget
        if "tool_relay_budget" in provided
        else (prev.get("tool_relay_budget") if prev is not None else None)
    )
    if "budgets" in provided:
        # exclude_none keeps each stored preset to its ONE limit key, so a
        # reader can branch on presence instead of on a null test.
        defaults["budgets"] = [b.model_dump(exclude_none=True) for b in body.budgets]
    defaults.setdefault("budgets", [])
    if "mcp_grants" in provided:
        defaults["mcp_grants"] = [[g.server, g.tool] for g in body.mcp_grants]
    defaults.setdefault("mcp_grants", [])
    if "live_grants" in provided:
        # §3a live grants: TRUE = the grant list evaluates AT CALL TIME for every
        # key of this profile (per-key rows stay exceptions); absent/false =
        # stamps-at-create. Sending false explicitly CLEARS the stored flag.
        if body.live_grants:
            defaults["live_grants"] = True
        else:
            defaults.pop("live_grants", None)
    if "limits" in provided:
        if body.limits is not None:
            defaults["limits"] = body.limits.model_dump(exclude_none=True)
        else:
            defaults.pop("limits", None)
    if "memory" in provided:
        if body.memory is not None:
            defaults["memory"] = body.memory.model_dump()
        else:
            defaults.pop("memory", None)

    # THE ORDERING IS ALSO AN ACL — REFUSE A STALE ID (2026-10-23 defect).
    # /v1/enroll derives an enrolled key's allowed_models as
    # [m for m in model_order if m in registered] (routes_enroll ~line 481),
    # which is the right least-privilege default but makes a never-registered
    # or RENAMED id a SILENT subtraction: the model vanishes from every key
    # minted from this profile, with no error anywhere. The live shape that
    # caused the bug report was an ordering naming "Qwen/Qwen3.8-27B-FP8"
    # while the registry served "Qwen3.8-27B" — an operator's model looked
    # "configured without limits for Qwen" and was in fact "configured without
    # Qwen". The ACL semantics are NOT changed here (an ACL is a security
    # boundary); the truncation is simply made impossible to reach silently.
    # Registered-but-unusual entries stay allowed: this checks registry
    # membership, not good taste.
    #
    # SCOPE — the guard applies only when the registry is NON-EMPTY. With no
    # models registered the derived ACL is [] whatever the ordering says
    # (`[m for m in order if m in registered]`), and routes_enroll passes
    # `allowed_models or None` into create_key — an empty ACL means
    # allow-ALL, so nothing can be hidden and there is no silent truncation to
    # prevent. Refusing there would instead block the legitimate
    # bootstrap/teardown ordering: a fresh install whose chart seeds profiles
    # before endpoints, and a site draining its registry. The defect this
    # guards needs a registry to hide models FROM.
    registered_models = model_router.models()
    # MODEL GROUPS (2026-11-08): a chat group is a valid LADDER entry — the
    # routing capability order may name the group instead of listing its
    # members (that is the whole point: one rung, not three). Chat groups only;
    # a non-chat group would never be a chat rung. The loader is TTL-cached and
    # never raises; a fault degrades to the pool-only check.
    if settings.model_groups_enabled:
        try:
            from ..core import model_groups as _mg

            await _mg.load()
            registered_models = [
                *registered_models,
                *[
                    _g.name
                    for _g in _mg.snapshot().values()
                    if getattr(_g, "model_type", "chat") == "chat" and _g.name not in registered_models
                ],
            ]
        except Exception:
            log.debug("profile: model groups unavailable for the ordering check (fail-open)", exc_info=True)
    # Validate the EFFECTIVE ordering, but only when the caller actually sent
    # one: a partial save (say, agents only) must not be refused because a model
    # stored months ago has since left the registry — that would make an
    # unrelated edit impossible to save. It was validated when it was written.
    stale = [m for m in model_order if m not in registered_models] if "model_order" in provided else []
    if stale and registered_models:
        raise HTTPException(
            400,
            f"model_order entries not registered: {stale} - registered: {registered_models} "
            "(a stale id here silently removes the model from every enrolled key's allowed_models)",
        )
    # routing_min_model must be empty or name a model ON the ladder: a floor
    # outside model_order is unusable downstream (core.model_routing pins the
    # floor to the ceiling and warns per user = "no downgrade"), so refuse it
    # here instead of persisting a config that silently never downgrades.
    if (
        ("routing_min_model" in provided or "model_order" in provided)
        and routing_min_model
        and routing_min_model not in model_order
    ):
        raise HTTPException(
            400,
            "routing_min_model must be one of the profile's models "
            f"{model_order} (or empty = no downgrade), got {routing_min_model!r}",
        )
    preset_unavailable: list[str] = []
    preset_pair_count = 0
    if body.mcp_grant_preset is not None:
        # Preset expansion (P0-3): live catalogs -> (server, tool) pairs ->
        # the named preset's selection. Catalog gaps are REPORTED, never
        # silently swallowed: a server that is down or unregistered at
        # stamp time contributes no pairs, so the stamp is a
        # FAIL-SAFE under-provision (fewer grants, never more) — but the
        # response and the audit row say so, because a stamp that reads
        # complete while a class's whole server was unreachable would
        # mislead the operator about what keys of this profile can call.
        catalogs, preset_unavailable = await _preset_stamp_catalogs()
        catalog_pairs = preset_catalog_pairs(catalogs)
        resolved = preset_pairs(body.mcp_grant_preset, catalog_pairs)
        preset_pair_count = len(resolved)
        explicit = [(g[0], g[1]) for g in defaults["mcp_grants"]]
        merged_pairs = list(dict.fromkeys([*explicit, *resolved]))
        defaults["mcp_grants"] = [[s, t] for s, t in merged_pairs]
        defaults["mcp_grant_preset"] = body.mcp_grant_preset
    elif "mcp_grant_preset" in provided:
        # An explicit null clears the recorded preset NAME without touching the
        # pairs it once expanded to (the operator is editing the grants now).
        defaults.pop("mcp_grant_preset", None)
    # ADMIN-4: agent-existence validation runs BEFORE the profiles upsert.
    # The old order upserted the profile (and invalidated the team-envelope
    # cache) and only THEN refused an unknown agent with a 400 — a failed
    # request left a persisted, unaudited write plus a stale routing cache.
    # The 400 now fires before any write; the audit/invalidate order below
    # is unchanged.
    wanted: list[str] | None = None
    if body.agents is not None:
        wanted = list(dict.fromkeys(str(a) for a in body.agents))
        if wanted:
            known = {
                str(r["name"]): r["id"]
                for r in await db.fetch("SELECT id, name FROM agent_profiles WHERE name = ANY($1::text[])", wanted)
            }
            missing = [a for a in wanted if a not in known]
            if missing:
                # FAIL LOUD: a profile offering a non-existent agent would look
                # configured while offering nothing (the stale-model_order
                # defect class this endpoint already refuses for models).
                raise HTTPException(
                    400,
                    f"agents not defined: {missing} — create them under POST /admin/agents first",
                )
    row = await db.fetchrow(
        # The NEW column is bound at $7 and listed FIRST, while the argument
        # tuple keeps the historical order (name, model_order, defaults,
        # offpeak, routing_policy, routing_min_model, tool_relay_budget):
        # $5/$6 stay the routing pair, so every existing positional reader
        # (the admin tests' args[3..5] fakes, the console) is unchanged.
        "INSERT INTO profiles (tool_relay_budget, name, model_order, defaults_json, offpeak_fraction, "
        "routing_policy, routing_min_model) "
        "VALUES ($7, $1, $2, $3, $4, $5, $6) "
        "ON CONFLICT (name) DO UPDATE SET model_order = $2, defaults_json = $3, "
        "offpeak_fraction = $4, routing_policy = $5, routing_min_model = $6, "
        "tool_relay_budget = $7 "
        "RETURNING id, name, model_order, defaults_json, offpeak_fraction, "
        "routing_policy, routing_min_model, tool_relay_budget",
        body.name,
        model_order,
        json.dumps(defaults),
        offpeak_fraction,
        routing_policy,
        routing_min_model,
        tool_relay_budget,
    )
    # PROFILE PRESETS FEED DERIVED TEAM CAPS (2026-10-30 review): the gate
    # caches each key's TeamEnrollment (model_caps included) for a short TTL, so
    # a preset edit must invalidate it exactly like an enrollment write —
    # otherwise the OLD N x preset caps keep enforcing for up to the TTL after
    # this save. "ANY write that changes an envelope" includes this one.
    teams.invalidate()
    # The profile row (model_order, offpeak_fraction, tool_relay_budget) is
    # committed: drop this pod's auth + profile-ordering caches so attached
    # keys re-read it on the next request.
    _invalidate_key_caches()
    # --- agent selection (2026-10-29) ---------------------------------------
    # Written to its OWN table, in ONE statement (delete+insert), because
    # create_profile rebuilds defaults_json from this request body — an agent
    # list stored there would be wiped by any older console POST.
    # The three-state body.agents (None = untouched, [] = clear) is what keeps
    # "an older console saves a budget change" from erasing the selection.
    if body.agents is not None:
        # `wanted` was validated ABOVE the upsert (ADMIN-4); reuse it here.
        assert wanted is not None
        wanted = wanted or []
        assert row is not None
        # BOTH halves are load-bearing (2026-11-06 incident, and the review
        # that followed it):
        #   * PostgreSQL evaluates a data-modifying CTE against the SAME
        #     snapshot as the outer statement, so a row the CTE deletes is
        #     STILL VISIBLE to the INSERT's uniqueness check. A blanket
        #     "DELETE every link, then INSERT every wanted agent" therefore
        #     raises duplicate key on EVERY re-save — the 500 that started
        #     this.
        #   * Adding ON CONFLICT DO NOTHING to that blanket delete would be
        #     WORSE than the 500: the delete commits while the conflicting
        #     insert is skipped, silently REMOVING the agents that were meant
        #     to stay. "Do nothing" is only correct when the conflicting row
        #     is one we intend to keep.
        # So the DELETE removes ONLY the links no longer selected. The kept
        # links stay live and untouched, their re-insert conflicts for real,
        # and DO NOTHING keeps them: final membership equals the requested
        # set, idempotently. The mcp_tool_acls propagate below has the same
        # delete+insert shape and the same guard for the same snapshot reason.
        await db.execute(
            "WITH gone AS ("
            "  DELETE FROM profile_agents WHERE profile_id = $1"
            "   AND agent_id NOT IN (SELECT id FROM agent_profiles WHERE name = ANY($2::text[]))) "
            "INSERT INTO profile_agents (profile_id, agent_id) "
            "SELECT $1, a.id FROM agent_profiles a WHERE a.name = ANY($2::text[]) "
            "ON CONFLICT (profile_id, agent_id) DO NOTHING",
            row["id"],
            wanted,
        )
    # P3 (audit 2026-10-29): the router's per-user policy cache had no
    # invalidator, so a floor/policy change lagged up to 60s per user in this
    # process. The DB write is done — drop the cache now (the seam added in
    # core.model_routing alongside the cache itself).
    from ..core import model_routing  # local: the module is deliberately import-light

    model_routing.clear_policy_cache()
    assert row is not None
    out = dict(row)
    out["budgets"] = defaults["budgets"]
    out["mcp_grants"] = defaults["mcp_grants"]
    out["mcp_grant_preset"] = defaults.get("mcp_grant_preset")
    out["preset_grants"] = preset_pair_count
    out["preset_catalog_ok"] = not preset_unavailable
    out["preset_unavailable_servers"] = preset_unavailable
    # Round-trip the agent selection so the console can re-render the form from
    # a save response (None = the caller did not speak, so report what is
    # stored — an empty list would read as "cleared").
    out["agents"] = body.agents if body.agents is not None else None
    # details: the preset payload IS the profile's durable shape (no secrets
    # — budgets/grants/limits/routing are all operator policy). Records the
    # EFFECTIVE values (post-merge), because that is what the row now holds;
    # `provided` names the fields this call actually changed, which is what
    # makes a partial save legible in the trail.
    await _audit(
        request,
        action="profile.upsert",
        resource_type="profile",
        resource_id=str(row["id"]),
        details={
            "name": body.name,
            "model_order": model_order,
            "budgets": defaults.get("budgets", []),
            "mcp_grants": defaults.get("mcp_grants", []),
            "limits": defaults.get("limits", {}),
            "offpeak_fraction": offpeak_fraction,
            "routing_policy": routing_policy,
            "routing_min_model": routing_min_model,
            "tool_relay_budget": tool_relay_budget,
            "provided": sorted(provided),
            "memory": defaults.get("memory"),
            "live_grants": bool(defaults.get("live_grants")),
            "agents": body.agents,
            "mcp_grant_preset": defaults.get("mcp_grant_preset"),
            "preset_grants": preset_pair_count,
            "preset_catalog_ok": not preset_unavailable,
            "preset_unavailable_servers": preset_unavailable,
        },
    )
    return out


@router.get("/profiles")
async def list_profiles(_: AdminDep) -> list[dict[str, Any]]:
    """All profiles with cascade orderings + creation presets (+ routing
    rollout knobs, so the console round-trips everything POST accepts).

    ADDITIVE per-profile reporting of the ordering's DOUBLE DUTY (2026-10-23):
    model_order is a cascade preference AND (via the enroll redeem path) the
    source of every enrolled key's allowed_models. The console could not show
    that, so an ordering that had drifted from the registry read as "no
    models configured" while it was actively hiding models from keys.
    'stale_models' names the ordering entries with no pool, and 'acl_effect'
    states what an enrolled key will actually be allowed. Existing fields are
    untouched — this is reporting, not a shape change.
    """
    registered = model_router.models()
    registered_set = set(registered)
    from ..core.cascade import serves_chat  # local: keeps this module import-light

    # Agents per profile (2026-10-29): the same reverse index the agents
    # listing carries, from the profile side — one query, no N+1.
    offered: dict[str, list[str]] = {}
    try:
        for link in await db.fetch(
            "SELECT pa.profile_id, a.name FROM profile_agents pa JOIN agent_profiles a ON a.id = pa.agent_id"
        ):
            offered.setdefault(str(link["profile_id"]), []).append(str(link["name"]))
    except Exception:
        log.warning("profiles: agent selection lookup failed — reporting none", exc_info=True)
    out = []
    for r in await db.fetch(
        "SELECT id, name, model_order, defaults_json, offpeak_fraction, "
        "routing_policy, routing_min_model, tool_relay_budget FROM profiles ORDER BY name"
    ):
        d = dict(r)
        try:
            defaults = json.loads(d.pop("defaults_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            defaults = {}
        d["budgets"] = defaults.get("budgets", [])
        d["mcp_grants"] = defaults.get("mcp_grants", [])
        d["live_grants"] = bool(defaults.get("live_grants"))  # §3a live evaluation flag
        d["mcp_grant_preset"] = defaults.get("mcp_grant_preset")  # P0-3 preset round-trip
        d["limits"] = defaults.get("limits", {})
        d["memory"] = defaults.get("memory")  # the enrollment-memory preset, round-tripped
        order = list(d.get("model_order") or [])
        d["stale_models"] = [m for m in order if m not in registered_set]
        # THE DOUBLE DUTY, reported (2026-10-29): model_order is BOTH the chat
        # cascade AND the source of every enrolled key's allowed_models, so a
        # non-chat entry is legitimate (it grants the pool to enrolled keys) and
        # can never be a cascade step (core.cascade.serves_chat skips it). The
        # panel shows these separately so "why is the embedding model in the
        # auto chain?" is answerable from the console instead of the source.
        d["non_chat_models"] = [m for m in order if m in registered_set and not serves_chat(m)]
        # The exact expression routes_enroll uses. Duplicated deliberately:
        # importing the redeem path here would invert the dependency (the
        # admin plane must not depend on the enrollment route module), and a
        # one-line list comprehension is cheaper to keep in sync than a
        # cross-module import cycle. If that expression changes, this display
        # becomes wrong — which is why the comment names its source.
        d["acl_effect"] = {"mode": "derived", "models": [m for m in order if m in registered_set]}
        # The agents this profile OFFERS, name-sorted. [] = none, which is the
        # honest answer for every profile that predates the feature (a key of
        # such a profile sees no agent entries in /v1/models).
        d["agents"] = sorted(offered.get(str(d["id"]), []))
        out.append(d)
    return out


@router.post("/profiles/{profile_id}/propagate-limits")
async def propagate_profile_limits(profile_id: uuid.UUID, request: Request, _: AdminDep) -> dict[str, Any]:
    """Push the profile's limit presets onto ALL keys of attached users.

    EXPLICIT action (never a side effect of saving): changing a profile's
    presets silently rewriting live keys' rate limits would be a surprise —
    this endpoint is the operator saying "apply now". Only fields the
    profile actually presets are written; keys are read per request, so
    changes are live immediately. Returns the per-field update counts.
    """
    if not await _exists("profiles", profile_id):
        raise HTTPException(404, f"profile {profile_id} not found")
    prow = await db.fetchrow("SELECT defaults_json FROM profiles WHERE id = $1", profile_id)
    try:
        defaults = json.loads((prow["defaults_json"] if prow else None) or "{}")
    except (json.JSONDecodeError, TypeError):
        defaults = {}
    limits = defaults.get("limits", {}) or {}
    sets: list[str] = []
    args: list[Any] = []
    for jcol, lkey in (
        ("rate_limit_rpm", "rate_limit_rpm"),
        ("rate_limit_tpm", "rate_limit_tpm"),
        ("max_concurrent", "max_concurrent"),
    ):
        if limits.get(lkey) is not None:
            args.append(int(limits[lkey]))
            sets.append(f"{jcol} = ${len(args)}")
    if not sets:
        raise HTTPException(400, "profile has no limit presets to propagate")
    args.append(profile_id)
    tag = await db.execute(
        f"UPDATE api_keys SET {', '.join(sets)} "
        f"WHERE user_id IN (SELECT id FROM users WHERE profile_id = ${len(args)}) "
        "AND revoked_at IS NULL",
        *args,
    )
    _invalidate_key_caches()
    await _audit(
        request,
        action="profile.limits.propagate",
        resource_type="profile",
        resource_id=str(profile_id),
        details={"fields": [s.split(" =")[0] for s in sets], "tag": tag},
    )
    return {"propagated": tag, "fields": [s.split(" =")[0] for s in sets]}


@router.post("/profiles/{profile_id}/propagate-grants")
async def propagate_profile_grants(profile_id: uuid.UUID, request: Request, _: AdminDep) -> dict[str, Any]:
    """Push the profile's MCP grant presets onto ALL keys of attached users.

    EXPLICIT action (never a save side effect): replacing live keys' tool ACLs
    silently would be a surprise — this endpoint is the operator saying "apply
    now", the grants twin of propagate-limits.

    WHY A BUTTON WHEN live_grants EXISTS: live grants are the drift-free answer
    (the profile's list IS the key's list on every call, no propagation at all).
    This is the STAMPED model every existing key was minted under, and an
    operator who does not want to switch a profile's evaluation mode still needs
    a way to re-sync keys created before the grants changed. Prefer
    live_grants for anything you expect to keep editing.

    DESTRUCTIVE BY DESIGN: each attached key's grant rows are REPLACED by the
    profile's list — per-key exceptions included, because this is a re-stamp and
    not a merge. Refuses when the profile declares NO grants: an accidental
    click must never zero a fleet's tool surface (clearing stays per-key, or an
    explicit profile edit).
    """
    if not await _exists("profiles", profile_id):
        raise HTTPException(404, f"profile {profile_id} not found")
    prow = await db.fetchrow("SELECT defaults_json FROM profiles WHERE id = $1", profile_id)
    try:
        defaults = json.loads((prow["defaults_json"] if prow else None) or "{}")
    except (json.JSONDecodeError, TypeError):
        defaults = {}
    pairs = {
        (str(g[0]), str(g[1]))
        for g in (defaults.get("mcp_grants") or [])
        if isinstance(g, (list, tuple)) and len(g) == 2
    }
    if not pairs:
        raise HTTPException(
            400,
            "profile has no mcp_grants to propagate — an empty list would REPLACE every"
            " attached key's grants with nothing (clear them per key instead)",
        )
    # ONE statement, delete-then-insert inside a CTE: a half-applied fleet is
    # not a reachable state. The pairs ride as two ALIGNED arrays through a
    # single unnest($2, $3) — that covers a full server x tool grid and a
    # hand-picked list with the same shape, so there is no second code path to
    # get wrong. ON CONFLICT flips a surviving allowed=FALSE row back to TRUE
    # (a deny row for a pair the profile now grants must not outlive the stamp).
    pair_servers = [p[0] for p in sorted(pairs)]
    pair_tools = [p[1] for p in sorted(pairs)]
    tag = await db.execute(
        "WITH gone AS ("
        "  DELETE FROM mcp_tool_acls WHERE key_id IN ("
        "    SELECT k.id FROM api_keys k JOIN users u ON u.id = k.user_id"
        "     WHERE u.profile_id = $1 AND k.revoked_at IS NULL)) "
        "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
        "SELECT k.id, p.srv, p.tool, TRUE "
        "  FROM api_keys k JOIN users u ON u.id = k.user_id "
        "  CROSS JOIN unnest($2::text[], $3::text[]) AS p(srv, tool) "
        " WHERE u.profile_id = $1 AND k.revoked_at IS NULL "
        "ON CONFLICT (key_id, server, tool) DO UPDATE SET allowed = TRUE",
        profile_id,
        pair_servers,
        pair_tools,
    )
    keys = await db.fetchval(
        "SELECT count(*) FROM api_keys k JOIN users u ON u.id = k.user_id "
        " WHERE u.profile_id = $1 AND k.revoked_at IS NULL",
        profile_id,
    )
    _invalidate_key_caches()
    await _audit(
        request,
        action="profile.grants.propagate",
        resource_type="profile",
        resource_id=str(profile_id),
        # Pair COUNT and key COUNT, never the pair list: the trail already
        # records the profile's grants on its own upsert row.
        details={"grants": len(pairs), "keys": int(keys or 0), "tag": tag},
    )
    return {"propagated": int(keys or 0), "grants": len(pairs), "tag": tag}


@router.delete("/profiles/{profile_id}")
async def delete_profile(profile_id: uuid.UUID, request: Request, _: AdminDep, force: bool = False) -> dict[str, Any]:
    """Delete a profile.

    Guards: users still attached to the profile would silently lose their
    cascade behavior (direct model resolution) — refused with a count unless
    ?force=true, which detaches them (users.profile_id -> NULL) and deletes.
    Enrollments referencing the profile would silently lose their derived
    team budget envelope (enrollments.profile_id -> NULL) — ALWAYS refused
    with a count (no force override): reassign the enrollments first.
    Keys created from the profile are UNAFFECTED either way: budgets and MCP
    grants were copied onto the key at creation, not referenced.
    """
    if not await _exists("profiles", profile_id):
        raise HTTPException(404, f"profile {profile_id} not found")
    attached = await db.fetchval("SELECT count(*) FROM users WHERE profile_id = $1", profile_id)
    n = int(attached or 0)
    if n and not force:
        raise HTTPException(
            409,
            f"profile has {n} attached user(s) — they would lose their cascade. "
            "Reassign them or retry with ?force=true to detach and delete.",
        )
    # CORE-9: enrollments.profile_id is ON DELETE SET NULL, so deleting a
    # profile an enrollment references SILENTLY strips the team's derived
    # budget envelope (the cap derives live from the profile's preset) while
    # the team's keys keep working — an invisible budget loss. Refused
    # unconditionally (even ?force=true: force detaches USERS explicitly,
    # it must not silently disarm an enrollment's cap). Reassign the
    # enrollments to another profile (or delete them) first.
    enrolled = await db.fetchval("SELECT count(*) FROM enrollments WHERE profile_id = $1", profile_id)
    m = int(enrolled or 0)
    if m:
        raise HTTPException(
            409,
            f"profile is referenced by {m} enrollment(s) — deleting would silently drop their "
            "derived team budget envelope (enrollments.profile_id -> NULL). "
            "Reassign those enrollments to another profile (or delete them) first.",
        )
    await db.execute("DELETE FROM profiles WHERE id = $1", profile_id)
    # The delete rewrote rows both caches mirror (teams.enrollment_from_row
    # derives the envelope from the profile; model_routing caches the
    # per-user policy derived from the profile). Drop both now — the create
    # path already invalidates the teams cache for the same reason.
    teams.invalidate()
    from ..core import model_routing  # local: the module is deliberately import-light

    model_routing.clear_policy_cache()
    _invalidate_key_caches()
    await _audit(
        request,
        action="profile.delete",
        resource_type="profile",
        resource_id=str(profile_id),
        details={"detached_users": n, "force": force},
    )
    return {"deleted": True, "detached_users": n}


@router.put("/users/{user_id}/profile", status_code=200)
async def assign_profile(user_id: uuid.UUID, body: UserAssignProfile, request: Request, _: AdminDep) -> dict[str, Any]:
    """Attach (or clear, with null) a profile on a user."""
    if not await _exists("users", user_id):
        raise HTTPException(404, f"user {user_id} not found")
    if body.profile_id is not None and not await _exists("profiles", body.profile_id):
        raise HTTPException(404, f"profile {body.profile_id} not found")
    row = await db.fetchrow(
        "UPDATE users SET profile_id = $2 WHERE id = $1 RETURNING id, tenant_id, name, profile_id",
        user_id,
        body.profile_id,
    )
    assert row is not None
    _invalidate_key_caches()
    await _audit(
        request,
        action="user.profile.set",
        resource_type="user",
        resource_id=str(user_id),
        details={"profile_id": str(body.profile_id) if body.profile_id else None},
    )
    return dict(row)


def _fold_unit_rows(rows: list[Any], group_cols: tuple[str, ...]) -> list[dict[str, Any]]:
    """Fold GROUPING SETS per-unit subrows into their group's total row.

    The unit-aware rollups (P10) group by (group, unit_kind) AS WELL AS the
    group itself — one SUM(billable_units) across kinds adds CHARS to SECONDS,
    which is not a number (cross-validation wave 2, 2026-11-10). The group
    total row (unit_kind IS NULL) keeps every shared aggregate EXACTLY as the
    pre-GROUPING-SETS query computed it; each per-unit subrow contributes one
    key to the total row's `billable_units_by_unit` object ({unit: units}).
    The fold runs AFTER the whole pass (subrows and totals interleave in the
    SQL ordering) and the folded list is re-sorted, so the API's own order is
    the one both consoles default to.

    ORDER BY BILLED COST (2026-11-23): the rollups are chargeback views and the
    consoles now DEFAULT to the billed-cost column, so the server's order must
    agree with them — sorting by gross cost_usd made by-model and by-key
    disagree about who the top spender is on any discounted (off-peak) traffic,
    and a client that trusts the server order inherited the wrong ranking.
    cost_usd is the tie-break: on an undiscounted deployment the two columns
    are equal and the previous, stable order is preserved.
    """
    folded: list[dict[str, Any]] = []
    by_unit: dict[tuple[Any, ...], dict[str, float]] = {}
    seen: set[tuple[Any, ...]] = set()
    for r in rows:
        d = dict(r)
        unit_kind = d.pop("unit_kind", None)
        unit_units = d.pop("unit_units", None)
        key = tuple(d.get(c) for c in group_cols)
        if unit_kind is None:
            # DEFENCE IN DEPTH (2026-11-13 duplicate-row report): GROUPING
            # SETS emits the (group) total AND, when the data carries NULL
            # unit_kinds, a (group, unit_kind) row whose unit_kind is also
            # NULL. For an all-NULL group the two are IDENTICAL; for a mixed
            # group the second is a PARTIAL wearing the total's name (the
            # live 18-vs-5 cohere-transcribe pair). The SQL's HAVING is the
            # primary fix (it never returns the phantom); this guard keeps a
            # reverted/older query from resurrecting the duplicate. Only the
            # total and the NULL subrow can share a key, so dropping a
            # repeated key is safe.
            if key in seen:
                continue
            seen.add(key)
            folded.append(d)
        else:
            by_unit.setdefault(key, {})[str(unit_kind)] = float(unit_units or 0.0)
    for d in folded:
        d["billable_units_by_unit"] = by_unit.get(tuple(d.get(c) for c in group_cols), {})
    folded.sort(
        key=lambda d: (d.get("billed_cost_usd") or 0.0, d.get("cost_usd") or 0.0),
        reverse=True,
    )
    return folded


async def _usage_summary_payload(since_dt: datetime | None, until_dt: datetime | None) -> dict[str, Any]:
    """Ledger rollup body for one bounded window (the console-cache loader).

    Split out of the /usage/summary route so the live, cached and prefetched
    paths all run the identical four queries. The wire contract (the bigint
    casts, the gate's own status predicate, the unit-aware folds and the
    window echo) is documented in full on the route below.
    """
    _since_dt, _until_dt = since_dt, until_dt
    _cond = " WHERE ts >= $1 AND ts <= $2" if _since_dt else ""
    _cond_l = " WHERE l.ts >= $1 AND l.ts <= $2" if _since_dt else ""
    _win = [_since_dt, _until_dt] if _since_dt else []
    row = await db.fetchrow(
        f"""
        SELECT
          -- The tenant made this many requests (cross-validation wave 2):
          -- routing rows are the gateway's OWN decision turn, settled under
          -- the caller's key — counting them here reported 2 requests where
          -- the tenant made 1. The routing spend stays visible as its own
          -- line below.
          count(*) FILTER (WHERE status <> 'routing')                AS requests,
          count(*) FILTER (WHERE status = 'routing')                 AS routing_requests,
          COALESCE(SUM(total_tokens), 0)::bigint                      AS total_tokens,
          COALESCE(SUM(prompt_tokens), 0)::bigint                     AS input_tokens,
          COALESCE(SUM(completion_tokens), 0)::bigint                 AS output_tokens,
          COALESCE(SUM(cached_tokens), 0)::bigint                     AS cached_tokens,
          count(*) FILTER (WHERE status = 'cache_hit')                AS cache_hit_requests,
          -- TOKEN-WEIGHTED cache hit rate (audit follow-up: the raw request-level
          -- count read 0 while 4.7B of 4.75B input tokens were upstream
          -- prompt-cached — vLLM/SGLang report those as cached_tokens>0 on 'ok'
          -- rows, not as status='cache_hit' rows). cache_hit rows are the
          -- GATEWAY response cache (embeddings, and chat since 2026-11-02):
          -- they never reached an upstream, so including them would report a
          -- 100%-cached request as if the model server had served it from
          -- prefix cache. The rate is therefore computed over rows that
          -- actually hit the upstream. cached/input is the number an
          -- operator means.
          CASE WHEN COALESCE(SUM(prompt_tokens) FILTER (WHERE status <> 'cache_hit'), 0) > 0
               THEN ROUND(100.0 * SUM(cached_tokens) FILTER (WHERE status <> 'cache_hit') / SUM(prompt_tokens) FILTER (WHERE status <> 'cache_hit'), 1)
               ELSE NULL END                                          AS cache_hit_rate_pct,
          COALESCE(SUM(cost_usd), 0)::float                           AS cost_usd,
          COALESCE(SUM(cost_usd) FILTER (WHERE status = 'routing'), 0)::float AS routing_cost_usd,
          -- The GATE's own number (2026-10-30) WITH the gate's own money
          -- predicate: the budget SUM adds AND status IN (_COSTED_SQL), so the
          -- console MUST too — comparing the gate's spend against a summary
          -- that also summed the gateway's own routing rows showed +26.7%
          -- phantom spend (cross-validation wave 2, measured).
          COALESCE(SUM({_budget_token_value("usage_ledger")})
                   FILTER (WHERE usage_ledger.status IN ({_COSTED_SQL})), 0)::float AS billed_tokens,
          COALESCE(SUM(cost_usd * billing_fraction), 0)::float        AS billed_cost_usd
        FROM usage_ledger{_cond}
        """,
        *_win,
    )
    raw_by_model = await db.fetch(
        f"""
        SELECT model,
               count(*)                                            AS requests,
               COALESCE(SUM(prompt_tokens), 0)::bigint             AS input_tokens,
               COALESCE(SUM(completion_tokens), 0)::bigint         AS output_tokens,
               COALESCE(SUM(cached_tokens), 0)::bigint             AS cached_tokens,
               count(*) FILTER (WHERE status = 'cache_hit')        AS cache_hits,
               CASE WHEN COALESCE(SUM(prompt_tokens) FILTER (WHERE status <> 'cache_hit'), 0) > 0
                    THEN ROUND(100.0 * SUM(cached_tokens) FILTER (WHERE status <> 'cache_hit') / SUM(prompt_tokens) FILTER (WHERE status <> 'cache_hit'), 1)
                    ELSE NULL END                                  AS cache_hit_rate_pct,
               COALESCE(SUM(cost_usd), 0)::float                   AS cost_usd,
               COALESCE(SUM(total_tokens * billing_fraction), 0)::float AS billed_tokens,
               COALESCE({_billable_tokens_sql("usage_ledger")}, 0)::float AS billable_tokens,
               COALESCE(SUM(cost_usd * billing_fraction), 0)::float     AS billed_cost_usd,
               unit_kind,
               -- P10 unit-aware billing (see the /usage explorer note):
               -- summed PER UNIT KIND only — one SUM across kinds adds chars
               -- to seconds (cross-validation wave 2, 2026-11-10); the
               -- per-unit GROUPING SETS subrows are folded into the model
               -- total row's billable_units_by_unit object in Python.
               COALESCE(SUM(billable_units), 0)::float             AS unit_units
        FROM usage_ledger{_cond}
        -- GROUPING SETS is a UNION ALL of the grouping sets: for rows whose
        -- unit_kind is NULL (every ordinary chat row) the (model, unit_kind)
        -- set emits a group that DUPLICATES the (model) total — and for a
        -- mixed group it emits a PARTIAL with the same name (the 2026-11-13
        -- "every usage row twice" report). Keep only the true total row and
        -- the real per-unit subrows.
        GROUP BY GROUPING SETS ((model), (model, unit_kind))
        HAVING GROUPING(unit_kind) = 1 OR unit_kind IS NOT NULL
        ORDER BY model, unit_kind NULLS FIRST
        """,
        *_win,
    )
    by_model = _fold_unit_rows(raw_by_model, ("model",))
    # CHARGEBACK ROLLUP (2026-10-20): grouped by (key NAME, user), NOT by
    # key_id. `POST /keys/{id}/rotate` mints a NEW key row with the SAME name
    # and user and revokes the old one, so grouping by id split one logical
    # credential's spend across every rotation generation — the console listed
    # andrew-admin four times with four unrelated cost figures. A chargeback
    # view answers "who consumed what", and that answer must survive rotation.
    #
    # SAFETY of the merge: api_keys.name is NOT unique, but (name, user) is the
    # unit an operator thinks in and u.name is what the console's user filter
    # keys on — so u.name STAYS in the GROUP BY and two different people can
    # never collapse into one row. usage_ledger.key_id has no FK, but keys are
    # only ever REVOKED (never deleted), so every ledger row resolves to a name.
    # `generations` counts the distinct key rows behind a row, so a rotated
    # credential stays visible as rotated instead of masquerading as one key.
    raw_by_key = await db.fetch(
        f"""
        SELECT k.name AS key_name, u.name AS user_name,
               count(DISTINCT l.key_id)                            AS generations,
               count(*)                                            AS requests,
               COALESCE(SUM(l.prompt_tokens), 0)::bigint           AS input_tokens,
               COALESCE(SUM(l.completion_tokens), 0)::bigint       AS output_tokens,
               COALESCE(SUM(l.cached_tokens), 0)::bigint           AS cached_tokens,
               count(*) FILTER (WHERE l.status = 'cache_hit')      AS cache_hits,
               CASE WHEN COALESCE(SUM(l.prompt_tokens) FILTER (WHERE l.status <> 'cache_hit'), 0) > 0
                    THEN ROUND(100.0 * SUM(l.cached_tokens) FILTER (WHERE l.status <> 'cache_hit') / SUM(l.prompt_tokens) FILTER (WHERE l.status <> 'cache_hit'), 1)
                    ELSE NULL END                                  AS cache_hit_rate_pct,
               COALESCE(SUM(l.cost_usd), 0)::float                 AS cost_usd,
               COALESCE(SUM(l.total_tokens * l.billing_fraction), 0)::float AS billed_tokens,
               COALESCE({_billable_tokens_sql("l")}, 0)::float             AS billable_tokens,
               COALESCE(SUM(l.cost_usd * l.billing_fraction), 0)::float     AS billed_cost_usd,
               l.unit_kind,
               -- P10 unit-aware billing (see the /usage explorer note):
               -- per-unit-kind sums only, folded into billable_units_by_unit
               -- in Python (one SUM across kinds adds chars to seconds).
               COALESCE(SUM(l.billable_units), 0)::float           AS unit_units
        FROM usage_ledger l
        LEFT JOIN api_keys k ON k.id = l.key_id
        LEFT JOIN users u ON u.id = k.user_id
        {_cond_l}
        -- Same NULL-subrow trap as the by-model rollup (see above): the
        -- (k.name, u.name, unit_kind) set re-emits the total row when
        -- unit_kind is NULL, which is every chat row.
        GROUP BY GROUPING SETS ((k.name, u.name), (k.name, u.name, l.unit_kind))
        HAVING GROUPING(l.unit_kind) = 1 OR l.unit_kind IS NOT NULL
        ORDER BY k.name, u.name, l.unit_kind NULLS FIRST
        """,
        *_win,
    )
    by_key = _fold_unit_rows(raw_by_key, ("key_name", "user_name"))
    # PER-KEY / PER-MODEL breakdown, for the console's expandable rows.
    # Same (key NAME, user) grouping as by_key so a rotated credential stays
    # one logical row; adding model splits it further without changing the
    # identity. Bounded by the same window as everything else here.
    by_key_model = await db.fetch(
        f"""
        SELECT k.name AS key_name, u.name AS user_name, l.model,
               count(*)                                            AS requests,
               COALESCE(SUM(l.prompt_tokens), 0)::bigint           AS input_tokens,
               COALESCE(SUM(l.completion_tokens), 0)::bigint       AS output_tokens,
               COALESCE(SUM(l.cached_tokens), 0)::bigint           AS cached_tokens,
               CASE WHEN COALESCE(SUM(l.prompt_tokens) FILTER (WHERE l.status <> 'cache_hit'), 0) > 0
                    THEN ROUND(100.0 * SUM(l.cached_tokens) FILTER (WHERE l.status <> 'cache_hit') / SUM(l.prompt_tokens) FILTER (WHERE l.status <> 'cache_hit'), 1)
                    ELSE NULL END                                  AS cache_hit_rate_pct,
               COALESCE(SUM(l.cost_usd), 0)::float                 AS cost_usd,
               COALESCE(SUM(l.cost_usd * l.billing_fraction), 0)::float AS billed_cost_usd
        FROM usage_ledger l
        LEFT JOIN api_keys k ON k.id = l.key_id
        LEFT JOIN users u ON u.id = k.user_id
        {_cond_l}
        GROUP BY k.name, u.name, l.model
        -- Billed cost first: the drill-down opens inside a parent row that is
        -- ordered by it (2026-11-23), so a child list in gross-cost order read
        -- as a different ranking than its own header.
        ORDER BY billed_cost_usd DESC, cost_usd DESC
        """,
        *_win,
    )
    # ACTUAL RETAINED HISTORY (2026-10-26). The usage ledger is NEVER pruned
    # (housekeeping's contract: it is both the audit trail and the budget
    # engine, so deleting rows would silently raise every key's headroom).
    # _MAX_WINDOW_DAYS is a QUERY cost guard, not a retention policy -- so
    # labelling the widest option 'Max (366d)' claimed a data horizon the
    # deployment does not have. Report the real oldest row instead and let the
    # console say 'since <date>' honestly. One cheap indexed MIN() on
    # idx_ledger_ts; bounded by the same window as everything else.
    oldest = await db.fetchval("SELECT MIN(ts) FROM usage_ledger")
    return {
        "totals": dict(row) if row else {},
        "by_model": [dict(r) for r in by_model],
        "by_key": [dict(r) for r in by_key],
        "by_key_model": [dict(r) for r in by_key_model],
        "window": {
            "since": _since_dt.isoformat() if _since_dt else None,
            "until": _until_dt.isoformat() if _until_dt else None,
            "default_days": 30,
            # The hard CAP this endpoint enforces (a query-cost guard, NOT a
            # retention policy). Exposed so the console labels its widest
            # option from the server's limit instead of a drifting copy.
            "max_days": _MAX_WINDOW_DAYS,
            # The true start of retained data (None = empty ledger).
            # Guard the TYPE, not just truthiness: a driver/fake may hand back
            # a non-datetime (int epoch, str) and .isoformat() would 500 the
            # whole summary. A label is not worth failing the endpoint over.
            "oldest_ts": oldest.isoformat() if hasattr(oldest, "isoformat") else None,
        },
    }


@router.get("/usage/summary")
async def usage_summary(
    _: AdminDep,
    since: str | None = None,
    until: str | None = None,
    level: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Ledger rollup: requests, tokens (in/out/cached split), cache hits,
    and USD totals — the numbers a capacity/chargeback view needs.

    The token sums are cast ::bigint: SUM(bigint) yields numeric, which
    asyncpg decodes as Decimal and the JSON layer then stringifies — the
    console received "4427047307" (a string) and its String.toLocaleString
    rendered it comma-less. bigint decodes as a plain int, so the wire
    carries real JSON numbers (exact well past any plausible token count).

    Status scope (cross-validation wave 2, 2026-11-10): the totals row is
    the number the USD budget GATE can be compared against, so its
    requests/billed_tokens projections carry the gate's OWN predicate —
    status IN _COSTED_SQL for billed tokens (cache_hit rows are free) and
    routing rows excluded from requests — instead of counting the
    gateway's own routing turns as if the tenant made them. The routing
    spend stays VISIBLE as its own routing_requests/routing_cost_usd line
    so chargeback still sees the decision model's real GPU time.

    Unit-aware rows (P10): by_model/by_key carry billable_units_by_unit —
    an object keyed by unit kind ({"second": 30.0, "char_estimate": 1000.0})
    — instead of one SUM across kinds (adding chars to seconds is not a
    number, it is a typo with a decimal point).

    Bounded (audit P1-4): defaults to the last 30 days; the ledger is never
    pruned and an unbounded aggregate on the pool the data plane shares
    stalls tenant traffic on every console refresh. Pass since= to widen,
    and since= together with until= for a CUSTOM range (quarterly/yearly
    chargeback reports pin both ends; span max 366 days, until >= since,
    both ISO-8601 WITH a UTC offset — 400 otherwise). The response's
    window block echoes the effective since/until either way.

    Console cache (2026-12-16): level=24h|7d|max (or a legacy since-only
    window that lands on a main level) is served from / refreshed into the
    shared Postgres console_cache (core/console_cache.py), and the response
    gains a top-level `cache` block (enabled/level/hit/refreshed/cached_at/
    age_s/ttl_s). refresh=1 bypasses the read and recomputes live. Non-level
    windows (30/90/365-day, or a custom since+until) keep the exact old live
    shape — no `cache` key and no cache-table access.
    """
    resolved_level, since_dt, until_dt = _resolve_console_window(level, since, until)
    if resolved_level is None:
        return await _usage_summary_payload(since_dt, until_dt)
    key = console_cache.make_key("usage_summary", resolved_level)
    payload, meta = await console_cache.get_or_compute(
        key,
        lambda: _usage_summary_payload(since_dt, until_dt),
        refresh=refresh,
        level=resolved_level,
    )
    return {**payload, "cache": meta}


# ---------------------------------------------------------------------------
# usage time series (per-user chart on the Usage tab)
# ---------------------------------------------------------------------------

_TS_BUCKETS = {"auto", "hour", "day", "week"}
_TS_STEPS = {"hour": timedelta(hours=1), "day": timedelta(days=1), "week": timedelta(weeks=1)}
# 'auto' picks the finest bucket that stays readable: 48h of hours is a
# legible intraday curve, past 120 days a per-day axis is 4k points nobody
# can read and PostgreSQL cannot answer cheaply.
_TS_AUTO_HOUR_MAX = timedelta(hours=48)
_TS_AUTO_DAY_MAX = timedelta(days=120)
# Hard point cap on the AXIS (an explicit bucket= request can outrun 'auto':
# hour over the 366-day window is 8784 points). Same spirit as _MAX_WINDOW_DAYS
# — a query/response cost guard, refused up front with a 400 that names the fix.
_TS_MAX_POINTS = 2000
# Series cap: the chart shows the top talkers; every extra series is a full
# zero-filled array on the wire.
_TS_MAX_USERS = 200

# What a series IS: one line pair per user (the chargeback question) or per
# model ("which model is burning the input tokens"). The projection is a
# whitelist, never interpolated from the request: the validated name is the
# only thing that reaches the SQL.
_TS_DIMENSIONS: dict[str, str] = {
    "user": ("k.user_id AS user_id, COALESCE(u.name, '(no user)') AS user_name, NULL::text AS model"),
    "model": ("NULL::uuid AS user_id, NULL::text AS user_name, l.model AS model"),
    # The JOINT view: one series per (user, model) combination — "who spent it
    # ON WHAT". It is the only breakdown where a heavy user on a cheap model
    # and a light user on an expensive one stay separable; the other two
    # dimensions each collapse one half of that sentence.
    "pair": ("k.user_id AS user_id, COALESCE(u.name, '(no user)') AS user_name, l.model AS model"),
}


def _bucket_floor(ts: datetime, bucket: str) -> datetime:
    """The bucket boundary at or before `ts` (UTC), for one bucket name.

    Week floors to MONDAY: PostgreSQL's date_trunc('week') is ISO (Monday),
    and an axis that disagreed by a day would shift every weekly point off
    the row it came from.
    """
    ts = ts.astimezone(UTC)
    if bucket == "hour":
        return ts.replace(minute=0, second=0, microsecond=0)
    day = ts.replace(hour=0, minute=0, second=0, microsecond=0)
    if bucket == "day":
        return day
    return day - timedelta(days=day.weekday())


def _bucket_axis(since: datetime, until: datetime, bucket: str) -> list[datetime]:
    """The x axis for /usage/timeseries: one entry per bucket boundary,
    stepping 1h / 1d / 7d from the bucket that CONTAINS `since` through the
    bucket that contains `until`, inclusive at both ends.

    UTC ONLY, and the start truncates DOWN: for bucket='week' the first entry
    can therefore precede `since` by up to six days. That is correct, not a
    rounding bug — the bucket is PARTIALLY covered, and the SQL's
    date_trunc('week') returns that same partial bucket. Dropping the leading
    entry (or shifting it forward to `since`) would either lose the tokens
    that landed in it or draw them at the wrong x.

    Raises 400 when the axis would exceed _TS_MAX_POINTS: 'auto' never
    produces that, but an explicit bucket=hour over a year is 8784 points and
    the operator can ask for it.
    """
    step = _TS_STEPS[bucket]
    start = _bucket_floor(since, bucket)
    end = until.astimezone(UTC)
    # Counted before building: the refusal must cost nothing, and the point
    # count is exact for a regular step ((end - start) // step + 1).
    if (end - start) // step + 1 > _TS_MAX_POINTS:
        raise HTTPException(
            400,
            f"window needs more than {_TS_MAX_POINTS} points at bucket {bucket!r} — pick a coarser bucket",
        )
    axis: list[datetime] = []
    ts = start
    while ts <= end:
        axis.append(ts)
        ts += step
    return axis


async def _usage_timeseries_payload(
    since_dt: datetime,
    until_dt: datetime,
    bucket: str,
    dimension: str,
    limit: int,
) -> dict[str, Any]:
    """Ledger time series: cache-free input tokens and output tokens per
    bucket, split per USER (default), per MODEL, or per (user, model) PAIR —
    the two lines the Usage tab's chart draws, whichever breakdown the operator
    picked.

    CACHE-FREE INPUT, not prompt_tokens: cached_tokens is UPSTREAM prompt
    cache (vLLM/SGLang prefix hits) the model did not have to process, so
    subtracting it is what makes the line mean "work the model actually did".
    GREATEST(..., 0) because cached_tokens is upstream-REPORTED — a buggy
    upstream that reports more cached than prompt would otherwise draw the
    line through the axis.

    TWO STATUSES ARE EXCLUDED, deliberately:
    - 'routing' is the gateway's own decision turn, not tenant traffic (the
      same reason usage_summary leaves it out of its requests count);
    - 'cache_hit' is a GATEWAY response-cache hit that never reached an
      upstream, so its prompt_tokens are not input any model processed —
      counting them would inflate precisely the number this chart exists to
      show.

    GROUPED BY USER, NOT KEY: POST /keys/{id}/rotate mints a NEW key row for
    the same person and revokes the old one, so key grouping splits one human
    across rotation generations (usage_summary records the same lesson for
    its by_key rollup). A ledger row whose key resolves to no user reports
    user_id '' — never the string 'None'.

    dimension swaps the identity columns, never the query:
    - `user`   k.user_id + u.name, model NULL;
    - `model`  l.model, user NULL;
    - `pair`   BOTH — one series per (user, model) combination, labelled
      '<user> · <model>', which is the only view where "who spent it" and
      "on what" are answered by the same line.
    Every series carries `label` whatever the dimension, and
    users_total/users_shown/truncated count SERIES (the keys are named for the
    default dimension and kept for the console that already reads them).

    The sums are cast ::bigint for the trap usage_summary documents: SUM over
    bigint is numeric, asyncpg decodes numeric as Decimal, the JSON layer
    stringifies it, and the console does arithmetic on these arrays.

    Buckets line up with date_trunc (see _bucket_axis) and every series is
    zero-filled to len(t), so the chart's x axis has no gaps. Same window
    contract as /usage/summary (default 30d, 366-day cap, both bounds
    ISO-8601 with a UTC offset).
    """
    if bucket not in _TS_BUCKETS:
        raise HTTPException(400, f"bucket must be one of {sorted(_TS_BUCKETS)}")
    if dimension not in _TS_DIMENSIONS:
        raise HTTPException(400, f"dimension must be one of {sorted(_TS_DIMENSIONS)}")
    span = until_dt - since_dt
    if bucket == "auto":
        if span <= _TS_AUTO_HOUR_MAX:
            bucket = "hour"
        elif span <= _TS_AUTO_DAY_MAX:
            bucket = "day"
        else:
            bucket = "week"
    if dimension not in _TS_DIMENSIONS:
        raise HTTPException(400, f"dimension must be one of {sorted(_TS_DIMENSIONS)}")
    axis = _bucket_axis(since_dt, until_dt, bucket)
    # The identity columns are SWAPPED per dimension rather than the whole query
    # duplicated: `GROUP BY 1, 2, 3` stays correct because the column a
    # dimension does not use is a typed NULL constant. Interpolated from a
    # whitelist keyed by a VALIDATED name — never from the request text.
    ident = _TS_DIMENSIONS[dimension]
    rows = await db.fetch(
        f"""
        SELECT date_trunc($3, l.ts AT TIME ZONE 'UTC') AS bucket,
               {ident},
               COALESCE(SUM(GREATEST(l.prompt_tokens - l.cached_tokens, 0)), 0)::bigint AS input_uncached,
               COALESCE(SUM(l.completion_tokens), 0)::bigint                            AS output
          FROM usage_ledger l
          LEFT JOIN api_keys k ON k.id = l.key_id
          LEFT JOIN users u    ON u.id = k.user_id
         WHERE l.ts >= $1 AND l.ts <= $2
           AND l.status NOT IN ('routing', 'cache_hit')
         GROUP BY 1, 2, 3, 4
         ORDER BY 1
        """,
        since_dt,
        until_dt,
        bucket,
    )
    index = {ts: i for i, ts in enumerate(axis)}
    step = _TS_STEPS[bucket]
    series: dict[Any, dict[str, Any]] = {}
    for row in rows:
        d = dict(row)
        # asyncpg hands date_trunc's `timestamp` back tz-NAIVE while the axis is
        # aware UTC: a raw dict lookup would miss on EVERY row and the chart
        # would render all zeros.
        ts = d["bucket"]
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        idx = index.get(ts)
        if idx is None:
            # Off-axis is a programming error, not data. Fold it into the
            # nearest slot rather than drop the tokens: an under-counted line
            # is a worse lie than a point that is one bucket early.
            idx = max(0, min(int((ts - axis[0]) / step), len(axis) - 1))
        # Identity per dimension. A USER series keeps user_id/user_name — the
        # pre-2026-11-30 wire shape, so an older console still reads it — and
        # gains `label`; a MODEL series carries model + label and no user; a
        # PAIR series carries both halves. `label` is the ONE field the chart
        # reads whatever the dimension is.
        #
        # series_key is deliberately HETEROGENEOUS — a uuid for the user
        # dimension, a model string, a (uuid, model) tuple for the pair — which
        # is why `series` above is keyed Any. It is ANNOTATED rather than
        # inferred: without it mypy types the variable from whichever branch it
        # reads first (the tuple) and then rejects the others, which is exactly
        # how this failed the release gate at 4.5.3.
        series_key: Any
        if dimension == "pair":
            pair_uid = d["user_id"]
            pair_model = d.get("model")
            series_key = (pair_uid, pair_model)
            ident_fields = {
                "user_id": str(pair_uid) if pair_uid is not None else "",
                "user_name": d["user_name"],
                "model": pair_model if pair_model is not None else "",
                # The pair is ONE series, so its label has to name both halves;
                # the legend has one row per series and no second column.
                "label": str(d["user_name"]) + " · " + str(pair_model or "(no model)"),
            }
        elif dimension == "model":
            series_key = d.get("model")
            ident_fields = {
                "user_id": "",
                "user_name": "",
                "model": series_key if series_key is not None else "",
                "label": series_key if series_key is not None else "(no model)",
            }
        else:
            series_key = d["user_id"]
            ident_fields = {
                "user_id": str(series_key) if series_key is not None else "",
                "user_name": d["user_name"],
                "label": d["user_name"],
            }
        entry = series.get(series_key)
        if entry is None:
            entry = {
                **ident_fields,
                "input_uncached": [0] * len(axis),
                "output": [0] * len(axis),
                "total_input_uncached": 0,
                "total_output": 0,
            }
            series[series_key] = entry
        # int() at the boundary: a reverted/mis-cast SUM comes back as Decimal
        # and leaves as a JSON string. The ::bigint above is the primary fix;
        # this keeps the wire numeric if that ever regresses.
        tokens_in = int(d["input_uncached"] or 0)
        tokens_out = int(d["output"] or 0)
        entry["input_uncached"][idx] += tokens_in
        entry["output"][idx] += tokens_out
        entry["total_input_uncached"] += tokens_in
        entry["total_output"] += tokens_out
    ordered = sorted(
        series.values(),
        key=lambda s: (-(s["total_input_uncached"] + s["total_output"]), s["label"]),
    )
    shown = ordered[: max(1, min(limit, _TS_MAX_USERS))]
    return {
        "window": {"since": since_dt.isoformat(), "until": until_dt.isoformat()},
        "bucket": bucket,
        "dimension": dimension,
        # '%Y-%m-%dT%H:%M:%SZ' rather than isoformat(): the browser's
        # new Date() must parse it unambiguously, and isoformat() writes
        # '+00:00' on some versions and 'Z' on none.
        "t": [ts.strftime("%Y-%m-%dT%H:%M:%SZ") for ts in axis],
        "series": shown,
        "users_total": len(ordered),
        "users_shown": len(shown),
        "truncated": len(ordered) - len(shown),
    }


@router.get("/usage/timeseries")
async def usage_timeseries(
    _: AdminDep,
    since: str | None = None,
    until: str | None = None,
    bucket: str = "auto",
    dimension: str = "user",
    limit: int = 50,
    level: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Per-bucket cache-free input / output token series for the Usage chart.

    The full contract (excluded statuses, user-not-key grouping, the three
    dimensions and the gap-free zero-filled axis) is documented on
    _usage_timeseries_payload above; the wire shape is unchanged.

    Window: same contract as /usage/summary (default 30d, 366-day cap, both
    bounds ISO-8601 with a UTC offset). Console cache (2026-12-16): with
    level=24h|7d|max (or a legacy since-only window that lands on a main
    level) the payload is served from / refreshed into the shared Postgres
    console_cache (core/console_cache.py); refresh=1 bypasses the read and
    recomputes live. bucket/dimension are validated BEFORE any cache access,
    and a non-level window stays live with the exact old payload (no `cache`
    key). A cached response gains a top-level `cache` block next to the
    unchanged window/bucket/dimension/t/series/users_* fields.
    """
    resolved_level, since_dt, until_dt = _resolve_console_window(level, since, until)
    # Validate BEFORE the cache: a bad bucket/dimension is a 400 regardless of
    # what happens to be cached, and the cache key below is built from the
    # validated names (never from unvalidated request text).
    if bucket not in _TS_BUCKETS:
        raise HTTPException(400, f"bucket must be one of {sorted(_TS_BUCKETS)}")
    if dimension not in _TS_DIMENSIONS:
        raise HTTPException(400, f"dimension must be one of {sorted(_TS_DIMENSIONS)}")
    eff_limit = max(1, min(limit, _TS_MAX_USERS))
    if resolved_level is None:
        return await _usage_timeseries_payload(since_dt, until_dt, bucket, dimension, eff_limit)
    key = console_cache.make_key(
        "usage_timeseries",
        resolved_level,
        bucket=bucket,
        dimension=dimension,
        limit=eff_limit,
    )
    payload, meta = await console_cache.get_or_compute(
        key,
        lambda: _usage_timeseries_payload(since_dt, until_dt, bucket, dimension, eff_limit),
        refresh=refresh,
        level=resolved_level,
    )
    return {**payload, "cache": meta}


# ---------------------------------------------------------------------------
# agent traces (0.3.x observability wave) — request-grouped relay timelines
# ---------------------------------------------------------------------------


def _parse_since(since: str | None, name: str = "since") -> datetime | None:
    """ISO-8601 `since` query param -> datetime; 400 on garbage.

    The trace explorer is a human console feed — a clear 400 beats FastAPI's
    generic 422 (and a silent ignore would show stale data with no hint why).
    `name` labels the offending param in the 400s: the same parser serves the
    custom chargeback range's `until`.
    """
    if since is None:
        return None
    try:
        dt = datetime.fromisoformat(since)
    except ValueError:
        raise HTTPException(400, f"{name} must be an ISO-8601 datetime (e.g. 2025-01-01T00:00:00Z)") from None
    # audit P2-6: a naive datetime would be interpreted as container-local
    # time by asyncpg (astimezone(utc)) - silently shifted on any non-UTC image.
    if dt.tzinfo is None:
        raise HTTPException(400, f"{name} must include a UTC offset (e.g. 2025-01-01T00:00:00Z)")
    return dt


TRACE_LIMIT_CAP = 200

_MAX_WINDOW_DAYS = 366


def _bounded_window(
    since: str | None, default_days: int | None, until: str | None = None
) -> tuple[datetime | None, datetime | None]:
    """Shared console-window bound (audit P1-4): the ledger and trace
    tables are never pruned; an unbounded aggregate on the pool the data
    plane shares stalls tenant traffic on every console refresh. Returns
    (since_dt, until_dt) — until_dt is `now` unless an explicit `until`
    is passed (the custom chargeback range pins both ends), or (None, None)
    when no bound applies. A span beyond _MAX_WINDOW_DAYS is a 400 (a typo,
    not an intent), and so is an `until` earlier than the window start (an
    inverted range) — same mirror-of-_parse_since 400 style for garbage."""
    dt = _parse_since(since)
    dt_until = _parse_since(until, name="until")
    if dt is None:
        if default_days is None:
            if dt_until is not None:
                raise HTTPException(400, "until requires an explicit since")
            return None, None
        dt = datetime.now(UTC) - timedelta(days=default_days)
    now = datetime.now(UTC)
    end = dt_until if dt_until is not None else now
    if dt > end:
        raise HTTPException(400, "until must not be earlier than since")
    # A 2-minute slack over the nominal cap absorbs a legacy Max client that
    # computed since=now-366d a moment before the request. Anything genuinely
    # wider is refused, never silently narrowed by the level canonicalizer.
    if (end - dt) > timedelta(days=_MAX_WINDOW_DAYS) + timedelta(seconds=120):
        raise HTTPException(400, f"window too large: more than {_MAX_WINDOW_DAYS} days")
    return dt, end


def _resolve_console_window(
    level: str | None, since: str | None, until: str | None
) -> tuple[str | None, datetime, datetime]:
    """Shared (level, since_dt, until_dt) resolver for the four console reads.

    - level= given: validated (400 on an unknown name), refused when combined
      with since/until (400), and expanded to the canonical level window.
    - no level: the legacy _bounded_window contract runs unchanged (same
      400s). A since-only window whose age lands on a main level is mapped to
      that level and canonicalized to its window, so legacy console/API
      callers get the cache too; a custom `until` is NEVER inferred (a pinned
      quarterly range must stay live). Anything else returns level None and the
      legacy bounds.
    """
    if level is not None:
        try:
            norm = console_cache.validate_level(level)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if since is not None or until is not None:
            raise HTTPException(400, "level cannot be combined with since/until")
        since_dt, until_dt = console_cache.level_window(norm)
        return norm, since_dt, until_dt
    bounded_since, bounded_until = _bounded_window(since, default_days=30, until=until)
    # default_days=30 always bounds the pair; the None shape belongs to the
    # default_days=None callers. Asserted for the type checker, not a branch.
    assert bounded_since is not None and bounded_until is not None
    # `until` here is the CALLER's explicit bound, not the synthesized now:
    # a since-only request may infer a main level, a pinned-until range never.
    inferred = console_cache.infer_level(bounded_since, bounded_until if until is not None else None)
    if inferred is not None:
        lo, hi = console_cache.level_window(inferred)
        return inferred, lo, hi
    return None, bounded_since, bounded_until


def _set_cache_headers(
    response: Response, meta: dict[str, Any], level: str | None, *, refresh: bool | None = None
) -> None:
    """Stamp the X-PCAI-Cache* diagnostic headers from a get_or_compute meta.

    State = disabled (refresh_s <= 0) / hit (served from console_cache) /
    refresh (the caller sent refresh=1 and forced a live recompute) / miss
    (no fresh row, so the live compute was stored). `refresh=None` is the
    helper's direct-call legacy mode and falls back to meta['refreshed'];
    routes always pass their own `refresh` flag so a cold load reads `miss`
    and an operator-forced reload reads `refresh`. Age/TTL/level/at are
    emitted only when they have a value, so a disabled cache reports
    `disabled` + TTL 0 without a fake age.
    """
    if not meta.get("enabled"):
        state = "disabled"
    elif meta.get("hit"):
        state = "hit"
    elif refresh is False:
        state = "miss"
    elif meta.get("refreshed"):
        state = "refresh"
    else:
        state = "miss"
    response.headers["X-PCAI-Cache"] = state
    age = meta.get("age_s")
    if age is not None:
        response.headers["X-PCAI-Cache-Age-S"] = str(age)
    ttl = meta.get("ttl_s")
    if ttl is not None:
        response.headers["X-PCAI-Cache-TTL-S"] = str(ttl)
    if level:
        response.headers["X-PCAI-Cache-Level"] = str(level)
    cached_at = meta.get("cached_at")
    if cached_at:
        response.headers["X-PCAI-Cache-At"] = str(cached_at)


@router.get("/traces")
async def list_traces(
    _: AdminDep,
    response: Response,
    user_id: uuid.UUID | None = None,
    key_id: uuid.UUID | None = None,
    since: str | None = None,
    limit: int = 50,
    level: str | None = None,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    """Request-grouped agent traces: one entry per relay request with its
    steps (model iterations + tool calls in ts order), wall-clock totals,
    and the actor join (key_name / user_name).

    Filters (AND-ed): user_id, key_id, since (ISO-8601); `limit` bounds the
    number of CONVERSATIONS returned — a conversation is one request-group
    (a thread_id, or a single request with no thread), and every request OF
    a returned conversation comes back with it, so a long conversation
    renders COMPLETE. Capped at 200 (default 50). Mirrors core.traces.recent's
    own contract ("limit bounds CONVERSATIONS, not requests").

    Console cache (2026-12-16): with level=24h|7d|max (or a legacy since-only
    window that lands on a main level) the list is served from / refreshed into
    the shared Postgres console_cache (core/console_cache.py); refresh=1
    bypasses the read and recomputes live. Non-level windows (custom since, e.g.
    the default 30d feed) stay live. X-PCAI-Cache* response headers report
    hit/miss/refresh/disabled/bypass; the response BODY is always the same JSON
    list (no `cache` key is injected into it — unlike the usage endpoints).
    """
    from ..core import traces

    resolved_level, since_dt, _until_dt = _resolve_console_window(level, since, None)
    capped = max(1, min(limit, TRACE_LIMIT_CAP))
    if resolved_level is not None:
        key = console_cache.make_key(
            "traces",
            resolved_level,
            limit=capped,
            user_id=str(user_id or ""),
            key_id=str(key_id or ""),
        )
        rows, meta = await console_cache.get_or_compute(
            key,
            lambda: traces.recent(user_id=user_id, key_id=key_id, since=since_dt, limit=capped),
            refresh=refresh,
            level=resolved_level,
        )
        _set_cache_headers(response, meta, resolved_level, refresh=refresh)
        return rows
    response.headers["X-PCAI-Cache"] = "bypass"
    return await traces.recent(user_id=user_id, key_id=key_id, since=since_dt, limit=capped)


@router.get("/traces/{request_id}")
async def get_trace(request_id: str, _: AdminDep) -> dict[str, Any]:
    """One request's full trace timeline (same shape as /admin/traces
    entries); 404 when nothing was traced for the request id."""
    from ..core import traces

    trace = await traces.get(request_id)
    if trace is None:
        raise HTTPException(404, f"no trace for request {request_id!r}")
    return trace


# ---------------------------------------------------------------------------
# off-peak billing evaluator (read-only snapshot)
# ---------------------------------------------------------------------------


@router.get("/offpeak")
async def offpeak_status(_: AdminDep) -> dict[str, Any]:
    """Off-peak billing evaluator snapshot — a READ-ONLY observability view.

    Operator-facing state of the demand-shaped billing evaluator
    (core.offpeak): whether the feature is on, whether the hysteresis is
    currently in the low-demand (discounted) state, the effective fraction
    every settle stamps, the evaluator's configuration, and the last
    observation/error. No DB access — a broken ledger cannot hide the
    billing state.
    """
    from ..core import offpeak

    return {
        "models": offpeak.models_snapshot(),
        "enabled": offpeak.state.enabled,
        "active": offpeak.state.active,
        "fraction": offpeak.fraction(),
        "enter_pct": settings.offpeak_enter_pct,
        "exit_pct": settings.offpeak_exit_pct,
        "check_s": settings.offpeak_check_s,
        "promql": settings.offpeak_promql,
        "mcp_server": settings.offpeak_mcp_server,
        "tool": settings.offpeak_tool,
        "last_value_pct": offpeak.state.last_value_pct,
        "last_check": offpeak.state.last_check,
        "last_error": offpeak.state.last_error,
        "state_since": offpeak.state.state_since,
        # utilization panel: the global evaluator's recent samples + the
        # fallback base the per-model ratio editor shows as the default
        "history": offpeak.state.history_json(),
        "default_fraction": settings.offpeak_fraction,
    }


@router.get("/offpeak/history")
async def offpeak_history(_: AdminDep, window: str = "24h") -> dict[str, Any]:
    """On-demand 24h/7d utilization history for the Off-peak panel's chart.

    Generated ONLY when the operator clicks (no background polling, no DB
    writes): range-queries the global evaluator PromQL and every per-model
    evaluator query through the registered prometheus MCP server's range tool
    and returns chart-ready ``[[iso_ts, value], ...]`` points per evaluator.
    A Prometheus/network failure is reported in-band as ``available=false``
    with a named error, never as a 5xx; an unknown window is a 400.
    """
    from ..core import offpeak

    try:
        return await offpeak.history_snapshot(window)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class OffpeakFraction(BaseModel):
    """Body of PUT /offpeak/models/{model}/fraction — None clears the
    override (the model falls back to its profile's fraction, else the
    gateway default). Bounds match the profiles.offpeak_fraction knob:
    a discount in (0, 1]."""

    fraction: float | None = Field(None, gt=0.0, le=1.0)


@router.put("/offpeak/models/{model_name:path}/fraction")
async def set_offpeak_model_fraction(
    model_name: str, body: OffpeakFraction, request: Request, _: AdminDep
) -> dict[str, Any]:
    """Set or clear ONE model's off-peak pricing ratio (the Off-peak panel's
    ratio editor).

    Precedence while the model's governing evaluator (its own when attached,
    else the global one) is in the low-demand state: this override, then the
    key's profile fraction, then the gateway default. Clearing (null) removes
    the row entirely — no tombstone.

    `{model_name:path}` — model names contain slashes ("Qwen/Qwen3.8-27B-
    FP8"); a plain path param matches one segment only (the DELETE /models
    lesson, verbatim).

    The ledger keeps TRUE usage (fraction lives on the row per settle), so
    edits are pure forward-looking commercial terms — no history rewrite.
    """
    from ..core import offpeak

    await offpeak.set_override(model_name, body.fraction)
    # details: the new commercial term (None = the row was CLEARED — the
    # model falls back to profile/gateway defaults). The ledger keeps true
    # usage, so this is forward-looking policy, recorded as such.
    await _audit(
        request,
        action="offpeak.set",
        resource_type="model",
        resource_id=model_name,
        details={"fraction": body.fraction, "cleared": body.fraction is None},
    )
    return {"model": model_name, "fraction": body.fraction}


# ---------------------------------------------------------------------------
# session distiller (admin runtime config)
#
# The DB-backed override layer over the env defaults (core.distiller_config).
# The env flag still owns the ROUTE MOUNT (unmounted = 404); these knobs own
# whether and how distills RUN: summarizer model (the "Qwen" summarizer in
# the fleet bundle), off-peak-only scheduling, the quiet-window debounce,
# and the output cap. Edits are audited like every admin mutation.


class DistillerConfigPatch(BaseModel):
    # All fields optional: only provided keys are written; None CLEARS the
    # row (back to the env default). Unknown keys are refused (400), not
    # silently dropped.
    model: str | None = None
    offpeak_only: bool | None = None
    enabled: bool | None = None
    debounce_minutes: int | None = Field(None, ge=1, le=1440)
    max_tokens: int | None = Field(None, ge=0, le=32768)

    @field_validator("max_tokens")
    @classmethod
    def _max_tokens_not_degenerate(cls, v: int | None) -> int | None:
        # F10 (audit 2026-10-29): ge=0 alone admitted max_tokens=1, and a cap
        # that small makes EVERY distill raise DistillTruncatedError (the
        # four-section memory contract can never complete) — the sweep then
        # retries the doomed distill on every pass. 0 stays legal: it is the
        # documented "back to env default" sentinel (core.distiller_config).
        if v is not None and 0 < v < 512:
            raise ValueError(
                "max_tokens below 512 can never fit a complete distilled document; use 0 for the env default"
            )
        return v


@router.get("/distiller/config")
async def get_distiller_config(_: AdminDep) -> dict[str, Any]:
    """The effective distiller runtime config (env defaults <- DB overrides),
    plus which rows are overridden (the UI renders overrides distinctly)."""
    from ..core import distiller_config

    cfg = await distiller_config._config()
    overridden: set[str] = set()
    try:
        rows = await db.fetch("SELECT key FROM distiller_config")
        overridden = {r["key"] for r in rows}
    except Exception:
        pass
    return {"config": cfg, "overridden": sorted(overridden)}


@router.put("/distiller/config")
async def put_distiller_config(body: DistillerConfigPatch, request: Request, _: AdminDep) -> dict[str, Any]:
    """Patch the distiller runtime config. Provided keys are written; a key
    explicitly set to null is CLEARED back to its env default."""
    from ..core import distiller_config

    provided = body.model_dump(exclude_unset=True)
    unknown = [k for k in provided if k not in distiller_config.DEFAULTS]
    if unknown:
        raise HTTPException(400, f"unknown distiller config keys: {unknown}")
    merged = await distiller_config.set_values(provided)
    await _audit(
        request,
        action="distiller.config",
        resource_type="system",
        resource_id="distiller",
        details={"keys": sorted(provided), "values": {k: provided[k] for k in provided}},
    )
    return {"config": merged}


# ---------------------------------------------------------------------------
# content guardrails (admin-plane curation)
#
# These endpoints only REGISTER and WIRE guardrails (the guardrails /
# model_guardrails tables + the model_endpoints picker). The runtime engine
# that EVALUATES them on model calls lives in core.guardrails and its
# evaluation machinery is deliberately NOT imported here — the contract
# between the two halves is the table shape, so the admin plane cannot grow
# an accidental dependency on (or regress) the hot path. ONE exception, the
# engine-NAME registry below: a hand-copied set here is how "secrets" shipped
# to the runtime while the admin plane still refused to register it.
# ---------------------------------------------------------------------------

GUARDRAIL_MODES = {"pre_call", "post_call"}
# Single source of truth: the runtime module's own registry (a tuple there,
# a set here). Names only — the evaluation engine is still never imported
# at module scope, and the cache-clear import below stays lazy.
GUARDRAIL_ENGINES = set(_GUARDRAIL_ENGINES)
REGEX_PII_ENTITIES = {"EMAIL", "PHONE", "CREDIT_CARD"}
GUARDRAIL_ACTIONS = {"block", "mask"}


class GuardrailCreate(BaseModel):
    name: str
    mode: str
    engine: str
    # Any (not dict) on purpose: a wrong-typed config must reach OUR validator
    # and come back as a 400 naming the rule, not a generic 422 dump.
    config: Any = Field(default_factory=dict)
    enabled: bool = True


class GuardrailPatch(BaseModel):
    """Partial guardrail update — only provided fields change.

    mode/engine/config are validated as a COMBINED triple against the row's
    current values (see patch_guardrail); `name` is deliberately absent —
    attachments reference the row, renaming would be an identity change.
    """

    mode: str | None = None
    engine: str | None = None
    config: Any = None  # must be a dict when provided (validated below)
    enabled: bool | None = None


class GuardrailModelsReplace(BaseModel):
    model_names: list[str] = Field(default_factory=list)


def _webhook_key_env_allowed(name: str) -> bool:
    """ADMIN-2: a webhook api_key_env may reference ONLY a process env var
    carrying the dedicated guardrail-key prefix (PCAI_LLM_GUARDRAIL_KEY__*).
    Anything else would let an admin-registered URL exfiltrate arbitrary
    process secrets (master key, DB credentials) as a Bearer token.

    core.guardrails.webhook_key_env_allowed() is the canonical check (the
    relay zone is landing it); tolerate its absence with the identical
    prefix rule inline until it arrives."""
    allowed = getattr(_guardrails_mod, "webhook_key_env_allowed", None)
    if callable(allowed):
        return bool(allowed(name))
    return name.startswith("PCAI_LLM_GUARDRAIL_KEY__")


def _validate_guardrail_name(name: str) -> None:
    """400 with the exact broken rule — guardrail names are typed into a
    console form, and a specific message beats a generic validation dump."""
    if not name.strip():
        raise HTTPException(400, "name must not be empty")
    if len(name) > 200:
        raise HTTPException(400, "name must be at most 200 characters")


async def _validate_guardrail(mode: str, engine: str, config: Any) -> None:
    """Validate mode / engine / config as ONE triple — the engine gives the
    config its meaning, so they are only coherent together (a length config
    on a blocklist row would strand a guardrail the engine misreads).

    Unknown config KEYS are tolerated (the engine owns its schema and may
    grow); the keys below are the ones the admin plane PROMISES to check.
    The serialized config is size-capped (audit finding 20) — the blob
    round-trips through the registry, every GET, the audit trail, and CSV.
    """
    _check_json_size(config, "guardrail config")
    if mode not in GUARDRAIL_MODES:
        raise HTTPException(400, f"mode must be one of {sorted(GUARDRAIL_MODES)}")
    if engine not in GUARDRAIL_ENGINES:
        raise HTTPException(400, f"engine must be one of {sorted(GUARDRAIL_ENGINES)}")
    if not isinstance(config, dict):
        raise HTTPException(400, "config must be a JSON object")
    # reply_text (all engines): a non-empty string turns a pre_call block
    # into a SOFT block — the proxy returns the notice as a normal chat
    # completion instead of the 400. Must be a string when present, or the
    # proxy would strand the guardrail (misreads non-str as hard-block).
    reply_text = config.get("reply_text")
    if reply_text is not None and (not isinstance(reply_text, str) or not reply_text.strip()):
        raise HTTPException(400, "guardrail 'reply_text' must be a non-empty string (absent/empty = hard 400 block)")
    if engine == "blocklist":
        keywords = config.get("keywords")
        if not isinstance(keywords, list) or any(not isinstance(k, str) for k in keywords):
            raise HTTPException(400, "blocklist config requires 'keywords': a list of strings (may be empty)")
        if config.get("action") is not None and config["action"] not in GUARDRAIL_ACTIONS:
            raise HTTPException(400, f"blocklist 'action' must be one of {sorted(GUARDRAIL_ACTIONS)}")
    elif engine == "regex_pii":
        entities = config.get("entities")
        if entities is not None:
            if not isinstance(entities, list) or any(not isinstance(e, str) for e in entities):
                raise HTTPException(400, "regex_pii 'entities' must be a list of strings")
            unknown = sorted(set(entities) - REGEX_PII_ENTITIES)
            if unknown:
                raise HTTPException(
                    400,
                    f"unknown PII entity name(s) {unknown}; allowed: {sorted(REGEX_PII_ENTITIES)}",
                )
    elif engine == "length":
        max_chars = config.get("max_chars")
        # bool is an int subclass — `true` must not pass as max_chars=1
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
            raise HTTPException(400, "length config requires 'max_chars': a positive integer")
    elif engine == "webhook":
        url = config.get("url")
        if not isinstance(url, str) or urlparse(url).scheme not in ("http", "https"):
            raise HTTPException(400, "webhook config requires 'url' starting with http:// or https://")
        # SSRF parity (integration decision): the gateway POSTs to this URL
        # server-side, exactly like an admin-registered model endpoint or
        # MCP server — so it passes the SAME _check_url gate (loopback and
        # metadata ranges hard-denied; private RFC1918 in-cluster allowed).
        await _check_url_async([url], "webhook url")
        api_key_env = config.get("api_key_env")
        if api_key_env is not None:
            if not isinstance(api_key_env, str):
                raise HTTPException(400, "webhook 'api_key_env' must be a string")
            if not _webhook_key_env_allowed(api_key_env):
                raise HTTPException(
                    400,
                    "webhook 'api_key_env' must reference an env var with the "
                    "PCAI_LLM_GUARDRAIL_KEY__ prefix (never arbitrary process secrets)",
                )
        timeout_s = config.get("timeout_s")
        if timeout_s is not None and (
            isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0
        ):
            raise HTTPException(400, "webhook 'timeout_s' must be a positive number")


def _guardrail_out(row: Any, models: list[str]) -> dict[str, Any]:
    """DB row -> API shape: config_json TEXT parsed into `config`, the
    attachment model names attached.

    A corrupted config_json degrades to {} instead of 500ing the whole
    console list — the row stays visible and editable, which is the path to
    FIXING it.
    """
    out = dict(row)
    try:
        config = json.loads(out.pop("config_json") or "{}")
    except (json.JSONDecodeError, TypeError):
        config = {}
    out["config"] = config if isinstance(config, dict) else {}
    out["models"] = models
    return out


@router.get("/guardrails")
async def list_guardrails(_: AdminDep) -> list[dict[str, Any]]:
    """All guardrails, name-ordered, each with its parsed config and the
    sorted model names it is attached to.

    Two plain queries aggregated in Python (guardrails, then attachments):
    console-refresh cadence makes the extra round-trip a non-issue, and both
    statements stay trivially testable — no JSON aggregation gymnastics.
    """
    rows = await db.fetch(
        "SELECT id, name, mode, engine, config_json, enabled, created_at FROM guardrails ORDER BY name"
    )
    attached: dict[Any, list[str]] = {}
    for a in await db.fetch("SELECT guardrail_id, model_name FROM model_guardrails"):
        attached.setdefault(a["guardrail_id"], []).append(a["model_name"])
    return [_guardrail_out(r, sorted(attached.get(r["id"], []))) for r in rows]


@router.post("/guardrails", status_code=201)
async def create_guardrail(body: GuardrailCreate, request: Request, _: AdminDep) -> dict[str, Any]:
    """Register a guardrail (mode + engine + engine-specific config).

    Validation runs BEFORE the write; the duplicate-name race is answered by
    the UNIQUE constraint (409), not a pre-SELECT — under concurrent creates
    the index is the only authoritative answer.
    """
    _validate_guardrail_name(body.name)
    await _validate_guardrail(body.mode, body.engine, body.config)
    try:
        row = await db.fetchrow(
            "INSERT INTO guardrails (name, mode, engine, config_json, enabled) "
            "VALUES ($1, $2, $3, $4, $5) "
            "RETURNING id, name, mode, engine, config_json, enabled, created_at",
            body.name,
            body.mode,
            body.engine,
            json.dumps(body.config),
            body.enabled,
        )
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, f"guardrail '{body.name}' already exists") from None
    assert row is not None
    await _audit(
        request,
        action="guardrail.create",
        resource_type="guardrail",
        resource_id=str(row["id"]),
        details={
            "name": body.name,
            "mode": body.mode,
            "engine": body.engine,
            # config KEY NAMES only (audit finding 10 — same rule as the
            # PATCH path: free-text config values never enter the trail)
            "config_keys": sorted(body.config) if isinstance(body.config, dict) else [],
            "enabled": body.enabled,
        },
    )
    _guardrail_spec_cache_clear()  # keep the data-plane spec cache coherent with the write
    return _guardrail_out(row, [])  # a fresh guardrail has no attachments yet


def _guardrail_spec_cache_clear() -> None:
    """Invalidate the core guardrails module's per-model spec TTL cache.

    REQUIRED on every admin-plane guardrail mutation (audit perf wave:
    the 60s TTL cache in guardrails.py serves the data plane; without this
    a PATCHed/attached guardrail is unenforced and a DELETED one keeps
    running for up to 60s — fail-open delivery, so an SLA gap, not a
    security hole, but it ships live without this wiring). Deferred import
    mirrors the catalog_cache_clear pattern — no import cycle.
    """
    from ..core.guardrails import guardrails_spec_cache_clear

    guardrails_spec_cache_clear()


@router.get("/guardrails/models")
async def list_guardrail_model_names(_: AdminDep) -> dict[str, Any]:
    """Registered virtual model names (DISTINCT model_name in
    model_endpoints) for the attachment picker.

    Declared BEFORE the /guardrails/{guardrail_id} routes on purpose: with a
    UUID path route first, FastAPI would match 'models' as the path param
    and fail UUID parsing with a 422 instead of serving this endpoint.
    """
    rows = await db.fetch("SELECT DISTINCT model_name FROM model_endpoints ORDER BY model_name")
    return {"models": [r["model_name"] for r in rows]}


@router.put("/guardrails/{guardrail_id}/models")
async def replace_guardrail_models(
    guardrail_id: uuid.UUID, body: GuardrailModelsReplace, request: Request, _: AdminDep
) -> dict[str, Any]:
    """Replace a guardrail's whole attachment set atomically (DELETE all +
    INSERT the list in ONE transaction).

    WHY replace-all: the checkbox list IS the desired state (same rationale
    as budgets / mcp-grants) — a diff would leave stale attachments routing
    live traffic through a policy the operator believes is detached, and
    readers must see the old set or the new one, never a half-applied mix.

    Every name is checked against model_endpoints BEFORE anything is
    written — an attachment to an unregistered model is dead config that can
    never route, and that mistake must fail at save time, not silently.
    """
    if not await _exists("guardrails", guardrail_id):
        raise HTTPException(404, f"guardrail {guardrail_id} not found")
    _check_list_len(body.model_names, "model_names")
    names = sorted(set(body.model_names))  # set semantics: a double-ticked model is one attachment
    known = {r["model_name"] for r in await db.fetch("SELECT DISTINCT model_name FROM model_endpoints")}
    unknown = [n for n in names if n not in known]
    if unknown:
        raise HTTPException(
            400,
            f"unknown model name(s): {unknown} — register them under POST /admin/models first",
        )
    async with db.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM model_guardrails WHERE guardrail_id = $1", guardrail_id)
        if names:
            await conn.executemany(
                "INSERT INTO model_guardrails (model_name, guardrail_id) VALUES ($1, $2)",
                [(n, guardrail_id) for n in names],
            )
    await _audit(
        request,
        action="guardrail.models.set",
        resource_type="guardrail",
        resource_id=str(guardrail_id),
        details={"model_names": names},
    )
    _guardrail_spec_cache_clear()  # attachment change must not wait out the 60s TTL
    return {"models": names}


@router.patch("/guardrails/{guardrail_id}")
async def patch_guardrail(
    guardrail_id: uuid.UUID, body: GuardrailPatch, request: Request, _: AdminDep
) -> dict[str, Any]:
    """Edit mode / engine / config / enabled in place (row is read first).

    The triple is validated as a unit against the row's CURRENT values: a
    config-only PATCH must fit the engine already on the row, and an
    engine-only PATCH must fit the config already there — validating the
    payload in isolation would strand a guardrail the runtime misreads at
    request time. `enabled` merges with `is not None` so an explicit false
    survives the falsy trap (the mcp-servers PATCH lesson)."""
    row = await db.fetchrow(
        "SELECT id, name, mode, engine, config_json, enabled FROM guardrails WHERE id = $1",
        guardrail_id,
    )
    if row is None:
        raise HTTPException(404, f"guardrail {guardrail_id} not found")
    if body.mode is None and body.engine is None and body.config is None and body.enabled is None:
        raise HTTPException(400, "no editable fields provided")
    mode = body.mode if body.mode is not None else row["mode"]
    engine = body.engine if body.engine is not None else row["engine"]
    if body.config is not None:
        config: Any = body.config
    else:
        try:
            config = json.loads(row["config_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            config = {}
        if not isinstance(config, dict):
            config = {}
    await _validate_guardrail(mode, engine, config)
    sets: list[str] = []
    args: list[Any] = []
    for field, col in (("mode", "mode"), ("engine", "engine"), ("config", "config_json"), ("enabled", "enabled")):
        val = getattr(body, field)
        if val is not None:
            args.append(json.dumps(val) if field == "config" else val)
            sets.append(f"{col} = ${len(args)}")
    args.append(guardrail_id)
    # column names above are a fixed tuple, never user input
    updated = await db.fetchrow(
        f"UPDATE guardrails SET {', '.join(sets)} WHERE id = ${len(args)} "
        "RETURNING id, name, mode, engine, config_json, enabled, created_at",
        *args,
    )
    assert updated is not None
    # details: only the fields the PATCH actually set (mode/engine/enabled as
    # scalars). The config blob is audited as KEY NAMES ONLY (audit finding
    # 10): free-text config values (blocklist keyword lists, webhook URLs and
    # paths) are exactly the content a compliance trail must not copy into a
    # permanent, CSV-exportable table — the trail records THAT the config
    # changed and which knobs it touched, never the values.
    cfg = getattr(body, "config", None)
    details: dict[str, Any] = {}
    for field in sorted(body.model_fields_set):
        if field == "config" and isinstance(cfg, dict):
            details["config_keys"] = sorted(cfg)
        else:
            details[field] = getattr(body, field)
    await _audit(
        request,
        action="guardrail.patch",
        resource_type="guardrail",
        resource_id=str(guardrail_id),
        details=details,
    )
    attached = await db.fetch(
        "SELECT model_name FROM model_guardrails WHERE guardrail_id = $1 ORDER BY model_name",
        guardrail_id,
    )
    _guardrail_spec_cache_clear()  # patch (mode/engine/config/enabled) must not wait out the 60s TTL
    return _guardrail_out(updated, [a["model_name"] for a in attached])


@router.delete("/guardrails/{guardrail_id}", status_code=204)
async def delete_guardrail(guardrail_id: uuid.UUID, request: Request, _: AdminDep) -> None:
    """Delete a guardrail. Attachment rows cascade via the FK
    (ON DELETE CASCADE) — a deleted policy must not keep routing traffic
    through a dangling join row. 204: nothing meaningful to return."""
    if not await _exists("guardrails", guardrail_id):
        raise HTTPException(404, f"guardrail {guardrail_id} not found")
    await db.execute("DELETE FROM guardrails WHERE id = $1", guardrail_id)
    await _audit(request, action="guardrail.delete", resource_type="guardrail", resource_id=str(guardrail_id))
    _guardrail_spec_cache_clear()  # deleted guardrail must not keep running out the 60s TTL


# ---------------------------------------------------------------------------
# model routing (admin runtime config + the decision-model prompt)
#
# The DB-backed operator layer over core.model_routing (core.routing_config):
# which models the router may route TO, the prompt a DECISION model
# (vllm-sr / d3-turbo) would receive, and whether live GPU demand is injected
# into it. The decision model itself is NOT called in this release — that is
# the point: the allowed set, the prompt and the load signal can be reviewed
# against live shadow-ledger traffic BEFORE a model is allowed to spend.
#
# The prompt is a TEMPLATE, not a format string: core.routing_config's
# render_prompt substitutes five named {{placeholders}} and leaves every other
# brace pair VERBATIM (a typo must be visible in the preview). The preview
# route is a pure read — no DB write, no audit row — so an operator can
# iterate on wording without littering the trail.


# Per-card description cap. A card is inlined into the criteria of EVERY
# decision call, so this is a per-request cost bound, not a UI nicety: 4000
# chars is ~4x the longest role description the fleet ships and still leaves
# the whole criteria map well inside the endpoint's validated input budget.
_CARD_DESCRIPTION_MAX = 4000


class RoutingConfigPatch(BaseModel):
    """Body of PUT /routing/config.

    Every field optional: only provided keys are written; a key explicitly set
    to null CLEARS its row (back to the default). exclude_unset in the handler
    is what distinguishes "absent" from "explicitly null" — without it every
    omitted field would read as a clear and a one-checkbox save would wipe the
    prompt.

    extra="allow" is load-bearing: pydantic's default ("ignore") DROPS an
    unknown key, so the handler's unknown-key 400 could never fire and a
    typo'd field name would answer 200 while changing nothing — the exact
    silent-no-op the check exists to prevent. Carrying the key through to the
    handler turns it into the contract's 400.
    """

    model_config = ConfigDict(extra="allow")

    enabled: bool | None = None
    decision_model: str | None = None
    allowed_models: list[str] | None = None
    # --- GLOBAL arming + ladder (2026-10-28) ---------------------------
    # Fleet-level defaults, so routing is armed once instead of per profile.
    # Declared here for TYPE checking only: the semantic checks live in
    # core.model_routing.global_policy()/global_ladder(), which are fail-safe
    # by construction (an unknown policy reads 'off', a non-list ladder reads
    # as no ladder), so a bad value can never arm routing by accident.
    routing_policy: str | None = None
    model_order: list[str] | None = None
    prompt: str | None = Field(None, max_length=20000)
    # {model: {"description": str}} — one card per ROUTABLE model, rendered
    # into the decision model's criteria at call time. Bounded per card so a
    # paste-bomb cannot inflate every decision call's prompt.
    model_cards: dict[str, dict[str, Any]] | None = None
    inject_gpu_load: bool | None = None
    gpu_load_source: str | None = None
    max_prompt_chars: int | None = Field(None, ge=200, le=60000)
    # --- decision-model execution (2026-10-23) -------------------------
    # decision_mode gates whether a CONFIGURED decision model is consulted:
    # "off" (the default) keeps the shipped heuristics byte-identical even
    # when decision_model is set, so a model can be pointed at without
    # changing behaviour; "shadow" asks it and records what it WOULD have
    # served while the heuristics still serve; "active" serves its choice
    # when it clears decision_min_confidence.
    decision_mode: str | None = None
    decision_min_confidence: float | None = Field(None, ge=0.0, le=1.0)
    decision_timeout_ms: int | None = Field(None, ge=250, le=30000)
    # --- request scope + conversation stickiness (2026-10-23) ----------
    # route_default_model is a DIFFERENT axis from decision_model: that
    # dropdown picks WHO decides, this picks WHICH requests get decided
    # (it promotes the legacy 'auto' alias into routing). Off by default so
    # arming routing never silently changes what an existing client's
    # request does; the explicit routing / routing__X names always route.
    route_default_model: bool | None = None
    # COST PREFERENCE (2026-12-03): how much the cost of the candidate matters
    # when routing. "none" (default) = the pre-existing behaviour, cost is not
    # a routing input; low/medium/high bias the pick toward the cheap end of the
    # ladder (a score scale for the heuristics, a state field for the decision
    # model). A per-request header (X-PCAI-Cost-Weight) overrides this value for
    # ONE request; the value here is the fleet default.
    cost_weight: str | None = None
    # Never-downgrade stickiness: a routed conversation holds a capability
    # floor and may escalate above it but never falls below it. Off by default.
    sticky_routing: bool | None = None
    # Idle reset for that floor (s). 0 = never reset. Bounded so a typo cannot
    # park a floor for years nor thrash it on every turn.
    sticky_routing_idle_reset_s: int | None = Field(None, ge=0, le=86400)


class RoutingPromptPreview(BaseModel):
    """Body of POST /routing/prompt-preview — in-memory overrides over the
    SAVED config. Null/absent = use the saved value."""

    prompt: str | None = None
    decision_model: str | None = None
    inject_gpu_load: bool | None = None
    # Unsaved card edits, so "preview" shows the descriptions as typed rather
    # than as last saved. Null/absent = use the saved map.
    model_cards: dict[str, dict[str, Any]] | None = None


def _routing_decision_models() -> list[str]:
    """Registered models that can ACT as the router: decision or chat pools.

    A decision model (vLLM-SR System One, model_type "decision") is the
    intended choice; "chat" stays accepted for the first-cut deployments that
    pointed the knob at a chat pool before the type existed. Embedding,
    reranker and voice pools are excluded — none of them can answer a choice
    question.
    """
    out: list[str] = []
    for m in model_router.models():
        pool = model_router.pool(m)
        if pool is not None and pool.endpoints and pool.endpoints[0].model_type in ("decision", "chat"):
            out.append(m)
    return out


async def _routing_chat_models() -> list[str]:
    """Registered models whose pool serves CHAT, plus chat MODEL GROUPS.

    The router's ladder is a chat concept: an embedding or reranker pool can
    never be a routing candidate, so the panel's checkboxes and the
    `routing__<model>` advertisement must not offer them. Same predicate as
    routes_proxy's /v1/models routing block — one definition, so the admin view
    and the data plane cannot disagree about what "a chat model" is.

    MODEL GROUPS (2026-11-08): a group is a chat-capable routing target whose
    MEMBER is picked at request time, so it belongs on this list exactly like a
    pool. The loader is awaited (TTL-cached, never raises) so a group created a
    moment ago is visible in the panel without waiting for a chat request to
    warm the cache.
    """
    from ..core.cascade import pool_serves_chat  # local: keeps this module import-light

    out: list[str] = []
    for m in model_router.models():
        pool = model_router.pool(m)
        # "has endpoints AND can serve chat" — serves_chat's any() predicate is
        # the SAME rule the data plane uses, so the docstring above is true at
        # the edge too (a mixed pool's first endpoint no longer decides it).
        # The explicit endpoints check is kept: a pool with none is not a
        # routing candidate at all, which is a different question from type.
        if pool is not None and pool.endpoints and pool_serves_chat(pool):
            out.append(m)
    if settings.model_groups_enabled:
        try:
            from ..core import model_groups as _mg

            await _mg.load()
            for _g in _mg.snapshot().values():
                if getattr(_g, "model_type", "chat") == "chat" and _g.name not in out:
                    out.append(_g.name)
        except Exception:
            log.debug("routing candidates: model groups unavailable (fail-open)", exc_info=True)
    return sorted(out)


@router.get("/routing/config")
async def get_routing_config(_: AdminDep) -> dict[str, Any]:
    """The routing runtime config: merged values, defaults, overrides, and the
    registry context the panel needs to render its checkboxes.

    effective_enabled is the AND the rest of the gateway will honor — the env
    flag still owns the MOUNT (unmounted = 404), the DB row owns whether
    routing ACTS. Reported as one field so the console shows one pill instead
    of asking the operator to compute an AND.
    """
    from ..core import routing_config

    cfg = await routing_config.get_config()
    overridden: set[str] = set()
    try:
        rows = await db.fetch("SELECT key FROM routing_config")
        overridden = {r["key"] for r in rows}
    except Exception:
        # The merged config already degraded to defaults/last-known; an
        # override LIST failing must not turn the whole panel into a 500.
        pass
    return {
        "config": cfg,
        "defaults": routing_config.defaults(),
        "overridden": sorted(overridden),
        "registered": model_router.models(),
        "chat_models": await _routing_chat_models(),
        # The decision-model dropdown source: decision pools first (the
        # intended type), chat pools accepted for first-cut deployments.
        "decision_models": _routing_decision_models(),
        "env_enabled": settings.routing_enabled,
        "effective_enabled": bool(cfg.get("enabled")) and settings.routing_enabled,
        "placeholders": list(routing_config.PLACEHOLDERS),
        # The per-model CARD tokens (resolved against one model's own row) and
        # the coverage count. Both are served rather than duplicated in the
        # browser: the legend, the warning and the renderer must agree.
        "criteria_placeholders": list(routing_config.CRITERIA_PLACEHOLDERS),
        # Counted over the CHAT pools, not the allowlisted subset: this answers
        # "does every model the panel can offer carry a description", and the
        # panel counts the same set -- two different denominators for one
        # concept is how a "3/3 described" panel disagrees with its own API.
        "card_coverage": routing_config.describe_coverage(cfg.get("model_cards"), await _routing_chat_models()),
        "gpu": await routing_config.gpu_load_snapshot(),
    }


def _hist_quantile(buckets: list[tuple[float, float]], count: float, q: float) -> float | None:
    """Linear interpolation inside the bucket that holds q. None when empty.

    Returning the bucket's UPPER BOUND (the naive version) over-reported the
    median by ~5x on a measured distribution (90x10ms + 10x3000ms reported
    p50=50.0 against a true 10.0). Interpolating between the previous cumulative
    and this bucket is what Prometheus' histogram_quantile does; a panel must
    not invent its own arithmetic and then be trusted over the alert thresholds
    it was built to explain.
    """
    if not buckets or count <= 0:
        return None
    ordered = sorted(buckets)
    target = q * count
    prev_le = 0.0
    prev_cum = 0.0
    for le, cumulative in ordered:
        if cumulative >= target:
            span = cumulative - prev_cum
            if span <= 0:
                return le
            return prev_le + (le - prev_le) * ((target - prev_cum) / span)
        prev_le, prev_cum = le, cumulative
    return ordered[-1][0]


def _prom_samples(family: str) -> list[Any]:
    """Every sample of one Prometheus metric family, or [] on any fault.

    prometheus_client strips the _total suffix from a COUNTER's family name
    (family "gateway_decision_calls", sample "gateway_decision_calls_total"),
    so matching on the family alone silently reports zeros for every counter —
    a stats panel that is quietly empty is worse than no panel. Both spellings
    are accepted. Never raises: observability must not be able to 500 the
    console.
    """
    try:
        from prometheus_client import REGISTRY
    except Exception:
        return []
    try:
        for metric in REGISTRY.collect():
            if metric.name == family or metric.name + "_total" == family:
                return list(metric.samples)
    except Exception:
        return []
    return []


@router.get("/routing/stats")
async def get_routing_stats(_: AdminDep) -> dict[str, Any]:
    """Live routing counters for the panel: what the router actually did.

    Read straight off the Prometheus registry the gateway already exports, so
    the panel and /metrics can never disagree. Counters are PER PROCESS (a
    2-replica deployment shows one pod at a time — `pod` names which), which
    is why every rate is reported alongside the raw counts it came from.

    Also reports where the decision-model PROMPT came from. That was the one
    thing nobody could answer from outside: an empty routing_config row falls
    back to decision_routing.DEFAULT_INSTRUCTIONS silently, so "is the model
    using my prompt?" had no observable answer anywhere in the gateway.
    """
    import os

    from ..core import routing_config

    _samples = _prom_samples

    def _counter(family: str, key: str) -> dict[str, float]:
        out: dict[str, float] = {}
        for s in _samples(family):
            if s.name != family:
                continue
            label = s.labels.get(key)
            if label:
                out[str(label)] = float(s.value)
        return out

    decision = _counter("gateway_decision_calls_total", "outcome")
    switches = _counter("gateway_route_switches_total", "outcome")
    # Histogram: count/sum are separate samples; buckets are le-labelled.
    latency_count = 0.0
    latency_sum = 0.0
    buckets: list[tuple[float, float]] = []
    for s in _samples("gateway_decision_latency_ms"):
        if s.name == "gateway_decision_latency_ms_count":
            latency_count += float(s.value)
        elif s.name == "gateway_decision_latency_ms_sum":
            latency_sum += float(s.value)
        elif s.name == "gateway_decision_latency_ms_bucket":
            le = s.labels.get("le")
            if le is not None and le != "+Inf":
                try:
                    buckets.append((float(le), float(s.value)))
                except ValueError:
                    continue

    head_picks: dict[str, float] = {}
    for s in _samples("gateway_cascade_head_picks_total"):
        if s.name != "gateway_cascade_head_picks_total":
            continue
        key = f"{s.labels.get('picked', '')}|{s.labels.get('reason', '')}"
        head_picks[key] = float(s.value)

    cfg = await routing_config.get_config()
    prompt = str(cfg.get("prompt") or "")
    calls = sum(decision.values())
    served = decision.get("served", 0.0)
    return {
        "pod": os.environ.get("HOSTNAME", ""),
        "counters": {
            "decision": decision,
            "switches": switches,
            "cascade_head_picks": head_picks,
        },
        "decision_latency_ms": {
            "count": latency_count,
            "mean": (latency_sum / latency_count) if latency_count else None,
            "p50": _hist_quantile(buckets, latency_count, 0.50),
            "p95": _hist_quantile(buckets, latency_count, 0.95),
        },
        "derived": {
            "decision_calls": calls,
            "served_rate": (served / calls) if calls else None,
            "abstain_rate": (decision.get("abstained", 0.0) / calls) if calls else None,
            "switch_rate": (switches.get("switched", 0.0) / calls if calls else None),
        },
        "config": {
            "decision_mode": str(cfg.get("decision_mode") or "off"),
            "decision_model": str(cfg.get("decision_model") or ""),
            "min_confidence": cfg.get("decision_min_confidence"),
            "switch_margin": cfg.get("decision_switch_margin"),
            "inject_gpu_load": bool(cfg.get("inject_gpu_load")),
        },
        "prompt": {
            # THE question this endpoint exists to answer: an empty row falls
            # back to the built-in template with nothing logging it.
            "source": "operator" if prompt.strip() else "default",
            "chars": len(prompt),
            "preview": prompt.strip()[:160],
        },
    }


@router.put("/routing/config")
async def put_routing_config(body: RoutingConfigPatch, request: Request, _: AdminDep) -> dict[str, Any]:
    """Patch the routing runtime config. Provided keys are written; a key set
    to null is CLEARED back to its default.

    Validation is against the LIVE registry, not the DB rows (the
    _validate_fallback_chain discipline): a name that is not registered today
    would be silently inert in every routing decision, so it is refused at
    save time where the operator can see why. allowed_models is deliberately
    NOT a key ACL — a key's own allowed_models stays a hard per-key boundary
    that no routing decision can widen — so this validates registry membership
    only.

    CHAT-ONLY (defect fix, cross-validation 2026-10-23): both name fields are
    validated against the CHAT pools, not the whole registry. The router's
    ladder is a chat concept, and an allowlist of embedding pools was
    ACTIVELY HARMFUL: routing_allowed_models intersects it with the chat
    candidates, the intersection came out empty, and its documented
    all-stale fallback then returned EVERY chat model — reporting the exact
    opposite of the restriction the operator saved. Refusing a non-chat name
    at save time is what keeps that fallback meaning what it says (it is
    reserved for ids that VANISHED from the registry, not for a category the
    operator should never have named).
    """
    from ..core import routing_config

    provided = body.model_dump(exclude_unset=True)
    unknown = [k for k in provided if k not in routing_config.DEFAULTS]
    if unknown:
        raise HTTPException(400, f"unknown routing config keys: {unknown}")
    if provided.get("gpu_load_source") is not None and provided["gpu_load_source"] not in (
        routing_config.GPU_LOAD_SOURCES
    ):
        raise HTTPException(
            400,
            f"gpu_load_source must be one of {list(routing_config.GPU_LOAD_SOURCES)}, "
            f"got {provided['gpu_load_source']!r}",
        )
    # CHAT pools, not the whole registry: the ladder is a chat concept, and an
    # allowlist naming only embedding pools would intersect to EMPTY against
    # the chat candidates — which trips routing_allowed_models' all-stale
    # fallback and reports EVERY chat model eligible, the opposite of the
    # saved restriction. Refusing here keeps that fallback reserved for ids
    # that genuinely vanished from the registry.
    chat_models = await _routing_chat_models()
    decision_model = provided.get("decision_model")
    # The decision model is NOT a ladder candidate — it is the thing that
    # CHOOSES a ladder candidate, so it is validated against the decision/chat
    # pool set instead. "chat" stays accepted because the first cut shipped
    # before the decision model_type existed and an operator may already have
    # pointed at a chat pool; "decision" is the correct type for d3-turbo.
    decision_capable = _routing_decision_models()
    if decision_model not in (None, "") and decision_model not in decision_capable:
        raise HTTPException(
            400,
            f"decision_model {decision_model!r} is not a registered decision (or chat) model — "
            f"candidates: {decision_capable}. Register the vLLM-SR endpoint with "
            "model_type='decision' under POST /admin/models first.",
        )
    mode = provided.get("decision_mode")
    if mode is not None:
        from ..core import decision_routing

        if mode not in decision_routing.DECISION_MODES:
            raise HTTPException(
                400,
                f"decision_mode must be one of {list(decision_routing.DECISION_MODES)}, got {mode!r}",
            )
    # cost_weight is a closed vocabulary, not free prose: it selects a scale
    # factor in model_routing and a state field for the decision model, so an
    # unknown value would be silently inert. Refuse it where the operator can
    # see why (the same rule as decision_mode above).
    cost_weight = provided.get("cost_weight")
    if cost_weight is not None:
        from ..core import model_routing

        if cost_weight not in model_routing.COST_WEIGHTS:
            raise HTTPException(
                400,
                f"cost_weight must be one of {list(model_routing.COST_WEIGHTS)}, got {cost_weight!r}",
            )
    allowed = provided.get("allowed_models")
    if isinstance(allowed, list):
        _check_list_len(allowed, "allowed_models")
        not_chat = [m for m in allowed if m not in chat_models]
        if not_chat:
            raise HTTPException(
                400,
                f"allowed_models entries are not registered CHAT models: {not_chat} — "
                f"chat pools: {chat_models}. An embedding/reranker pool can never be a "
                "routing candidate, and an allowlist of them would intersect to empty "
                '(silently meaning "every chat model", the opposite of the intent)',
            )
    # model_modalities is a {model: [modality...]} map. Validate it the way
    # allowed_models is validated: an entry naming an unregistered model is a
    # typo that would silently never match a candidate, and an unknown
    # modality would be a claim the router cannot act on.
    modalities = provided.get("model_modalities")
    if modalities is not None:
        if not isinstance(modalities, dict):
            raise HTTPException(400, "model_modalities must be an object of {model: [modality]}")
        _check_list_len(modalities, "model_modalities")
        bad_models = [m for m in modalities if m not in chat_models]
        if bad_models:
            raise HTTPException(
                400,
                f"model_modalities entries are not registered CHAT models: {bad_models} — "
                f"chat pools: {chat_models}. A capability declared for a model the router "
                "can never choose is dead config that reads as if it were in effect.",
            )
        bad_mods = sorted(
            {
                str(x)
                for v in modalities.values()
                if isinstance(v, (list, tuple))
                for x in v
                if str(x) not in ("text", "image", "video", "audio")
            }
        )
        if bad_mods:
            raise HTTPException(
                400,
                f"model_modalities has unknown modalities {bad_mods} — allowed: text, image, video, audio",
            )
    # model_cards is a {model: {"description": str}} map: same registry check
    # as model_modalities (a card for a model the router can never choose is
    # dead config that reads as if it were in effect), plus a length bound —
    # every card is inlined into EVERY decision call, so one pasted essay
    # would tax every routed request.
    cards = provided.get("model_cards")
    if cards is not None:
        if not isinstance(cards, dict):
            raise HTTPException(400, "model_cards must be an object of {model: {description}}")
        _check_list_len(cards, "model_cards")
        bad_card_models = [m for m in cards if m not in chat_models]
        if bad_card_models:
            raise HTTPException(
                400,
                f"model_cards entries are not registered CHAT models: {bad_card_models} — "
                f"chat pools: {chat_models}. A card for a model the router can never "
                "choose is dead config that reads as if it were in effect.",
            )
        for name, card in cards.items():
            if not isinstance(card, dict):
                raise HTTPException(400, f"model_cards[{name!r}] must be an object with a description")
            unknown_card_keys = [k for k in card if k not in ("description",)]
            if unknown_card_keys:
                raise HTTPException(
                    400,
                    f"model_cards[{name!r}] has unknown keys {unknown_card_keys} — "
                    "only 'description' is rendered into the criteria",
                )
            desc = card.get("description")
            if desc is not None and not isinstance(desc, str):
                raise HTTPException(400, f"model_cards[{name!r}].description must be a string")
            if isinstance(desc, str) and len(desc) > _CARD_DESCRIPTION_MAX:
                raise HTTPException(
                    400,
                    f"model_cards[{name!r}].description is {len(desc)} chars; "
                    f"the cap is {_CARD_DESCRIPTION_MAX} (it is inlined into every decision call)",
                )
    merged = await routing_config.set_values(provided)
    # P3 (audit 2026-10-29): the per-user policy cache must drop on a GLOBAL
    # routing write too — the kill switch (routing_policy), the global floor
    # (routing_min_model) and the ladder all ride through profile_routing_config's
    # 60s cache. Without this, a panel save lags per user for up to a minute.
    from ..core import model_routing  # local: keeps the heavy core import local

    model_routing.clear_policy_cache()
    await _audit(
        request,
        action="routing.config",
        resource_type="system",
        resource_id="routing",
        # The PROMPT is operator prose up to 20 000 chars — auditing it
        # verbatim would put a full prompt body in every row of an append-only,
        # never-pruned trail (put_distiller_config's inherited shape, which had
        # the same problem at a smaller scale). Record its LENGTH instead; every
        # other value is a bounded scalar or a model-name list.
        details={
            "keys": sorted(provided),
            "values": {
                k: (
                    # Cards are operator PROSE too (a card is a paragraph per
                    # model). Record their shape, not their text -- the same
                    # reason the prompt is length-redacted.
                    {
                        name: f"<{len(str(c.get('description') or ''))} chars>"
                        for name, c in v.items()
                        if isinstance(c, dict)
                    }
                    if k == "model_cards" and isinstance(v, dict)
                    else (f"<{len(v)} chars>" if k == "prompt" and isinstance(v, str) else v)
                )
                for k, v in provided.items()
            },
        },
    )
    return {"config": merged}


@router.post("/routing/prompt-preview")
async def preview_routing_prompt(body: RoutingPromptPreview, _: AdminDep) -> dict[str, Any]:
    """Render the decision-model prompt WITHOUT writing anything.

    Read-only by design (no audit row): the preview exists so an operator can
    iterate on wording, and auditing every keystroke-preview would bury the
    real mutations in the trail. Overrides are in-memory only — the saved
    config is untouched, so "preview then discard" needs no revert path.

    used_placeholders is computed against the TEMPLATE (before substitution),
    which is what makes it useful: an empty list means the prompt references no
    live data at all. A name missing from the list means the prompt does not
    contain that exact token — which MAY be a misspelling ({{gpu-load}} instead
    of {{gpu_load}}) or may simply be a placeholder this prompt does not use.
    The field reports PRESENCE, not correctness.
    """
    from ..core import routing_config

    cfg = await routing_config.get_config()
    # The LIVE path resolves an empty prompt to the shipped default
    # ("policy['prompt'] or DEFAULT_INSTRUCTIONS"). The preview must mirror
    # that, or "clear the prompt and press Preview" shows a blank (or, with
    # prompt omitted, the OLD saved text) for a configuration that actually
    # serves the built-in policy -- which is precisely the question the preview
    # exists to answer.
    template = body.prompt if body.prompt is not None else str(cfg.get("prompt") or "")
    if not template.strip():
        from ..core import decision_routing

        template = decision_routing.DEFAULT_INSTRUCTIONS
    decision_model = body.decision_model if body.decision_model is not None else str(cfg.get("decision_model") or "")
    inject = body.inject_gpu_load if body.inject_gpu_load is not None else bool(cfg.get("inject_gpu_load"))
    # CHAT pools only: the router's ladder is a chat concept, and the prompt
    # must not offer the decision model an embedding/reranker candidate it
    # could never serve. Same candidate set presented-models reports as
    # routing_eligible, so the preview and the panel cannot disagree.
    models = await routing_config.routing_allowed_models(await _routing_chat_models())
    snapshot = await routing_config.gpu_load_snapshot()
    # 'inject' is the DECISION being previewed (possibly overridden); the
    # snapshot's own 'available' is only the data question. Folding the
    # override in here is what lets an operator preview inject=false on a site
    # whose evaluator does have live samples.
    gpu = {**snapshot, "inject": inject}
    rendered = routing_config.render_prompt(template, gpu=gpu, models=models, decision_model=decision_model)
    try:
        cap = max(200, int(cfg.get("max_prompt_chars") or 8000))
    except (TypeError, ValueError):
        cap = 8000
    truncated = len(rendered) > cap
    if truncated:
        rendered = rendered[:cap]
    used = [name for name in routing_config.PLACEHOLDERS if "{{" + name + "}}" in template]
    # The criteria half of the question. Previewed alongside the instructions
    # because the two are ONE call: an operator approving the instructions
    # while the option descriptions are empty (or stale) has not seen what the
    # model is actually given.
    cards = body.model_cards if body.model_cards is not None else cfg.get("model_cards")
    try:
        from ..core import costs as _costs

        prices = await _costs.price_hints(models)
    except Exception:  # a pricing fault costs a hint, never the preview
        prices = {}
    criteria = routing_config.render_criteria(
        cards,
        models,
        gpu=gpu,
        costs=prices,
        modalities=cfg.get("model_modalities") or None,
    )
    used_criteria = sorted(
        {
            token
            for token in routing_config.CRITERIA_PLACEHOLDERS
            if isinstance(cards, dict)
            and any(
                isinstance(c, dict) and "{{" + token + "}}" in str(c.get("description") or "") for c in cards.values()
            )
        }
    )
    return {
        "rendered": rendered,
        "truncated": truncated,
        "chars": len(rendered),
        "gpu": snapshot,
        "models": models,
        "used_placeholders": used,
        "criteria": criteria,
        "used_criteria_placeholders": used_criteria,
        # Same DENOMINATOR as the panel and the GET: the chat pools, not the
        # allowlisted subset this preview happens to render. Otherwise a site
        # with a 2-of-3 allowlist sees "2/2 described" here and "2/3" in the
        # panel for the same config.
        "card_coverage": routing_config.describe_coverage(cards, await _routing_chat_models()),
    }


def _endpoint_pools() -> dict[str, list[str]]:
    """Pool name -> its endpoint base URLs, for the metrics panel's join.

    The pod a metric comes from is identified by IP/pod name, never by the
    gateway's model name, so the collector needs this map to attribute a row.
    Built from the live registry per call (pools are edited at runtime).
    """
    out: dict[str, list[str]] = {}
    for name in model_router.models():
        pool = model_router.pool(name)
        if pool is None:
            continue
        urls = [ep.base_url for ep in pool.endpoints if getattr(ep, "base_url", "")]
        if urls:
            out[name] = urls
    return out


@router.get("/endpoint-metrics")
async def get_endpoint_metrics(window_s: int = 300, _: AdminDep = None) -> dict[str, Any]:
    """Live per-endpoint throughput and load, from the inference servers' metrics.

    Read-only and NEVER raises: an unreachable prometheus answers
    available=false with the error, so the panel degrades to "no data"
    instead of a 500. window_s is the rate() window (clamped in the collector).
    """
    from ..core import endpoint_metrics

    return await endpoint_metrics.snapshot(window_s=window_s, pools=_endpoint_pools())


@router.get("/presented-models")
async def presented_models(_: AdminDep) -> dict[str, Any]:
    """Everything GET /v1/models can advertise (the panel's Advertised tab).

    Delegates to presented_models_payload() — the route's only job is the
    admin gate. The payload (and the full honesty-contract docstring that
    specifies it) lives there, so the team-leader console can serve the
    BYTE-IDENTICAL view through its own gate
    (GET /team_leader/presented-models) without importing an admin route
    handler or duplicating the builder.
    """
    return await presented_models_payload()


async def presented_models_payload() -> dict[str, Any]:
    """Everything GET /v1/models can advertise — REGISTRY TRUTH + CONFIG TRUTH.

    WHY an admin route instead of reading /v1/models: that listing is
    caller-scoped (a key's allowed_models filters it, and the routing entries
    depend on that key's PROFILE policy), so an operator debugging "why is
    model X missing from my dropdown" needs a view that is not itself filtered
    by one key's ACL. Admin keys hold no profile, so there is no ordering to
    read: 'order' is DERIVED (registered models, chat first, then name) and
    every alias 'reason' says so rather than presenting a derivation as fact.

    Honest by construction: 'present' reflects what the data plane WOULD
    advertise under this registry/config, not what one caller sees. A model
    whose key ACL excludes it is still 'registered' here — that difference is
    exactly the thing this view exists to make legible.
    """
    from ..core import routing_config
    from ..core.cascade import DEMAND_AWARE_ALIAS

    registered = model_router.models()
    snapshot = await routing_config.gpu_load_snapshot()
    raw_offpeak = snapshot.get("models")
    offpeak_models: dict[str, Any] = raw_offpeak if isinstance(raw_offpeak, dict) else {}
    chat_models = await _routing_chat_models()
    # DERIVED ordering (no profile on an admin key): the CHAT pools in the
    # registry's own (name-sorted) order. CHAT ONLY (2026-10-29): this used to
    # append every non-chat pool to the tail, so the panel rendered
    # "auto: GLM -> Qwen -> cohere-transcribe -> fish-s2-pro ->
    # qwen3-vl-embedding -> ..." — a walk the data plane can never perform.
    # `auto` is a chat alias (core.cascade.serves_chat enforces that on the
    # request path), so an embedding pool in this list is a displayed step that
    # cannot happen, and `alias_present`/`primary` derived from it would claim
    # a default model the chat path refuses. Non-chat pools still appear in
    # `models` below with their real `type` — the panel just no longer
    # pretends they are cascade steps.
    order = list(chat_models)
    routing_eligible_set = set(await routing_config.routing_allowed_models(chat_models))

    models_out: list[dict[str, Any]] = []
    for m in registered:
        pool = model_router.pool(m)
        endpoints = pool.endpoints if pool is not None else []
        healthy = pool.healthy() if pool is not None else []
        off = offpeak_models.get(m) or {}
        models_out.append(
            {
                "id": m,
                "type": endpoints[0].model_type if endpoints else "chat",
                "primary": bool(order) and order[0] == m,
                "endpoints": len(endpoints),
                "healthy": len(healthy),
                # The clamp that actually applies to this model's upstream
                # calls (config.py max_tokens_ceiling); None = uncapped. Shown
                # here because a silently reduced max_tokens is otherwise
                # invisible from the client side.
                "max_tokens_ceiling": settings.max_tokens_ceiling.get(m),
                "offpeak": {
                    "value_pct": off.get("value_pct"),
                    "active": off.get("active"),
                    "fraction": off.get("fraction"),
                },
                # Never picked as the demand-aware conversation head, but still
                # reachable pinned / as a budget fall-through.
                "demand_aware_excluded": m in set(settings.demand_aware_excluded_models),
                # Whether the ROUTER may route to it (core.routing_config
                # allowed_models ∩ chat pools). Config truth, not a key ACL.
                "routing_eligible": m in routing_eligible_set,
            }
        )

    # The alias pair /v1/models inserts ahead of the registered models. Both
    # are advertised under ONE condition there (at least one callable ordering
    # candidate); with a derived ordering that is simply "the registry is not
    # empty".
    alias_present = bool(order)
    aliases = [
        {
            "id": "auto",
            "type": "cascade",
            "order": order,
            "demand_aware": False,
            "present": alias_present,
            "reason": "admin view — a key profile order decides actual presentation",
        },
        {
            "id": DEMAND_AWARE_ALIAS,
            "type": "cascade",
            "order": order,
            "demand_aware": True,
            "present": alias_present,
            "reason": "admin view — a key profile order decides actual presentation",
        },
    ]

    # Pseudo-models. /v1/models gates these on the FLEET switch AND the calling
    # key's profile policy; an admin key has no profile, so only the fleet
    # switch is knowable here and the reason says as much.
    # A registry with no CHAT pool can never resolve a routing decision:
    # model_routing refuses a bare `routing` without an ordering and has no
    # `routing__X` to offer. Claiming present there would be the same kind of
    # lie as an unconditional pool pill.
    routing_present = bool(settings.routing_enabled) and bool(chat_models)
    routing_reason = (
        "fleet switch on — a key profile routing_policy in shadow/active decides actual presentation"
        if routing_present
        else "PCAI_LLM_ROUTING_ENABLED is off — no key sees the routing pseudo-models"
    )
    routing_out = [
        {"id": "routing", "type": "routing", "present": routing_present, "reason": routing_reason},
        *(
            {
                "id": f"routing__{m}",
                "type": "routing",
                "present": routing_present,
                "reason": routing_reason,
            }
            for m in chat_models
        ),
    ]

    # --- AGENTS (2026-10-29) -------------------------------------------------
    # An agent IS a model entry in the data plane (/v1/models, pcai.type="agent"),
    # so a panel that claims to show "what /v1/models advertises" and omits them
    # would be lying by omission. Admin view = no key, so 'offered' is not
    # knowable here: every ENABLED agent is listed with its server set and the
    # profiles that offer it, and the reason says a profile decides actual
    # presentation (the same honesty rule the aliases use).
    agents_out: list[dict[str, Any]] = []
    try:
        offered_by: dict[str, list[str]] = {}
        for link in await db.fetch(
            "SELECT pa.agent_id, p.name FROM profile_agents pa JOIN profiles p ON p.id = pa.profile_id"
        ):
            offered_by.setdefault(str(link["agent_id"]), []).append(str(link["name"]))
        for a in await agents_mod.list_all():
            agents_out.append(
                {
                    "id": a.name,
                    "type": "agent",
                    "description": a.description,
                    "servers": list(a.servers),
                    "model": a.model or "auto",
                    "enabled": a.enabled,
                    "profiles": sorted(offered_by.get(str(a.id), [])),
                    "present": bool(a.enabled),
                    "reason": (
                        "profile offers it — a key with no profile sees every enabled agent"
                        if a.enabled
                        else "agent disabled — no key sees it"
                    ),
                }
            )
    except Exception:
        log.warning("presented-models: agent listing failed (reporting none)", exc_info=True)

    # --- MODEL GROUPS (F3, 2026-11-08) --------------------------------------
    # A group is a model id /v1/models advertises (owned_by "group"), so this
    # view must list them or it lies by omission — the agents section's rule.
    # They are CONFIG truth (a DB row, not a registry pool), so they are their
    # own section and never mixed into 'models'. 'present' is the fleet switch
    # only: an admin key has no profile, so no ACL is knowable here.
    # best-effort — the loader never raises, but this view must not 500 on a
    # DB/loader fault either (the same degrade-first posture as agents above).
    groups_out: list[dict[str, Any]] = []
    if settings.model_groups_enabled:
        try:
            from ..core import model_groups as model_groups_mod

            loaded = await model_groups_mod.load()
            for g in sorted(loaded.values(), key=lambda item: item.name):
                groups_out.append(
                    {
                        "id": g.name,
                        "type": "group",
                        "owned_by": "group",
                        "model_type": g.model_type,
                        "policy": g.policy,
                        "members": list(g.members),
                        "description": g.description,
                        "present": True,
                        "reason": "fleet switch on — the data plane /v1/models lists groups too",
                    }
                )
        except Exception:
            log.warning("presented-models: model-group listing failed (reporting none)", exc_info=True)

    presented = (
        len(models_out)
        + sum(1 for a in aliases if a["present"])
        + sum(1 for r in routing_out if r["present"])
        + sum(1 for a in agents_out if a["present"])
        + sum(1 for g in groups_out if g["present"])
    )
    return {
        "aliases": aliases,
        "models": models_out,
        "routing": routing_out,
        "agents": agents_out,
        "groups": groups_out,
        "env": {
            "routing_enabled": bool(settings.routing_enabled),
            "load_aware_cascade": bool(settings.load_aware_cascade),
            "model_groups_enabled": bool(settings.model_groups_enabled),
        },
        "counts": {"presented": presented, "registered": len(registered)},
    }


# ---------------------------------------------------------------------------
# enrollment budget top-up requests (THREAD B, closeout): the admin side of
# the leader-initiated pool queue. The LEADER writes pending rows only
# (routes_team_leader); approve/deny HERE is the only path a
# leader-initiated amount can reach an enrollment cap, and it is
# admin-gated like every other cap write.
# ---------------------------------------------------------------------------


class TopupApprove(BaseModel):
    """Optional OVERRIDE amounts for an approve: omitted (or an absent
    body) = approve AS REQUESTED. Bounds mirror the cap columns the
    approve writes (a limit the column cannot hold would 500 the
    resolution — an admin-action contract of 400/422)."""

    tokens: int | None = Field(default=None, gt=0, le=MAX_LIMIT_TOKENS)
    usd: float | None = Field(default=None, gt=0, allow_inf_nan=False, le=MAX_LIMIT_USD)


class TopupDeny(BaseModel):
    """Optional admin note ON THE DENIAL. The queue table has no
    deny-note column (the schema is deliberately minimal), so the note
    lives in the AUDIT trail's details — the trail is the record of the
    resolution commentary, the table is the queue state."""

    note: str | None = Field(default=None, max_length=500)


_TOPUP_STATUSES = ("pending", "approved", "denied")


@router.get("/topup-requests")
async def list_topup_requests(
    _: AdminDep,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """The top-up queue across ALL enrollments, newest first, bounded at
    200 (default 100) — the same console-page discipline as /admin/audit.
    Optional status filter (pending|approved|denied); rows carry the
    enrollment label + tenant name so the admin can act without a join
    of their own."""
    if status is not None and status not in _TOPUP_STATUSES:
        raise HTTPException(400, f"status must be one of {list(_TOPUP_STATUSES)}")
    capped = max(1, min(limit, 200))
    conds: list[str] = []
    args: list[Any] = []
    if status is not None:
        args.append(status)
        conds.append(f"r.status = ${len(args)}")
    where = f"WHERE {' AND '.join(conds)}" if conds else ""
    args.append(capped)
    rows = await db.fetch(
        f"""
        SELECT r.id, r.enrollment_id, r.requested_tokens, r.requested_usd, r.note,
               r.status, r.created_at, r.resolved_at, r.resolved_by,
               e.label AS enrollment_label, t.name AS tenant_name
        FROM enrollment_topup_requests r
        JOIN enrollments e ON e.id = r.enrollment_id
        JOIN tenants t ON t.id = e.tenant_id
        {where}
        ORDER BY r.created_at DESC, r.id DESC
        LIMIT ${len(args)}
        """,
        *args,
    )
    return [dict(r) for r in rows]


async def _topup_or_404(topup_id: uuid.UUID) -> dict[str, Any]:
    """The queue row, or the honest 404 (unknown id). The status gate
    (409 on an already-resolved row) lives at the call sites."""
    row = await db.fetchrow(
        "SELECT id, enrollment_id, requested_tokens, requested_usd, note, status, created_at, resolved_at, resolved_by "
        "FROM enrollment_topup_requests WHERE id = $1",
        topup_id,
    )
    if row is None:
        raise HTTPException(404, f"top-up request {topup_id} not found")
    return dict(row)


@router.post("/topup-requests/{topup_id}/approve")
async def approve_topup_request(
    topup_id: uuid.UUID, request: Request, _: AdminDep, body: TopupApprove | None = None
) -> dict[str, Any]:
    """Approve a top-up: THE ONLY PATH by which a leader-initiated amount
    reaches an enrollment cap, admin-gated like every other cap write.

    CAP SEMANTICS (the contract): the approved amount is ADDED to the
    existing cap of that kind; when the enrollment has NO cap of that
    kind, the approved amount BECOMES the cap (the \'establish a cap\'
    case — a team launched without a USD cap gets one the moment an
    amount of that kind is approved). A kind the request does not name
    (and no override provides) is left UNTOUCHED.

    The override lets the admin approve LESS than asked (never more than
    the column bounds). The resolution and the cap change commit AS ONE
    transaction, and the cap UPDATE does the ADDITION IN SQL
    (COALESCE(cap, 0) + amount) so two concurrent approvals of two
    different requests serialize on the row lock and BOTH add — never a
    lost update. teams.invalidate() afterwards: the gate caches the
    enrollment row for 30s, and a raised cap must be live immediately.

    409 when the request is already resolved (the conditional UPDATE
    re-checks status inside the transaction — a double-click resolves
    once and the loser refuses)."""
    row = await _topup_or_404(topup_id)
    if row["status"] != "pending":
        raise HTTPException(
            409,
            f"top-up request {topup_id} is already {row['status']} (resolved {row['resolved_at']}) — refusing to resolve it twice",
        )
    override_tokens = body.tokens if body is not None else None
    override_usd = body.usd if body is not None else None
    applied_tokens = override_tokens if override_tokens is not None else row["requested_tokens"]
    applied_usd = override_usd if override_usd is not None else row["requested_usd"]
    if applied_tokens is None and applied_usd is None:
        raise HTTPException(400, "this request asks for nothing (no tokens, no USD) — nothing to approve")
    # column-bound guard on the RESULT: each amount was bounded at write
    # time, but existing + approved can still overflow the column — refuse
    # BEFORE the transaction (the DB bound is the backstop, this is the
    # readable 400).
    enroll = await db.fetchrow(
        "SELECT budget_tokens, budget_usd, budget_period FROM enrollments WHERE id = $1",
        row["enrollment_id"],
    )
    if enroll is None:
        raise HTTPException(404, f"enrollment {row['enrollment_id']} not found")
    if applied_tokens is not None and (enroll["budget_tokens"] or 0) + applied_tokens > MAX_LIMIT_TOKENS:
        raise HTTPException(400, "resulting token cap would exceed the column maximum")
    if applied_usd is not None and float(enroll["budget_usd"] or 0.0) + applied_usd > MAX_LIMIT_USD:
        raise HTTPException(400, "resulting USD cap would exceed the column maximum")
    resolved_by = _actor_subject_of(request)
    async with db.acquire() as conn, conn.transaction():
        resolved = await conn.fetchrow(
            "UPDATE enrollment_topup_requests SET status = 'approved', resolved_at = now(), resolved_by = $2 "
            "WHERE id = $1 AND status = 'pending' "
            "RETURNING id, enrollment_id, requested_tokens, requested_usd, note, status, created_at, resolved_at, resolved_by",
            topup_id,
            resolved_by,
        )
        if resolved is None:
            # lost the race with a concurrent resolution — the read above
            # saw pending, the conditional UPDATE did not
            raise HTTPException(
                409,
                f"top-up request {topup_id} was resolved concurrently — refusing to resolve it twice",
            )
        # THE cap write: ADD in SQL (never replace) — concurrent approvals
        # serialize on the row lock and both add. A kind with no cap and no
        # approved amount keeps its value (the CASE skips it); a NULL cap
        # plus an approved amount ESTABLISHES the cap.
        caps = await conn.fetchrow(
            "UPDATE enrollments SET "
            "budget_tokens = CASE WHEN $2::bigint IS NULL THEN budget_tokens ELSE COALESCE(budget_tokens, 0) + $2::bigint END, "
            "budget_usd = CASE WHEN $3::numeric IS NULL THEN budget_usd ELSE COALESCE(budget_usd, 0) + $3::numeric END "
            "WHERE id = $1 "
            "RETURNING budget_tokens, budget_usd, budget_period",
            row["enrollment_id"],
            applied_tokens,
            applied_usd,
        )
        assert caps is not None
    # the cap changed — the gate's cached enrollment row must not serve the
    # old cap for up to a TTL
    teams.invalidate(row["enrollment_id"])
    await _audit(
        request,
        action="enroll.topup.approve",
        resource_type="topup",
        resource_id=str(topup_id),
        details={
            "enrollment_id": str(row["enrollment_id"]),
            "requested_tokens": row["requested_tokens"],
            "requested_usd": row["requested_usd"],
            "applied_tokens": applied_tokens,
            "applied_usd": applied_usd,
            "new_caps": {
                "budget_tokens": caps["budget_tokens"],
                "budget_usd": float(caps["budget_usd"]) if caps["budget_usd"] is not None else None,
                "budget_period": caps["budget_period"],
            },
        },
    )
    out = dict(resolved)
    out["applied"] = {"tokens": applied_tokens, "usd": applied_usd}
    out["enrollment_caps"] = {
        "budget_tokens": caps["budget_tokens"],
        "budget_usd": float(caps["budget_usd"]) if caps["budget_usd"] is not None else None,
        "budget_period": caps["budget_period"],
    }
    return out


@router.post("/topup-requests/{topup_id}/deny")
async def deny_topup_request(
    topup_id: uuid.UUID, request: Request, _: AdminDep, body: TopupDeny | None = None
) -> dict[str, Any]:
    """Deny a top-up request: the queue row resolves, the enrollment caps
    are untouched (nothing to invalidate), and the optional admin note
    lives in the audit trail (the table has no deny-note column — see
    TopupDeny). Same 409-on-double-resolve guard as approve."""
    row = await _topup_or_404(topup_id)
    if row["status"] != "pending":
        raise HTTPException(
            409,
            f"top-up request {topup_id} is already {row['status']} (resolved {row['resolved_at']}) — refusing to resolve it twice",
        )
    resolved_by = _actor_subject_of(request)
    resolved = await db.fetchrow(
        "UPDATE enrollment_topup_requests SET status = 'denied', resolved_at = now(), resolved_by = $2 "
        "WHERE id = $1 AND status = 'pending' "
        "RETURNING id, enrollment_id, requested_tokens, requested_usd, note, status, created_at, resolved_at, resolved_by",
        topup_id,
        resolved_by,
    )
    if resolved is None:
        raise HTTPException(
            409,
            f"top-up request {topup_id} was resolved concurrently — refusing to resolve it twice",
        )
    await _audit(
        request,
        action="enroll.topup.deny",
        resource_type="topup",
        resource_id=str(topup_id),
        details={
            "enrollment_id": str(row["enrollment_id"]),
            "requested_tokens": row["requested_tokens"],
            "requested_usd": row["requested_usd"],
            "deny_note": (body.note if body is not None else None),
        },
    )
    return dict(resolved)


# ---------------------------------------------------------------------------
# model groups (F3, 2026-11-08) — named sets of EQUIVALENT chat models.
#
# A group is a first-class ROUTE TARGET (direct request, fallback-chain entry,
# advertised in /v1/models); the DATA PLANE resolves it (routes_proxy) and
# core.model_groups owns the cache + the load pick. These endpoints only CURATE
# the rows — the same split as guardrails/fallbacks, so the admin plane never
# grows a dependency on the hot path: core.model_groups is imported LAZILY
# inside each handler.
#
# Validation happens HERE, at save time, against the LIVE registry: a group
# naming a dead model would be a silently-unroutable config (the guardrail
# attachment lesson), so every reject reason is a 400 the operator can act on.
# ---------------------------------------------------------------------------


class ModelGroupUpsert(BaseModel):
    """PUT body for one group — REPLACE semantics (the whole member set is the
    desired state; a diff would leave stale members routing traffic).

    model_type/policy default to the only v1 values, and the handlers REFUSE
    any other value rather than storing a mode the data plane does not
    implement: core.model_groups treats an unknown policy as 'load', so a typo
    would otherwise look saved and behave differently from what was asked.
    """

    model_type: str = "chat"
    policy: str = "load"
    members: list[str]
    description: str = Field("", max_length=1000)


# A group name IS a model id: /v1/models advertises it, a request may name it,
# and X-PCAI-Group echoes it. So it is closed at the edge like every other name
# surface (no markup / control chars) and it is a SLUG — no whitespace, no '/'
# — because it is a virtual id, not a namespaced registry model (and a slash
# would make it unaddressable as a plain path parameter).
_GROUP_NAME_BAD_CHARS = re.compile(r"""[<>"'&\x00-\x1f\x7f/\s]""")
_GROUP_NAME_MAX_LEN = 200


def _validate_model_group_name(name: str) -> str:
    """Validate a group name (returns it unchanged, or raises a 400).

    Refuses the cascade aliases too: 'auto' and the demand-aware alias are
    model ids the data plane already resolves, so a group with one of those
    names would shadow (or be shadowed by) the alias depending on resolution
    order — an ambiguity with no correct answer, refused at the edge.
    """
    from ..core.cascade import DEMAND_AWARE_ALIAS

    if name != name.strip():
        raise HTTPException(400, "model group name must not have leading/trailing whitespace")
    if not name:
        raise HTTPException(400, "model group name must not be empty")
    if len(name) > _GROUP_NAME_MAX_LEN:
        raise HTTPException(400, f"model group name must be at most {_GROUP_NAME_MAX_LEN} characters")
    if _GROUP_NAME_BAD_CHARS.search(name):
        raise HTTPException(
            400,
            "model group name must not contain whitespace, '/', control characters or HTML metacharacters",
        )
    if name in {"auto", DEMAND_AWARE_ALIAS}:
        raise HTTPException(400, f"model group name {name!r} is a reserved cascade alias")
    # PSEUDO-MODELS (review F3-2): detect_pseudo_model claims 'routing' and
    # 'routing__<model>' BEFORE any group lookup, so a group saved under one of
    # those names would be stored and then unaddressable. Refuse at the edge.
    if name == "routing" or name.startswith("routing__"):
        raise HTTPException(400, f"model group name {name!r} is a reserved routing pseudo-model")
    return name


def _group_member_names(raw: Any) -> list[str]:
    """Member names from a stored JSONB members value.

    The documented shape is [{"model": name, "weight": w}] (db/schema.py); the
    pool registers no JSONB codec, so the column arrives as a RAW STRING. A
    bare [name, ...] is tolerated — a hand-edited row must degrade to a
    readable list, not 500 the whole admin page. Order is preserved (the editor
    shows the stored order), empties dropped, duplicates collapsed.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        member = item.get("model") if isinstance(item, dict) else item
        if isinstance(member, str) and member and member not in out:
            out.append(member)
    return out


def _model_group_out(row: Any) -> dict[str, Any]:
    """One group in the admin API's wire shape.

    members are NAMES, not the stored [{model, weight}] objects: weight is
    reserved for the not-yet-implemented weighted policy and would be a number
    the operator cannot set through this API, so exposing it would invite a
    config that looks tunable and is not.
    """
    data = dict(row)
    return {
        "name": data.get("name"),
        "model_type": data.get("model_type") or "chat",
        "policy": data.get("policy") or "load",
        "members": _group_member_names(data.get("members")),
        "description": data.get("description") or "",
        "created_at": data.get("created_at"),
    }


async def _invalidate_model_groups_best_effort() -> None:
    """Drop the model-group cache AFTER a committed write.

    Best effort, same posture as _refresh_registry_best_effort: the row is
    already durable, so an invalidate fault must never 500 the request that
    wrote it (the operator would retry and double-write). The stale window is
    the loader's cache TTL at worst.
    """
    try:
        from ..core import model_groups as model_groups_mod

        await model_groups_mod.invalidate()
    except Exception:
        log.exception(
            "model-group cache invalidation failed after a COMMITTED admin mutation — "
            "routing keeps the previous group snapshot until the loader TTL expires"
        )


@router.get("/model-groups")
async def list_model_groups(_: AdminDep) -> dict[str, Any]:
    """Every group, straight from the table (the console's list + edit source).

    DB truth, not the routing cache: an operator editing a group must see what
    is STORED even while the loader still serves its previous snapshot.
    """
    rows = await db.fetch(
        "SELECT name, model_type, policy, members, description, created_at FROM model_groups ORDER BY name"
    )
    return {"groups": [_model_group_out(r) for r in rows]}


@router.put("/model-groups/{name}")
async def upsert_model_group(name: str, body: ModelGroupUpsert, request: Request, _: AdminDep) -> dict[str, Any]:
    """Create or replace a group (upsert; a 409-on-duplicate is not attempted —
    the console edits through the same verb, and a PUT is idempotent by
    definition).

    Rejects BEFORE the write: a bad name, a non-chat group type, an
    unimplemented policy, a member set core.model_groups refuses (empty /
    unknown / duplicate / a group / >32), plus the chat-only member rule the
    member validator cannot see (it has no registry types).
    """
    from ..core import model_groups as model_groups_mod

    group_name = _validate_model_group_name(name)
    if body.model_type != "chat":
        raise HTTPException(
            400,
            f"model_type {body.model_type!r} is not supported for a model group — v1 groups are chat-only",
        )
    if body.policy != "load":
        raise HTTPException(400, f"policy {body.policy!r} is not implemented — must be 'load'")
    _check_list_len(body.members, "members")
    # Store the TRIMMED names: validate_members trims before it checks, so
    # persisting the raw payload would let " glm " pass validation and then
    # never match the registry — an unroutable member the validator believed
    # was fine.
    members = [str(m or "").strip() for m in body.members]
    members = [m for m in members if m]
    known = set(model_router.models())
    existed = await db.fetchval("SELECT 1 FROM model_groups WHERE name = $1", group_name) is not None
    if not existed and group_name in known:
        raise HTTPException(
            400,
            f"model group name {group_name!r} is already a registered model — a group may not shadow a pool",
        )
    # snapshot() only knows what the loader has cached, and the ONE-LEVEL rule
    # (a member may not itself be a group) is enforced against it — so warm the
    # cache first, or a cold process could persist a cycle the schema comment
    # promises cannot exist. load() is TTL-cached and never raises.
    await model_groups_mod.load()
    reason = model_groups_mod.validate_members(members, known, model_groups_mod.snapshot())
    if reason:
        raise HTTPException(400, reason)
    non_chat = []
    for member in members:
        pool = model_router.pool(member)
        endpoints = pool.endpoints if pool is not None else []
        types = sorted({str(getattr(ep, "model_type", "") or "") for ep in endpoints} - {""})
        # ANY chat endpoint makes the pool chat-servable: the data plane's
        # serves_chat() is an any() predicate, so endpoints[0] would refuse a
        # pool whose first registered endpoint happens to be non-chat (the
        # exact order-dependence defect the proxy fixed — review F3-1).
        if types and "chat" not in types:
            non_chat.append(f"{member} ({', '.join(types)})")
    if non_chat:
        raise HTTPException(400, f"model group members must be chat models — refusing {non_chat}")
    # The stored shape is [{model, weight}] (db/schema.py). weight is RESERVED
    # for the not-yet-implemented weighted policy; 1.0 for every member keeps a
    # future weighted pick equivalent to today's uniform one.
    members_json = json.dumps([{"model": m, "weight": 1.0} for m in members])
    row = await db.fetchrow(
        "INSERT INTO model_groups (name, model_type, policy, members, description) "
        "VALUES ($1, $2, $3, $4::jsonb, $5) "
        "ON CONFLICT (name) DO UPDATE SET model_type = EXCLUDED.model_type, "
        "policy = EXCLUDED.policy, members = EXCLUDED.members, description = EXCLUDED.description "
        "RETURNING name, model_type, policy, members, description, created_at",
        group_name,
        body.model_type,
        body.policy,
        members_json,
        body.description,
    )
    assert row is not None
    await _invalidate_model_groups_best_effort()
    out = _model_group_out(row)
    await _audit(
        request,
        action="model_group.update" if existed else "model_group.create",
        resource_type="model_group",
        resource_id=group_name,
        details={
            "name": out["name"],
            "model_type": out["model_type"],
            "policy": out["policy"],
            "members": out["members"],
            "description": out["description"],
        },
    )
    return out


@router.delete("/model-groups/{name}")
async def delete_model_group(name: str, request: Request, _: AdminDep) -> dict[str, Any]:
    """Remove a group. 404 when absent — a delete of nothing is not a success
    (the console would otherwise report "deleted" for a typo). The cache is
    invalidated after the commit so the data plane stops selecting the
    members."""
    group_name = _validate_model_group_name(name)
    row = await db.fetchrow("DELETE FROM model_groups WHERE name = $1 RETURNING name", group_name)
    if row is None:
        raise HTTPException(404, f"model group {group_name!r} not found")
    await _invalidate_model_groups_best_effort()
    await _audit(
        request,
        action="model_group.delete",
        resource_type="model_group",
        resource_id=group_name,
        details={"name": group_name},
    )
    return {"deleted": True, "name": group_name}


@router.post("/model-groups/{name}/preview")
async def preview_model_group(name: str, _: AdminDep) -> dict[str, Any]:
    """What the LOAD PICK would choose right now — read-only.

    Never pins and never writes: the data plane's grp: pin is per (key,
    conversation) and only a real request may take one. This is the operator's
    "would it go to GLM or Deepseek right now?" probe, so the per-member score
    (min queue across the member's endpoints; null = no metrics) is returned
    next to the pick, plus each member's pool health — a group whose members
    are all unhealthy picks something that cannot serve, and the panel must say
    so instead of showing a confident member.
    """
    from ..core import load_snapshot
    from ..core import model_groups as model_groups_mod

    group_name = _validate_model_group_name(name)
    # load() is TTL-cached and never raises; calling it makes the preview work
    # on a cold cache (first request after boot, before any /v1 call).
    await model_groups_mod.load()
    group = model_groups_mod.group_for(group_name)
    if group is None:
        raise HTTPException(404, f"model group {group_name!r} not found")
    candidates = []
    for member in group.members:
        pool = model_router.pool(member)
        candidates.append(
            {
                "model": member,
                "score": load_snapshot.member_score(member),
                "healthy": bool(pool.healthy()) if pool is not None else False,
            }
        )
    return {
        "member": model_groups_mod.pick_member(group, None, load_snapshot.member_score),
        "candidates": candidates,
    }


# ---------------------------------------------------------------------------
# console read cache: prefetch registration (2026-12-16)
#
# The admin Usage/Traces main-window reads are the expensive console queries
# (core/console_cache.py caches them in Postgres). Register one zero-arg loader
# per cached key so the background prefetch loop keeps the shared table warm
# for every replica — a console load then answers from one indexed row.
#
# CRITICAL: the key shapes here MUST match the ones the routes build
# (console_cache.make_key argument-for-argument), or the prefetcher would warm
# a key no request ever reads. The loaders capture ONLY the level and recompute
# the (since, until) window AT CALL TIME: a prefetch tick ten minutes into the
# TTL must cover the CURRENT last-24h, not the window that was current at
# import. Filters/limits registered here are the console's DEFAULT view (the
# page load the cache exists to accelerate); other filter combinations are
# cached by their own request path on first use and age out via housekeeping
# if nothing re-reads them.
# ---------------------------------------------------------------------------


def _register_console_prefetch() -> None:
    """Register the main-level prefetch loaders (called at import; idempotent)."""

    def _usage_summary_loader(lvl: str):
        async def load() -> dict[str, Any]:
            since_dt, until_dt = console_cache.level_window(lvl)
            return await _usage_summary_payload(since_dt, until_dt)

        return load

    def _usage_timeseries_loader(lvl: str):
        async def load() -> dict[str, Any]:
            since_dt, until_dt = console_cache.level_window(lvl)
            # Same effective limit a default request resolves:
            # max(1, min(50, _TS_MAX_USERS)) == 50.
            return await _usage_timeseries_payload(since_dt, until_dt, "auto", "user", 50)

        return load

    def _usage_ledger_loader(lvl: str):
        async def load() -> list[dict[str, Any]]:
            since_dt, until_dt = console_cache.level_window(lvl)
            # Unfiltered default view: limit=100, no key/user/model/status.
            return await _usage_ledger_payload(since_dt, until_dt, capped=100)

        return load

    def _traces_loader(lvl: str):
        async def load() -> list[dict[str, Any]]:
            from ..core import traces

            since_dt, _until_dt = console_cache.level_window(lvl)
            # Unfiltered default view: limit=50, no user/key filter.
            return await traces.recent(user_id=None, key_id=None, since=since_dt, limit=50)

        return load

    for level in console_cache.LEVELS:
        console_cache.register_prefetch(
            console_cache.make_key("usage_summary", level),
            _usage_summary_loader(level),
        )
        console_cache.register_prefetch(
            console_cache.make_key(
                "usage_timeseries",
                level,
                bucket="auto",
                dimension="user",
                limit=50,
            ),
            _usage_timeseries_loader(level),
        )
        console_cache.register_prefetch(
            console_cache.make_key(
                "usage_ledger",
                level,
                limit=100,
                user_id="",
                key_id="",
                model="",
                status="",
            ),
            _usage_ledger_loader(level),
        )
        console_cache.register_prefetch(
            console_cache.make_key(
                "traces",
                level,
                limit=50,
                user_id="",
                key_id="",
            ),
            _traces_loader(level),
        )


_register_console_prefetch()
