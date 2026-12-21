"""The run summary shown on the status page. Contains no tokens and no email addresses.

By default only totals are stored. Per-key rows (model, project, days left) are stored, and shown,
only when `KEYWATCH_STATUS_DETAIL=true`, because the page has no login in front of it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from . import __version__
from .config import Settings
from .evaluate import matches
from .keys import ApiKey
from .runner import CheckResult


def build_summary(
    settings: Settings,
    keys: list[ApiKey],
    result: CheckResult,
    fetch_errors: list[str],
    now: datetime,
) -> dict[str, Any]:
    grace_days = settings.grace.total_seconds() / 86400
    watched = [
        k
        for k in keys
        if matches(k, settings.project_filter, settings.model_filter)
        and k.days_left(now) >= -grace_days
    ]
    live = [k.days_left(now) for k in watched if k.days_left(now) > 0]
    summary: dict[str, Any] = {
        "version": __version__,
        "checked_at": now.isoformat(),
        "keys_total": result.keys_total,
        "watched": len(watched),
        "expired": sum(1 for k in watched if k.days_left(now) <= 0),
        "due_now": len(result.alerts),
        "soonest_days": round(min(live), 1) if live else None,
        "notified": len(result.sent_to),
        "errors": len(fetch_errors) + len(result.failures),
    }
    if settings.status_detail:
        summary["keys"] = [
            {
                "model": k.model,
                "project": k.project,
                "status": k.status,
                "key": k.name,
                "expires": k.expires.isoformat(),
                "days_left": round(k.days_left(now), 1),
            }
            for k in sorted(watched, key=lambda k: k.expires)
        ]
    return summary
