from __future__ import annotations

from zoneinfo import ZoneInfo

from aie_keywatch.aie import AieError, Owner
from aie_keywatch.evaluate import Alert
from aie_keywatch.notify import build_mails
from aie_keywatch.recipients import Resolver, Route, mask_email

from .conftest import NOW, make_key


class Dir:
    owners = {
        "models": Owner("User", "nchanduka"),
        "user-skoch": Owner("User", "skoch"),
        "team": Owner("Group", "ops"),
        "user-noemail": Owner("User", "noemail"),
    }
    emails = {"nchanduka": "nishant@example.com", "skoch": "skoch@example.com"}

    def project_owner(self, project: str) -> Owner | None:
        if project == "boom":
            raise AieError("GET /api/v1/projects/boom: HTTP 500")
        return self.owners.get(project)

    def email_of(self, username: str) -> str | None:
        return self.emails.get(username)


def test_mask_email() -> None:
    assert mask_email("nishant@example.com") == "n***@example.com"


def test_owner_gets_the_mail() -> None:
    r = Resolver(Dir()).route("models")
    assert (r.to, r.owner, r.note) == ("nishant@example.com", "nchanduka", "")


def test_unroutable_without_fallback_and_with_fallback() -> None:
    for project in ("ghost", "team", "user-noemail", "boom"):
        assert Resolver(Dir()).route(project).to is None
        r = Resolver(Dir(), fallback="admin@example.com").route(project)
        assert r.to == "admin@example.com" and r.note  # the reason is kept for the mail


def test_redirect_overrides_every_recipient_and_says_so() -> None:
    r = Resolver(Dir(), redirect="me@example.com").route("models")
    assert r.to == "me@example.com" and "TEST MODE" in r.note and "n***@example.com" in r.note
    assert "nishant@example.com" not in r.note  # the real address is not revealed


def test_lookups_are_cached_per_project() -> None:
    calls = []

    class Counting(Dir):
        def project_owner(self, project: str) -> Owner | None:
            calls.append(project)
            return super().project_owner(project)

    res = Resolver(Counting())
    res.route("models"), res.route("models"), res.route("models")
    assert calls == ["models"]


def alert(name: str, project: str, days: float) -> Alert:
    k = make_key(name, days, project=project)
    return Alert(k, 5, k.days_left(NOW))


def test_each_owner_gets_one_mail_with_only_their_keys() -> None:
    res = Resolver(Dir())
    routed = [
        (a, res.route(a.key.project))
        for a in [
            alert("k1", "models", 4),
            alert("k2", "user-skoch", 2),
            alert("k3", "models", 0.5),
        ]
    ]
    mails, unroutable = build_mails(routed, ZoneInfo("Asia/Kolkata"))
    assert unroutable == []
    by_to = {m.to: m for m in mails}
    assert set(by_to) == {"nishant@example.com", "skoch@example.com"}
    mine = by_to["nishant@example.com"]
    assert "k1" in mine.body and "k3" in mine.body and "k2" not in mine.body
    assert mine.subject.startswith("[CRITICAL] ") and "2 keys" in mine.subject
    assert "IST" in mine.body and "owner of: models" in mine.body
    assert not by_to["skoch@example.com"].subject.startswith("[CRITICAL]")


def test_alerts_without_a_recipient_are_returned_not_dropped() -> None:
    routed = [(alert("k1", "ghost", 3), Route(None, None, "project ghost has no owner"))]
    assert build_mails(routed, ZoneInfo("UTC")) == ([], [routed[0][0]])


def test_fallback_mail_explains_why() -> None:
    res = Resolver(Dir(), fallback="admin@example.com")
    mails, _ = build_mails([(alert("k1", "ghost", 3), res.route("ghost"))], ZoneInfo("UTC"))
    assert "project ghost has no owner" in mails[0].body
