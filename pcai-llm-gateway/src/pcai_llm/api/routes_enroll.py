"""Self-service enrollment (invite codes) + per-key MCP credential overrides.

Three surfaces live here, all backend for the "admin-burden killer" batch:

1. ``POST /v1/enroll`` — the PUBLIC self-service door. No auth BY DESIGN: the
   bearer of a minted code IS the credential. The brute-force surface is
   neutralized by code entropy (32 random bytes, urlsafe), hash-only storage
   (SHA-256, same discipline as api_keys), a generic rejection message (no
   expired/exhausted/revoked oracle), and an in-process per-IP redeem
   throttle (10 attempts/hour -> 429).

2. Admin enrollment management (AdminDep-gated): mint / list / revoke codes.
   The plaintext code is returned exactly once at mint time; only its hash
   is stored, so a database leak cannot redeem anything.

3. Per-key MCP credential overrides (``/admin/keys/{id}/mcp-creds``): the
   memory-MCP pattern — a tenant identifies itself to an upstream MCP server
   with request headers (X-Memory-Dataset / X-Dataset-Password). Headers are
   stored Fernet-encrypted JSON per (key, server), never returned in
   plaintext by any endpoint, and merged into upstream call headers
   AFTER server-level auth (see routes_mcp.resolve_mcp_headers).

Profile seeding replicates routes_admin's create_key seeding statements
verbatim (this module may not edit routes_admin): a key created through an
enrollment with a profile gets the profile's budgets + MCP grants stamped on
at creation, in one transaction.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from ..config import settings
from ..core import enroll_memory, identity, secretbox, teams
from ..core.audit import audit_action
from ..core.budgets import MAX_LIMIT_TOKENS, MAX_LIMIT_USD, split_preset_budgets
from ..core.cascade import invalidate_profile_order_cache
from ..core.identity import (
    IDP_OAUTH2_PROXY,
    IDP_SELF_ASSERTED,
    MCP_CALLER_CLASS_HEADER,
    MCP_CALLER_HEADER,
    MCP_CALLER_SUBJECT_HEADER,
    VIA_ENROLLMENT,
    VIA_SSO_CREATE,
    bind_key_subject,
    browser_identity_from_headers,
    normalize_subject,
    settings_trust_proxy_identity,
)
from ..core.keys import create_key, hash_key, invalidate_auth_cache
from ..db import db
from ..routing.router import router as model_router
from . import auth as auth_mod
from .routes_admin import _NAME_PATTERN, AdminDep

log = logging.getLogger(__name__)

# Public self-service router (the enroll door) and the admin management
# router. BOTH are exported; app.py wires them alongside the other routers.
router = APIRouter(prefix="/v1", tags=["enroll"])
admin_router = APIRouter(prefix="/admin", tags=["enroll-admin"])

CODE_PREFIX = "enroll-"
CODE_BYTES = 32  # brute-force-proof: 2^256 keyspace, same size as api_keys
ENROLL_CODE_RE = re.compile(r"^enroll-[A-Za-z0-9_-]+$")

# Redeem throttle (in-process, same spirit as any in-process counter):
# keyed by client IP, sliding 1h window, attempts counted BEFORE validation
# so garbage-code spraying is throttled identically to real attempts.
REDEEM_WINDOW_S = 3600.0
REDEEM_MAX_ATTEMPTS = 10
_MAX_TRACKED_IPS = 10_000  # bound the dict; stale IPs pruned opportunistically
_redeem_attempts: dict[str, list[float]] = {}

# Single-statement ATOMIC redeem: Postgres serializes concurrent redeemers on
# the row lock and re-evaluates the WHERE clause for the loser (READ
# COMMITTED), so a code cannot be double-spent past max_uses. Every refusal
# shape (unknown / expired / exhausted / revoked) returns no row — callers
# emit ONE generic message, never a per-cause oracle.
_REDEEM_SQL = (
    "UPDATE enrollments SET uses = uses + 1 "
    "WHERE code_hash = $1 AND revoked_at IS NULL "
    "AND (expires_at IS NULL OR expires_at > now()) "
    # STRICTLY POSITIVE (2026-10-30): the old "max_uses = 0 OR ..." made 0 mean
    # UNLIMITED, which is the one shape a mint allowance must never have — the
    # team ceiling is derived from it, so an unbounded N silently unbounded the
    # envelope too. A legacy 0 row is now EXHAUSTED (0 uses < 0 is false): fail
    # closed, and the admin fixes it with PATCH .../enrollments/{id}.
    "AND (uses < max_uses) "
    "RETURNING id, tenant_id, profile_id, model_acl_mode, allowed_models"
)
_GENERIC_CODE_REJECTION = "invalid, expired, or exhausted code"

ENROLL_SCOPES = ["proxy", "mcp"]

# Model ACL stamped onto keys minted from an enrollment (2026-11-23).
#   'profile'  - the profile's model_order ∩ registered models, frozen at redeem
#                time. The historical behaviour and the default.
#   'all'      - stamp nothing. An empty ACL is resolved against the REGISTRY at
#                request time, so a model deployed later is reachable with no
#                re-stamp (the repo's "empty = every registered model" rule).
#   'explicit' - stamp the enrollment's own allowed_models list.
# WHY configurable: the stamped ACL is a SNAPSHOT, so adding a model to the
# fleet stranded every already-issued key until someone hand-patched it, and the
# freeze was neither visible nor optional from the console.
MODEL_ACL_MODES = ("profile", "all", "explicit")

# Per-key MCP credential override limits (header-injection hygiene: these
# become upstream request headers, so both names and values are bounded —
# names by grammar, values by LENGTH and CHARSET; the charset half is
# CRED_VALUE_RE, audit 2026-11-10 P2-3).
MAX_CRED_HEADERS = 16
MAX_CRED_VALUE_LEN = 512
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
# A header field value is printable ASCII (plus TAB) — RFC 9110 field-vchar.
# CR/LF would let a stored override inject a header line upstream, and
# non-ASCII is not legal in a field value at all; httpx would either raise at
# call time (a 500 on someone else's request) or send it raw.
CRED_VALUE_RE = re.compile(r"^[\t\x20-\x7e]*$")
# Reserved override names (see _validate_creds_headers): the gateway's own
# attribution stamps, imported from the identity module so the stamp sites
# and the reservation site can never drift apart. X-MCP-Caller rides every
# keyed call; -Subject/-Class ride it when a real subject resolved (the
# SQLhandler relay-attribution vocabulary).
RESERVED_HEADER_NAMES = (
    MCP_CALLER_HEADER,
    MCP_CALLER_SUBJECT_HEADER,
    MCP_CALLER_CLASS_HEADER,
    # Routing-relevant hop headers (audit P1-5): a tenant override that set
    # Host / X-Forwarded-* / X-Real-IP / Forwarded / Content-Length picked
    # the upstream vhost or forged forwarding metadata on an in-cluster MCP
    # call (verified: httpx2 emits a caller-supplied Host verbatim). These
    # are transport/hop concerns the CALLER does not get to choose.
    "Host",
    "Content-Length",
    "Forwarded",
    "X-Forwarded-For",
    "X-Forwarded-Host",
    "X-Forwarded-Proto",
    "X-Forwarded-Port",
    "X-Real-IP",
    # Aligned with routes_mcp._RESERVED_HOP_HEADERS (the post-merge strip is
    # the matching pair): hop-by-hop names a caller never chooses, plus the
    # reverse-proxy override/routing headers. A 400 here keeps the refusal
    # loud — the strip alone would silently no-op a stored row.
    "X-Forwarded-Prefix",
    "Transfer-Encoding",
    "Connection",
    "TE",
    "Upgrade",
    "X-HTTP-Method-Override",
    "X-Original-URL",
    "X-Rewrite-URL",
)


def generate_code() -> str:
    """A fresh enrollment code: `enroll-` + 32 random urlsafe bytes."""
    return CODE_PREFIX + secrets.token_urlsafe(CODE_BYTES)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


async def _exists(table: str, row_id: uuid.UUID) -> bool:
    """Existence check up front — clearer 404s than FK violations (the
    routes_admin pattern, implemented locally: this module does not edit
    routes_admin). `table` is always a literal from this file, never input."""
    return await db.fetchval(f"SELECT 1 FROM {table} WHERE id = $1", row_id) is not None


def _client_ip(request: Request) -> str:
    """Best-effort client IP for the redeem throttle.

    Behind the Istio ingress the FIRST X-Forwarded-For entry is the client
    address the mesh observed; without the header (direct/dev traffic) the
    TCP peer is used. Trade-off accepted for a soft in-process control: a
    directly-exposed deployment lets clients rotate spoofed XFF buckets —
    the code's 32-byte entropy, not this throttle, is the brute-force
    defense (the throttle exists to make spraying loud, not impossible).
    """
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


async def _enroll_audit(
    request: Request,
    *,
    action: str,
    resource_type: str,
    resource_id: str,
    actor_source: str = "",
    actor_subject: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    """Enroll-surface audit write — the same best-effort contract as
    routes_admin._audit (core.audit: an audit failure is logged loudly and
    never fails the operation), with the enroll-specific actor vocabulary:
    actor_source='enroll' for the PUBLIC redeem door (unauthenticated by
    design — the code is the credential, so the actor is the created
    key/subject, never an admin), 'admin-key' for the AdminDep-gated
    management routes (resolved from the request's admin bearer when the
    caller omits the argument), 'proxy-identity' when a trusted browser
    identity is present, 'key' for the self-service surfaces (a ledger key,
    never an admin credential).

    EXPLICIT-ACTOR RULE (audit w6 F3): an actor_source the caller SUPPLIES
    is authoritative and is never overwritten — the bearer/browser
    resolution below runs only when the caller supplied none. The previous
    behavior relabeled ANY non-'enroll' actor carrying a Bearer to
    'admin-key', which misattributed self-service writes (mcp.creds.self,
    actor_source='key') and SSO self-mints ('proxy-identity' — behind the
    SSO chain the proxy injects its id_token Bearer into every request) to
    the admin actor class in the hash-chained trail. No new vocabulary: the
    callers' own values simply stand, and no subject is fabricated for a
    source the bearer-label vocabulary does not describe (an explicit
    non-admin source carries the subject it names, or none).

    Redaction happens at the single writer; details here carry counts and
    ids only."""
    if not actor_source:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            from .routes_admin import stable_actor_label

            actor_subject = actor_subject or stable_actor_label(auth[7:].strip())
            actor_source = "admin-key"
        elif settings_trust_proxy_identity():
            browser = browser_identity_from_headers(dict(request.headers))
            if browser is not None:
                actor_subject = actor_subject or browser[0]
                actor_source = "proxy-identity"
    rid = getattr(request.state, "request_id", None)
    fwd = request.headers.get("x-forwarded-for", "")
    source_ip = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else None)
    await audit_action(
        None,  # the audit module's own seam (see core.audit.audit_action)
        actor_subject=actor_subject or "",
        actor_source=actor_source,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        details=details,
        request_id=str(rid) if rid else (request.headers.get("x-request-id") or None),
        source_ip=source_ip or None,
    )


def _throttle_redeem(request: Request) -> None:
    """Count one redeem attempt for this IP; 429 past 10 in the hour window.

    In-process by design (single-process-per-pod, same as the concurrency
    counter): multi-replica deployments get per-pod budgets, which is the
    accepted posture for every in-process counter in this gateway.
    """
    ip = _client_ip(request)
    now = time.monotonic()
    recent = [t for t in _redeem_attempts.get(ip, []) if now - t < REDEEM_WINDOW_S]
    recent.append(now)
    over = len(recent) > REDEEM_MAX_ATTEMPTS
    # cap the STORED list (review flag: the trim must bound memory even while
    # every attempt 429s — check the TRUE count first, then trim before
    # storing; the next attempt's filter+append re-crosses the threshold).
    del recent[:-REDEEM_MAX_ATTEMPTS]
    _redeem_attempts[ip] = recent
    # HARD cap on distinct tracked IPs (audit: spoofed-XFF spray minted one
    # dict entry per forged address and the old prune only removed entries
    # whose last attempt was >= 1h old — N fresh entries all survived).
    # Evict oldest-INSERTED (FIFO) beyond the cap; a spoofed spray then
    # evicts itself rather than OOMing the pod. Tracking is a soft, loud-
    # spray control (see _client_ip), so FIFO loss is acceptable.
    while len(_redeem_attempts) > _MAX_TRACKED_IPS:
        oldest = next(iter(_redeem_attempts))
        _redeem_attempts.pop(oldest, None)
    stale = [k for k, v in _redeem_attempts.items() if not v or now - v[-1] >= REDEEM_WINDOW_S]
    for k in stale:
        _redeem_attempts.pop(k, None)
    if over:
        raise HTTPException(
            429,
            "too many enrollment attempts from this address; try again later",
            headers={"Retry-After": "3600"},
        )


# ---------------------------------------------------------------------------
# 1. public self-service enrollment
# ---------------------------------------------------------------------------


class EnrollRequest(BaseModel):
    code: str = Field(min_length=1, max_length=200)
    # THE NAME CHARSET ON THE RAW VALUE (audit W6 FIX 8 — the public door):
    # this field IS api_keys.name via the redeem create_key, and the admin
    # console renders it — the stored-XSS source the UI zone closed at the
    # sinks closes HERE, at the edge, with the SAME pattern the admin
    # (_NAME_PATTERN, routes_admin) and team-leader mint surfaces enforce.
    # A pydantic 422 fires BEFORE the handler runs, so an invalid name never
    # burns the code. Interplay with _clean_name (strips below): whitespace
    # passes the pattern and is all the cleaner removes, so a pattern-passing
    # raw value always strips to a pattern-clean name; a raw value with
    # control chars at the edges (tab / newline) is now a 422 instead of a
    # silent strip — refuse-don't-mutate at an unauthenticated door.
    name: str = Field(pattern=_NAME_PATTERN)  # 1-64 chars AFTER strip (validated below)
    # OPTIONAL self-asserted subject ("who am I"): bound to the minted key
    # with idp='self-asserted' — a CLAIM, honestly provenance-stamped (the
    # UI renders the "self-asserted" chip) and never a verification. When
    # SSO identity headers are present on the redeem request (the redeem
    # page served behind oauth2-proxy), the BROWSER identity wins and this
    # field is ignored — no silent upgrade, but the verified identity beats
    # a typed one. Max 200 (subjects.subject column hygiene).
    subject: str | None = Field(default=None, max_length=200)
    # OPTIONAL memory opt-in (review §2; DECISIONS: "opt-in at redemption"):
    # True/False = the redeemer's explicit answer to "also provision my
    # private memory dataset?"; None (omitted) falls back to the
    # deployment default (PCAI_LLM_ENROLL_MEMORY_DEFAULT) — or the
    # enrollment's profile preset ("memory": {"provision": …}) when the
    # profile declares one. A provisioning FAILURE never fails the
    # redemption: the response reports it in `memory.provisioned=False`.
    memory_opt_in: bool | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        v = v.strip()
        if not 1 <= len(v) <= 64:
            raise ValueError("name must be 1-64 characters after trimming whitespace")
        return v


async def _create_enroll_user(
    tenant_id: uuid.UUID,
    name: str,
    *,
    profile_id: uuid.UUID | None = None,
    conn: Any | None = None,
) -> dict[str, Any]:
    """Insert the enrollment user; keys are identity, names are labels.

    users carries UNIQUE (tenant_id, name), but enrollment must let two
    people redeem into the same tenant as "Alice" — a collision is retried
    with a short random suffix instead of failing the redemption (schema.py
    is off-limits for this feature, so the API absorbs the constraint).

    Audit fixes: (a) `profile_id` is now STAMPED at insert (finding 8c —
    enrolled users previously never linked the profile, so cascade ordering,
    routing policy, and the profile off-peak fraction silently never applied
    to those keys); (b) an optional `conn` joins the caller's transaction so
    the redeem flow (code consumption + user + key + presets) commits or
    rolls back AS ONE.
    """
    target = conn if conn is not None else db
    for attempt in range(3):
        candidate = name if attempt == 0 else f"{name}-{secrets.token_hex(2)}"
        # ENR-1: ON CONFLICT DO NOTHING (not catch-and-retry) — inside the
        # redeem transaction a UniqueViolationError ABORTS the whole
        # transaction, so the suffix retry used to die as
        # InFailedSQLTransactionError (an uncaught 500) instead of landing on
        # the next candidate. With DO NOTHING the no-row answer IS the
        # signal to try the next suffix, in-tx and out.
        try:
            row = await target.fetchrow(
                "INSERT INTO users (tenant_id, name, profile_id) VALUES ($1, $2, $3) "
                "ON CONFLICT (tenant_id, name) DO NOTHING "
                "RETURNING id, name",
                tenant_id,
                candidate,
                profile_id,
            )
        except asyncpg.UniqueViolationError:
            # Defensive only: ON CONFLICT DO NOTHING never raises for the
            # (tenant_id, name) pair on a real driver — a raw violation can
            # only come from a different unique index (or an out-of-scope
            # test double). In a live transaction the tx is already aborted
            # at this point and the next statement would fail anyway; the
            # DO NOTHING/row-None path above is the one that works in-tx.
            log.warning("enroll: unexpected UniqueViolationError despite ON CONFLICT — retrying with a suffix")
            continue
        if row is None:
            continue
        return dict(row)
    raise HTTPException(503, "could not allocate a user name; retry the enrollment")


async def _read_profile_seed_tx(
    profile_id: uuid.UUID,
    conn: Any | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """READ + VALIDATE a profile's presets WITHOUT writing anything (the
    validate-before-write half of the redeem fix, finding 8): an invalid
    budget preset is a 400 naming the profile and — because the caller runs
    this INSIDE the redeem transaction — consumed NOTHING (previously an
    invalid preset raised an unhandled CheckViolation 500 AFTER the redeem
    had burned a single-use code).

    Returns (budgets, parsed defaults, model_order). The model_order rides
    back so the redeem flow can stamp the key's model ACL (finding 8b —
    enrolled keys previously minted allow-all)."""
    target = conn if conn is not None else db
    prow = await target.fetchrow("SELECT id, name, defaults_json, model_order FROM profiles WHERE id = $1", profile_id)
    if prow is None:
        # Profile deleted between mint and redeem: the enrollment still
        # succeeds (the key is valid) — it just carries no presets.
        log.warning("enrollment profile %s vanished before redeem; key created without presets", profile_id)
        return [], {}, []
    defaults = enroll_memory.parse_profile_defaults(prow["defaults_json"])
    budgets = defaults.get("budgets", [])
    # Validate BEFORE any write: a schema CHECK violation here used to be a
    # 500 mid-redeem (code burned). Refuse with the profile named. The
    # splitter is the SAME validator the admin profile save runs, so a
    # preset this build would refuse on save can never reach a redeem; the
    # refusal names the entry because the operator has to go fix the profile.
    try:
        split_preset_budgets(budgets)
    except ValueError as exc:
        raise HTTPException(
            400,
            f"profile {prow['name']!r} has an invalid budget preset ({exc}) — ask the operator to fix the profile",
        ) from None
    model_order_raw = prow["model_order"] if (hasattr(prow, "keys") and "model_order" in prow.keys()) else []  # noqa: SIM118 — fake rows are dicts, Record membership is fine either way
    model_order = [str(m) for m in (model_order_raw or [])]
    return budgets, defaults, model_order


async def _seed_profile_defaults(
    profile_id: uuid.UUID,
    key_id: uuid.UUID,
    profile_seed: tuple[list[dict[str, Any]], dict[str, Any], list[str]],
    *,
    conn: Any | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """WRITE the (already-validated) profile presets onto the fresh key —
    the SAME statements routes_admin's create-key seeding runs (budgets rows
    + mcp_tool_acls grants). Called INSIDE the redeem transaction (conn
    passed) so code consumption + user + key + presets commit or roll back
    as one. Returns (budgets, defaults, model_order) — the parsed defaults
    ride along so the memory decision (core.enroll_memory) reads the SAME
    parse the seeding used, never a second divergent one."""
    budgets, defaults, model_order = profile_seed
    grants = defaults.get("mcp_grants", [])
    # The seed writer is only ever called from the redeem transaction (conn
    # always provided); the Any-typed conn carries executemany — the
    # module-pool fallback below exists for direct/test callers whose fakes
    # expose executemany too.
    target: Any = conn if conn is not None else db
    # Both preset KINDS are stamped (core.budgets.split_preset_budgets):
    # token presets -> budgets, dollar presets -> cost_budgets. The
    # validation already ran in _read_profile_seed_tx, so the split here
    # cannot raise.
    token_rows, usd_rows = split_preset_budgets(budgets)
    if token_rows:
        await target.executemany(
            "INSERT INTO budgets (key_id, model, period, limit_tokens) VALUES ($1,$2,$3,$4)",
            [(key_id, m, p, lim) for m, p, lim in token_rows],
        )
    if usd_rows:
        await target.executemany(
            "INSERT INTO cost_budgets (key_id, model, period, limit_usd) VALUES ($1,$2,$3,$4)",
            [(key_id, m, p, lim) for m, p, lim in usd_rows],
        )
    if grants:
        await target.executemany(
            "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
            "VALUES ($1,$2,$3,TRUE) ON CONFLICT (key_id, server, tool) DO UPDATE SET allowed = TRUE",
            [(key_id, g[0], g[1]) for g in grants],
        )
    return budgets, defaults, model_order


@router.post("/enroll", status_code=201)
async def enroll(body: EnrollRequest, request: Request) -> dict[str, Any]:
    """Redeem an enrollment code for a personal API key. NO AUTH — this is
    the self-service door; the code is the credential.

    Flow: throttle -> format gate -> ATOMIC redeem (single UPDATE) -> create
    user + key (proxy+mcp scopes) -> apply the enrollment's profile presets
    -> OPTIONAL per-user memory dataset (opt-in; never fatal) -> optional
    subject binding (Phase A identity). The plaintext key is returned
    exactly once (hash-only storage, same convention as every key this
    gateway mints).

    Binding (Phase A, additive — a failed binding NEVER fails the
    redemption; the key then stays anonymous, i.e. today's behavior):
    - SSO headers on the redeem request (the page is served behind
      oauth2-proxy) AND PCAI_LLM_TRUST_PROXY_IDENTITY=true → the browser
      identity is bound, idp='oauth2-proxy' — the VERIFIED identity wins.
    - else the request's optional self-asserted `subject` → idp='self-
      asserted' (a claim, provenance-stamped so the UI can chip it honestly).
    bound_via='enrollment' in both cases.

    Memory (review §2, opt-in at redemption): when the opt-in resolves
    True (request field → profile preset → deployment default), a private
    RAG dataset `mem-<tenant>-<user>-<key6>` is provisioned through the
    REGISTERED memory MCP server's REST API and its credential pair
    stamped onto this key's mcp_server_creds row (write-only, merged into
    this key's relay calls to that server only). The response's `memory`
    block reports the outcome; the password rides it ONCE. ORDERING: key
    first, then provision, then stamp — the over-provision-on-crash
    posture rotate_key uses (a crash can only leave a live key without
    memory, never a provisioned dataset without a live key).
    """
    _throttle_redeem(request)  # counts BEFORE validation: spraying is throttled too
    code = body.code.strip()
    if not ENROLL_CODE_RE.match(code):
        # Same generic message as every dead-code path — the format gate
        # must not become a cheap oracle distinguishing "malformed" from
        # "real but spent" codes.
        raise HTTPException(400, _GENERIC_CODE_REJECTION)

    # --- TRANSACTIONAL REDEEM (audit finding 8) ---
    # Code consumption + user + key + preset seeding now commit or roll back
    # AS ONE: any failure inside the transaction (name allocation, key
    # insert, a preset insert, the preset-validation 400 below) rolls the
    # uses-counter BACK, so a single-use code is never burned by a transient
    # failure or a bad profile preset — the redeemer can simply retry, and
    # the validation 400 consumes nothing.
    # Model ACL (finding 8b): the key's allowed_models is stamped from the
    # profile's model_order ∩ registered models — the ordering is the
    # admin's signed-off model set for this enrollment; an empty ordering
    # keeps allow-all (unchanged semantics for un-profiled codes).
    registered = set(model_router.models())
    async with db.acquire() as conn, conn.transaction():
        redeemed = await conn.fetchrow(_REDEEM_SQL, hash_key(code))
        if redeemed is None:
            raise HTTPException(400, _GENERIC_CODE_REJECTION)
        tenant_id: uuid.UUID = redeemed["tenant_id"]
        profile_id: uuid.UUID | None = redeemed["profile_id"]

        # Read + VALIDATE the profile seed INSIDE the transaction, before
        # any other write: an invalid preset raises 400 → the whole
        # transaction (including the uses-increment) rolls back.
        profile_seed = await _read_profile_seed_tx(profile_id, conn) if profile_id is not None else None
        profile_defaults: dict[str, Any] = {}
        profile_order: list[str] = []
        if profile_seed is not None:
            _, profile_defaults, profile_order = profile_seed
        # Model ACL, per the enrollment's configured mode (2026-11-23). The
        # stamped list is a SNAPSHOT of the admin's signed-off set (finding 8b);
        # mode='all' is the deliberate escape from that freeze, mode='explicit'
        # makes the set the admin's own rather than the profile's.
        # .get on every new column: production rows are asyncpg Records, test
        # fakes are dicts, and a pre-migration snapshot must still redeem.
        acl_mode = str(redeemed.get("model_acl_mode") or "profile")
        if acl_mode == "all":
            # Stamp NOTHING: an empty ACL is resolved against the registry at
            # request time, so a model deployed later needs no re-stamp.
            allowed_models = []
        elif acl_mode == "explicit":
            explicit = [str(m) for m in (redeemed.get("allowed_models") or [])]
            allowed_models = [m for m in explicit if m in registered]
            if not allowed_models:
                if explicit:
                    # Every explicitly-listed model was decommissioned between mint
                    # and redeem. Falling through to allow-all would be a SILENT
                    # widening of an explicit ACL, so fall back to the profile's
                    # signed-off order instead, and say so.
                    allowed_models = [m for m in profile_order if m in registered] if profile_order else []
                    log.warning(
                        "enroll redeem: explicit model ACL %s has no registered member left "
                        "(enrollment %s) — fell back to the profile order (%d model(s))",
                        explicit,
                        redeemed["id"],
                        len(allowed_models),
                    )
                # ENR-2: fail CLOSED. Whether the list was explicitly empty or
                # every entry (and the profile fallback) was decommissioned,
                # `allowed_models or None` downstream would stamp allow-all —
                # a silent widening of an explicit ACL. The raise rolls the
                # transaction back (the code is NOT consumed); an admin must
                # update the enrollment's ACL or the registry.
                if not allowed_models:
                    raise HTTPException(
                        409,
                        "enrollment cannot be redeemed: every explicitly allowed model was "
                        "decommissioned and the profile fallback is empty — ask an admin "
                        "to update the enrollment's model ACL",
                    )
        else:
            # 'profile' and any unknown value: the historical behaviour.
            allowed_models = [m for m in profile_order if m in registered] if profile_order else []

        user = await _create_enroll_user(tenant_id, body.name, profile_id=profile_id, conn=conn)
        # stream_pcai_events=True: the DSH harness (this enrollment's primary
        # client) PARSES the in-stream {"pcai": …} telemetry (consumer-inventory
        # finding) — enroll keys opt in even though the new-key default is now
        # spec-clean FALSE. SSO for-me keys below take the new default.
        # enrollment_id stamps the minted key into the TEAM (team-leader
        # wave): the team-leader console and the team budget envelope only
        # see keys minted from THIS enrollment because the column says so.
        # None-safe: a legacy row (or a fake) lacking the column still
        # redeems — redeemed["id"] is always present on the RETURNING row.
        plaintext, key_id = await create_key(
            user["id"],
            body.name,
            ENROLL_SCOPES,
            allowed_models or None,
            stream_pcai_events=True,
            conn=conn,
            enrollment_id=redeemed["id"],
        )
        if profile_id is not None and profile_seed is not None:
            budgets, _pd, _order = await _seed_profile_defaults(profile_id, key_id, profile_seed, conn=conn)
        else:
            budgets = []
    tenant_name = await db.fetchval("SELECT name FROM tenants WHERE id = $1", tenant_id)

    # --- optional per-user memory dataset (review §2; NEVER fatal) ---
    # The opt-in resolution happens even before the "should we" check so a
    # profile preset is honored exactly once per redeem; provisioning is a
    # black box that returns a report block and cannot raise.
    memory_block: dict[str, Any] = {"provisioned": False}
    if enroll_memory.memory_opt_in_requested(body.memory_opt_in, profile_defaults):
        memory_block = await enroll_memory.provision_memory_for_key(
            key_id,
            tenant_name=tenant_name or "",
            user_name=user["name"],
            profile_defaults=profile_defaults,
        )

    # --- Phase A subject binding (best-effort; see the docstring) ---
    bound_subject: str | None = None
    bound_idp = ""
    # Browser identity wins when present AND the trust flag is on — the same
    # rule as the resolver's rung 1 (identity.py): flag + an ENFORCING proxy
    # in front is the deployment precondition.
    browser: tuple[str, list[str]] | None = None
    if settings_trust_proxy_identity():
        browser = browser_identity_from_headers(dict(request.headers))
    if browser is not None:
        bound_subject, bound_idp = browser[0], IDP_OAUTH2_PROXY
    elif body.subject is not None and normalize_subject(body.subject):
        bound_subject, bound_idp = normalize_subject(body.subject), IDP_SELF_ASSERTED
    if bound_subject is not None:
        subject_id = await bind_key_subject(
            key_id,
            subject=bound_subject,
            idp=bound_idp,
            bound_via=VIA_ENROLLMENT,
            tenant_id=tenant_id,
            display_name=user["name"],
            groups=browser[1] if browser else [],
        )
        if subject_id is None:
            # degrade-not-fail: the key is live and returned; only the
            # identity enrichment was refused.
            bound_subject, bound_idp = None, ""

    # AUDIT (enroll.redeem): the redemption IS an admin-plane mutation (it
    # creates a key, user, budgets, grants) — actor_source='enroll' marks
    # the unauthenticated-by-design door. The CODE itself is never recorded
    # (not even its hash — enrollments.code_hash already holds it); details
    # carry the provisioning outcome, never credential values.
    await _enroll_audit(
        request,
        action="enroll.redeem",
        resource_type="key",
        resource_id=str(key_id),
        actor_source="enroll",
        actor_subject=bound_subject or user["name"],
        details={
            "user": user["name"],
            "tenant_id": str(tenant_id),
            "profile_id": str(profile_id) if profile_id else None,
            "budgets_applied": len(budgets),
            "memory_provisioned": bool(memory_block.get("provisioned")),
            "subject_bound": bound_subject,
            "bound_idp": bound_idp,
        },
    )

    return {
        "key": plaintext,
        "key_prefix": plaintext[:10],
        "user": user["name"],
        "tenant": tenant_name or "",
        "budgets": budgets,
        "subject": bound_subject,
        "idp": bound_idp,
        # Review §2: the memory outcome rides EVERY response (provisioned
        # false when not opted in — the field's presence is the contract;
        # callers branch on it instead of sniffing for missing keys). The
        # dataset password, when present, is shown ONCE here alongside the
        # key and is then only ever stored Fernet-encrypted.
        "memory": memory_block,
        "message": "copy this key now — it is shown once",
    }


# ---------------------------------------------------------------------------
# 1b. SSO-authenticated self-service key creation (Phase B; review §1.3 flow 2)
# ---------------------------------------------------------------------------


class ForMeKeyCreated(BaseModel):
    """The /v1/keys/for-me response: the shown-once plaintext, the binding
    provenance (subject + idp — always the CALLER'S OWN identity), and the
    message convention every key-minting surface shares."""

    key: str
    key_prefix: str
    subject: str
    idp: str
    message: str = "copy this key now — it is shown once"


FOR_ME_SCOPES = ["proxy", "mcp"]
FOR_ME_RATE_LIMIT_RPM = 60
FOR_ME_RATE_LIMIT_TPM = 100_000


class ForMeMintRequest(BaseModel):
    """The OPTIONAL /v1/keys/for-me body. One field, deliberately: a mint
    can never carry grants (scopes/limits are fixed — the no-admin-
    escalation contract the no-body tests pin); ``rotate`` is the
    one-key-per-identity replacement consent (a second blind mint for a
    subject that already holds a live key is a 409 — the D25 mirror).
    Extra body fields are ignored, so legacy clients that POST junk (or
    nothing at all) keep minting exactly as before.

    NOTE: this model is only ever built by _parse_for_me_body (the
    endpoint reads the request manually — see that helper for why a
    pydantic body parameter was rejected)."""

    rotate: bool = False


async def _parse_for_me_body(request: Request) -> ForMeMintRequest:
    """Tolerant body parse for the mint endpoint.

    WHY not a pydantic body parameter: FastAPI's parser 422s a MALFORMED
    body (invalid JSON, a non-object like `[1,2]`) BEFORE the handler
    runs — but this surface's legacy callers (pre-feature scripts, curl
    one-liners) POST no body or junk, and pre-change those bodies reached
    the mint and succeeded (the endpoint took no body at all). A 422
    would be a flag-OFF-visible behavior change (cross-cutting invariant
    1: with the flags off every response byte equals the baseline). So
    the body is read manually: absent, blank, non-object, or unparseable
    → ForMeMintRequest() (rotate=False — the exact legacy semantics); an
    object body → pydantic (extra fields ignored, unknown types coerce
    as pydantic always has).

    The GLOBAL ASGI body cap (app.py RequestBodyCapMiddleware, audit
    2026-12-21 P2-1) bounds this read at settings.max_body_bytes — an
    oversized body 413s BEFORE the parse — so the deliberately tolerant
    read is not an unbounded-buffer door."""
    raw = await request.body()
    if not raw or not raw.strip():
        return ForMeMintRequest()
    try:
        import json as _json

        parsed = _json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return ForMeMintRequest()
    if not isinstance(parsed, dict):
        return ForMeMintRequest()
    try:
        return ForMeMintRequest.model_validate(parsed)
    except Exception:
        # a JSON object whose fields don't validate (e.g. rotate: "yes")
        # is a junk body like any other — legacy semantics, rotate=False
        return ForMeMintRequest()


def _origin_authority(origin: str) -> str | None:
    """'scheme://host[:port][/path]' → 'host[:port]' lowercased, default ports
    stripped (a browser omits :443/:80, a Host header may carry them). None
    for anything unparseable — INCLUDING the 'null' origin a sandboxed
    iframe/file: page sends — which callers must treat as NOT same-origin."""
    scheme, sep, rest = origin.strip().lower().partition("://")
    if not sep or not rest:
        return None
    authority = rest.split("/", 1)[0].lower()
    if not authority:
        return None
    return _strip_default_port(authority, scheme)


def _strip_default_port(authority: str, scheme: str = "") -> str:
    """Drop a trailing :443 (https) / :80 (http) from one authority string.

    CV2 P2-2 (2026-12-21): the first cut stripped default ports only from the
    ORIGIN side; a Host / X-Forwarded-Host carrying :443 (nginx $host:$server_port,
    TLS-terminating proxies) never matched the browser's portless Origin and
    403'd a legitimate same-origin SSO mint. One normalizer is applied to BOTH
    sides; with an empty scheme both default ports are stripped (a Host header
    carries no scheme, and :443/:80 are exactly the two defaults a browser omits).
    IPv6 literals like [::1]:443 keep their brackets — only the trailing port goes.
    """
    a = authority.strip().lower()
    if not a:
        return a
    if scheme in ("https", "") and a.endswith(":443"):
        return a[: -len(":443")]
    if scheme in ("http", "") and a.endswith(":80"):
        return a[: -len(":80")]
    return a


def _reject_cross_site_mint(request: Request) -> None:
    """CSRF gate for POST /v1/keys/for-me — the ONE ambient-cookie POST
    (audit 2026-12-21 P3).

    WHY: every other write surface in the gateway rides a BEARER header,
    which a cross-site form cannot forge. This endpoint authenticates on the
    oauth2-proxy BROWSER COOKIES (ambient auth), so a cross-site <form> POST
    from a victim's browser would mint (or, with a rotate body, replace) a
    key bound to the VICTIM. The proxy + AuthorizationPolicy keep the path
    edge-reachable by design; this is the app-side shape check the audit
    asked for — the surface no longer leans ENTIRELY on the proxy.

    The minimal, proxy-safe discipline (the audit's own suggestion):

    * Sec-Fetch-Site: cross-site → refuse, when present (modern browsers
      always send it; same-origin / same-site / none pass);
    * Origin ABSENT → allowed (curl, legacy scripts, first-party clients
      that predate the header — an attacker already holding the victim's
      cookies is past this gate; the residual is exactly that shape);
    * Origin PRESENT → must name the deployment's OWN origin: the request's
      Host header or the LAST X-Forwarded-Host entry (proxies append: the
      last entry is the one the edge added; a client-supplied first entry is
      ignored — CV2 P2-2). Comparison is on the AUTHORITY (host[:port]) with
      ONE normalizer on both sides stripping default ports (:443 for https,
      :80 for http; a Host header carries no scheme so either default port is
      stripped) since a browser omits the default port; schemes differ
      legitimately behind a TLS-terminating edge. A cross-site
      browser page CANNOT set either header: forms carry no custom headers,
      and a fetch with one forces a CORS preflight this gateway (no CORS
      surface) never answers — so the only clients that can shape these
      headers are non-browser clients that lack the victim's cookies anyway.

    Refusal is a bare 403 — no detail beyond the refusal itself.
    """
    fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if fetch_site == "cross-site":
        raise HTTPException(403, "cross-site request rejected")
    origin = request.headers.get("origin")
    if origin is None:
        return  # absent: allowed (curl/legacy); see the docstring's residual note
    authority = _origin_authority(origin)
    if authority is None:
        # 'null' origin (sandboxed iframe / file: page) or garbage: not a
        # browser shape this endpoint serves.
        raise HTTPException(403, "cross-site request rejected")
    allowed: set[str] = set()
    # CV2 P2-2 + CV3 P3-1/P3-2: normalise BOTH sides with the same default-port
    # stripper, add the RAW lowercased authority too (a Host/XFH can carry the
    # OTHER scheme's default port — Host :443 with Origin http://gw:443 — which
    # the scheme-less stripper would rewrite), and read ALL X-Forwarded-Host
    # header lines + comma entries so a repeated header cannot hide the edge's
    # appended value behind a client-supplied first line.
    host_raw = (request.headers.get("host") or "").strip().lower()
    if host_raw:
        allowed.add(host_raw)
        allowed.add(_strip_default_port(host_raw))
    # LAST X-Forwarded-Host entry: proxies APPEND to the chain (header lines
    # and/or comma entries), so the last non-empty entry is the one the edge
    # itself added; a client-supplied first entry is ignored.
    xfh_values = request.headers.getlist("x-forwarded-host") or []
    forwarded_entries = [p.strip().lower() for v in xfh_values for p in v.split(",") if p.strip()]
    if forwarded_entries:
        forwarded_raw = forwarded_entries[-1]
        allowed.add(forwarded_raw)
        allowed.add(_strip_default_port(forwarded_raw))
    if authority not in allowed:
        raise HTTPException(403, "cross-site request rejected")


# The owner-view / rotate-lookup query pair: UNIQUE (idp, subject) →
# subject row → the subject's NEWEST NON-REVOKED sso-create key (the same
# newest-wins shape find_shadow_key uses for the token-shadow keys).
_FOR_ME_SUBJECT_SQL = "SELECT id FROM subjects WHERE idp = $1 AND subject = $2"

_FOR_ME_KEY_SQL = """
SELECT k.id, k.user_id, k.key_prefix, k.name, k.created_at, k.spend_ancestors,
       k.key_group
FROM api_keys k
WHERE k.subject_id = $1 AND k.bound_via = $2 AND k.revoked_at IS NULL
ORDER BY k.created_at DESC, k.id DESC
LIMIT 1
"""

_FOR_ME_REVOKE_SQL = "UPDATE api_keys SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL"

# ONE string for BOTH sources of the one-key-per-identity refusal (audit
# 2026-11-10 P2-13): the advisory pre-check in create_key_for_me AND the partial
# unique index uq_api_keys_one_live_sso (db/schema.py) that catches the
# concurrent double-mint the pre-check cannot see (it reads OUTSIDE the mint
# transaction). A caller must not be able to tell which one refused it — the
# SPA branches on one shape: 409 + this message -> offer the rotate prompt.
_FOR_ME_ONE_KEY_MSG = 'key already exists for this identity — POST {"rotate": true} to replace it'

# ENR-3 (audit 2026-12-21 P3): the GENERIC 503 the for-me mint/rotate returns
# when the tenant's SSO default profile is unusable. ProfilePresetConfigError
# carries the tenant's profile NAME and the preset-validation text — internal
# detail that must not reach an SSO BROWSER caller; the full detail is logged
# server-side (with the request path + subject) at each raise site instead.
_FOR_ME_PROFILE_UNAVAILABLE_MSG = "SSO key creation is unavailable; ask an operator"


async def _bind_user_profile(
    conn: Any,
    user_id: uuid.UUID,
    profile: dict[str, Any] | None,
    tenant_id: uuid.UUID | None = None,
) -> None:
    """Bind an SSO-created user to the tenant default profile when it has none.

    WHY (2026-10-29): the tenant default profile used to land ONLY as stamped
    presets on the key row, so everything that reads users.profile_id — the
    cascade ordering (core.cascade.profile_order_for_key), the routing policy,
    the off-peak fraction (keys.authenticate's LEFT JOIN), and the agents menu
    (core.agents.for_key) — saw NO profile. "SSO defaults to <profile>" has to
    mean the user ROW or the profile is only half applied: the key gets its
    budgets and grants while every profile-scoped feature silently ignores it.

    NULL OR AN SSO SLOT (2026-11-08, review F1-3): a NULL row is bound (the
    first mint). A row already pointing at ONE OF THIS TENANT'S TWO SSO SLOTS
    was assigned by the SSO flow, so it follows a tier change on rotate
    (default -> admin, or admin -> default). A profile an operator assigned BY
    HAND (Keys > Profile) is a different id and is never re-scoped — the
    tenant setting is a DEFAULT, not an override.

    Runs INSIDE the mint transaction (same conn), so a failed stamp and a
    failed bind roll back together: no key is issued against a half-applied
    profile.
    """
    if profile is None:
        return
    if tenant_id is None:
        await conn.execute(
            "UPDATE users SET profile_id = $2 WHERE id = $1 AND profile_id IS NULL",
            user_id,
            profile["id"],
        )
        return
    # TIER RE-SCOPE ON ROTATE (review F1-3): a user row pointing at EITHER of
    # this tenant's SSO slots was assigned by the SSO flow, so it follows the
    # tier on a re-resolve (default -> admin, or admin -> default). A profile
    # assigned by hand is a DIFFERENT id and is never re-scoped — the original
    # "the tenant setting is a default, not an override" contract holds.
    await conn.execute(
        "UPDATE users SET profile_id = $2 WHERE id = $1 AND ("
        "  profile_id IS NULL OR profile_id IN ("
        "    SELECT sso_default_profile_id FROM tenants WHERE id = $3 AND sso_default_profile_id IS NOT NULL"
        "    UNION"
        "    SELECT sso_admin_profile_id FROM tenants WHERE id = $3 AND sso_admin_profile_id IS NOT NULL"
        "  )"
        ")",
        user_id,
        profile["id"],
        tenant_id,
    )


async def _sso_profile(conn: Any, tenant_id: uuid.UUID, groups: list[str]) -> dict[str, Any] | None:
    """The tenant's SSO self-mint profile for THIS caller's groups (SSO tier
    profiles, 2026-11-08), or None when unset / the profile row vanished
    (profiles FK is ON DELETE SET NULL — a deleted profile degrades to the
    bare grant, never blocks a mint).

    TIER SPLIT: when ``tenants.sso_admin_groups`` is non-empty AND any of
    its entries (comma-separated, case-sensitive, whitespace-trimmed,
    empties ignored) appears in ``groups``, the ADMIN profile
    (``tenants.sso_admin_profile_id``) is chosen over the tenant default.
    An empty ``sso_admin_groups`` (the column default) DISABLES the split:
    resolution is byte-identical to the single-profile deployment, so an
    upgrade never re-scopes an existing tenant. The admin profile is also
    skipped when its row vanished (ON DELETE SET NULL left the id NULL) —
    the default profile degrades in.

    BOTH joins are LEFT (review fix, 2026-11-08): the two profile settings
    are INDEPENDENT. A tenant may ship an admin tier with NO default
    profile (members mint the bare grant, admins get the admin profile) —
    an INNER default join would have returned None for EVERYONE there.
    Admin wins on a group match with a live admin row; otherwise the
    default profile applies when wired; otherwise None (the bare grant).

    Shape mirrors routes_admin's create-key preset resolution: budgets
    (model/period plus exactly one of limit_tokens / limit_usd), mcp_grants
    ([server, tool] pairs), limits (rpm/tpm/max_concurrent presets that
    OVERRIDE the mint's bare defaults). One row, one round-trip.
    """
    row = await conn.fetchrow(
        "SELECT t.sso_admin_groups, p.id, p.name, p.defaults_json, "
        "ap.id AS admin_id, ap.name AS admin_name, ap.defaults_json AS admin_json "
        "FROM tenants t "
        "LEFT JOIN profiles p ON p.id = t.sso_default_profile_id "
        "LEFT JOIN profiles ap ON ap.id = t.sso_admin_profile_id "
        "WHERE t.id = $1",
        tenant_id,
    )
    if row is None:
        return None
    admin_cfg = str(row.get("sso_admin_groups") or "")
    admin_entries = {g.strip() for g in admin_cfg.split(",") if g.strip()}
    caller_groups = {g.strip() for g in groups}
    # Admin wins when the tier split is on, the caller carries a matching
    # group, AND the admin profile row is still there. Matching is SET
    # intersection: case-sensitive, trimmed on both sides, empty entries
    # ignored. Otherwise the default profile applies WHEN IT EXISTS (both
    # joins are LEFT — an unset default with a live admin tier is a legal
    # configuration and must not drop the admin branch); neither wired ->
    # None (the bare grant).
    use_admin = bool(admin_entries) and bool(admin_entries & caller_groups) and row.get("admin_id") is not None
    if use_admin:
        prof_id, prof_name, prof_json = row["admin_id"], row.get("admin_name", ""), row["admin_json"]
    elif row.get("id") is not None:
        prof_id, prof_name, prof_json = row["id"], row.get("name", ""), row["defaults_json"]
    else:
        return None
    try:
        defaults = json.loads(prof_json or "{}")
    except (json.JSONDecodeError, TypeError):
        defaults = {}
    return {
        "id": prof_id,
        # name rides along so a stamp-time config failure can NAME the
        # profile in the 503 the self-mint returns (an operator cannot act
        # on "invalid budget preset" without knowing which profile).
        "name": prof_name,
        "budgets": defaults.get("budgets", []),
        "mcp_grants": defaults.get("mcp_grants", []),
        "limits": defaults.get("limits", {}) or {},
    }


def _profile_limits(profile: dict[str, Any] | None, rpm: int, tpm: int) -> tuple[int, int]:
    """The profile's limit presets OVERRIDE the mint's bare defaults (the
    console create path's exact rule: 'the profile is the operator's
    declared baseline for this population')."""
    lim = (profile or {}).get("limits", {}) if profile else {}
    out_rpm = int(lim.get("rate_limit_rpm") or rpm)
    out_tpm = int(lim.get("rate_limit_tpm") or tpm)
    return out_rpm, out_tpm


class ProfilePresetConfigError(Exception):
    """A tenant/profile preset is invalid at STAMP time — a config failure,
    not a caller error. Raised so the for-me route can answer 503 naming the
    profile instead of leaking a bare 500 from a key-creation transaction."""


async def _stamp_profile_grants(conn: Any, key_id: uuid.UUID, profile: dict[str, Any]) -> None:
    """Stamp the profile's budgets + MCP grants onto a FRESH key row, on the
    caller's transaction (mint or rotate — both create new rows, so both
    stamp; a half-stamped key is worse than a failed mint).

    Both budget KINDS are stamped (token -> budgets, dollar ->
    cost_budgets) through the shared splitter. An invalid preset here is
    a deployment misconfiguration rather than caller input — it raises,
    rolling the mint/rotate back, instead of minting a key whose budgets
    silently differ from the profile. Callers translate the ValueError to
    a status the client can act on (the for-me route: 503 naming the
    profile) — a bare 500 would tell a user nothing they could report.

    ON CONFLICT DO NOTHING (audit 2026-11-10 P2-14): on a ROTATE the caller
    has already carried the old key's budget rows onto the fresh key (their
    limits may have drifted from the profile — the operator's per-key reality
    wins), so the stamp must GAP-FILL, not raise on the overlap. A plain
    INSERT here would 500 every rotate whose profile preset the old key
    already carried."""
    try:
        token_rows, usd_rows = split_preset_budgets(profile.get("budgets") or [])
    except ValueError as exc:
        raise ProfilePresetConfigError(f"profile {profile.get('name') or profile.get('id')!r}: {exc}") from None
    if token_rows:
        await conn.executemany(
            "INSERT INTO budgets (key_id, model, period, limit_tokens) VALUES ($1,$2,$3,$4) "
            "ON CONFLICT (key_id, model, period) DO NOTHING",
            [(key_id, m, p, lim) for m, p, lim in token_rows],
        )
    if usd_rows:
        await conn.executemany(
            "INSERT INTO cost_budgets (key_id, model, period, limit_usd) VALUES ($1,$2,$3,$4) "
            "ON CONFLICT (key_id, model, period) DO NOTHING",
            [(key_id, m, p, lim) for m, p, lim in usd_rows],
        )
    if profile.get("mcp_grants"):
        await conn.executemany(
            "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
            "VALUES ($1,$2,$3,TRUE) ON CONFLICT (key_id, server, tool) DO UPDATE SET allowed = TRUE",
            [(key_id, g[0], g[1]) for g in profile["mcp_grants"]],
        )


async def _live_sso_key_for_subject(subject: str) -> Any | None:
    """The subject's newest non-revoked ``sso-create`` key row, or None.

    ONE helper for BOTH readers that must agree — GET /v1/keys/for-me's
    masked view and POST's one-key conflict check (a GET that misses a
    key the POST would 409 on, or vice versa, lets the SPA and the mint
    disagree about whether this identity already holds a key). The idp is
    pinned to oauth2-proxy: this surface only ever sees browser-header
    subjects (the 401 gate upstream), and bound_via='sso-create' keys are
    minted only here. Raises on DB failure — fail-closed, like every
    identity-ledger read on an auth-adjacent surface.
    """
    if not subject:
        return None
    srow = await db.fetchrow(_FOR_ME_SUBJECT_SQL, IDP_OAUTH2_PROXY, subject)
    if srow is None:
        return None
    return await db.fetchrow(_FOR_ME_KEY_SQL, srow["id"], VIA_SSO_CREATE)


async def _self_mint_allowed(subject: str) -> bool:
    """Admin-governed eligibility for ONE browser subject, delegated to
    routes_identity._self_mint_allowed_for_subject (z2's function — the
    ONE eligibility lookup the probe's flags.self_mint and this mint both
    consult, so a blocked subject sees a consistent "not allowed" on both
    surfaces and the console toggle governs them together). The function
    reads users.self_mint_enabled (db/schema.py; written only by the
    admin API, default TRUE — existing users stay eligible).

    POSTURE (agreed with z2, wave 1): this wrapper is PASS-THROUGH — it
    never converts a failure into False. An eligibility-store outage
    raising out of the hook PROPAGATES to the route handlers, which map
    it to 503 — the probe's exact fail-closed semantics (z2's
    test_eligibility_hook_failure_is_503_fail_closed): an unavailable
    eligibility store must surface as an error, never read as "not
    eligible" — a silent False would deny every user during an outage
    with a 403 that lies about the cause. A False RETURN is the only
    "blocked" signal, and it means the lookup SUCCEEDED and said no."""
    from .routes_identity import _self_mint_allowed_for_subject

    return bool(await _self_mint_allowed_for_subject(subject))


@router.get("/keys/for-me")
async def get_key_for_me(request: Request) -> dict[str, Any]:
    """Owner-safe masked view of the CALLING BROWSER IDENTITY's own key.

    Same gates as the POST, read-only otherwise: 403 when the trust flag
    or ``sso_key_create_enabled`` is off (the surface does not exist in
    that deployment posture), 401 without the oauth2-proxy browser
    headers. The response is the SPA's
    branching contract — HTTP 200 ALWAYS (a 404 here would be
    indistinguishable from route-absent on older backends), with
    ``exists`` carrying the state: {"exists": false} when the subject
    holds no live sso-create key, else {"exists": true, "key_prefix",
    "name", "created_at"}. NEVER the plaintext: prefix/name/timestamp
    only — the same masked vocabulary the console keys list shows, for
    the owner's own key. No audit: a read mutates nothing.
    """
    if not settings_trust_proxy_identity():
        raise HTTPException(403, "SSO key creation is not enabled on this deployment")
    # THE OTHER POSTURE SWITCH (audit w6 F1): sso_key_create_enabled is the
    # documented kill switch the probe's flags.self_mint already ANDs in —
    # consulted HERE, before the browser-header read and the eligibility
    # lookup, so a flags-off deployment never touches subject data and every
    # caller gets the byte-identical surface-off refusal.
    if not settings.sso_key_create_enabled:
        raise HTTPException(403, "SSO key creation is not enabled on this deployment")
    browser = browser_identity_from_headers(dict(request.headers))
    if browser is None:
        raise HTTPException(401, "no browser identity headers present")
    # ADMIN-GOVERNED ELIGIBILITY: a subject the console blocked reads the
    # SAME 403 a flags-off deployment gives — the refusal detail never
    # distinguishes "surface off" from "you are not eligible" (a blocked
    # subject probing the endpoint learns nothing). An eligibility-store
    # FAILURE is a different class entirely (the agreed z2 posture): the
    # hook's exception propagates here and maps to 503 — infrastructure
    # failure must surface as an error, never read as "not eligible".
    try:
        allowed = await _self_mint_allowed(browser[0])
    except Exception as exc:
        log.exception("keys/for-me GET: eligibility lookup failed — failing closed as 503")
        raise HTTPException(503, "SSO key creation is not available (eligibility store)") from exc
    if not allowed:
        raise HTTPException(403, "SSO key creation is not enabled on this deployment")
    row = await _live_sso_key_for_subject(browser[0])
    if row is None:
        return {"exists": False}
    created_at = row["created_at"]
    return {
        "exists": True,
        "key_prefix": row["key_prefix"],
        "name": row["name"],
        # asyncpg returns a timezone-aware datetime; isoformat() renders the
        # RFC3339 shape the SPA parses. (String in → string out: any caller
        # that pre-formats stays byte-identical.)
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
    }


@router.post("/keys/for-me", status_code=201)
async def create_key_for_me(request: Request) -> ForMeKeyCreated:
    """Mint a key bound to the CALLING BROWSER IDENTITY's own subject.

    WHO may call: a request whose identity resolves through the
    oauth2-proxy BROWSER HEADERS under PCAI_LLM_TRUST_PROXY_IDENTITY=true
    AND settings.sso_key_create_enabled=true (ladder rung 1 — the
    deployment precondition is the enforcing proxy +
    AuthorizationPolicy, documented in core/identity.py). Any other
    caller shape (bearer key, token, nothing) is a 401: this surface is
    the browser's, deliberately NOT a bearer-key self-service door (a
    leaked key could then mint replacements forever).

    WHAT it grants: a key bound to the caller's OWN subject only —
    idp='oauth2-proxy', bound_via='sso-create'. There is NO admin
    escalation here: scopes are fixed (proxy+mcp), limits are fixed
    defaults, no allowed_models, no profile, no subject choice — grants
    remain admin-controlled (federation ACLs are default-deny until an
    admin grants). 403 when the trust flag or ``sso_key_create_enabled``
    is off (the surface does not exist in that deployment posture).

    WHY the user row: api_keys.user_id is NOT NULL (schema contract,
    review §1.2 "do NOT merge users into subjects") — the key needs a
    tenancy/policy holder. A per-subject user named after the identity is
    created on demand (UNIQUE (tenant_id, name) collisions get the
    enrollment suffix-retry), so repeated mints for the same human land
    on the same tenant user; the SUBJECT (UNIQUE (idp, subject)) stays
    the identity anchor. The minting tenant is the shadow-key tenant
    (PCAI_LLM_TOKEN_SHADOW_TENANT_ID) — the deployment's SSO population
    home; refusing when it is unset (503: config incompleteness, fail
    loud like db.connect) rather than inventing a tenant.

    ONE KEY PER IDENTITY (the MM RAG D25 mirror): a blind second mint for
    a subject that already holds a live sso-create key is a 409 — the old
    key must be consciously replaced, not silently orphaned. The
    replacement is EXPLICIT: body {"rotate": true} creates the new key
    and revokes the old one INSIDE ONE TRANSACTION (create-then-revoke,
    both on the acquired connection) — a crash mid-rotate can leave the
    old key live and no new key (the pre-rotate state, retryable), never
    two live keys and never zero. The revoke is the same revoked_at=now()
    the admin console writes; authenticate() already refuses revoked
    keys, so the old plaintext stops working the moment the transaction
    commits. The plaintext rides the response exactly once, mint or
    rotate alike.
    """
    # CSRF gate FIRST (audit 2026-12-21 P3): request-shape checks run before
    # any deployment-state read — see the helper for the WHY (the only
    # ambient-cookie POST in the gateway).
    _reject_cross_site_mint(request)
    if not settings_trust_proxy_identity():
        raise HTTPException(403, "SSO key creation is not enabled on this deployment")
    # THE OTHER POSTURE SWITCH (audit w6 F1): sso_key_create_enabled is the
    # documented kill switch the probe's flags.self_mint already ANDs in —
    # consulted HERE, before the browser-header read and the eligibility
    # lookup, so a flags-off deployment never touches subject data and every
    # caller gets the byte-identical surface-off refusal.
    if not settings.sso_key_create_enabled:
        raise HTTPException(403, "SSO key creation is not enabled on this deployment")
    browser = browser_identity_from_headers(dict(request.headers))
    if browser is None:
        raise HTTPException(401, "no browser identity headers present")
    subject, groups = browser
    # TOKEN GROUPS OVERRIDE (SSO tier profiles, 2026-11-08): behind the proxy
    # chain the Bearer IS the caller's id_token, so when a JWKS-validated
    # bearer rides the request its ``groups`` claim is the freshest IdP
    # assertion and outranks the proxy-injected header. groups_from_
    # validated_token NEVER raises and returns None on every failure shape
    # (no token, validation unconfigured, bad token, JWKS blip) — the header
    # groups stay the fallback and the mint cannot fail on an IdP blip.
    # Applies to BOTH branches below (mint and rotate): the profile tier and
    # the subject binding see the same groups.
    bearer = auth_mod._bearer_of(request)
    # SUBJECT-BOUND (review F1-1): token groups are adopted only when the token
    # identifies the SAME person as the header subject — a valid token for a
    # different subject must never stamp ITS groups (admin tier) onto this key.
    token_groups = await identity.groups_from_validated_token(bearer, subject)
    if token_groups is not None:
        groups = token_groups
    tenant_setting = settings.token_shadow_tenant_id
    try:
        tenant_id = uuid.UUID(tenant_setting)
    except ValueError:
        raise HTTPException(503, "SSO key creation is not configured (no tenant)") from None

    # ADMIN-GOVERNED ELIGIBILITY (before the one-key lookup — a blocked
    # subject must not even learn whether it holds a key): the SAME 403
    # detail a flags-off deployment gives; the refusal never says which
    # of the two gates refused (a blocked subject probing learns nothing).
    # An eligibility-store FAILURE is a different class (the agreed z2
    # posture): the hook's exception maps to 503 here — infrastructure
    # failure must surface as an error, never read as "not eligible".
    try:
        allowed = await _self_mint_allowed(subject)
    except Exception as exc:
        log.exception("keys/for-me POST: eligibility lookup failed — failing closed as 503")
        raise HTTPException(503, "SSO key creation is not available (eligibility store)") from exc
    if not allowed:
        raise HTTPException(403, "SSO key creation is not enabled on this deployment")

    # One-key-per-identity: consult the SAME helper GET reads (the SPA's
    # exists:true and the 409 must never disagree). A rotate consent (or
    # a legacy body without the field) proceeds; a blind second mint
    # refuses with the exact shape the SPA branches on. The lookup sits
    # BEFORE the mint transaction — a concurrent double-mint is
    # serialized by the caller, and the conflict check is advisory
    # consistency, not the concurrency control. The body is parsed
    # TOLERANTLY (_parse_for_me_body: junk/absent → rotate=False, never a
    # 422 — the pre-change surface took no body, and legacy junk callers
    # must keep minting exactly as before).
    mint = await _parse_for_me_body(request)
    rotate = bool(mint.rotate)
    existing = await _live_sso_key_for_subject(subject)
    if existing is not None and not rotate:
        raise HTTPException(409, _FOR_ME_ONE_KEY_MSG)

    if existing is not None:
        # ROTATE: create-then-revoke in ONE transaction (the enroll-redeem
        # ACQUIRED-connection pattern — key + revoke + binding all on the
        # acquired connection). Any failure inside rolls EVERYTHING back —
        # the old key survives live, no new key exists (never two live
        # keys, never zero; the crash-safety contract). ONE ordering
        # constraint is load-bearing, not cosmetic: uq_api_keys_one_live_sso
        # allows ONE live bound_via='sso-create' key per subject
        # (db/schema.py), so the BIND must come AFTER the revoke — binding
        # while this transaction still held the old row live raised a unique
        # violation on EVERY rotate. The revoke is the same revoked_at=now()
        # the admin console writes; authenticate() already refuses revoked
        # keys, so the old plaintext stops working once the transaction
        # commits.
        #
        # USER ROW REUSE (why NOT _create_enroll_user here): the live key
        # row IS the subject's per-subject user anchor (api_keys.user_id —
        # the invariant the admin eligibility PUT resolves subjects
        # through). _create_enroll_user's UNIQUE (tenant_id, name) retry
        # cannot run inside a transaction: attempt 1's collision aborts
        # the tx (Postgres InFailedSQLTransactionError), so every retry
        # re-raises on the SAME aborted connection — and the collision is
        # GUARANTEED on rotate, because the first mint already created
        # users.name=<subject>. Reusing the existing user_id sidesteps the
        # insert entirely AND keeps the model-consistency contract: the
        # rotated key lands on the SAME user row as the original mint
        # (no orphaned "alice-2887" user holding the revoked key's
        # attribution).
        rotate_user_id: uuid.UUID = existing["user_id"]
        async with db.acquire() as conn, conn.transaction():
            profile = await _sso_profile(conn, tenant_id, groups)
            rpm, tpm = _profile_limits(profile, FOR_ME_RATE_LIMIT_RPM, FOR_ME_RATE_LIMIT_TPM)
            plaintext, key_id = await create_key(
                rotate_user_id,
                f"sso-{subject[:40]}",
                FOR_ME_SCOPES,
                rate_limit_rpm=rpm,
                rate_limit_tpm=tpm,
                conn=conn,
            )
            # REVOKE BEFORE THE BIND — see the ORDER note above (audit
            # 2026-11-10 P2-13): the partial unique index tolerates ONE live
            # sso-create key per subject, so binding the new row while this one
            # was still live raised a unique violation on EVERY rotate. The
            # revoke is inside the transaction, so a later failure rolls it
            # back (and it must come AFTER create_key, so a create failure
            # leaves the old credential untouched).
            await conn.execute(_FOR_ME_REVOKE_SQL, existing["id"])
            # bind_key_subject's conn= posture JOINS this transaction (its
            # failures propagate → rollback) — a committed mint can never
            # be anonymous, and the revoked old key can never be the
            # subject's only key.
            try:
                await bind_key_subject(
                    key_id,
                    subject=subject,
                    idp=IDP_OAUTH2_PROXY,
                    bound_via=VIA_SSO_CREATE,
                    tenant_id=tenant_id,
                    display_name=subject,  # the user row already carries the name
                    groups=groups,
                    conn=conn,
                )
            except asyncpg.UniqueViolationError as exc:
                # CONCURRENT ROTATE (audit 2026-11-10 P2-13): a second rotate
                # for this subject won the partial unique index; this one
                # answers the pre-check's own 409 and the transaction (revoke
                # included) rolls back — the old key stays live.
                raise HTTPException(409, _FOR_ME_ONE_KEY_MSG) from exc
            # BUDGET LIMIT CARRY — **BEFORE** THE PROFILE STAMP (audit
            # 2026-11-10 P2-14). The old key's EXISTING budget/cost_budget
            # rows copy over: their limits may have drifted from the profile
            # since minting (an operator's per-key edit), and that per-key
            # reality WINS. The ORDER is the fix: this copy used to run AFTER
            # _stamp_profile_grants with ON CONFLICT DO NOTHING, so the PROFILE
            # claimed every overlapping (model, period) cell and the operator's
            # drift was silently reverted on the next "Sign in with SSO" — the
            # opposite of what the old comment here claimed, and of what the
            # grants copy below always did (DO UPDATE). Landing the old rows
            # first lets the profile stamp fill only the cells the old key
            # never had. JOINs the transaction.
            for btable, bcols in (
                ("budgets", "model, period, limit_tokens"),
                ("cost_budgets", "model, period, limit_usd"),
            ):
                await conn.fetchrow(
                    f"INSERT INTO {btable} (key_id, {bcols}) "
                    f"SELECT $1, {bcols} FROM {btable} WHERE key_id = $2 "
                    "ON CONFLICT (key_id, model, period) DO NOTHING",
                    key_id,
                    existing["id"],
                )
            # Tenant default profile stamping on ROTATE too (the rotate's
            # fresh key row would otherwise silently DROP the budgets/grants
            # the original mint stamped — grants dying at first rotation).
            # The carried rows above are already in place, so this stamp is
            # GAP-FILL ONLY (its INSERTs are ON CONFLICT DO NOTHING): the
            # operator's drifted limits survive, a preset the old key never
            # had still lands.
            if profile is not None:
                # The profile must reach the USER row too, not just the key's
                # stamped presets — otherwise the cascade ordering, routing
                # policy, off-peak fraction and agents menu all see "no profile"
                # (see _bind_user_profile). Only when the user has none.
                await _bind_user_profile(conn, rotate_user_id, profile, tenant_id)
                try:
                    await _stamp_profile_grants(conn, key_id, profile)
                except ProfilePresetConfigError as exc:
                    # A tenant-default profile with a bad preset is a CONFIG
                    # failure: 503 (retryable once the operator fixes it).
                    # ENR-3 (audit 2026-12-21 P3): the browser-facing detail is
                    # GENERIC — the exception carries the tenant's profile name
                    # and the preset-validation text, which must not reach an
                    # SSO browser caller; the full detail is logged SERVER-SIDE
                    # with the request path + subject instead. The transaction
                    # rolls back — no key is issued.
                    log.error(
                        "keys/for-me rotate: tenant default profile unusable "
                        "(path=%s subject=%r): %s",
                        request.url.path,
                        subject,
                        exc,
                    )
                    raise HTTPException(503, _FOR_ME_PROFILE_UNAVAILABLE_MSG) from None
            # Spend lineage (the budget-reset bypass fix): the fresh key
            # inherits the old key's spend_ancestors (+ the old id), so
            # in-window budget spend survives rotation — rotating mid-month can
            # never reset the period budget.
            await conn.fetchrow(
                # KEY GROUP (2026-11-03): the replacement credential joins the
                # OLD key's group. Rotation is the flow that used to orphan
                # saved conversations (the new key_id listed nothing), and the
                # SSO "Sign in with SSO" click is exactly the path that
                # rotates — so this is the line that makes history survive it.
                "UPDATE api_keys SET spend_ancestors = $2, key_group = $3 WHERE id = $1",
                key_id,
                list(existing["spend_ancestors"] or []) + [existing["id"]],
                existing.get("key_group") or existing["id"],
            )
            # GRANT + CREDENTIAL carry-over (2026-11-03 cross-validation): the
            # ADMIN rotate has copied these since the 2026-09-18 incident (a
            # rotated key dropped from ~102 federated tools to 2); THIS branch
            # never did, so an SSO "Sign in with SSO" replacement silently
            # dropped per-key grants AND the memory attachment — and the
            # distill sweep's attachment gate joins mcp_server_creds, so the
            # user's history also stopped being distilled. Two sharp edges:
            #   * the profile stamp above already inserted rows for the fresh
            #     key, so a plain INSERT..SELECT raises on the
            #     (key_id, server, tool) PK -> 500 on EVERY SSO rotate. DO
            #     UPDATE, not DO NOTHING: the OLD key's per-key reality must
            #     win, including a deliberate DENY row (allowed=FALSE) — DO
            #     NOTHING would leave the profile's allow in place and
            #     RESURRECT a grant the operator turned off.
            #   * mcp_server_creds has no profile-stamped rows on the fresh
            #     key, so a verbatim copy is safe (same shape as the admin
            #     rotate).
            await conn.execute(
                "INSERT INTO mcp_tool_acls (key_id, server, tool, allowed) "
                "SELECT $1, server, tool, allowed FROM mcp_tool_acls WHERE key_id = $2 "
                "ON CONFLICT (key_id, server, tool) DO UPDATE SET allowed = EXCLUDED.allowed",
                key_id,
                existing["id"],
            )
            await conn.execute(
                "INSERT INTO mcp_server_creds (key_id, server_name, headers_enc) "
                "SELECT $1, server_name, headers_enc FROM mcp_server_creds WHERE key_id = $2",
                key_id,
                existing["id"],
            )
            # (the OLD key was revoked just above the bind — the revoke has to
            # precede the bind, see the ORDER note at the top of this branch)
    else:
        user = await _create_enroll_user(tenant_id, subject)
        async with db.acquire() as conn, conn.transaction():
            profile = await _sso_profile(conn, tenant_id, groups)
            rpm, tpm = _profile_limits(profile, FOR_ME_RATE_LIMIT_RPM, FOR_ME_RATE_LIMIT_TPM)
            plaintext, key_id = await create_key(
                user["id"],
                f"sso-{subject[:40]}",
                FOR_ME_SCOPES,
                rate_limit_rpm=rpm,
                rate_limit_tpm=tpm,
                conn=conn,
            )
            # Bind to the caller's OWN subject — verified identity, provenance
            # 'sso-create'. JOINS the transaction now (the rotate branch's
            # posture): with tenant default-profile stamping inside the same
            # tx, a best-effort-outside-tx bind could commit a stamped key
            # that is anonymous — binding + stamping must commit or fail as
            # one. (The plaintext is still irreplaceable; a rollback here
            # fails the mint before it exists, which is the honest outcome.)
            try:
                bound = await bind_key_subject(
                    key_id,
                    subject=subject,
                    idp=IDP_OAUTH2_PROXY,
                    bound_via=VIA_SSO_CREATE,
                    tenant_id=tenant_id,
                    display_name=user["name"],
                    groups=groups,
                    conn=conn,
                )
            except asyncpg.UniqueViolationError as exc:
                # CONCURRENT FIRST MINT (audit 2026-11-10 P2-13): two browser
                # tabs raced past the advisory pre-check (it reads OUTSIDE this
                # transaction, so it cannot see the other mint). The partial
                # unique index uq_api_keys_one_live_sso is the serialization
                # point: the loser lands here, its whole transaction rolls back
                # (no orphan key) and it answers the pre-check's own 409 — the
                # SPA's rotate prompt — instead of a 500.
                raise HTTPException(409, _FOR_ME_ONE_KEY_MSG) from exc
            if profile is not None:
                await _bind_user_profile(conn, user["id"], profile, tenant_id)
                try:
                    await _stamp_profile_grants(conn, key_id, profile)
                except ProfilePresetConfigError as exc:
                    # ENR-3 (audit 2026-12-21 P3): generic 503 to the browser
                    # caller; profile name + preset-validation text stay
                    # server-side (logged with the request path + subject).
                    log.error(
                        "keys/for-me mint: tenant default profile unusable "
                        "(path=%s subject=%r): %s",
                        request.url.path,
                        subject,
                        exc,
                    )
                    raise HTTPException(503, _FOR_ME_PROFILE_UNAVAILABLE_MSG) from None
        if bound is None:
            log.warning("keys/for-me: binding failed for subject %r — key issued unbound", subject)
    # A mint or rotate wrote a key row; a rotate also revoked the old key and
    # may have re-scoped the user's profile. Drop this pod's auth + ordering
    # caches so the old plaintext stops authenticating IMMEDIATELY (not after
    # the short TTL) and profile changes are read fresh. Other pods converge
    # within the TTLs.
    invalidate_auth_cache()
    invalidate_profile_order_cache()
    # AUDIT (sso key creation): a verified-identity mint or rotate,
    # attributed to the caller's OWN subject — never an admin action.
    await _enroll_audit(
        request,
        # DISTINCT ACTION (audit 2026-11-10 P3): this used to reuse
        # "enroll.redeem", so a "how many codes were redeemed" report was
        # inflated by every SSO self-mint/rotate. details.via still carries the
        # flow ("sso-create") for the cross-surface view.
        action="enroll.sso_mint",
        resource_type="key",
        resource_id=str(key_id),
        actor_source="proxy-identity",
        actor_subject=subject,
        details={"via": "sso-create", "bound_via": VIA_SSO_CREATE, "rotate": rotate},
    )
    return ForMeKeyCreated(key=plaintext, key_prefix=plaintext[:10], subject=subject, idp=IDP_OAUTH2_PROXY)


# ---------------------------------------------------------------------------
# 2. admin enrollment management
# ---------------------------------------------------------------------------


class EnrollmentCreate(BaseModel):
    label: str = Field(min_length=1, max_length=200)
    tenant_id: uuid.UUID
    profile_id: uuid.UUID | None = None
    # STRICTLY POSITIVE (2026-10-30): required, no unlimited option. 0 used to
    # mean "unlimited", which made the derived team envelope (N x the profile's
    # per-key presets) unbounded as well — the exact hole the envelope exists to
    # close. le: INT column bound, so an oversized value is a 422 and never a
    # NumericValueOutOfRange 500 from the INSERT.
    max_uses: int = Field(gt=0, le=2_147_483_647)
    # le: a huge value overflows timedelta inside the handler (OverflowError ->
    # 500). 100 years is past any deployment's horizon; refuse it at the edge.
    expires_days: int | None = Field(default=None, ge=1, le=36500)
    # --- team budget envelope (team-leader wave) ---
    # The enrollment is a TEAM invite: these set the HARD cap on the whole
    # team's spend per budget_period (None = no cap of that kind), and each
    # teammate key's own allocation draws against it (the /team_leader
    # console enforces the envelope at allocation time). bounds mirror the
    # column limits the way core.budgets.MAX_LIMIT_* does for budget rows —
    # a limit the column cannot hold would 500 the mint (a key-creation
    # site whose contract is 400/422), so the API is the gate.
    budget_tokens: int | None = Field(default=None, gt=0, le=MAX_LIMIT_TOKENS)
    budget_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False, le=MAX_LIMIT_USD)
    # Validated app-side against core.teams.TEAM_PERIODS (a 400, not a
    # 422 — the period set lives in the core module, so a CHECK-less
    # column stays a code-owned vocabulary; see db/schema.py).
    budget_period: str = "month"
    # TRUE (default) = a teammate key may exceed its own allocation while
    # the enrollment envelope still has headroom (the unallocated remainder
    # is a shared overflow pool); FALSE = each key is hard-capped at its
    # own allocation.
    overflow_enabled: bool = True
    # Mint a team leader key in the same breath: its plaintext is returned
    # ONCE in this response (hash-only storage, the enroll-code convention),
    # so the admin hands it to the team lead in the same action that mints
    # the invite.
    with_team_leader: bool = False
    # --- model ACL stamped onto the keys this code mints (2026-11-23) ---
    # 'profile' (default) = the profile's model_order ∩ registered, FROZEN at
    # redeem time (the historical behaviour); 'all' = stamp nothing, so the
    # key's ACL is resolved at request time and later roster changes need no
    # re-stamp; 'explicit' = stamp allowed_models. Validated app-side against
    # MODEL_ACL_MODES (a 400 — code-owned vocabulary, like budget_period).
    model_acl_mode: str = "profile"
    # Only read when model_acl_mode = 'explicit'. Must then be non-empty and
    # name registered models (a 400 otherwise: an unregistered name would be a
    # dead ACL entry, and an empty list is the allow-all the mode exists to
    # avoid making accidental).
    allowed_models: list[str] = Field(default_factory=list)


@admin_router.post("/enrollments", status_code=201)
async def create_enrollment(body: EnrollmentCreate, request: Request, _: AdminDep) -> dict[str, Any]:
    """Mint an enrollment code bound to tenant (+ optional profile).

    The plaintext code is in THIS response only — the row stores its
    SHA-256 hash, so no admin endpoint (and no database leak) can ever
    recover it. Reissue = mint a new code.

    Team envelope (team-leader wave): the budget fields ride the INSERT;
    budget_period is validated app-side against core.teams.TEAM_PERIODS
    (400 — the period set is a code-owned vocabulary, see the model).
    with_team_leader also mints the TEAM LEADER key here and returns its
    plaintext once (team_leader_key) — mint AFTER the insert commits:
    a failed mint can then only leave an enrollment without a leader key
    (the operator rotates one in), never a leader key without an
    enrollment row — the over-provision-on-crash posture rotate_key uses.
    """
    if body.budget_period not in teams.TEAM_PERIODS:
        raise HTTPException(400, f"budget_period must be one of {sorted(teams.TEAM_PERIODS)}")
    # Model ACL mode (2026-11-23): code-owned vocabulary -> 400, the same
    # convention as budget_period. 'explicit' is validated against the REGISTRY
    # HERE rather than at redeem: a code whose ACL no registered model can
    # satisfy is dead config, and discovering that at redeem time burns a use.
    if body.model_acl_mode not in MODEL_ACL_MODES:
        raise HTTPException(400, f"model_acl_mode must be one of {list(MODEL_ACL_MODES)}")
    explicit_acl: list[str] = []
    if body.model_acl_mode == "explicit":
        explicit_acl = [m.strip() for m in body.allowed_models if m and m.strip()]
        if not explicit_acl:
            raise HTTPException(400, "model_acl_mode=explicit needs a non-empty allowed_models list")
        registered_now = set(model_router.models())
        unknown = [m for m in explicit_acl if m not in registered_now]
        if unknown:
            raise HTTPException(400, f"allowed_models not registered: {unknown}")
    if not await _exists("tenants", body.tenant_id):
        raise HTTPException(404, f"tenant {body.tenant_id} not found")
    if body.profile_id is not None and not await _exists("profiles", body.profile_id):
        raise HTTPException(404, f"profile {body.profile_id} not found")
    code = generate_code()
    expires_at = datetime.now(UTC) + timedelta(days=body.expires_days) if body.expires_days else None
    row = await db.fetchrow(
        "INSERT INTO enrollments (code_hash, label, tenant_id, profile_id, max_uses, expires_at, "
        "budget_tokens, budget_usd, budget_period, overflow_enabled, model_acl_mode, allowed_models) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12) "
        "RETURNING id, label, tenant_id, profile_id, max_uses, uses, expires_at, revoked_at, created_at, "
        "model_acl_mode, allowed_models",
        hash_key(code),
        body.label,
        body.tenant_id,
        body.profile_id,
        body.max_uses,
        expires_at,
        body.budget_tokens,
        body.budget_usd,
        body.budget_period,
        body.overflow_enabled,
        body.model_acl_mode,
        # Only 'explicit' stores a list; the other modes must not carry one that
        # a later mode flip could silently re-activate.
        explicit_acl or None,
    )
    assert row is not None
    out = dict(row)
    out["code"] = code
    leader_plaintext: str | None = None
    if body.with_team_leader:
        leader_plaintext, leader_prefix = await teams.mint_leader_key(row["id"])
        out["team_leader_key"] = leader_plaintext
        out["team_leader_key_prefix"] = leader_prefix
    # AUDIT (enroll.code.mint): the CODE/hash never rides the trail — the
    # label + bounds are the metadata a compliance review needs.
    await _enroll_audit(
        request,
        action="enroll.code.mint",
        resource_type="enrollment",
        resource_id=str(row["id"]),
        details={
            "label": body.label,
            "tenant_id": str(body.tenant_id),
            "profile_id": str(body.profile_id) if body.profile_id else None,
            "max_uses": body.max_uses,
            "expires_days": body.expires_days,
            "budget_tokens": body.budget_tokens,
            "budget_usd": body.budget_usd,
            "budget_period": body.budget_period,
            "overflow_enabled": body.overflow_enabled,
            "with_team_leader": body.with_team_leader,
        },
    )
    if leader_plaintext is not None:
        # AUDIT (team.key.create): the leader mint is its own trail row — the
        # plaintext (and its hash) never rides the details, same discipline as
        # every key-minting surface.
        await _enroll_audit(
            request,
            action="team.key.create",
            resource_type="enrollment",
            resource_id=str(row["id"]),
            details={"via": "enrollment-create", "label": body.label},
        )
    return out


@admin_router.get("/enrollments")
async def list_enrollments(_: AdminDep) -> list[dict[str, Any]]:
    """All enrollment codes with usage state. code_hash is deliberately
    absent from the projection — the hash never needs to leave the DB.

    Team-envelope columns (team-leader wave) are ADDITIVE: the console's
    existing JS renders from the keys it already knows; the new keys
    (budget_*, overflow_enabled, team_leader_key_*, key_count,
    spend_tokens, allocated_tokens) only add columns. spend/allocated
    ride the core.teams helpers so the numbers CANNOT drift from what
    the budget gate enforces (visibility that disagrees with the gate is
    worse than none), computed for that enrollment's own period.

    BATCHED (audit 2026-11-10 P2-34): the stats used to cost 2-3 aggregate
    round trips PER ROW, serially — 2N + K statements for a page of N rows.
    The page is now priced by teams.team_totals_bulk (one statement per
    DISTINCT period) plus teams.team_cap_spend_bulk (one statement for every
    cap on the page), so the listing is a constant number of statements. A
    lookup fault still never 500s the console listing: it degrades the PAGE's
    numbers to 0 (logged) — the same fail-soft contract, one blast radius
    wider than the per-row version it replaces.
    """
    rows = await db.fetch(
        "SELECT e.id, e.label, t.name AS tenant_name, p.name AS profile_name, "
        "e.max_uses, e.uses, e.expires_at, e.revoked_at, e.created_at, "
        "e.budget_tokens, e.budget_usd, e.budget_period, e.overflow_enabled, p.defaults_json, "
        "e.model_acl_mode, e.allowed_models, "
        "e.team_leader_key_prefix, e.team_leader_key_created_at, e.team_leader_key_revoked_at, "
        "e.team_leader_key_last_used_at, "
        "(SELECT count(*) FROM api_keys ak WHERE ak.enrollment_id = e.id) AS key_count "
        "FROM enrollments e "
        "JOIN tenants t ON t.id = e.tenant_id "
        "LEFT JOIN profiles p ON p.id = e.profile_id "
        "ORDER BY e.created_at DESC"
    )
    out: list[dict[str, Any]] = []
    # The bulk stats need the DERIVED envelope first (it decides which caps the
    # page has to price), so the row shaping runs before the aggregate calls.
    by_period: dict[str, list[uuid.UUID]] = {}
    caps_by_id: dict[uuid.UUID, tuple[teams.TeamModelCap, ...]] = {}
    for r in rows:
        row = dict(r)
        # The SELECT projects every new column; setdefault keeps the ADDITIVE
        # contract honest even when a row (test fake, mid-migration snapshot)
        # arrives without them — the console can always read these keys.
        row.setdefault("budget_tokens", None)
        row.setdefault("budget_usd", None)
        row.setdefault("budget_period", "month")
        row.setdefault("overflow_enabled", True)
        row.setdefault("model_acl_mode", "profile")
        row.setdefault("allowed_models", None)
        # DERIVED ENVELOPE (2026-10-30): same rule the gate and the team console
        # use — an enrollment with a profile and a mint allowance but no explicit
        # cap reports max_uses x the profile's per-key presets for its period.
        # Without this the admin table said "—" while the team console showed a
        # real, enforced cap.
        # ONE derivation for display and enforcement (2026-10-30 review): the
        # shared helper strips caps of an explicitly-capped dimension, so the
        # table can never advertise a per-model pool the gate does not enforce.
        row["budget_tokens"], row["budget_usd"], derived_dims, caps = teams.apply_derived_envelope(
            row.pop("defaults_json", None),
            row.get("max_uses"),
            row.get("budget_period") or "month",
            row.get("budget_tokens"),
            row.get("budget_usd"),
        )
        row["budget_derived"] = bool(derived_dims)
        row.setdefault("team_leader_key_prefix", "")
        row.setdefault("team_leader_key_created_at", None)
        row.setdefault("team_leader_key_revoked_at", None)
        row.setdefault("team_leader_key_last_used_at", None)
        row.setdefault("key_count", 0)
        by_period.setdefault(row.get("budget_period") or "month", []).append(row["id"])
        if caps:
            caps_by_id[row["id"]] = caps
        out.append(row)
    try:
        totals = await teams.team_totals_bulk(by_period)
    except Exception:
        log.warning("enrollments listing: spend/allocated lookup failed — reporting 0 for the page", exc_info=True)
        totals = {}
    try:
        cap_spends_by_id = await teams.team_cap_spend_bulk(
            {eid: [(c.model, c.period) for c in caps] for eid, caps in caps_by_id.items()}
        )
    except Exception:
        log.warning("enrollments listing: per-cap spend lookup failed — reporting 0", exc_info=True)
        cap_spends_by_id = {}
    for row in out:
        spent_tokens, _spent_usd, alloc_tokens, _alloc_usd = totals.get(row["id"], (0, 0.0, 0, 0.0))
        row["spend_tokens"] = int(spent_tokens)
        row["allocated_tokens"] = int(alloc_tokens)
        # The PER-MODEL caps of a derived envelope (2026-10-30): the console
        # renders one line per limit instead of one opaque pooled number, so
        # "budget 48M / allocated 24M" stops reading as nonsense. Empty for
        # an explicit envelope (the pooled budget_* fields are the truth).
        row_caps = caps_by_id.get(row["id"])
        if row_caps:
            # PER-CAP SPEND (2026-10-30 review): the admin cell shows one line
            # per pool, so each line must carry the number that pool has
            # consumed — otherwise the team-wide Spent column sits beside
            # per-model caps and reads as if it were one pool's spend. ONE
            # statement priced every cap on the page (audit P2-34).
            cap_spends = cap_spends_by_id.get(row["id"], {})
            row["budget_caps"] = [
                {
                    "model": c.model,
                    "period": c.period,
                    "limit_tokens": c.limit_tokens,
                    "limit_usd": c.limit_usd,
                    "spent_tokens": int(cap_spends.get((c.model, c.period), (0, 0.0))[0]),
                    "spent_usd": float(cap_spends.get((c.model, c.period), (0, 0.0))[1]),
                }
                for c in row_caps
            ]
        else:
            row["budget_caps"] = []
    return out


@admin_router.post("/enrollments/{enrollment_id}/revoke")
async def revoke_enrollment(enrollment_id: uuid.UUID, request: Request, _: AdminDep) -> dict[str, Any]:
    """Kill a code. Idempotent: an already-revoked code reports revoked
    again (the UPDATE simply matches nothing)."""
    if not await _exists("enrollments", enrollment_id):
        raise HTTPException(404, f"enrollment {enrollment_id} not found")
    await db.execute(
        "UPDATE enrollments SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL",
        enrollment_id,
    )
    await _enroll_audit(
        request,
        action="enroll.code.revoke",
        resource_type="enrollment",
        resource_id=str(enrollment_id),
    )
    return {"revoked": True}


@admin_router.delete("/enrollments/{enrollment_id}")
async def delete_enrollment(enrollment_id: uuid.UUID, request: Request, _: AdminDep) -> dict[str, Any]:
    """Forget a REVOKED enrollment row — the cleanup half of revoke.

    Deletion is restricted to already-revoked codes on purpose: revoke is the
    soft off switch every other surface understands (redemption dies, minted
    keys keep working), while DELETE removes the row entirely — its top-up
    requests cascade away, and minted keys keep working but lose the team
    grouping (api_keys.enrollment_id is ON DELETE SET NULL), so the team
    envelope stops applying to them. An ACTIVE code is a 409, never a silent
    delete.
    """
    row = await db.fetchrow("SELECT label, revoked_at FROM enrollments WHERE id = $1", enrollment_id)
    if row is None:
        raise HTTPException(404, f"enrollment {enrollment_id} not found")
    if row["revoked_at"] is None:
        raise HTTPException(
            409,
            "enrollment is not revoked — revoke it first (delete is for revoked rows only)",
        )
    # The key count is audit context, not a blocker: the FK hands those keys
    # enrollment_id = NULL and they keep working on their own per-key budgets.
    keys_left = await db.fetchval("SELECT count(*) FROM api_keys WHERE enrollment_id = $1", enrollment_id)
    await db.execute("DELETE FROM enrollments WHERE id = $1", enrollment_id)
    # The deleted row's cached ENVELOPE (and the cached negatives of the keys
    # it just un-grouped) must not keep refusing against a deleted cap for up
    # to the 30s TTL — the same immediate-visibility rule the PATCH path
    # follows (core.teams.invalidate drops that team's entries AND every
    # cached negative).
    teams.invalidate(enrollment_id)
    await _enroll_audit(
        request,
        action="enroll.delete",
        resource_type="enrollment",
        resource_id=str(enrollment_id),
        details={"label": row["label"], "keys_ungrouped": int(keys_left or 0)},
    )
    return {"deleted": True, "keys_ungrouped": int(keys_left or 0)}


class EnrollmentPatch(BaseModel):
    """Partial enrollment update — all fields optional; only provided ones change.

    The team envelope is EDITABLE after mint (the operator tightens or
    widens a team's cap without re-issuing codes). budget_period None
    (omitted) = untouched; an EXPLICIT value replaces it and is validated
    against core.teams.TEAM_PERIODS exactly like the create path. budgets
    carry the same column bounds the create model enforces (a limit the
    column cannot hold would 500 the UPDATE — a key-creation-site
    contract of 400/422). expires_at / budget_tokens / budget_usd explicit
    null CLEARS; omitted = untouched (model_fields_set, the admin KeyPatch
    convention — audit 2026-11-10 P2-24: only expires_at used to have the
    clear path, so a team cap could never be removed without deleting the
    whole enrollment).
    """

    # None = untouched; a value must be positive (0 is refused — see the create
    # model). This is also the repair path for a legacy max_uses=0 row.
    max_uses: int | None = Field(default=None, gt=0, le=2_147_483_647)
    expires_at: datetime | None = None
    budget_tokens: int | None = Field(default=None, gt=0, le=MAX_LIMIT_TOKENS)
    budget_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False, le=MAX_LIMIT_USD)
    budget_period: str | None = None
    overflow_enabled: bool | None = None
    # Model ACL mode (2026-11-23): an EXISTING enrollment can stop freezing its
    # keys' ACL ('all'), or stamp its own list ('explicit'). Omitted = untouched.
    model_acl_mode: str | None = None
    allowed_models: list[str] | None = None


@admin_router.patch("/enrollments/{enrollment_id}")
async def patch_enrollment(
    enrollment_id: uuid.UUID, body: EnrollmentPatch, request: Request, _: AdminDep
) -> dict[str, Any]:
    """Edit an enrollment's budget envelope / overflow switch / bounds.

    Scoped by id: an unknown enrollment is a 404 (no oracle distinction).
    core.teams.invalidate() runs after the write — the envelope change
    must be visible to the budget gate immediately, not up to a cache
    TTL later.
    """
    if not await _exists("enrollments", enrollment_id):
        raise HTTPException(404, f"enrollment {enrollment_id} not found")
    if body.budget_period is not None and body.budget_period not in teams.TEAM_PERIODS:
        raise HTTPException(400, f"budget_period must be one of {sorted(teams.TEAM_PERIODS)}")
    sets: list[str] = []
    args: list[Any] = []
    for col in ("max_uses", "budget_period", "overflow_enabled", "model_acl_mode"):
        val = getattr(body, col)
        if val is not None:
            args.append(val)
            sets.append(f"{col} = ${len(args)}")
    # EXPLICIT-NULL CLEAR (audit 2026-11-10 P2-24): these columns are
    # NULLABLE and "omitted" must keep meaning "untouched" — so the clear is
    # keyed on model_fields_set, never on the value. expires_at always had
    # this path; budget_tokens/budget_usd did not, so a team cap could never be
    # REMOVED through the API (the only alternative was deleting the whole
    # enrollment, which un-groups its keys).
    for col in ("expires_at", "budget_tokens", "budget_usd"):
        if col in body.model_fields_set:
            args.append(getattr(body, col))
            sets.append(f"{col} = ${len(args)}")
    # --- model ACL (2026-11-23) ---
    # allowed_models has a reader ONLY while the mode is 'explicit', so it is
    # written together with that mode and CLEARED when the mode moves away —
    # otherwise a stale list would come back to life on a later flip back to
    # 'explicit'. Flipping to 'explicit' without a list is a 400: the mode would
    # otherwise be a no-op that looks configured.
    if body.model_acl_mode is not None and body.model_acl_mode not in MODEL_ACL_MODES:
        raise HTTPException(400, f"model_acl_mode must be one of {list(MODEL_ACL_MODES)}")
    mode_after = body.model_acl_mode
    if mode_after is None and body.allowed_models is not None:
        mode_after = await db.fetchval("SELECT model_acl_mode FROM enrollments WHERE id = $1", enrollment_id)
    if mode_after == "explicit":
        cleaned: list[str] | None = None
        if body.allowed_models is not None:
            cleaned = [m.strip() for m in body.allowed_models if m and m.strip()]
            if not cleaned:
                raise HTTPException(400, "allowed_models must be a non-empty list when provided")
            registered_now = set(model_router.models())
            unknown = [m for m in cleaned if m not in registered_now]
            if unknown:
                raise HTTPException(400, f"allowed_models not registered: {unknown}")
        elif body.model_acl_mode == "explicit":
            raise HTTPException(400, "model_acl_mode=explicit needs a non-empty allowed_models list")
        if cleaned is not None:
            args.append(cleaned)
            sets.append(f"allowed_models = ${len(args)}")
    elif body.model_acl_mode is not None or body.allowed_models is not None:
        sets.append("allowed_models = NULL")
    if not sets:
        raise HTTPException(400, "no editable fields provided")
    # column names above are a fixed tuple, never user input
    row = await db.fetchrow(
        f"UPDATE enrollments SET {', '.join(sets)} WHERE id = ${len(args) + 1} "
        "RETURNING id, label, max_uses, expires_at, budget_tokens, budget_usd, budget_period, "
        "overflow_enabled, model_acl_mode, allowed_models",
        *args,
        enrollment_id,
    )
    assert row is not None
    # the envelope feeds the budget gate through teams.enrollment_for_key's
    # cache — a stale entry would enforce the OLD cap for up to a TTL
    teams.invalidate(enrollment_id)
    await _enroll_audit(
        request,
        action="enroll.envelope.patch",
        resource_type="enrollment",
        resource_id=str(enrollment_id),
        details={field: getattr(body, field) for field in sorted(body.model_fields_set)},
    )
    return dict(row)


@admin_router.post("/enrollments/{enrollment_id}/team-leader/rotate", status_code=201)
async def rotate_team_leader(enrollment_id: uuid.UUID, request: Request, _: AdminDep) -> dict[str, Any]:
    """Mint a NEW team leader key for the enrollment, replacing the old one.

    core.teams.mint_leader_key overwrites the hash/prefix and clears the
    revoked stamp, so the previous leader key stops authenticating the
    moment this commits (authenticate_leader reads the single hash
    column). The plaintext is in THIS response only — shown once, the
    enroll-code convention. Unknown enrollment: 404 (mint_leader_key's
    LookupError translated).
    """
    if not await _exists("enrollments", enrollment_id):
        raise HTTPException(404, f"enrollment {enrollment_id} not found")
    plaintext, prefix = await teams.mint_leader_key(enrollment_id)
    await _enroll_audit(
        request,
        action="team.key.rotate",
        resource_type="enrollment",
        resource_id=str(enrollment_id),
    )
    return {"team_leader_key": plaintext, "team_leader_key_prefix": prefix}


@admin_router.post("/enrollments/{enrollment_id}/team-leader/revoke")
async def revoke_team_leader(enrollment_id: uuid.UUID, request: Request, _: AdminDep) -> dict[str, Any]:
    """Kill the enrollment's team leader key. Idempotent: an enrollment
    without a live leader key still reports revoked (the core helper's
    UPDATE simply matches nothing)."""
    if not await _exists("enrollments", enrollment_id):
        raise HTTPException(404, f"enrollment {enrollment_id} not found")
    await teams.revoke_leader_key(enrollment_id)
    await _enroll_audit(
        request,
        action="team.key.revoke",
        resource_type="enrollment",
        resource_id=str(enrollment_id),
    )
    return {"revoked": True}


# ---------------------------------------------------------------------------
# 3. per-key MCP credential overrides (admin management)
# ---------------------------------------------------------------------------


class McpCredsUpsert(BaseModel):
    server: str = Field(min_length=1, max_length=200)
    headers: dict[str, str]


def _validate_creds_headers(headers: dict[str, str]) -> dict[str, str]:
    """Bound + normalize the override headers before they become upstream
    request headers: RFC token-ish names (^[A-Za-z0-9-]+$), <=16 headers,
    values <=512 chars of PRINTABLE ASCII + TAB (the charset bound is as
    load-bearing as the length one — see CRED_VALUE_RE). Empty set is
    refused — clearing goes through DELETE, so an empty PUT is always a
    mistake, not a semantic.

    RESERVED NAMES: the gateway's attribution stamps (identity.py) —
    ``X-MCP-Caller`` on every keyed upstream call, plus
    ``X-MCP-Caller-Subject`` / ``X-MCP-Caller-Class`` whenever a real
    subject resolved (the SQLhandler relay-attribution companions). All
    three are set AFTER the last-wins override merge, so a stored value
    would be dead weight at best; accepting one would also advertise a
    spoofing surface the merge order no longer has (an unbound key must not
    inherit a subject a tenant once stored). Tenants get a 400 naming the
    reservation (the verified vector from review §1.4: the names are valid
    per the token-ish grammar and a last-wins merge would otherwise let
    them through)."""
    if not headers:
        raise HTTPException(400, "headers must not be empty (use DELETE to clear stored credentials)")
    if len(headers) > MAX_CRED_HEADERS:
        raise HTTPException(400, f"too many headers: {len(headers)} exceeds the maximum of {MAX_CRED_HEADERS}")
    reserved_lower = {reserved.lower() for reserved in RESERVED_HEADER_NAMES}
    clean: dict[str, str] = {}
    for name, value in headers.items():
        if not HEADER_NAME_RE.fullmatch(name):
            raise HTTPException(400, f"invalid header name {name!r}: must match {HEADER_NAME_RE.pattern}")
        if name.lower() in reserved_lower:
            raise HTTPException(
                400,
                f"header name {name} is reserved: the gateway stamps it "
                "(attribution-never-authorization) and tenant overrides cannot supply it",
            )
        if len(value) > MAX_CRED_VALUE_LEN:
            raise HTTPException(400, f"header {name!r} value exceeds {MAX_CRED_VALUE_LEN} characters")
        # CHARSET BOUND (audit 2026-11-10 P2-3, the WRITE side): the length
        # check above was the only value bound, and the comment at the top of
        # this module claimed "both names and values are bounded" — a stored
        # value could carry CR/LF (header injection at the upstream call) or
        # non-ASCII (not a legal field value). Refuse it here, at the write,
        # where the operator gets a 400 instead of a request-time 500.
        if not CRED_VALUE_RE.fullmatch(value):
            raise HTTPException(
                400,
                f"header {name!r} value must be printable ASCII (TAB allowed): "
                "control characters and non-ASCII are not legal in a header field value",
            )
        clean[name] = value
    return clean


@admin_router.put("/keys/{key_id}/mcp-creds")
async def put_mcp_creds(key_id: uuid.UUID, body: McpCredsUpsert, request: Request, _: AdminDep) -> dict[str, Any]:
    """Set (or replace) one key's header overrides for one MCP server.

    Stored Fernet-encrypted JSON (fail 503 when the master key is
    unconfigured — identical posture to endpoint-credential writes).
    Upsert on (key_id, server_name). Values are NEVER returned by any
    endpoint; only the header NAMES echo back.
    """
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    if not await db.fetchval("SELECT 1 FROM mcp_servers WHERE name = $1", body.server):
        raise HTTPException(404, f"MCP server {body.server!r} not found")
    clean = _validate_creds_headers(body.headers)
    if not secretbox.enabled():
        raise HTTPException(
            503,
            "credential storage disabled: PCAI_LLM_SECRETS_MASTER_KEY is not set",
        )
    headers_enc = secretbox.encrypt(json.dumps(clean))
    await db.execute(
        "INSERT INTO mcp_server_creds (key_id, server_name, headers_enc) VALUES ($1, $2, $3) "
        "ON CONFLICT (key_id, server_name) DO UPDATE SET headers_enc = $3, updated_at = now()",
        key_id,
        body.server,
        headers_enc,
    )
    # AUDIT (mcp.creds.set): THE redaction case. The credential VALUES
    # (X-Dataset-Password et al.) are Fernet-encrypted into
    # mcp_server_creds; the trail records ONLY the header NAMES + count —
    # details_redact (applied at the single writer) would redact them, but
    # the payload here never contains values in the first place (defense
    # in depth: the redaction is the safety net, not the plan).
    await _enroll_audit(
        request,
        action="mcp.creds.set",
        resource_type="key",
        resource_id=str(key_id),
        details={"server": body.server, "header_names": sorted(clean), "header_count": len(clean)},
    )
    return {"key_id": str(key_id), "server": body.server, "header_names": sorted(clean)}


@admin_router.get("/keys/{key_id}/mcp-creds")
async def list_mcp_creds(key_id: uuid.UUID, _: AdminDep) -> list[dict[str, Any]]:
    """Which servers this key carries overrides for, and which header NAMES
    — never the values (write-only credentials, same discipline as the
    panel's endpoint tokens). Undecryptable rows (rotated master key) list
    with empty names rather than failing the listing."""
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    rows = await db.fetch(
        "SELECT server_name, headers_enc FROM mcp_server_creds WHERE key_id = $1 ORDER BY server_name",
        key_id,
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        names: list[str] = []
        raw = secretbox.decrypt(r["headers_enc"])
        if raw:
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                names = sorted(str(k) for k in parsed)
        out.append({"server": r["server_name"], "header_names": names})
    return out


@admin_router.delete("/keys/{key_id}/mcp-creds/{server}")
async def delete_mcp_creds(key_id: uuid.UUID, server: str, request: Request, _: AdminDep) -> dict[str, Any]:
    """Clear one key's overrides for one server."""
    if not await _exists("api_keys", key_id):
        raise HTTPException(404, f"key {key_id} not found")
    tag = await db.execute(
        "DELETE FROM mcp_server_creds WHERE key_id = $1 AND server_name = $2",
        key_id,
        server,
    )
    if tag == "DELETE 0":
        raise HTTPException(404, f"no stored MCP credentials for server {server!r} on key {key_id}")
    await _enroll_audit(
        request,
        action="mcp.creds.delete",
        resource_type="key",
        resource_id=str(key_id),
        details={"server": server},
    )
    return {"deleted": True, "server": server}
