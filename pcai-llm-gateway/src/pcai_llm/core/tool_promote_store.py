"""Durable memory of `pcai_tools describe` promotions (relay hybrid surface).

WHY: promotion used to be a function local of relay_stream(), so it died with
the HTTP request. A DSH step that ends in a handback (run_code) is a NEW
request, so every step restarted at meta-tools-only while the model's own
history still showed the server's tools answering. Measured live 2026-12-01: a
harness turn spent seven steps emitting no-op run_code calls, then wrapped a
relay call INSIDE the program and got
`TypeError: tools.prometheus__prom_query is not a function`.

WHY POSTGRES AND NOT AN IN-PROCESS DICT: the gateway runs more than one
replica and consecutive steps of one conversation land on different pods. An
in-process map would make "did this conversation already discover prometheus?"
a replica lottery — the same argument toolcompress_store records for its
digests. One primary-key SELECT per relayed request is the same cost class as
load_grants(), which is already uncached.

SCOPE: (key_id, thread) where thread is the canonical conversation fingerprint
(core.canonical.thread_key: hash of the key and the FIRST user message, with
the per-turn harness preamble stripped). A promotion is a DISCOVERY
convenience, never an authorization: grants are re-read from the DB on every
request and build_tools() only offers servers the CURRENT catalog lists, so a
remembered server that was de-granted contributes no tools.

FAIL-OPEN: every call swallows a database fault and reports "nothing
remembered". The relay then behaves exactly as it did before this module
existed (per-request promotion); it must never fail a turn over a cache.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from ..db import db

log = logging.getLogger(__name__)

# Read-with-touch throttle (audit P2-6), same 300 s as tool_pin.TOUCH_INTERVAL_S.
# load() refreshes the TTL window only when the row's updated_at is older than
# this (and never later than half the TTL, so a short operator TTL still sees
# activity before it expires); a steady-state non-frozen turn is then a plain
# SELECT instead of an UPDATE-write per relayed request.
TOUCH_INTERVAL_S = 300.0


def _thread(value: Any) -> str:
    """The conversation column value; empty string when the caller has none.

    Empty is a legal, stable scope ("this key, no conversation fingerprint") —
    it is NOT the same as "remember everything": a keyless request never
    reaches here at all (see toolrelay._promote_scope_key).
    """
    return str(value or "")


async def load(key_id: uuid.UUID | None, thread: Any, ttl_s: float) -> set[str]:
    """Servers already promoted for this scope, unexpired — and refresh the window.

    The TTL has to mean "this scope has been active recently", not "someone
    described a server recently": a model that describes k8s-ops and then
    spends twenty minutes reading files still needs k8s-ops on the next step.
    An ACTIVE scope therefore keeps its memory and an abandoned one expires.

    ONE CTE does the read-with-touch (audit P2-6): the UPDATE only runs when the
    row is older than the touch throttle (min(TOUCH_INTERVAL_S, ttl_s / 2), so
    an active scope is always refreshed before its TTL lapses); otherwise the
    statement is a plain SELECT and a steady-state non-frozen relay turn issues
    NO write. The TTL is still enforced by the LOOKUP itself.

    Returns an empty set — never raises — when the request is keyless, the
    feature is off (ttl_s <= 0), the row is older than the TTL, or the database
    is unavailable.
    """
    if key_id is None or ttl_s <= 0.0:
        return set()
    touch_interval = min(TOUCH_INTERVAL_S, float(ttl_s) / 2.0)
    try:
        row = await db.fetchrow(
            """
            WITH touched AS (
                UPDATE tool_promotions
                   SET updated_at = now()
                 WHERE key_id = $1
                   AND thread = $2
                   AND updated_at > now() - make_interval(secs => $3)
                   AND updated_at < now() - make_interval(secs => $4)
                RETURNING servers
            )
            SELECT servers FROM touched
            UNION ALL
            SELECT servers
              FROM tool_promotions
             WHERE key_id = $1
               AND thread = $2
               AND updated_at > now() - make_interval(secs => $3)
               AND NOT EXISTS (SELECT 1 FROM touched)
            LIMIT 1
            """,
            key_id,
            _thread(thread),
            float(ttl_s),
            touch_interval,
        )
    except Exception:
        log.warning("tool_promote_store: load failed — falling back to per-request promotion", exc_info=True)
        return set()
    if row is None:
        return set()
    servers = row["servers"]
    if servers is None:
        return set()
    return {str(s) for s in servers if s}


async def save(key_id: uuid.UUID | None, thread: Any, servers: set[str] | list[str]) -> None:
    """Remember the conversation's promoted servers (UPSERT, idempotent).

    A save fault is logged and swallowed: the promotion still applies to the
    CURRENT request (the relay's in-memory set is authoritative for it), only
    the cross-request memory is lost.
    """
    if key_id is None or not servers:
        return
    try:
        await db.execute(
            """
            INSERT INTO tool_promotions (key_id, thread, servers, updated_at)
            VALUES ($1, $2, $3, now())
            ON CONFLICT (key_id, thread) DO UPDATE
               SET servers = EXCLUDED.servers,
                   updated_at = now()
            """,
            key_id,
            _thread(thread),
            sorted({str(s) for s in servers if s}),
        )
    except Exception:
        log.warning("tool_promote_store: save failed — promotion stays per-request", exc_info=True)


async def forget(key_id: uuid.UUID | None, thread: Any) -> None:
    """Drop one conversation's memory (tests, admin resets). Never raises."""
    if key_id is None:
        return
    try:
        await db.execute(
            "DELETE FROM tool_promotions WHERE key_id = $1 AND thread = $2",
            key_id,
            _thread(thread),
        )
    except Exception:
        log.warning("tool_promote_store: forget failed", exc_info=True)


async def prune(ttl_seconds: float) -> int:
    """Reclaim rows no longer inside any usable window; returns rows removed.

    Housekeeping backstop only: the LOOKUP already filters by age, so an
    unreclaimed row can never extend a promotion's life. 0 disables reclamation
    (the operator contract shared with the other retention knobs).
    """
    if ttl_seconds <= 0.0:
        return 0
    try:
        tag = await db.execute(
            "DELETE FROM tool_promotions WHERE updated_at < now() - make_interval(secs => $1)",
            float(ttl_seconds),
        )
    except Exception:
        log.warning("tool_promote_store: prune failed", exc_info=True)
        return 0
    try:
        return int(str(tag).split()[-1])
    except (ValueError, IndexError):
        return 0
