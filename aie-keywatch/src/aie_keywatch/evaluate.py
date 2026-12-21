"""Pure logic: which keys need a notification now? No I/O."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from fnmatch import fnmatchcase

from .keys import ApiKey


@dataclass(frozen=True)
class Alert:
    key: ApiKey
    threshold: int  # days; 0 means "expired"
    days_left: float

    @property
    def expired(self) -> bool:
        return self.days_left <= 0


def parse_list(value: str) -> list[str]:
    return [p.strip() for p in value.split(",") if p.strip()]


def parse_thresholds(value: str) -> list[int]:
    out = sorted({int(p) for p in parse_list(value)}, reverse=True)
    if any(t < 0 for t in out):
        raise ValueError("thresholds must be >= 0")
    return out


def matches(key: ApiKey, projects: list[str], models: list[str]) -> bool:
    """Empty filter lists match everything. Entries are shell-style globs, case-sensitive."""
    if projects and not any(fnmatchcase(key.project, p) for p in projects):
        return False
    return not (models and not any(fnmatchcase(key.model, m) for m in models))


def due_alerts(
    keys: Iterable[ApiKey],
    state: dict[str, int],
    now: datetime,
    thresholds: list[int],
    projects: list[str],
    models: list[str],
    expired_grace: timedelta,
) -> list[Alert]:
    """A key alerts when it crosses a threshold it has not been announced for yet.

    The most urgent (smallest) threshold already crossed is used, so a key first seen with 2 days
    left yields one "3 days" alert, not three. ``state`` maps key name -> smallest threshold sent.
    Keys expired for longer than ``expired_grace`` are ignored (AIE never deletes them).
    """
    alerts: list[Alert] = []
    for key in keys:
        if not matches(key, projects, models):
            continue
        days_left = key.days_left(now)
        if days_left < -expired_grace.total_seconds() / 86400:
            continue
        crossed = [t for t in thresholds if days_left <= t]
        if not crossed:
            continue
        threshold = min(crossed)
        sent = state.get(key.name)
        if sent is None or threshold < sent:
            alerts.append(Alert(key, threshold, days_left))
    return sorted(alerts, key=lambda a: a.days_left)


def next_state(
    state: dict[str, int], alerts: list[Alert], live_keys: Iterable[ApiKey]
) -> dict[str, int]:
    """Record what was sent and forget keys that no longer exist."""
    live = {k.name for k in live_keys}
    new = {name: t for name, t in state.items() if name in live}
    for a in alerts:
        new[a.key.name] = a.threshold
    return new
