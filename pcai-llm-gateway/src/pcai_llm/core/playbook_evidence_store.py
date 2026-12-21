"""Durable playbook-evidence deltas for FROZEN relay prefixes (2026-12-18).

WHY: a frozen relay prefix keeps the recalled-playbook block at its FIRST-turn
evidence counters (re-rendering the block would invalidate the upstream prefix
cache - the whole reason the prefix is frozen). The evidence loop still scores
the frozen ids at turn completion; without somewhere to put the outcome, the
model would never see updated counters for the rest of the conversation. This
table queues the gateway-recorded outcome for the NEXT turn, which claims the
pending rows and delivers them as a compact TAIL note - a trailing user-role
message AFTER the conversation, never in the prefix. Cache stays intact and the
model still learns what changed.

SCOPE: (key_id, thread), the SAME scope as prefix_freezes - a row belongs to
exactly the frozen conversation whose block it annotates. An empty thread or a
missing key records nothing (no scope means nothing to deliver to).

DELIVERY IS AT-MOST-ONCE PER ROW: claim() stamps delivered_at in the same
UPDATE that returns the rows, so two replicas (or a retry) can never both
deliver the same outcome. A claimed row that never reaches a model call (the
request dies during setup) is lost - acceptable: the note is advisory evidence,
and the store counter remains the source of truth.

FAIL-OPEN: every call swallows a database fault (record -> False, claim -> [],
prune -> 0). Evidence delivery must never break or delay a turn.
"""

from __future__ import annotations

import logging
from typing import Any

from ..db import db

log = logging.getLogger(__name__)

OUTCOME_SUCCESS = "success"
OUTCOME_FAIL = "fail"
_OUTCOMES = frozenset((OUTCOME_SUCCESS, OUTCOME_FAIL))


def _thread(value: Any) -> str:
    """The conversation column value; empty string when the caller has none."""
    return str(value or "")


async def record(key_id: Any, thread: Any, memory_id: Any, outcome: Any) -> bool:
    """Queue ONE recorded outcome for the conversation's next turn; fail-open.

    Returns True when the row was inserted, False otherwise (keyless, blank
    thread/id, unknown outcome, or a database fault - logged, never raised).
    """
    if key_id is None:
        return False
    tid = _thread(thread)
    mid = str(memory_id or "").strip()
    oc = str(outcome or "").strip().lower()
    if not tid or not mid or oc not in _OUTCOMES:
        return False
    try:
        await db.execute(
            """
            INSERT INTO playbook_evidence_updates (key_id, thread, memory_id, outcome)
            VALUES ($1, $2, $3, $4)
            """,
            key_id,
            tid,
            mid,
            oc,
        )
        return True
    except Exception:
        log.warning("playbook_evidence_store: record failed - tail update dropped", exc_info=True)
        return False


async def claim(key_id: Any, thread: Any) -> list[tuple[str, str]]:
    """Atomically claim pending (memory_id, outcome) rows for this scope.

    The UPDATE ... RETURNING is the claim: a row is pending only while
    delivered_at IS NULL, and this statement stamps it as it returns it.
    Results are ordered by insertion id (first-recorded first). Fail-open:
    keyless/blank/DB fault -> [] (the turn simply carries no tail note).
    """
    if key_id is None:
        return []
    tid = _thread(thread)
    if not tid:
        return []
    try:
        rows = await db.fetch(
            """
            UPDATE playbook_evidence_updates
               SET delivered_at = now()
             WHERE key_id = $1
               AND thread = $2
               AND delivered_at IS NULL
            RETURNING id, memory_id, outcome
            """,
            key_id,
            tid,
        )
    except Exception:
        log.warning("playbook_evidence_store: claim failed - no tail updates this turn", exc_info=True)
        return []
    if not rows:
        return []
    try:
        ordered = sorted(rows, key=lambda row: int(row["id"]))
        return [(str(row["memory_id"]), str(row["outcome"])) for row in ordered]
    except Exception:
        log.warning("playbook_evidence_store: unreadable claim rows - ignoring", exc_info=True)
        return []


async def prune(ttl_seconds: float) -> int:
    """Reclaim rows older than the retention window (delivered and pending).

    ttl <= 0 is a no-op (the operator's keep-forever contract); fail-open 0.
    """
    try:
        ttl = float(ttl_seconds)
    except (TypeError, ValueError):
        return 0
    if ttl <= 0.0:
        return 0
    try:
        tag = await db.execute(
            "DELETE FROM playbook_evidence_updates WHERE created_at < now() - make_interval(secs => $1)",
            ttl,
        )
        return int(str(tag).split()[-1])
    except Exception:
        log.warning("playbook_evidence_store: prune failed", exc_info=True)
        return 0


async def forget(key_id: Any, thread: Any) -> None:
    """Drop one conversation's queue (tests, admin resets). Never raises."""
    if key_id is None:
        return
    try:
        await db.execute(
            "DELETE FROM playbook_evidence_updates WHERE key_id = $1 AND thread = $2",
            key_id,
            _thread(thread),
        )
    except Exception:
        log.warning("playbook_evidence_store: forget failed", exc_info=True)
