from __future__ import annotations

import json
from datetime import timedelta

from aie_keywatch.aie import Owner
from aie_keywatch.config import Settings
from aie_keywatch.notify import Mail, NotifyError
from aie_keywatch.recipients import Resolver
from aie_keywatch.runner import run_check
from aie_keywatch.state import ConfigMapState, FileState

from .conftest import NOW, make_key


class Dir:
    def project_owner(self, project: str) -> Owner | None:
        return None if project == "ghost" else Owner("User", project)

    def email_of(self, username: str) -> str | None:
        return f"{username}@example.com"


class MemStore:
    def __init__(self, state: dict[str, int] | None = None) -> None:
        self.state, self.saves = dict(state or {}), 0

    def load(self) -> dict[str, int]:
        return dict(self.state)

    def save(self, state: dict[str, int]) -> None:
        self.state, self.saves = dict(state), self.saves + 1


class SmtpFake:
    def __init__(self, fail_for: str = "", name: str = "email") -> None:
        self.fail_for, self.sent, self.name = fail_for, [], name

    def send(self, mail: Mail) -> None:
        if self.fail_for and self.fail_for in mail.to:
            raise NotifyError("email to x***: SMTPException")
        self.sent.append(mail)


def run(keys, store=None, mailer="default", dry=False, fallback="", now=NOW):
    mailer = SmtpFake() if mailer == "default" else mailer
    senders = [] if mailer is None else mailer if isinstance(mailer, list) else [mailer]
    store = store or MemStore()
    r = run_check(Settings(), keys, Resolver(Dir(), fallback), senders, store, now, dry)
    return r, store, mailer


def test_owner_is_mailed_once_then_stays_quiet() -> None:
    keys = [make_key("a", 4, project="models")]
    r1, store, mailer = run(keys)
    assert [m.to for m in mailer.sent] == ["models@example.com"] and store.state == {"a": 5}
    r2, _, _ = run(keys, store, mailer, now=NOW + timedelta(hours=1))
    assert r2.alerts == [] and len(mailer.sent) == 1


def test_two_projects_two_mails() -> None:
    r, _, mailer = run([make_key("a", 4, project="x"), make_key("b", 4, project="y")])
    assert sorted(m.to for m in mailer.sent) == ["x@example.com", "y@example.com"]


def test_dry_run_sends_and_saves_nothing() -> None:
    r, store, mailer = run([make_key("a", 4)], dry=True)
    assert len(r.mails) == 1 and mailer.sent == [] and store.saves == 0


def test_a_failed_mail_is_retried_but_the_others_are_recorded() -> None:
    keys = [make_key("a", 4, project="x"), make_key("b", 4, project="y")]
    r, store, mailer = run(keys, mailer=SmtpFake(fail_for="x@"))
    assert store.state == {"b": 5} and len(r.failures) == 1
    r2, store, _ = run(keys, store, SmtpFake())  # next run: only x is retried
    assert [m.to for m in r2.mails] == ["x@example.com"] and store.state == {"a": 5, "b": 5}


def test_no_owner_and_no_fallback_is_reported_and_retried() -> None:
    r, store, mailer = run([make_key("a", 4, project="ghost")])
    assert (
        "no recipient for project ghost" in r.failures[0]
        and store.state == {}
        and mailer.sent == []
    )
    r2, store, mailer = run([make_key("a", 4, project="ghost")], fallback="admin@example.com")
    assert [m.to for m in mailer.sent] == ["admin@example.com"] and store.state == {"a": 5}


def test_no_channel_configured_does_not_swallow_alerts() -> None:
    r, store, _ = run([make_key("a", 4)], mailer=None)
    assert r.failures == ["no notification channel is configured (Teams webhook or SMTP)"]
    assert store.state == {}


def test_one_working_channel_is_enough_to_record_but_the_failure_is_reported() -> None:
    teams, mail = SmtpFake(fail_for="models", name="teams"), SmtpFake()
    r, store, _ = run([make_key("a", 4)], mailer=[teams, mail])
    assert store.state == {"a": 5} and r.sent_to == ["email:m***@example.com"]
    assert r.failures == ["email to x***: SMTPException"]  # the fake's message for any failure


def test_all_channels_failing_means_retry_next_run() -> None:
    chans = [SmtpFake(fail_for="models", name="teams"), SmtpFake(fail_for="models")]
    r, store, _ = run([make_key("a", 4)], mailer=chans)
    assert store.state == {} and len(r.failures) == 2


def test_deleted_keys_are_pruned_from_state() -> None:
    _, store, _ = run([make_key("a", 27)], MemStore({"gone": 1, "a": 5}))
    assert store.state == {"a": 5}


def test_file_state_roundtrip_and_corruption(tmp_path) -> None:
    f = FileState(str(tmp_path / "sub" / "state.json"))
    assert f.load() == {}
    f.save({"a": 3})
    assert f.load() == {"a": 3}
    (tmp_path / "sub" / "state.json").write_text("{not json")
    assert f.load() == {}


def test_configmap_state_creates_then_replaces() -> None:
    from kubernetes.client.rest import ApiException

    class Api:
        cm = None

        def read_namespaced_config_map(self, name, ns):
            if self.cm is None:
                raise ApiException(status=404)
            return self.cm

        def replace_namespaced_config_map(self, name, ns, body):
            if self.cm is None:
                raise ApiException(status=404)
            self.cm = body

        def create_namespaced_config_map(self, ns, body):
            self.cm = body

    api = Api()
    s = ConfigMapState(api, "keywatch", "aie-keywatch-state")
    assert s.load() == {}
    s.save({"a": 5})
    assert json.loads(api.cm.data["state.json"]) == {"a": 5}
    s.save({"a": 3})
    assert s.load() == {"a": 3}
