"""Gateway-side store for the Responses API (`store` / `previous_response_id`).

The SGLang upstream store is disabled, so this route used to REFUSE stateful
requests. The gateway can hold them itself: a response's `output` items are
enough to resume, because a follow-up turn is just "prepend the stored items to
`input` and send the whole thing again" - the API is stateless by contract, and
the only thing missing was the convenience of NAMING a prior turn.

KEY-SCOPED and TTL'd: a response id is a bearer-ish handle, so a key may resume
only its OWN responses, and rows expire on a clock the operator can reason
about. Fail-safe by construction (the canonical store's contract): a store
fault costs the ability to resume, never the request that produced it.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from ..db import db

log = logging.getLogger(__name__)

# One day: long enough for an agent loop to resume a turn, short enough that a
# leaked response id is not a permanent handle on the conversation.
DEFAULT_TTL_S = 86400

# Housekeeping batch size for purge_expired (audit P2-4): the table had a TTL
# but NO reaper, so expired output JSONB stayed forever. Bounded batches keep a
# backlog (a retention change or long outage) from becoming one huge DELETE on
# the pool the data plane shares — same shape as the canonical prunes.
PURGE_BATCH_SIZE = 2000
PURGE_MAX_BATCHES = 50


def _rows_affected(tag: object) -> int:
    """Rows named by an asyncpg command tag ("DELETE 3"); unreadable -> 0."""
    try:
        return int(str(tag).split()[-1])
    except (ValueError, IndexError):
        return 0


async def save(
    key_id: uuid.UUID,
    response_id: str,
    model: str,
    output: list[dict[str, Any]],
    ttl_s: int = DEFAULT_TTL_S,
) -> None:
    """Store one response's output items. NEVER raises (a store fault is not a
    request fault)."""
    if not response_id or not isinstance(output, list) or not output:
        return
    try:
        await db.execute(
            "INSERT INTO responses_store (response_id, key_id, model, output, expires_at) "
            "VALUES ($1, $2, $3, $4::jsonb, now() + make_interval(secs => $5)) "
            "ON CONFLICT (response_id) DO UPDATE SET output = EXCLUDED.output, "
            "model = EXCLUDED.model, expires_at = EXCLUDED.expires_at "
            # FIRST WRITER WINS across keys (audit P3): response_id is an
            # upstream-chosen global handle, so two keys can collide on it
            # (upstream restart/retry or a static id). Without this guard the
            # conflict UPDATE overwrote output while leaving key_id = the first
            # key — the first key then read the SECOND key's output (a
            # cross-tenant read), and the second key's own stored row was lost.
            # Same-key re-saves still refresh output/expiry; a foreign-key
            # collision is a silent no-op (the foreign key's resume 404s).
            "WHERE responses_store.key_id = EXCLUDED.key_id",
            response_id,
            key_id,
            model,
            json.dumps(output, default=str),
            int(ttl_s),
        )
    except Exception:
        log.warning("responses_store: save failed for %s (non-fatal)", str(response_id)[:16], exc_info=True)


async def purge_expired(
    *,
    batch_size: int = PURGE_BATCH_SIZE,
    max_batches: int = PURGE_MAX_BATCHES,
) -> int:
    """Housekeeping: delete expired rows in bounded batches; returns rows removed.

    Audit P2-4: responses_store carries an `expires_at` (DEFAULT_TTL_S = 1 day)
    and load() hides expired rows, but NOTHING ever deleted them — the one
    advertised TTL with no reaper, on a database whose PVC alert warns about
    table growth. Expiry is pure space reclamation: an expired row is already
    invisible to load().

    Each statement deletes at most `batch_size` rows selected by ctid, and the
    loop stops when a batch comes back short or after `max_batches` statements,
    so a backlog can never become one unbounded DELETE inside the 60 s sweep.
    NEVER raises (same contract as response_cache.purge_expired): a fault is
    logged at debug and the sweep continues.
    """
    total = 0
    size = max(1, int(batch_size))
    try:
        for _ in range(max(1, int(max_batches))):
            tag = await db.execute(
                "DELETE FROM responses_store WHERE ctid IN ("
                "SELECT ctid FROM responses_store WHERE expires_at < now() LIMIT $1)",
                size,
            )
            reclaimed = _rows_affected(tag)
            total += reclaimed
            if reclaimed < size:
                break
    except Exception:
        log.debug("responses_store: expiry purge skipped", exc_info=True)
    return total


async def load(key_id: uuid.UUID, response_id: str) -> list[dict[str, Any]] | None:
    """The stored output items for one response, or None (unknown/expired/other
    key). NEVER raises."""
    if not response_id:
        return None
    try:
        row = await db.fetchrow(
            "SELECT output FROM responses_store WHERE response_id = $1 AND key_id = $2 AND expires_at > now()",
            response_id,
            key_id,
        )
    except Exception:
        log.warning("responses_store: load failed for %s (treated as unknown)", str(response_id)[:16], exc_info=True)
        return None
    if row is None:
        return None
    raw = row["output"]
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, list) else None
