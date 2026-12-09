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
            "model = EXCLUDED.model, expires_at = EXCLUDED.expires_at",
            response_id,
            key_id,
            model,
            json.dumps(output, default=str),
            int(ttl_s),
        )
    except Exception:
        log.warning("responses_store: save failed for %s (non-fatal)", str(response_id)[:16], exc_info=True)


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
