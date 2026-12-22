"""Virtual API key management.

Keys are random 32-byte urlsafe tokens, stored only as SHA-256 hashes.
Plaintext is returned exactly once at creation. Rotation = create new key,
migrate, revoke old (fleet convention, same as the applygate api-keys
Secret rotation story).
"""

from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from ..config import settings
from ..db import db

KEY_BYTES = 32


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


@dataclass
class KeyRecord:
    id: uuid.UUID
    user_id: uuid.UUID
    name: str
    key_prefix: str
    scopes: list[str]
    allowed_models: list[str]
    rate_limit_rpm: int
    rate_limit_tpm: int
    max_concurrent: int  # 0 = unlimited (backpressure cap, NOT a fallback)
    expires_at: datetime | None
    # TRUE = tool relay engages WITHOUT the client header (per-key default;
    # the X-PCAI-Execute-Tools header still overrides per request)
    relay_default: bool = False
    # TRUE = the in-stream {"pcai": …} SSE telemetry events are emitted on
    # this key's relayed streams (RFC-PER-KEY-STREAM-EVENTS). TRUE keeps
    # today's bytes (console/DSH parse these events); a key flipped OFF gets
    # a byte-clean OpenAI-spec stream — strict validating clients (opencode,
    # clearwing) abort on the non-spec lines. The X-PCAI-Stream-Events
    # header (0|1) still overrides per request, like relay_default's.
    stream_pcai_events: bool = True
    # Per-profile off-peak billing fraction (NULL = gateway default). Read
    # via the profile JOIN at authenticate time so every request bills by
    # the CURRENT profile setting — console edits are live immediately.
    offpeak_fraction: float | None = None
    # MCP-surface admin opt-in (P0-3 hardening, 2026-10-26): DEFAULT FALSE is
    # the control. admin-tool verbs (sqlhandler admin_*) are refused for any
    # key whose record carries False — and a row that predates the column or
    # a test fake that omits the field reads as False (getattr/get-safe), so
    # no un-flagged key can ever authenticate into admin capability.
    mcp_admin: bool = False
    # Per-profile tool-relay BUDGET, in fractional UNITS (2026-11-03). Read
    # via the SAME profile JOIN as offpeak_fraction, so a console edit is live
    # on the next request without a restart. None = the profile declares none
    # => INHERIT settings.tool_relay_max_iterations (read as a unit budget);
    # the relay applies that fallback, not this mapper, so the record stays a
    # faithful projection of the row.
    tool_relay_budget: int | None = None
    # The rotation-stable KEY GROUP (2026-11-03): every rotate copies the old
    # key's group onto the new row, so a credential chain A -> B -> C is ONE
    # group. Saved conversations are scoped by it (rotation must not orphan a
    # user's transcripts), NOT by user_id — independent keys of one user get
    # their own group, so this never widens visibility across them.
    # None only for a fake/legacy row that predates the column; the mapper
    # falls back to the key's own id, which is the correct "group of one".
    key_group: uuid.UUID | None = None


def generate_key() -> tuple[str, str]:
    """Return (plaintext, sha256-hash). The plaintext is never stored."""
    plaintext = "hllm-" + secrets.token_urlsafe(KEY_BYTES)
    return plaintext, hash_key(plaintext)


def key_record_from_row(row: Any) -> KeyRecord | None:
    """THE one row→record mapper, with the fail-closed gate INSIDE it.

    Every door that turns an api_keys row into an authorization anchor goes
    through here — authenticate() (the bearer-key door), load_key_record()
    (the by-id/scheduled-distill door) and identity.find_shadow_key() (the
    JWT/SSO token door). Returns None for a row that must not authorize:
    missing, revoked, or EXPIRED.

    WHY one mapper (audit C2, 2026-10-29): the shadow-key lookup used to have
    its own copy of this mapping that copied expires_at into the record and
    never compared it, so an expired token-shadow key kept authorizing through
    the token rung while core.keys refused the very same row. Expiry was
    enforced on one door and not the other; two mappers are two places for
    that check to be forgotten.

    Optional columns are read with .get (asyncpg Records AND the tests' dict
    fakes both implement it): a SELECT or a fake row missing mcp_admin /
    expires_at degrades to the CONTROL DEFAULT (False / no expiry), never to a
    KeyError.
    """
    if row is None:
        return None
    if row.get("revoked_at") is not None:
        return None
    expires_at = row.get("expires_at")
    if expires_at is not None and expires_at <= datetime.now(UTC):
        return None
    return KeyRecord(
        id=row["id"],
        user_id=row["user_id"],
        name=row["name"],
        key_prefix=row["key_prefix"],
        scopes=list(row["scopes"]),
        allowed_models=list(row["allowed_models"]),
        rate_limit_rpm=row["rate_limit_rpm"],
        rate_limit_tpm=row["rate_limit_tpm"],
        max_concurrent=row["max_concurrent"],
        expires_at=expires_at,
        relay_default=bool(row["relay_default"]),
        stream_pcai_events=bool(row["stream_pcai_events"]),
        offpeak_fraction=row["offpeak_fraction"],
        # row.get (not row[...]): asyncpg Records AND the tests' dict fakes
        # both implement .get — a SELECT or a fake row missing the column
        # degrades to False (the control default), never to a KeyError.
        mcp_admin=bool(row.get("mcp_admin", False)),
        # Same idiom (the mcp_admin comment above): a fake/legacy row that
        # does not carry the column degrades to None = "inherit the site
        # default", which is the pre-feature behaviour, never a KeyError.
        tool_relay_budget=row.get("tool_relay_budget"),
        # Same .get idiom: a pre-column row/fake reads as "its own group",
        # which keeps conversation scoping correct (the id is always a valid
        # group of one) and never raises.
        key_group=row.get("key_group") or row["id"],
    )


async def create_key(
    user_id: uuid.UUID,
    name: str,
    scopes: list[str],
    allowed_models: list[str] | None = None,
    rate_limit_rpm: int = 60,
    rate_limit_tpm: int = 100_000,
    expires_at: datetime | None = None,
    relay_default: bool = False,
    # DEFAULT-FLIP (RFC-PER-KEY-STREAM-EVENTS consumer inventory, 2026-09-24):
    # new keys are spec-clean by default (unknown OpenAI-compatible clients
    # never see the non-spec {"pcai": …} lines). The inventory's two
    # event-PARSING consumers opt in explicitly: the console's create form
    # posts stream_pcai_events=true, and enrollment (the DSH key path)
    # passes True below. Existing keys keep their stored value.
    stream_pcai_events: bool = False,
    *,
    # Transactional variant (audit fix, enroll-redeem): pass an ACQUIRED
    # connection to join the caller's transaction — the redeem flow needs
    # code-consumption + user + key + preset seeding to commit or roll back
    # AS ONE, so a post-increment crash can never burn a single-use code
    # (finding 8). conn=None (default) = module-pool write, today's behavior.
    conn: Any | None = None,
    # Spend lineage (budget-carry across rotation, 2026-10-09): the rotate
    # paths pass the OLD key's spend_ancestors || [old_id] so the fresh key's
    # budget gates sum the whole lineage's in-window ledger spend — rotation
    # must never reset a period budget (the SSO rotation budget-reset bypass).
    # Default [] = a fresh mint (spend starts at zero, which is correct).
    spend_ancestors: list[uuid.UUID] | None = None,
    # Team membership (team leader tier): the enrollment this key was minted
    # from. It groups the key under that enrollment's budget ENVELOPE
    # (core.budgets.check_budgets) and under its team console's scope. Default
    # None = a key outside any team, i.e. every pre-feature row and every
    # admin/CLI mint — nothing about those changes. Keyword-only like every
    # other post-hoc column so no positional CALL SITE moves, and appended
    # LAST in the INSERT so every existing parameter keeps its index (only a
    # trailing slot is added — an assertion that counts from the END of the
    # arg tuple must account for it).
    enrollment_id: uuid.UUID | None = None,
    # Rotation-stable KEY GROUP (2026-11-03): the rotate paths pass the OLD
    # key's key_group so conversations survive the rotation. None = a
    # brand-new credential gets a fresh group of its own (generated HERE, not
    # by the column default: an explicit NULL in VALUES would override that
    # default, and a COALESCE() expression inside VALUES trips the release
    # gate's arity check — scripts/check_sql_schema.py splits VALUES on
    # commas, so a nested call counts as two expressions. The DB default
    # still covers any direct SQL insert.)
    key_group: uuid.UUID | None = None,
) -> tuple[str, uuid.UUID]:
    plaintext, key_hash = generate_key()
    row = await (conn if conn is not None else db).fetchrow(
        """
        INSERT INTO api_keys
            (user_id, name, key_hash, key_prefix, scopes, allowed_models,
             rate_limit_rpm, rate_limit_tpm, expires_at, relay_default,
             stream_pcai_events, spend_ancestors, enrollment_id, key_group)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
        RETURNING id
        """,
        user_id,
        name,
        key_hash,
        plaintext[:10],
        scopes,
        allowed_models or [],
        rate_limit_rpm,
        rate_limit_tpm,
        expires_at,
        relay_default,
        stream_pcai_events,
        spend_ancestors or [],
        enrollment_id,
        # Always a concrete uuid: a fresh mint starts its own group, a rotate
        # inherits the old key's. (See the parameter comment for why this is
        # generated here rather than left to the column default.)
        key_group or uuid.uuid4(),
    )
    assert row is not None  # INSERT ... RETURNING always yields a row
    return plaintext, row["id"]


# --- short-TTL auth cache (perf round 2, 2026-12-20) ----------------------
# authenticate() runs the api_keys JOIN on every data-plane request (REST and
# /mcp), BEFORE the handler — inside client TTFT. Cache SUCCESSFUL lookups for
# a few seconds:
# sha256(plaintext) -> (monotonic expiry, KeyRecord).
# The cache key is the sha256 the DB lookup already uses; the PLAINTEXT is
# never stored in the cache (or anywhere else in this module).
# `_auth_cache_db` remembers WHICH db handle produced each entry, compared by
# IDENTITY (the core.model_fallbacks pattern): tests swap `keys.db` for a fake,
# and a cache keyed on the hash alone would serve one handle's record for
# another's read. In production `db` is the process-wide Database singleton.
_auth_cache: dict[str, tuple[float, KeyRecord]] = {}
_auth_cache_db: dict[str, object] = {}
# Invalidation generation: bumped by invalidate_auth_cache so an in-flight
# authenticate() that read its row BEFORE a revoke/patch cannot store the
# stale record afterward and serve it for a full TTL.
_auth_cache_gen = 0
# Bound on distinct cached hashes (successful auths only — failures are NEVER
# cached, so an unknown-key probe cannot grow the dict). The cap + prune only
# stops a long-lived process from accumulating entries for rotated/revoked
# keys that are never presented again.
_AUTH_CACHE_MAX = 4096


def _prune_auth_cache(now: float) -> None:
    for stale in [h for h, (expiry, _) in _auth_cache.items() if expiry <= now]:
        _auth_cache.pop(stale, None)
        _auth_cache_db.pop(stale, None)


def _copy_record(rec: KeyRecord) -> KeyRecord:
    """A caller-owned copy of a cached record.

    ``scopes`` / ``allowed_models`` are lists: returning the SAME KeyRecord to
    every request would let one handler mutate the next request's authorization
    anchor. The copy keeps the cache's private record untouched.
    """
    return replace(rec, scopes=list(rec.scopes), allowed_models=list(rec.allowed_models))


def invalidate_auth_cache() -> None:
    """Drop every cached bearer-key record for THIS process.

    Clear-all by design: admin write endpoints know the key ID, not the
    plaintext, and any key write (revoke/patch/rotate/apply-profile) can change
    the cached row's scopes/limits/expiry. REPLICA BEHAVIOR: the cache is
    per-process, so the admin write that calls this only invalidates the pod
    that served it — other pods keep their cached record until its TTL
    (``settings.auth_cache_ttl_s``, default 2 s) expires; that short TTL is the
    convergence bound, so a revocation reaches every pod within it.
    """
    global _auth_cache_gen
    _auth_cache_gen += 1
    _auth_cache.clear()
    _auth_cache_db.clear()


async def authenticate(plaintext: str) -> KeyRecord | None:
    """Resolve a bearer key to its record, enforcing revocation/expiry.

    Returns None for unknown/revoked/expired keys — callers MUST treat that
    as 401 (fail closed; the AgentBuilder audit lesson: never default-open).

    Served from a short-TTL per-process cache of SUCCESSFUL lookups when fresh
    (``settings.auth_cache_ttl_s``, default 2.0 s; 0 = cache disabled, one
    SELECT per call). FAILURES ARE NEVER CACHED (unknown/revoked/expired keys
    are re-read from the DB every time, and an unknown-key probe cannot grow
    the cache). On a cache hit the record's ``expires_at`` is re-checked
    against NOW: an expired key is dropped from the cache and treated as
    unauthenticated (never served past its expiry), and a cached entry's TTL
    is never extended past ``expires_at``. A DB fault propagates and is never
    cached.
    """
    key_hash = hash_key(plaintext)
    ttl = float(settings.auth_cache_ttl_s)
    handle = db
    now = time.monotonic()
    gen = _auth_cache_gen
    if ttl > 0:
        entry = _auth_cache.get(key_hash)
        if entry is not None and entry[0] > now:
            # An entry written by authenticate carries its db handle; one
            # seeded directly (no _auth_cache_db marker) is trusted as-is.
            cached_handle = _auth_cache_db.get(key_hash)
            if cached_handle is None or cached_handle is handle:
                cached_rec = entry[1]
                # NEVER serve an expired key from cache: re-check expiry on
                # EVERY hit (the row's expires_at could have passed since the
                # record was cached, and an admin PATCH moving it earlier may
                # only have invalidated another pod).
                if cached_rec.expires_at is not None and cached_rec.expires_at <= datetime.now(UTC):
                    _auth_cache.pop(key_hash, None)
                    _auth_cache_db.pop(key_hash, None)
                    return None
                return _copy_record(cached_rec)
    row = await handle.fetchrow(
        """
        SELECT k.id, k.user_id, k.name, k.key_prefix, k.scopes, k.allowed_models,
               k.rate_limit_rpm, k.rate_limit_tpm, k.max_concurrent,
               k.expires_at, k.revoked_at, k.relay_default, k.stream_pcai_events,
               k.mcp_admin, k.key_group, p.offpeak_fraction, p.tool_relay_budget
        FROM api_keys k
        JOIN users u ON u.id = k.user_id
        LEFT JOIN profiles p ON p.id = u.profile_id
        WHERE k.key_hash = $1
        """,
        key_hash,
    )
    # Revocation + expiry are enforced INSIDE the shared mapper (audit C2).
    rec = key_record_from_row(row)
    if rec is None:
        # Failures (unknown / revoked / expired) are NEVER cached.
        return None
    if ttl > 0:
        now_utc = datetime.now(UTC)
        if rec.expires_at is not None and rec.expires_at <= now_utc:
            # Expired between the mapper's check and here: fail closed, do not
            # cache.
            return None
        if gen == _auth_cache_gen:
            store_now = time.monotonic()
            expiry = store_now + ttl
            if rec.expires_at is not None:
                # Never extend past expires_at.
                expiry = min(expiry, store_now + (rec.expires_at - now_utc).total_seconds())
            if len(_auth_cache) >= _AUTH_CACHE_MAX:
                _prune_auth_cache(store_now)
                # HARD-CAP ENFORCEMENT (audit 2026-12-21 P3): the prune above
                # only drops EXPIRED entries, so a burst of fresh DISTINCT keys
                # would otherwise grow the cache past _AUTH_CACHE_MAX. Evict
                # the oldest-inserted survivor until the cap holds. FIFO by
                # insertion, deliberately NOT 'earliest expiry': entries share
                # the TTL but an entry near its expires_at can expire sooner
                # than an older insertion (CV2 P3-9 — the hard bound still holds
                # either way; a near-expiry survivor is rare and harmless). The
                # TTL, the generation counter and the failures-never-cached rule
                # are untouched.
                while len(_auth_cache) >= _AUTH_CACHE_MAX:
                    _oldest = next(iter(_auth_cache))
                    _auth_cache.pop(_oldest, None)
                    _auth_cache_db.pop(_oldest, None)
            _auth_cache[key_hash] = (expiry, _copy_record(rec))
            _auth_cache_db[key_hash] = handle
    return rec


async def load_key_record(key_id: uuid.UUID) -> KeyRecord | None:
    """Resolve a key BY ID to its record (the scheduled-distill path: a sweep
    row is a key id, not a bearer token). Same SELECT shape and the SAME
    fail-closed contract as authenticate - revoked/expired keys are None,
    never a record (a revoked key's conversation must not mint spend).

    COLUMN PARITY IS LOAD-BEARING (2026-11-03 cross-validation): this SELECT
    feeds the SAME key_record_from_row as authenticate, and the mapper's
    fallbacks are SILENT. Omitting k.key_group made every scheduled distill
    read the key's OWN id as its group — so a conversation written after a
    rotation (row key_group = the chain root) was looked up under the new id,
    missed, and its marker dropped as "gone/purged" on every sweep. Omitting
    k.mcp_admin would silently demote the record to the fail-closed default.
    Any column the mapper reads MUST be named here; tests with fakes that
    pre-populate the column cannot catch the omission."""
    row = await db.fetchrow(
        """
        SELECT k.id, k.user_id, k.name, k.key_prefix, k.scopes, k.allowed_models,
               k.rate_limit_rpm, k.rate_limit_tpm, k.max_concurrent,
               k.expires_at, k.revoked_at, k.relay_default, k.stream_pcai_events,
               k.mcp_admin, k.key_group, p.offpeak_fraction, p.tool_relay_budget
        FROM api_keys k
        JOIN users u ON u.id = k.user_id
        LEFT JOIN profiles p ON p.id = u.profile_id
        WHERE k.id = $1
        """,
        key_id,
    )
    # Same mapper, same gate (audit C2): revoked/expired rows are None here too.
    return key_record_from_row(row)


async def revoke_key(key_id: uuid.UUID) -> bool:
    tag = await db.execute(
        "UPDATE api_keys SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL",
        key_id,
    )
    # Any revoke door (admin DELETE, team-leader DELETE, self-service revoke)
    # must not leave the local auth cache serving the just-revoked credential:
    # drop every cached record on this pod. Other pods converge within
    # settings.auth_cache_ttl_s.
    invalidate_auth_cache()
    return tag == "UPDATE 1"


async def list_keys(
    user_id: uuid.UUID | None = None,
    include_revoked: bool = False,
    enrollment_id: uuid.UUID | None = None,
    enrollment_search: str | None = None,
) -> list[dict[str, Any]]:
    """Active keys by default, alphabetical by key name (the console's
    scan order); same-name ties (a rotation reissues under the SAME name)
    keep newest-first. Revoked rows stay in the DB (the ledger
    references them) but are hidden from the list unless asked for.

    Phase A identity projection: bound_via + the bound subject string ride
    along via a read-time LEFT JOIN through api_keys.subject_id (the binding
    is immutable after issuance, so the join is faithful); unbound keys read
    NULL/'' and render as "no binding" in the console.

    Self-mint projection (review F1/F5): users.self_mint_enabled rides along
    from the existing users JOIN — the admin console's Self-mint column and
    its toggle render from the SAME payload as every other column. Without
    it the column's `typeof k.self_mint_enabled === 'boolean'` gate saw
    undefined on every row and the toggle was unreachable from the UI. A
    per-USER constant repeated across the user's key rows is safe: the
    console renders one toggle per key row and PUT /keys/self-mint-
    eligibility + loadKeys() re-read re-converge every row of that user.

    Profile projection (2026-10-17): the user's PROFILE rides along from the
    same users JOIN, plus the profile NAME from a LEFT JOIN on profiles.
    WHY: profiles are USER-scoped (api_keys carries NO profile column — the
    cascade resolves through api_keys -> users -> profiles, see
    core.cascade.profile_order_for_key), so a key row is the ONLY place the
    console can show and edit which ordering actually governs that key. The
    admin had no control to reassign an existing user's profile at all:
    Keys > Profile was create-time only, and the tenant SSO default only
    affects NEW SSO mints. LEFT JOIN because a user may carry no profile
    (NULL profile_id = no cascade ordering; the console renders the dash).
    Repeated per-key like self_mint_enabled — a per-USER constant across the
    user's rows is safe, and every row re-converges on the next loadKeys().

    Enrollment projection + filters (team leader tier): every row carries
    k.enrollment_id and the enrollment's LABEL (LEFT JOIN enrollments — a key
    outside any team must survive the join as NULL, never be dropped), so the
    admin console can render the Enrollment column from the same payload as
    every other column. `enrollment_id` scopes the list to ONE team (the team
    console's key tab) and `enrollment_search` is the console's case-insensitive
    label filter — trimmed and length-capped, and an EMPTY search is treated as
    "no filter" (a console that clears the box must not hide every row)."""
    sql = """
        SELECT k.id, k.user_id, u.name AS user_name, k.name, k.key_prefix,
               k.scopes, k.allowed_models, k.rate_limit_rpm, k.rate_limit_tpm,
               k.expires_at, k.revoked_at, k.created_at, k.relay_default,
               k.stream_pcai_events, k.mcp_admin,
               k.bound_via, k.bound_at, s.subject AS subject, s.idp AS subject_idp,
               u.self_mint_enabled AS self_mint_enabled,
               u.profile_id AS user_profile_id, p.name AS user_profile_name,
               k.enrollment_id, e.label AS enrollment_label
        FROM api_keys k JOIN users u ON u.id = k.user_id
        LEFT JOIN subjects s ON s.id = k.subject_id
        LEFT JOIN profiles p ON p.id = u.profile_id
        LEFT JOIN enrollments e ON e.id = k.enrollment_id
    """
    args: list[Any] = []
    conds = []
    if user_id is not None:
        args.append(user_id)
        conds.append(f"k.user_id = ${len(args)}")
    if enrollment_id is not None:
        args.append(enrollment_id)
        conds.append(f"k.enrollment_id = ${len(args)}")
    # The search term is a PARAMETER, never concatenated into the SQL; the
    # literal '%' || $n || '%' shape keeps the wildcard on the SQL side so a
    # caller cannot smuggle a pattern boundary. Trim + 100-char cap: a console
    # search box has no business sending more, and an all-spaces value must
    # not become a filter that matches nothing.
    search = (enrollment_search or "").strip()[:100]
    if search:
        args.append(search)
        conds.append(f"e.label ILIKE '%' || ${len(args)} || '%'")
    if not include_revoked:
        conds.append("k.revoked_at IS NULL")
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY k.name, k.created_at DESC"
    return [dict(r) for r in await db.fetch(sql, *args)]
