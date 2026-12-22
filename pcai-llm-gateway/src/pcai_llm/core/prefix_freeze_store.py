"""Durable frozen relay prompt prefix, scoped to (key_id, conversation).

WHY: the gateway authors the leading system prefix on every relayed request —
the agent system prompt, the recalled-playbook block, and the relay surface
hint — and offers a gateway-side tool set. Upstream serving reuses its KV /
prefix cache only while that leading byte sequence is IDENTICAL across turns.
A turn that re-renders the prefix differently (a freshly recalled playbook,
drifted evidence counters inside the block, a changed surface hint, or a tool
set that gained/lost a server) makes the engine re-prefill the conversation
from the first changed byte; on 200k-400k-token sessions that is a multi-second
to multi-minute prefill instead of a prefix-cache hit.

So the FIRST turn of a (key_id, thread) scope freezes the rendered prefix (plus
the offered gateway tool set and the ids that produced it) in this table, and
every later turn of the same scope reuses the exact stored text instead of
re-rendering. FIRST WRITER WINS (ON CONFLICT DO NOTHING): two concurrent first
turns — a harness retry, or two pods given the first step — must converge on
ONE frozen prefix rather than race to overwrite each other. A frozen scope
never re-renders: evidence counters, the surface hint, and the tool set cannot
drift mid-conversation, because any drift would invalidate the upstream cache
for the rest of the session. load() refreshes updated_at on a hit — but only
when the row is STALE (older than TOUCH_INTERVAL_S, 300 s), one CTE that
updates-or-selects; a steady-state relay turn therefore issues NO write just to
extend a 7-day TTL (audit P2-6: the unconditional UPDATE ... RETURNING was a
non-HOT update + WAL write per relayed step). An ACTIVE conversation still
keeps its row while an abandoned scope ages out.

WHY POSTGRES AND NOT AN IN-PROCESS DICT: the gateway runs more than one
replica and consecutive steps of one conversation land on different pods; an
in-process map would make the frozen prefix a replica lottery — the same
argument tool_promote_store and toolcompress_store record. One primary-key
UPDATE per relayed request is the same cost class as load_grants().

SCOPE: (key_id, thread), where thread is the canonical conversation
fingerprint (core.canonical.thread_key). An empty thread is a legal, stable
scope ("this key, no conversation fingerprint"), matching tool_promote_store.
A keyless request never reaches here.

FAIL-OPEN: every call swallows a database fault and reports "nothing frozen"
(load -> None, save -> False, forget -> no-op, prune -> 0). A store fault
degrades to per-turn rendering — the pre-feature behaviour — and must never
fail a turn.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable
from typing import Any

from ..db import db

log = logging.getLogger(__name__)

# Read-with-touch throttle (audit P2-6): an active scope's updated_at is only
# refreshed when it is older than this, mirroring core.tool_pin.TOUCH_INTERVAL_S.
# The row's TTL (tool_prefix_freeze_ttl_s, default 7 days) is three orders of
# magnitude larger, so a 5-minute touch granularity still means "idle for the
# whole window" while removing the per-relayed-request UPDATE write.
TOUCH_INTERVAL_S = 300.0


def _thread(value: Any) -> str:
    """The conversation column value; empty string when the caller has none.

    Empty is a legal, stable scope ("this key, no conversation fingerprint") —
    the same convention tool_promote_store._thread uses.
    """
    return str(value or "")


def _strings(value: Any) -> list[str]:
    """Normalise a TEXT[]-shaped value to list[str], preserving caller order.

    asyncpg returns TEXT[] as a Python list; a fake (or a future codec) may
    hand back None or a JSON-encoded string. Empty strings and None entries
    are dropped — neither a server name nor a playbook id is ever empty.
    """
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            value = [value]
    if isinstance(value, (dict, bytes, bytearray)) or not isinstance(value, Iterable):
        return []
    return [text for text in (str(item) for item in value if item is not None) if text]


def _meta(value: Any) -> dict[str, Any]:
    """Decode the stored JSONB meta object; corrupt/foreign shapes become {}.

    asyncpg returns JSONB as text (no codec is registered on the pool) and
    accepts json.dumps text on insert — the canonical / embedcache convention.
    An already-decoded dict (a fake, or a future codec) is tolerated as-is.
    meta is observability metadata only, never load-bearing: a corrupt payload
    must not make load() raise, so it degrades to {}.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            log.warning("prefix_freeze_store: corrupt meta JSONB — treating as {}")
            return {}
    if isinstance(value, dict):
        return dict(value)
    if value is not None:
        log.warning("prefix_freeze_store: meta JSONB is not an object — treating as {}")
    return {}


def _rows_affected(tag: Any) -> int:
    """Rows named by an asyncpg command tag ("INSERT 0 1" / "DELETE 2").

    execute() hands back only the tag. A driver (or a test fake) that returns
    something unexpected must read as "no rows" rather than crash the call:
    for save() that means "assume another writer won"; for prune() only a log
    count is lost.
    """
    try:
        return int(str(tag).split()[-1])
    except (ValueError, IndexError):
        return 0


async def load(key_id: uuid.UUID | None, thread: Any) -> dict[str, Any] | None:
    """The frozen prefix for this scope, or None when nothing is frozen.

    ONE CTE does the read-with-touch (audit P2-6): the row's updated_at is
    refreshed ONLY when it is older than TOUCH_INTERVAL_S, and otherwise the
    statement is a plain key lookup. That still makes the housekeeping TTL mean
    "this conversation has been active recently" — a long conversation that
    keeps stepping keeps its row alive and an abandoned scope ages out — while
    a steady-state turn issues no UPDATE (the old unconditional UPDATE ...
    RETURNING was a non-HOT heap + index + WAL write per relayed step).

    Returns {"prefix_text", "prefix_sha256", "promoted", "playbook_ids",
    "meta"} — never raises — when the request is keyless, there is no row for
    (key_id, thread), or the database is unavailable. A store fault degrades
    to per-turn rendering (the pre-feature behaviour).
    """
    if key_id is None:
        return None
    try:
        row = await db.fetchrow(
            """
            WITH touched AS (
                UPDATE prefix_freezes
                   SET updated_at = now()
                 WHERE key_id = $1
                   AND thread = $2
                   AND updated_at < now() - make_interval(secs => $3)
                RETURNING prefix_text, prefix_sha256, promoted, playbook_ids, meta
            )
            SELECT prefix_text, prefix_sha256, promoted, playbook_ids, meta FROM touched
            UNION ALL
            SELECT prefix_text, prefix_sha256, promoted, playbook_ids, meta
              FROM prefix_freezes
             WHERE key_id = $1
               AND thread = $2
               AND NOT EXISTS (SELECT 1 FROM touched)
            LIMIT 1
            """,
            key_id,
            _thread(thread),
            TOUCH_INTERVAL_S,
        )
    except Exception:
        log.warning("prefix_freeze_store: load failed — falling back to per-turn rendering", exc_info=True)
        return None
    if row is None:
        return None
    try:
        return {
            "prefix_text": str(row["prefix_text"] or ""),
            "prefix_sha256": str(row["prefix_sha256"] or ""),
            "promoted": _strings(row["promoted"]),
            "playbook_ids": _strings(row["playbook_ids"]),
            "meta": _meta(row["meta"]),
        }
    except Exception:
        log.warning(
            "prefix_freeze_store: unreadable row for thread %r — treating as absent",
            _thread(thread),
            exc_info=True,
        )
        return None


async def save(
    key_id: uuid.UUID | None,
    thread: Any,
    *,
    prefix_text: str,
    prefix_sha256: str,
    promoted: Iterable[str],
    playbook_ids: Iterable[str],
    meta: dict[str, Any] | None = None,
) -> bool:
    """Persist the FIRST frozen prefix for this scope; True only if we won.

    INSERT ... ON CONFLICT (key_id, thread) DO NOTHING is the whole
    concurrency contract: two concurrent first turns (a retry, or two replicas
    receiving the first step) both render a prefix, but only ONE row is ever
    created and both callers then load that same row on their next turn — they
    converge on one frozen prefix instead of racing to overwrite. An existing
    row is NEVER rewritten: this returns False when a row already existed, and
    True only when THIS call created the new row.

    Also returns False — never raises — for a keyless request or a database
    fault (logged at warning). A lost save means the next turn retries the
    first-writer path; it never fails the turn.
    """
    if key_id is None:
        return False
    try:
        meta_blob = json.dumps(
            meta if isinstance(meta, dict) else {},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        tag = await db.execute(
            """
            INSERT INTO prefix_freezes
                (key_id, thread, prefix_text, prefix_sha256, promoted, playbook_ids, meta)
            VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)
            ON CONFLICT (key_id, thread) DO NOTHING
            """,
            key_id,
            _thread(thread),
            prefix_text,
            prefix_sha256,
            _strings(promoted),
            _strings(playbook_ids),
            meta_blob,
        )
    except Exception:
        log.warning("prefix_freeze_store: save failed — prefix stays per-turn", exc_info=True)
        return False
    return _rows_affected(tag) > 0


async def forget(key_id: uuid.UUID | None, thread: Any) -> None:
    """Drop one conversation's frozen prefix (tests, admin resets). Never raises."""
    if key_id is None:
        return
    try:
        await db.execute(
            "DELETE FROM prefix_freezes WHERE key_id = $1 AND thread = $2",
            key_id,
            _thread(thread),
        )
    except Exception:
        log.warning("prefix_freeze_store: forget failed", exc_info=True)


async def prune(ttl_seconds: float) -> int:
    """Reclaim rows not touched within ttl_seconds; returns rows removed.

    Housekeeping backstop: load() refreshes updated_at on every hit, so a row
    is only stale once its conversation has been inactive for the whole TTL.
    Unlike tool_promote_store's lookup, the TTL is NOT a WHERE clause in
    load(): a frozen prefix is still CORRECT for an existing conversation even
    if a sweep has not run yet, so a slow prune never changes what a turn
    sees. 0 (or negative) disables reclamation — the operator contract shared
    with the other retention knobs.
    """
    if ttl_seconds <= 0.0:
        return 0
    try:
        tag = await db.execute(
            "DELETE FROM prefix_freezes WHERE updated_at < now() - make_interval(secs => $1)",
            float(ttl_seconds),
        )
    except Exception:
        log.warning("prefix_freeze_store: prune failed", exc_info=True)
        return 0
    return _rows_affected(tag)
