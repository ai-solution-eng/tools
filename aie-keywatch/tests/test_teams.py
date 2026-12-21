from __future__ import annotations

import json
from zoneinfo import ZoneInfo

import httpx
import pytest

from aie_keywatch.config import Settings
from aie_keywatch.evaluate import Alert
from aie_keywatch.notify import NotifyError, TeamsSender, build_mails, build_senders
from aie_keywatch.recipients import Route

from .conftest import NOW, make_key

SECRET_URL = "https://prod-01.westus.logic.azure.com/workflows/SECRETVALUE/triggers/manual"  # noqa: S105


def mail(days: float = 4.0):
    k = make_key("isvc-ep-9", days, project="models")
    mails, _ = build_mails(
        [(Alert(k, 5, k.days_left(NOW)), Route("nishant@example.com", "nchanduka", ""))],
        ZoneInfo("Asia/Kolkata"),
    )
    return mails[0]


def client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def capture(mode: str, m=None) -> dict:
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(json.loads(req.content))
        return httpx.Response(202)

    TeamsSender(SECRET_URL, mode, client(handler)).send(m or mail())
    return seen


def test_channel_mode_mentions_the_owner_by_email() -> None:
    p = capture("channel")
    assert "recipient" not in p  # the standard template gets exactly the card
    card = p["attachments"][0]["content"]
    ent = card["msteams"]["entities"][0]
    assert ent["mentioned"] == {"id": "nishant@example.com", "name": "nchanduka"}
    assert ent["text"] == "<at>nchanduka</at>"
    texts = [b["text"] for b in card["body"]]
    assert any(ent["text"] in t for t in texts)  # the mention text really appears in the card
    assert any("isvc-ep-9" in t and "IST" in t for t in texts)


def test_direct_mode_adds_the_recipient_for_a_custom_flow() -> None:
    p = capture("direct")
    assert p["recipient"] == "nishant@example.com" and p["attachments"][0]["content"]["body"]


def test_critical_keys_are_marked() -> None:
    body = capture("channel", mail(0.5))["attachments"][0]["content"]["body"]
    assert body[0]["color"] == "Attention" and body[0]["text"].startswith("[CRITICAL]")


def test_http_error_is_reported_without_the_url_or_the_full_address() -> None:
    sender = TeamsSender(SECRET_URL, "channel", client(lambda r: httpx.Response(400)))
    with pytest.raises(NotifyError) as e:
        sender.send(mail())
    assert str(e.value) == "teams for n***@example.com: HTTP 400"


def test_network_error_does_not_leak_the_url() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {req.url}")

    with pytest.raises(NotifyError) as e:
        TeamsSender(SECRET_URL, "channel", client(handler)).send(mail())
    assert "SECRET" not in repr(e.value) and e.value.__cause__ is None


def test_channels_follow_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    c = client(lambda r: httpx.Response(200))
    assert build_senders(Settings(), c) == []
    monkeypatch.setenv("KEYWATCH_TEAMS_WEBHOOK_URL", SECRET_URL)
    assert [s.name for s in build_senders(Settings(), c)] == ["teams"]
    monkeypatch.setenv("KEYWATCH_SMTP_HOST", "relay.example.com")
    monkeypatch.setenv("KEYWATCH_SMTP_FROM", "k@example.com")
    assert [s.name for s in build_senders(Settings(), c)] == ["email", "teams"]
    monkeypatch.setenv("KEYWATCH_TEAMS_WEBHOOK_URL", "")  # empty means off
    assert [s.name for s in build_senders(Settings(), c)] == ["email"]


def test_the_webhook_url_is_not_in_the_settings_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEYWATCH_TEAMS_WEBHOOK_URL", SECRET_URL)
    assert "SECRETVALUE" not in repr(Settings())


def test_unknown_mode_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEYWATCH_TEAMS_MODE", "broadcast")
    with pytest.raises(ValueError, match="teams_mode"):
        Settings()
