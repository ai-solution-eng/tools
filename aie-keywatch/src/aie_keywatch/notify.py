"""Delivery: one message per project owner, by email (SMTP) and/or Microsoft Teams.

Secrets (SMTP password, the Teams webhook URL) are never logged or put in error messages: errors
carry the channel, the exception type or the HTTP status, and a masked address only.
"""

from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

import httpx

from .config import Settings
from .evaluate import Alert
from .recipients import Route, mask_email


class NotifyError(Exception):
    pass


@dataclass(frozen=True)
class Mail:
    """One message for one recipient (rendered as email text, or as a Teams card)."""

    to: str
    subject: str
    owner: str | None
    critical: bool
    lines: list[str]  # one per key
    footer: str  # how to renew
    notes: list[str]  # why this recipient (fallback / test redirect)
    alerts: list[Alert] = field(default_factory=list)

    @property
    def body(self) -> str:
        parts = [
            "Hello,",
            "",
            "These API keys of AIE model endpoints expire soon (or already have). Applications "
            "using them will get 401 errors once they expire:",
            "",
            *(f"  - {line}" for line in self.lines),
            "",
            self.footer,
            *(["", *self.notes] if self.notes else []),
        ]
        return "\n".join(parts).rstrip() + "\n"

    @property
    def display_name(self) -> str:
        return self.owner or self.to.split("@")[0]


def _fmt_date(dt: datetime, tz: ZoneInfo) -> str:
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")


def _fmt_left(days: float) -> str:
    if days >= 1:
        return f"in {days:.1f} days"
    hours = days * 24
    return f"in {hours:.0f} hours" if hours >= 1 else "within the hour"


def build_mails(
    routed: list[tuple[Alert, Route]], tz: ZoneInfo, ui_url: str = ""
) -> tuple[list[Mail], list[Alert]]:
    """Group alerts per recipient. Returns (mails, alerts nobody could be found for)."""
    by_to: dict[str, list[tuple[Alert, Route]]] = {}
    unroutable: list[Alert] = []
    for alert, route in routed:
        if route.to is None:
            unroutable.append(alert)
        else:
            by_to.setdefault(route.to, []).append((alert, route))
    mails = []
    for to, items in by_to.items():
        alerts = [a for a, _ in items]
        lines = []
        for a in alerts:
            k = a.key
            if a.expired:
                when = f"EXPIRED on {_fmt_date(k.expires, tz)}"
            else:
                when = f"expires {_fmt_date(k.expires, tz)} ({_fmt_left(a.days_left)})"
            lines.append(f"{k.model} (project {k.project}, {k.status}): key {k.name} {when}")
        critical = any(a.days_left <= 1 for a in alerts)
        n = len(alerts)
        footer = (
            "To renew: Gen AI > Model Endpoints > <model> > Generate API Token, then update the "
            "applications that use the old key."
        )
        if ui_url:
            footer += f" {ui_url}"
        owners = sorted({r.owner for _, r in items if r.owner})
        projects = ", ".join(sorted({a.key.project for a in alerts}))
        notes = []
        if owners:
            notes.append(f"You receive this as the owner of: {projects}.")
        notes += sorted({r.note for _, r in items if r.note})
        mails.append(
            Mail(
                to=to,
                subject=("[CRITICAL] " if critical else "")
                + f"AIE API key expiry: {n} key{'s' if n != 1 else ''} for your model endpoints",
                owner=owners[0] if len(owners) == 1 else None,
                critical=critical,
                lines=lines,
                footer=footer,
                notes=notes,
                alerts=alerts,
            )
        )
    return mails, unroutable


class Sender(Protocol):
    name: str

    def send(self, mail: Mail) -> None: ...


class SmtpMailer:
    name = "email"

    def __init__(self, s: Settings) -> None:
        self._s = s

    @property
    def configured(self) -> bool:
        return bool(self._s.smtp_host and self._s.smtp_from)

    def send(self, mail: Mail) -> None:
        s = self._s
        email = EmailMessage()
        email["Subject"], email["From"], email["To"] = mail.subject, s.smtp_from, mail.to
        email.set_content(mail.body)
        try:
            ctx = ssl.create_default_context()
            if s.smtp_security == "ssl":
                server: smtplib.SMTP = smtplib.SMTP_SSL(
                    s.smtp_host, s.smtp_port, timeout=s.http_timeout_seconds, context=ctx
                )
            else:
                server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=s.http_timeout_seconds)
            with server:
                if s.smtp_security == "starttls":
                    server.starttls(context=ctx)
                if s.smtp_username and s.smtp_password:
                    server.login(s.smtp_username, s.smtp_password.get_secret_value())
                server.send_message(email)
        except (smtplib.SMTPException, OSError) as e:
            raise NotifyError(f"email to {mask_email(mail.to)}: {type(e).__name__}") from None


class TeamsSender:
    """Posts to a Microsoft Teams *Workflows* webhook (Power Automate), which holds the real
    credentials. The URL is the only secret we hold.

    mode "channel": the standard template "Post to a channel when a webhook request is received".
        The card @mentions the owner by email, which notifies them.
    mode "direct": same payload plus a top-level "recipient" (the email), for a custom flow that
        posts a private chat message to that person ("Post card in a chat or channel").
    """

    name = "teams"

    def __init__(self, url: str, mode: Literal["channel", "direct"], client: httpx.Client) -> None:
        self._url, self._mode, self._client = url, mode, client

    def payload(self, mail: Mail) -> dict[str, Any]:
        name = mail.display_name
        at = f"<at>{name}</at>"
        body: list[dict[str, Any]] = [
            {
                "type": "TextBlock",
                "text": mail.subject,
                "weight": "Bolder",
                "size": "Medium",
                "wrap": True,
                "color": "Attention" if mail.critical else "Warning",
            },
            {
                "type": "TextBlock",
                "text": f"{at}, these API keys of your model endpoints expire soon:",
                "wrap": True,
            },
            *({"type": "TextBlock", "text": f"- {line}", "wrap": True} for line in mail.lines),
            {"type": "TextBlock", "text": mail.footer, "wrap": True, "isSubtle": True},
            *({"type": "TextBlock", "text": n, "wrap": True, "isSubtle": True} for n in mail.notes),
        ]
        card: dict[str, Any] = {
            "type": "message",
            "attachments": [
                {
                    "contentType": "application/vnd.microsoft.card.adaptive",
                    "contentUrl": None,
                    "content": {
                        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                        "type": "AdaptiveCard",
                        "version": "1.4",
                        "body": body,
                        "msteams": {
                            "width": "Full",
                            "entities": [
                                {
                                    "type": "mention",
                                    "text": at,
                                    "mentioned": {"id": mail.to, "name": name},
                                }
                            ],
                        },
                    },
                }
            ],
        }
        if self._mode == "direct":
            card["recipient"] = mail.to
        return card

    def send(self, mail: Mail) -> None:
        try:
            resp = self._client.post(self._url, json=self.payload(mail))
        except httpx.HTTPError as e:
            raise NotifyError(f"teams for {mask_email(mail.to)}: {type(e).__name__}") from None
        if resp.status_code >= 300:  # Workflows answers 200/202 when it accepts the request
            raise NotifyError(f"teams for {mask_email(mail.to)}: HTTP {resp.status_code}")


def build_senders(s: Settings, teams_client: httpx.Client) -> list[Sender]:
    senders: list[Sender] = []
    smtp = SmtpMailer(s)
    if smtp.configured:
        senders.append(smtp)
    if s.teams_webhook_url:
        senders.append(
            TeamsSender(s.teams_webhook_url.get_secret_value(), s.teams_mode, teams_client)
        )
    return senders
