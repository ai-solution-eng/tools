"""Audit 2026-12-15 regression tests — ops/admin/enroll zone.

Focused pins for the AUDIT-2026-12-15 findings fixed in routes_admin.py,
routes_team_leader.py, routes_enroll.py (see documentation/Audits/
AUDIT-2026-12-15.md). Self-contained fakes; no live DB, network or clock.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_admin, routes_enroll, routes_team_leader
from pcai_llm.config import settings
from pcai_llm.core import secretbox
from pcai_llm.core.audit import stable_actor_label
from pcai_llm.core.keys import hash_key

ADMIN_H = {"Authorization": "Bearer admin-secret-123"}


def _request(headers: dict[str, str]):
    """A standalone starlette Request with no middleware — the audit
    helpers and require_admin only read headers + stash on .state."""
    from starlette.requests import Request

    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "path": "/admin/x",
            "raw_path": b"/admin/x",
            "query_string": b"",
            "headers": raw,
            "client": ("1.2.3.4", 4321),
            "server": ("test", 80),
            "scheme": "http",
        }
    )


# ---------------------------------------------------------------------------
# ADMIN-1: audit actor attribution must follow the WINNING credential
# ---------------------------------------------------------------------------


def test_require_admin_bearer_path_stashes_admin_key_actor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    req = _request({"Authorization": "Bearer admin-secret-123"})

    import asyncio

    asyncio.run(routes_admin.require_admin(req))

    assert routes_admin._actor_source_of(req) == "admin-key"
    assert routes_admin._actor_subject_of(req) == stable_actor_label("admin-secret-123")


def test_require_admin_x_api_key_envelope_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """X-API-Key-only admin call: audited as admin-key + the envelope label —
    never a bogus token row, never an empty subject."""
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    req = _request({"X-API-Key": "admin-secret-123"})

    import asyncio

    asyncio.run(routes_admin.require_admin(req))

    assert routes_admin._actor_source_of(req) == "admin-key"
    assert routes_admin._actor_subject_of(req) == stable_actor_label("admin-secret-123")


def test_require_admin_envelope_beats_co_forwarded_proxy_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SSO replace-header chain: the proxy swaps its id_token in for the
    console's Bearer while X-API-Key survives. Without the stash this audited
    as admin-key + label(proxy_id_token) — the trail named the PROXY as the
    actor. The winning credential (the envelope) must be named instead."""
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    req = _request({"Authorization": "Bearer proxy-id-token", "X-API-Key": "admin-secret-123"})

    import asyncio

    asyncio.run(routes_admin.require_admin(req))

    assert routes_admin._actor_source_of(req) == "admin-key"
    assert routes_admin._actor_subject_of(req) == stable_actor_label("admin-secret-123")
    assert routes_admin._actor_subject_of(req) != stable_actor_label("proxy-id-token")


def test_require_admin_proxy_identity_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Browser-group path (trusted identity): source proxy-identity, the
    recorded subject is the group-list head — the pre-existing attribution
    semantics, unchanged by ADMIN-1."""
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    monkeypatch.setattr(settings, "admin_groups", "ops")
    monkeypatch.setattr(settings, "trust_proxy_identity", True)
    req = _request({"X-Auth-Request-User": "alice@example.com", "X-Auth-Request-Groups": "ops,dev"})

    import asyncio

    asyncio.run(routes_admin.require_admin(req))

    assert routes_admin._actor_source_of(req) == "proxy-identity"
    assert routes_admin._actor_subject_of(req) == "ops"


# ---------------------------------------------------------------------------
# ADMIN-10: the hash/group sets memoize on the RAW settings value
# ---------------------------------------------------------------------------


def test_admin_key_hashes_rederive_on_value_change(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "admin_api_keys", "alpha, beta")
    first = routes_admin._admin_key_hashes()
    assert first == frozenset({hash_key("alpha"), hash_key("beta")})

    monkeypatch.setattr(settings, "admin_api_keys", "gamma")
    second = routes_admin._admin_key_hashes()
    assert second == frozenset({hash_key("gamma")})
    assert hash_key("alpha") not in second
    # memoized: the same raw value yields the same cached object
    assert routes_admin._admin_key_hashes() is second


def test_admin_group_set_rederive_on_value_change(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "admin_groups", "ops, sec")
    first = routes_admin._admin_group_set()
    assert first == frozenset({"ops", "sec"})

    monkeypatch.setattr(settings, "admin_groups", "platform")
    second = routes_admin._admin_group_set()
    assert second == frozenset({"platform"})
    assert routes_admin._admin_group_set() is second


# ---------------------------------------------------------------------------
# ADMIN-2: webhook guardrail api_key_env may only reference PCAI_LLM_GUARDRAIL_KEY__*
# ---------------------------------------------------------------------------


def test_webhook_key_env_allowed_prefix_rule() -> None:
    assert routes_admin._webhook_key_env_allowed("PCAI_LLM_GUARDRAIL_KEY__WH_HOOK") is True
    assert routes_admin._webhook_key_env_allowed("PCAI_LLM_SECRETS_MASTER_KEY") is False
    assert routes_admin._webhook_key_env_allowed("PCAI_LLM_DB_PASSWORD") is False
    assert routes_admin._webhook_key_env_allowed("AWS_SECRET_ACCESS_KEY") is False
    assert routes_admin._webhook_key_env_allowed("") is False


def test_webhook_registration_rejects_non_guardrail_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """An admin-registered webhook URL is reachable-by-the-admin-plane; an
    api_key_env pointing at an arbitrary process secret (master key, DB creds)
    exfiltrates it as a Bearer to that URL. Refused with 400 at
    registration."""
    import asyncio

    async def _noop(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(routes_admin, "_check_url_async", _noop)

    config = {"url": "https://hooks.example.test/callback", "api_key_env": "PCAI_LLM_SECRETS_MASTER_KEY"}
    with pytest.raises(routes_admin.HTTPException) as excinfo:
        asyncio.run(routes_admin._validate_guardrail("pre_call", "webhook", config))
    assert excinfo.value.status_code == 400
    assert "PCAI_LLM_GUARDRAIL_KEY__" in excinfo.value.detail


def test_webhook_registration_accepts_guardrail_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    async def _noop(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(routes_admin, "_check_url_async", _noop)

    config = {"url": "https://hooks.example.test/callback", "api_key_env": "PCAI_LLM_GUARDRAIL_KEY__WEBHOOK"}
    asyncio.run(routes_admin._validate_guardrail("pre_call", "webhook", config))  # no exception

    # and a missing api_key_env stays fine (the field is optional)
    asyncio.run(routes_admin._validate_guardrail("pre_call", "webhook", {"url": "https://hooks.example.test/c"}))


# ---------------------------------------------------------------------------
# ADMIN-4: agent validation happens BEFORE the profile upsert
# ---------------------------------------------------------------------------


def test_profile_save_agent_validation_precedes_the_upsert(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed save (unknown agent) must leave NO partial write behind —
    the profile row must not be persisted, and the teams/routing caches
    must not be invalidated for a write that never happened."""
    executed: list[tuple[str, tuple]] = []
    fetchrows: list[tuple[str, tuple]] = []

    class _FakeDB:
        async def fetch(self, sql: str, *a: Any):
            if "FROM agent_profiles WHERE name = ANY" in sql:
                return []  # every agent "missing"
            return []

        async def fetchrow(self, sql: str, *a: Any):
            fetchrows.append((sql, a))
            if "FROM profiles WHERE name" in sql:
                return None  # no prior profile
            return {"id": uuid.uuid4(), "name": a[0] if a else "x"}

        async def execute(self, sql: str, *a: Any):
            executed.append((sql, a))
            return "UPDATE 1"

    monkeypatch.setattr(routes_admin, "db", _FakeDB())
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    monkeypatch.setattr(settings, "model_groups_enabled", False)

    class _Router:
        def models(self):
            return ["m1"]

    monkeypatch.setattr(routes_admin, "model_router", _Router())
    teams_invalidations: list[Any] = []
    monkeypatch.setattr(routes_admin.teams, "invalidate", lambda eid=None: teams_invalidations.append(eid))

    app = FastAPI()
    app.include_router(routes_admin.router)
    tc = TestClient(app, raise_server_exceptions=False)

    r = tc.post("/admin/profiles", json={"name": "p1", "agents": ["ghost-agent"]}, headers=ADMIN_H)
    assert r.status_code == 400, r.text
    assert "ghost-agent" in r.text
    assert not any("INSERT INTO profiles" in sql for sql, _ in executed)
    assert not any("INSERT INTO profiles" in sql for sql, _ in fetchrows)
    assert teams_invalidations == []


# ---------------------------------------------------------------------------
# ADMIN-5: the team envelope check runs INSIDE the transaction, behind the
#          enrollment row lock (SELECT ... FOR UPDATE)
# ---------------------------------------------------------------------------


class _TeamBudgetsFake:
    """Minimal team-leader fake: records statement ordering across the
    pool and the acquired connection so the lock-before-envelope order
    (and the nothing-written-on-refusal contract) is pin-able."""

    def __init__(self) -> None:
        import uuid as _uuid

        from pcai_llm.core.teams import TeamEnrollment

        self.enrollment_id = _uuid.uuid4()
        self.enrollment = {
            "id": self.enrollment_id,
            "label": "station-9",
            "tenant_id": _uuid.uuid4(),
            "profile_id": None,
            "budget_tokens": 1_000,
            "budget_usd": 10.0,
            "budget_period": "month",
            "overflow_enabled": True,
        }
        self.TeamEnrollment = TeamEnrollment
        self.executed: list[tuple[str, tuple]] = []
        self.fetchrows: list[tuple[str, tuple]] = []
        self.events: list[str] = []
        self.bulk: list[tuple[str, list]] = []

    # the pool face
    def acquire(self):
        return _TeamBudgetsConn(self)

    async def fetchrow(self, sql: str, *a: Any):
        self.fetchrows.append((sql, a))

    async def fetchval(self, sql: str, *a: Any):
        if "FROM api_keys WHERE id = $1 AND enrollment_id = $2" in sql:
            return 1  # key exists within the enrollment
        return 1

    async def fetch(self, sql: str, *a: Any):
        return []

    async def execute(self, sql: str, *a: Any):
        self.executed.append((sql, a))
        return "DELETE 1"


class _TeamBudgetsConn:
    def __init__(self, db: _TeamBudgetsFake) -> None:
        self._db = db

    def transaction(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: object):
        return False

    async def fetchval(self, sql: str, *a: Any):
        if "FOR UPDATE" in sql:
            self._db.events.append("lock")
            return self._db.enrollment_id
        return None

    async def execute(self, sql: str, *a: Any):
        self._db.executed.append((sql, a))
        if "DELETE FROM budgets" in sql:
            self._db.events.append("delete")
        return "DELETE 1"

    async def executemany(self, sql: str, args: Any):
        self._db.bulk.append((sql, list(args)))

    async def fetch(self, sql: str, *a: Any):
        return []


def _team_budgets_client(
    monkeypatch: pytest.MonkeyPatch,
    fake: _TeamBudgetsFake,
    *,
    available: tuple[float | None, float | None],
    cap: tuple[int | None, float | None],
):
    import pcai_llm.core.budgets as budgets_mod
    import pcai_llm.core.keys as keys_mod
    import pcai_llm.core.teams as teams_mod
    from pcai_llm.core.teams import TeamEnrollment

    enrollment = TeamEnrollment(**fake.enrollment)

    async def fake_auth(plaintext: str):
        return enrollment if plaintext == "leader-key" else None

    async def fake_spend(eid: Any, period: str):
        return (0, 0.0)

    async def fake_available(eid: Any, period: str, *, exclude_key_id: Any = None):
        fake.events.append("envelope_check")
        return available

    async def fake_state(eid: Any, period: str):
        return {}

    monkeypatch.setattr(teams_mod, "authenticate_leader", fake_auth)
    monkeypatch.setattr(teams_mod, "team_spend", fake_spend)
    monkeypatch.setattr(teams_mod, "team_available", fake_available)
    monkeypatch.setattr(teams_mod, "team_allocation_state", fake_state, raising=False)
    monkeypatch.setattr(teams_mod, "invalidate", lambda eid=None: None)
    monkeypatch.setattr(teams_mod, "stamp_leader_used", lambda *a, **kw: _noop_async())
    monkeypatch.setattr(routes_team_leader, "db", fake)
    monkeypatch.setattr(routes_admin, "db", fake)
    monkeypatch.setattr(keys_mod, "db", fake)
    monkeypatch.setattr(budgets_mod, "db", fake)
    monkeypatch.setattr(routes_team_leader, "_audit", _capture_audit(monkeypatch))
    monkeypatch.setattr(settings, "admin_api_keys", "")

    app = FastAPI()
    app.include_router(routes_team_leader.router)
    return TestClient(app, raise_server_exceptions=False)


async def _noop_async() -> None:
    return None


def _capture_audit(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict[str, Any]] = []

    async def _fake(request: Any, **kw: Any) -> None:
        calls.append(kw)

    _fake.calls = calls  # type: ignore[attr-defined]
    return _fake


def test_replace_team_budgets_locks_enrollment_before_envelope_check(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _TeamBudgetsFake()
    tc = _team_budgets_client(monkeypatch, fake, available=(10_000, 100.0), cap=(None, None))
    kid = str(uuid.uuid4())
    r = tc.put(
        f"/team_leader/keys/{kid}/budgets",
        json={"budgets": [{"model": "*", "period": "month", "limit_tokens": 100}]},
        headers={"Authorization": "Bearer leader-key"},
    )
    assert r.status_code == 200, r.text
    assert fake.events.index("lock") < fake.events.index("envelope_check")
    assert fake.events.index("envelope_check") < fake.events.index("delete")


def test_replace_team_budgets_refusal_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _TeamBudgetsFake()
    tc = _team_budgets_client(monkeypatch, fake, available=(10, 1.0), cap=(None, None))
    kid = str(uuid.uuid4())
    r = tc.put(
        f"/team_leader/keys/{kid}/budgets",
        json={"budgets": [{"model": "*", "period": "month", "limit_tokens": 100}]},
        headers={"Authorization": "Bearer leader-key"},
    )
    assert r.status_code == 409
    assert not any("DELETE FROM budgets" in s for s, _ in fake.executed)
    assert not any("DELETE FROM cost_budgets" in s for s, _ in fake.executed)
    assert not any("INSERT INTO budgets" in s for s, _ in fake.bulk)


# ---------------------------------------------------------------------------
# ADMIN-13: the usage explorers enforce the same bounded window as their
#           summary/timeseries siblings (366-day cap, 30-day default,
#           naive datetimes rejected) — on EVERY path incl. group_by
# ---------------------------------------------------------------------------


def _admin_usage_app(monkeypatch: pytest.MonkeyPatch):
    seen: list[tuple[str, tuple]] = []

    class _FakeDB:
        async def fetch(self, sql: str, *a: Any):
            seen.append((sql, a))
            return []

        async def fetchval(self, sql: str, *a: Any):
            return 1

    monkeypatch.setattr(routes_admin, "db", _FakeDB())
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    app = FastAPI()
    app.include_router(routes_admin.router)
    return TestClient(app, raise_server_exceptions=False), seen


def test_admin_usage_naive_datetime_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    tc, _ = _admin_usage_app(monkeypatch)
    r = tc.get("/admin/usage", params={"since": "2025-01-01T00:00:00"}, headers=ADMIN_H)
    assert r.status_code == 400
    assert "offset" in r.json()["detail"]


def test_admin_usage_span_over_366_days_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    tc, _ = _admin_usage_app(monkeypatch)
    r = tc.get(
        "/admin/usage", params={"since": "2024-01-01T00:00:00Z", "until": "2025-06-01T00:00:00Z"}, headers=ADMIN_H
    )
    assert r.status_code == 400
    assert "window too large" in r.json()["detail"]


def test_admin_usage_default_window_bounds_plain_and_group_by(monkeypatch: pytest.MonkeyPatch) -> None:
    tc, seen = _admin_usage_app(monkeypatch)
    r = tc.get("/admin/usage", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert seen and "l.ts >=" in seen[-1][0]
    assert any(isinstance(a, datetime) and a.tzinfo is not None for a in seen[-1][1])

    seen.clear()
    r = tc.get("/admin/usage", params={"group_by": "model"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert seen and "l.ts >=" in seen[-1][0] and "GROUP BY" in seen[-1][0]
    assert any(isinstance(a, datetime) for a in seen[-1][1])


def _team_usage_app(monkeypatch: pytest.MonkeyPatch):
    import pcai_llm.core.teams as teams_mod
    from pcai_llm.core.teams import TeamEnrollment

    enrollment_id = uuid.uuid4()
    enrollment = TeamEnrollment(
        id=enrollment_id,
        label="station-9",
        tenant_id=uuid.uuid4(),
        profile_id=None,
        budget_tokens=1_000_000,
        budget_usd=50.0,
        budget_period="month",
        overflow_enabled=True,
    )
    seen: list[tuple[str, tuple]] = []

    class _FakeDB:
        async def fetch(self, sql: str, *a: Any):
            seen.append((sql, a))
            return []

        async def fetchval(self, sql: str, *a: Any):
            return 1

        async def fetchrow(self, sql: str, *a: Any):
            if "team_leader_key_prefix" in sql:
                return {"team_leader_key_prefix": "hllm-LD00"}
            return None

    async def fake_auth(plaintext: str):
        return enrollment if plaintext == "leader-key" else None

    async def fake_stamp(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(teams_mod, "authenticate_leader", fake_auth)
    monkeypatch.setattr(teams_mod, "stamp_leader_used", fake_stamp, raising=False)
    monkeypatch.setattr(routes_team_leader, "db", _FakeDB())
    monkeypatch.setattr(settings, "admin_api_keys", "")
    app = FastAPI()
    app.include_router(routes_team_leader.router)
    return TestClient(app, raise_server_exceptions=False), seen


def test_team_leader_usage_naive_datetime_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    tc, _ = _team_usage_app(monkeypatch)
    r = tc.get(
        "/team_leader/usage", params={"until": "2025-06-01T00:00:00"}, headers={"Authorization": "Bearer leader-key"}
    )
    assert r.status_code == 400


def test_team_leader_usage_span_over_366_days_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    tc, _ = _team_usage_app(monkeypatch)
    r = tc.get(
        "/team_leader/usage",
        params={"since": "2024-01-01T00:00:00Z", "until": "2025-06-01T00:00:00Z"},
        headers={"Authorization": "Bearer leader-key"},
    )
    assert r.status_code == 400


def test_team_leader_usage_default_window_bounds_plain_and_group_by(monkeypatch: pytest.MonkeyPatch) -> None:
    tc, seen = _team_usage_app(monkeypatch)
    h = {"Authorization": "Bearer leader-key"}
    r = tc.get("/team_leader/usage", headers=h)
    assert r.status_code == 200, r.text
    assert seen and "l.ts >=" in seen[-1][0]
    # the enrollment scope is the FIRST bound arg, the window bounds follow
    assert seen[-1][1][0] is not None

    seen.clear()
    r = tc.get("/team_leader/usage", params={"group_by": "key"}, headers=h)
    assert r.status_code == 200, r.text
    assert seen and "l.ts >=" in seen[-1][0] and "GROUP BY" in seen[-1][0]


# ---------------------------------------------------------------------------
# ADMIN-15: probe, detect-type and registry/refresh write admin audit rows
# ---------------------------------------------------------------------------


def _capture_routes_admin_audit(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _fake(request: Any, **kw: Any) -> None:
        calls.append(kw)

    monkeypatch.setattr(routes_admin, "_audit", _fake)
    return calls


def test_probe_model_writes_audit_row(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _capture_routes_admin_audit(monkeypatch)
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    ep = SimpleNamespace(
        base_url="http://vllm.test/v1",
        api_key_secret=None,
        auth_token_enc=None,
        model_type="chat",
    )

    class _Pool:
        def pick(self):
            return ep

    class _Router:
        def pool(self, _name: str):
            return _Pool()

    monkeypatch.setattr(routes_admin, "model_router", _Router())

    from pcai_llm.api import routes_proxy

    monkeypatch.setattr(routes_proxy, "_upstream_headers", lambda _ep, _rid: {})

    class _Resp:
        status_code = 200

    class _Client:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc: object):
            return False

        async def get(self, url: str, headers: dict[str, str] | None = None):
            return _Resp()

    monkeypatch.setattr(routes_admin, "upstream_client", _Client)

    app = FastAPI()
    app.include_router(routes_admin.router)
    tc = TestClient(app, raise_server_exceptions=False)
    r = tc.post("/admin/models/m1/probe", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    probes = [c for c in audit if c.get("action") == "model.probe"]
    assert len(probes) == 1
    assert probes[0]["resource_id"] == "m1"
    assert probes[0]["details"]["ok"] is True
    assert probes[0]["details"]["status_code"] == 200


def test_probe_model_failure_still_audits(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx2

    audit = _capture_routes_admin_audit(monkeypatch)
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    ep = SimpleNamespace(base_url="http://vllm.test/v1", api_key_secret=None, auth_token_enc=None, model_type="chat")

    class _Pool:
        def pick(self):
            return ep

    class _Router:
        def pool(self, _name: str):
            return _Pool()

    monkeypatch.setattr(routes_admin, "model_router", _Router())

    from pcai_llm.api import routes_proxy

    monkeypatch.setattr(routes_proxy, "_upstream_headers", lambda _ep, _rid: {})

    class _Client:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc: object):
            return False

        async def get(self, url: str, headers: dict[str, str] | None = None):
            raise httpx2.HTTPError("boom")

    monkeypatch.setattr(routes_admin, "upstream_client", _Client)

    app = FastAPI()
    app.include_router(routes_admin.router)
    tc = TestClient(app, raise_server_exceptions=False)
    r = tc.post("/admin/models/m1/probe", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is False
    probes = [c for c in audit if c.get("action") == "model.probe"]
    assert len(probes) == 1
    assert probes[0]["details"]["ok"] is False


def test_detect_type_writes_audit_row(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _capture_routes_admin_audit(monkeypatch)
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    ep = SimpleNamespace(base_url="http://vllm.test/v1", api_key_secret=None, auth_token_enc=None, model_type=None)

    class _Pool:
        def pick(self):
            return ep

    class _Router:
        def pool(self, _name: str):
            return _Pool()

    monkeypatch.setattr(routes_admin, "model_router", _Router())

    async def _fake_probe(base_url: str, secret: Any, enc: Any) -> Any:
        return SimpleNamespace(served_id="m1-prod", type="chat", reason="ok", evidence={"chat": 200})

    monkeypatch.setattr(routes_admin, "_probe_endpoint_type", _fake_probe)

    app = FastAPI()
    app.include_router(routes_admin.router)
    tc = TestClient(app, raise_server_exceptions=False)
    r = tc.post("/admin/models/m1/detect-type", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    det = [c for c in audit if c.get("action") == "model.detect"]
    assert len(det) == 1
    assert det[0]["resource_id"] == "m1"
    assert det[0]["details"]["type"] == "chat"


def test_registry_refresh_writes_audit_row(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _capture_routes_admin_audit(monkeypatch)
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    monkeypatch.setattr(routes_admin.registry, "refresh", lambda: _noop_async())
    monkeypatch.setattr(routes_admin.registry, "mcp_servers", lambda: _async_list([]))
    monkeypatch.setattr(routes_admin.model_router, "models", lambda: ["m1", "m2"])
    monkeypatch.setattr(routes_admin, "_guardrail_spec_cache_clear", lambda: None)
    from pcai_llm.api import routes_proxy

    monkeypatch.setattr(routes_proxy, "catalog_cache_clear", lambda: None)

    app = FastAPI()
    app.include_router(routes_admin.router)
    tc = TestClient(app, raise_server_exceptions=False)
    r = tc.post("/admin/registry/refresh", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    refresh = [c for c in audit if c.get("action") == "registry.refresh"]
    assert len(refresh) == 1
    assert refresh[0]["details"]["models"] == 2
    assert refresh[0]["details"]["mcp_servers"] == 0


async def _async_list(v: list[Any]) -> list[Any]:
    return v


# ---------------------------------------------------------------------------
# CORE-3: /admin/audit/chain never 500s — unknown anchor statuses rank
#         as the MOST severe, so a tamper verdict reaches the operator
# ---------------------------------------------------------------------------


def _audit_chain_app(monkeypatch: pytest.MonkeyPatch, admin: dict[str, Any], mcp: dict[str, Any]) -> Any:
    from pcai_llm.core import chain_audit

    async def _admin() -> dict[str, Any]:
        return admin

    async def _mcp() -> dict[str, Any]:
        return mcp

    monkeypatch.setattr(chain_audit, "verify_admin_audit_chain", _admin)
    monkeypatch.setattr(chain_audit, "verify_mcp_call_chain", _mcp)
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    app = FastAPI()
    app.include_router(routes_admin.router)
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("admin_status", "mcp_status", "expected"),
    [
        # the real _anchor_verdict vocabulary (chain_audit.py) — every one of
        # which used to 500 the endpoint via min(...index) on a missing key
        ("anchored", "anchored", "anchored"),
        ("stale", "anchored", "stale"),
        ("empty-trail", "anchored", "empty-trail"),
        ("trail-wiped", "anchored", "trail-wiped"),
        ("anchor-missing", "anchored", "anchor-missing"),
        ("anchor-invalid", "anchored", "anchor-invalid"),
        ("anchor-mismatch", "anchored", "anchor-mismatch"),
        ("no-master-key", "anchored", "no-master-key"),
        ("unavailable", "anchored", "unavailable"),
        ("anchor-invalid", "anchor-mismatch", "anchor-mismatch"),
        ("trail-wiped", "anchor-missing", "trail-wiped"),
        ("anchored", "empty-trail", "empty-trail"),
        # worst-of ordering among the formerly-500ing statuses
        ("empty-trail", "trail-wiped", "trail-wiped"),
        # a status this build has never seen fails CLOSED (most severe)
        ("anchor-from-the-future", "anchor-mismatch", "anchor-from-the-future"),
        ("anchored", "anchor-from-the-future", "anchor-from-the-future"),
    ],
)
def test_audit_chain_anchor_rollup_never_500s(
    monkeypatch: pytest.MonkeyPatch, admin_status: str, mcp_status: str, expected: str
) -> None:
    admin = {"ok": True, "anchored": True, "anchor_status": admin_status}
    mcp = {"ok": True, "anchored": True, "anchor_status": mcp_status}
    tc = _audit_chain_app(monkeypatch, admin, mcp)
    r = tc.get("/admin/audit/chain", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.json()["anchor_status"] == expected


# ---------------------------------------------------------------------------
# CORE-9: deleting a profile referenced by an enrollment is refused;
#         a successful delete invalidates both caches
# ---------------------------------------------------------------------------


def _profile_delete_app(monkeypatch: pytest.MonkeyPatch, *, users: int, enrollments: int):
    executed: list[tuple[str, tuple]] = []
    pid = uuid.uuid4()

    class _FakeDB:
        async def fetchval(self, sql: str, *a: Any):
            if "SELECT 1 FROM profiles" in sql:
                return 1
            if "count(*) FROM users" in sql:
                return users
            if "count(*) FROM enrollments" in sql:
                return enrollments
            return 1

        async def execute(self, sql: str, *a: Any):
            executed.append((sql, a))
            return "DELETE 1"

    monkeypatch.setattr(routes_admin, "db", _FakeDB())
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")

    async def _fake_audit(request: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(routes_admin, "_audit", _fake_audit)
    teams_invalidated: list[Any] = []
    monkeypatch.setattr(routes_admin.teams, "invalidate", lambda eid=None: teams_invalidated.append(eid))
    from pcai_llm.core import model_routing

    routing_cleared: list[int] = []
    monkeypatch.setattr(model_routing, "clear_policy_cache", lambda: routing_cleared.append(1))

    app = FastAPI()
    app.include_router(routes_admin.router)
    return TestClient(app, raise_server_exceptions=False), pid, executed, teams_invalidated, routing_cleared


def test_delete_profile_refused_when_enrollment_references(monkeypatch: pytest.MonkeyPatch) -> None:
    tc, pid, executed, teams_invalidated, routing_cleared = _profile_delete_app(monkeypatch, users=0, enrollments=2)
    r = tc.delete(f"/admin/profiles/{pid}", headers=ADMIN_H)
    assert r.status_code == 409
    assert "2 enrollment" in r.json()["detail"]
    assert not any("DELETE FROM profiles" in sql for sql, _ in executed)
    assert teams_invalidated == []
    assert routing_cleared == []


def test_delete_profile_success_invalidates_both_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    tc, pid, executed, teams_invalidated, routing_cleared = _profile_delete_app(monkeypatch, users=0, enrollments=0)
    r = tc.delete(f"/admin/profiles/{pid}", headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert any("DELETE FROM profiles" in sql for sql, _ in executed)
    assert teams_invalidated == [None]
    assert routing_cleared == [1]


# ---------------------------------------------------------------------------
# ENR-1: the name-allocation retry works INSIDE the redeem transaction
# ---------------------------------------------------------------------------


def test_create_enroll_user_suffix_retry_uses_on_conflict() -> None:
    """A colliding (tenant_id, name) must not abort the redeem transaction:
    the INSERT carries ON CONFLICT DO NOTHING RETURNING, so a no-row answer
    is the retry signal rather than a UniqueViolationError that poisons
    the tx."""
    import asyncio

    class _FakeConn:
        def __init__(self, taken: set[str]) -> None:
            self.taken = taken
            self.attempts: list[str] = []
            self.sql: list[str] = []

        async def fetchrow(self, sql: str, *a: Any):
            self.sql.append(sql)
            assert "ON CONFLICT (tenant_id, name) DO NOTHING" in sql
            candidate = a[1]
            self.attempts.append(candidate)
            if candidate in self.taken:
                return None  # DO NOTHING hit the unique index
            return {"id": uuid.uuid4(), "name": candidate}

    conn = _FakeConn({"Alice"})
    out = asyncio.run(routes_enroll._create_enroll_user(uuid.uuid4(), "Alice", conn=conn))

    assert conn.attempts[0] == "Alice"
    assert conn.attempts[1].startswith("Alice-")
    assert out["name"] == conn.attempts[1]
    assert len(conn.attempts) == 2


# ---------------------------------------------------------------------------
# ENR-2: an explicit ACL whose registered set is empty fails CLOSED —
#        never mints an allow-all key
# ---------------------------------------------------------------------------


class _EnrollConn:
    def __init__(self, db: _EnrollDB) -> None:
        self._db = db

    def transaction(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: object):
        return False

    async def fetchrow(self, sql: str, *a: Any):
        return await self._db.fetchrow(sql, *a)

    async def fetchval(self, sql: str, *a: Any):
        return await self._db.fetchval(sql, *a)

    async def execute(self, sql: str, *a: Any):
        self._db.executed.append((sql, a))
        return "UPDATE 1"

    async def executemany(self, sql: str, args: Any):
        self._db.bulk.append((sql, list(args)))


class _EnrollDB:
    """Minimal redeem-path fake: the atomic code-consumption UPDATE hands
    back the enrollment row; the profile seed SELECT returns an EMPTY
    model_order; INSERT INTO users must never be reached on the refusal
    path."""

    def __init__(self) -> None:
        self.redeemed = {
            "id": uuid.uuid4(),
            "tenant_id": uuid.uuid4(),
            "profile_id": uuid.uuid4(),
            "model_acl_mode": "explicit",
            "allowed_models": ["Decommissioned-9B"],
        }
        self.profile = {
            "id": self.redeemed["profile_id"],
            "name": "starter",
            "defaults_json": "{}",
            "model_order": [],
        }
        self.executed: list[tuple[str, tuple]] = []
        self.fetchrows: list[tuple[str, tuple]] = []
        self.bulk: list[tuple[str, list]] = []

    def acquire(self) -> _EnrollConn:
        return _EnrollConn(self)

    async def fetchrow(self, sql: str, *a: Any):
        self.fetchrows.append((sql, a))
        if "UPDATE enrollments SET uses" in sql:
            return dict(self.redeemed)
        if "FROM profiles WHERE id" in sql:
            return dict(self.profile)
        if "INSERT INTO users" in sql:
            raise AssertionError("user INSERT reached on the fail-closed path")
        if "INSERT INTO api_keys" in sql:
            raise AssertionError("key INSERT reached on the fail-closed path")
        return None

    async def fetchval(self, sql: str, *a: Any):
        if "FROM tenants" in sql:
            return "acme"
        return 1


def test_redeem_explicit_acl_fail_closed_when_everything_decommissioned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pcai_llm.core.enroll_memory as enroll_memory_mod
    import pcai_llm.core.keys as keys_mod

    fake = _EnrollDB()
    monkeypatch.setattr(routes_enroll, "db", fake)
    monkeypatch.setattr(keys_mod, "db", fake)
    monkeypatch.setattr(enroll_memory_mod, "db", fake)
    monkeypatch.setattr(routes_enroll.model_router, "models", lambda: ["Qwen3.8-27B"])
    routes_enroll._redeem_attempts.clear()

    app = FastAPI()
    app.include_router(routes_enroll.router)
    tc = TestClient(app, raise_server_exceptions=False)
    r = tc.post("/v1/enroll", json={"code": routes_enroll.generate_code(), "name": "Bob"})
    assert r.status_code == 409
    assert "decommissioned" in r.json()["detail"].lower()
    # fail closed: NOTHING minted, NOTHING written beyond the (rolled-back) use claim
    assert not any("INSERT INTO api_keys" in sql for sql, _ in fake.executed)
    assert not any("INSERT INTO api_keys" in sql for sql, _ in fake.fetchrows)


# ---------------------------------------------------------------------------
# ADMIN-8: model.upsert audit derives the credential tri-state from the
#          DB outcome — a clear is never recorded as set:true
# ---------------------------------------------------------------------------


def test_model_upsert_audit_clear_is_not_reported_as_set(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _capture_routes_admin_audit(monkeypatch)
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    monkeypatch.setattr(settings, "secrets_master_key", "audit-test-master")
    monkeypatch.setattr(secretbox, "_fernet", None)

    class _Conn:
        def __init__(self, db: _EndpointsDB) -> None:
            self._db = db

        def transaction(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc: object):
            return False

        async def execute(self, sql: str, *a: Any):
            return await self._db.execute(sql, *a)

        async def fetch(self, sql: str, *a: Any):
            return await self._db.fetch(sql, *a)

        async def fetchrow(self, sql: str, *a: Any):
            return None

    class _EndpointsDB:
        def __init__(self) -> None:
            self.rows: dict[tuple[str, str], dict[str, Any]] = {
                ("glm", "http://glm.test/v1"): {"auth_token_enc": "enc-keep"},
            }

        def acquire(self):
            return _Conn(self)

        async def execute(self, sql: str, *a: Any):
            if "INSERT INTO model_endpoints" in sql and "auth_token_enc" in sql.split("VALUES")[0]:
                model, url, pri, weight, secret, enc, mtype = a
                row = self.rows.setdefault((model, url), {"auth_token_enc": None})
                row.update(
                    priority=pri,
                    weight=weight,
                    api_key_secret=secret,
                    auth_token_enc=(None if enc in ("", None) else enc),
                    model_type=mtype,
                )
                return "INSERT 0 1"
            if "INSERT INTO model_endpoints" in sql:
                model, url, pri, weight, secret, mtype = a
                row = self.rows.setdefault((model, url), {"auth_token_enc": None})
                row.update(priority=pri, weight=weight, api_key_secret=secret, model_type=mtype)
                return "INSERT 0 1"
            if "DELETE FROM model_endpoints" in sql:
                model, urls = a
                for key in [k for k in self.rows if k[0] == model and k[1] not in urls]:
                    del self.rows[key]
                return "DELETE 1"
            return "OK"

        async def fetch(self, sql: str, *a: Any):
            if "FROM model_endpoints" in sql and "WHERE model_name = $1" in sql:
                return [
                    {
                        "base_url": url,
                        "priority": r.get("priority", 0),
                        "weight": r.get("weight", 1),
                        "api_key_secret": r.get("api_key_secret"),
                        "auth_configured": r.get("auth_token_enc") is not None,
                        "model_type": r.get("model_type", "chat"),
                    }
                    for (m, url), r in self.rows.items()
                    if m == a[0]
                ]
            return []

    fake = _EndpointsDB()
    monkeypatch.setattr(routes_admin, "db", fake)
    monkeypatch.setattr(routes_admin, "_refresh_registry_best_effort", lambda: _noop_async())

    app = FastAPI()
    app.include_router(routes_admin.router)
    tc = TestClient(app, raise_server_exceptions=False)

    # explicit CLEAR: stored credential must be removed, and the audit must
    # NOT record set:true
    r = tc.post(
        "/admin/models",
        json={
            "model_name": "glm",
            "model_type": "chat",
            "endpoints": [{"base_url": "http://glm.test/v1", "api_key": ""}],
        },
        headers=ADMIN_H,
    )
    assert r.status_code == 200, r.text
    assert fake.rows[("glm", "http://glm.test/v1")]["auth_token_enc"] is None
    row = audit[-1]
    ep0 = row["details"]["endpoints"][0]
    assert ep0["panel_credential_set"] is False
    assert ep0["panel_credential_state"] == "cleared"
    assert ep0["panel_credential_cleared"] is True
    assert ep0["panel_credential_stored"] is False

    # typed key: set, stored, state set
    r = tc.post(
        "/admin/models",
        json={
            "model_name": "glm",
            "model_type": "chat",
            "endpoints": [{"base_url": "http://glm.test/v1", "api_key": "sk-live-value"}],
        },
        headers=ADMIN_H,
    )
    assert r.status_code == 200, r.text
    row = audit[-1]
    ep0 = row["details"]["endpoints"][0]
    assert ep0["panel_credential_set"] is True
    assert ep0["panel_credential_state"] == "set"
    assert ep0["panel_credential_stored"] is True

    # keep: field omitted -> state kept, stored reflects the DB outcome
    r = tc.post(
        "/admin/models",
        json={
            "model_name": "glm",
            "model_type": "chat",
            "endpoints": [{"base_url": "http://glm.test/v1", "api_key": None}],
        },
        headers=ADMIN_H,
    )
    assert r.status_code == 200, r.text
    row = audit[-1]
    ep0 = row["details"]["endpoints"][0]
    assert ep0["panel_credential_set"] is False
    assert ep0["panel_credential_state"] == "kept"
    assert ep0["panel_credential_stored"] is True
