"""One check run: evaluate, resolve owners, notify each one, remember what was sent."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .config import Settings
from .evaluate import Alert, due_alerts, next_state
from .keys import ApiKey
from .notify import Mail, NotifyError, Sender, build_mails
from .recipients import Resolver, mask_email
from .state import StateStore


@dataclass
class CheckResult:
    keys_total: int
    alerts: list[Alert]
    mails: list[Mail] = field(default_factory=list)  # what was (or, in a dry run, would be) sent
    sent_to: list[str] = field(default_factory=list)  # "channel:masked address"
    failures: list[str] = field(default_factory=list)
    dry_run: bool = False


def run_check(
    settings: Settings,
    keys: list[ApiKey],
    resolver: Resolver,
    senders: list[Sender],
    store: StateStore,
    now: datetime,
    dry_run: bool = False,
) -> CheckResult:
    state = store.load()
    alerts = due_alerts(
        keys,
        state,
        now,
        settings.thresholds,
        settings.project_filter,
        settings.model_filter,
        settings.grace,
    )
    result = CheckResult(keys_total=len(keys), alerts=alerts, dry_run=dry_run)
    routed = [(a, resolver.route(a.key.project)) for a in alerts]
    mails, unroutable = build_mails(routed, settings.tz, settings.ui_url)
    result.mails = mails
    if dry_run:
        return result

    for a in unroutable:
        result.failures.append(
            f"no recipient for project {a.key.project} (key {a.key.name}); set KEYWATCH_FALLBACK_TO"
        )
    sent: list[Alert] = []
    for mail in mails:
        if not senders:
            result.failures.append("no notification channel is configured (Teams webhook or SMTP)")
            break
        delivered = False
        for sender in senders:
            try:
                sender.send(mail)
            except NotifyError as e:
                result.failures.append(str(e))  # reported; if no channel works, retried next run
            else:
                delivered = True
                result.sent_to.append(f"{sender.name}:{mask_email(mail.to)}")
        if delivered:  # at least one channel got through
            sent.extend(mail.alerts)

    new_state = next_state(state, sent, keys)
    if new_state != state:
        store.save(new_state)
    return result
