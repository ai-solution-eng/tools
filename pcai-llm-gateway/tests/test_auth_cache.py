"""Short-TTL auth-key cache (perf round 2, 2026-12-20) — Task B2.

Pins the core.keys.authenticate cache contract:
- a successful lookup is cached by sha256(plaintext); the PLAINTEXT is never
  stored anywhere in the cache;
- failures (unknown / revoked / expired) are NEVER cached;
- an expired key is NEVER served from cache: expires_at is re-checked on every
  hit, an expired entry is dropped and treated as unauthenticated, and a cached
  entry's TTL is never extended past expires_at;
- invalidate_auth_cache() / any admin key write forces a fresh DB read on this
  pod (other pods converge within auth_cache_ttl_s = 2 s);
- TTL 0 disables the cache; the cache is keyed by the db-handle identity so a
  different fake handle never serves another handle's record.

Plus integration coverage of the routes_admin write-side invalidation hooks for
the auth cache AND the cascade profile-order cache.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_admin
from pcai_llm.config import settings
from pcai_llm.core import cascade as cascade_mod
from pcai_llm.core import keys

# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------

_ADMIN_H = {"Authorization": "Bearer admin-secret-123"}


@pytest.fixture(autouse=True)
def _clean_caches(monkeypatch: pytest.MonkeyPatch):
    """Deterministic TTLs + no cross-test cache leakage."""
    monkeypatch.setattr(settings, "auth_cache_ttl_s", 2.0)
    monkeypatch.setattr(settings, "profile_order_cache_ttl_s", 30.0)
    keys.invalidate_auth_cache()
    cascade_mod.invalidate_profile_order_cache()
    yield
    keys.invalidate_auth_cache()
    cascade_mod.invalidate_profile_order_cache()


def _row(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "name": "test-key",
        "key_prefix": "hllm-ABCD",
        "scopes": ["proxy", "mcp"],
        "allowed_models": [],
        "rate_limit_rpm": 60,
        "rate_limit_tpm": 100_000,
        "max_concurrent": 0,
        "expires_at": None,
        "revoked_at": None,
        "relay_default": False,
        "stream_pcai_events": True,
        "offpeak_fraction": None,
    }
    base.update(over)
    return base


class FakeDB:
    """Records authenticate() lookups; returns a canned row."""

    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self.row = row
        self.fetches = 0
        self.executes = 0

    async def fetchrow(self, sql: str, *args: Any):
        self.fetches += 1
        return self.row

    async def fetch(self, sql: str, *args: Any):
        return []

    async def execute(self, sql: str, *args: Any):
        self.executes += 1
        return "UPDATE 1"


@pytest.fixture
def auth_db(monkeypatch: pytest.MonkeyPatch):
    def _install(row: dict[str, Any] | None = None) -> FakeDB:
        fake = FakeDB(row)
        keys.invalidate_auth_cache()
        monkeypatch.setattr(keys, "db", fake)
        return fake

    return _install


def _freeze_monotonic(monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    monkeypatch.setattr(keys, "time", SimpleNamespace(monotonic=lambda: clock[0]))


def _freeze_now(monkeypatch: pytest.MonkeyPatch, clock: list[datetime]) -> None:
    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return clock[0]

    monkeypatch.setattr(keys, "datetime", _FrozenDateTime)


class _OrderFakeDB:
    """Minimal cascade.db fake for profile_order_for_key."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.reads = 0

    async def fetchrow(self, sql: str, *args: Any):
        self.reads += 1
        return {"model_order": list(self.order)}


class _AdminFakeDB:
    """Minimal routes_admin.db fake for key PATCH/DELETE + profile writes."""

    def __init__(self) -> None:
        self.key_id = uuid.uuid4()
        self.user_id = uuid.uuid4()
        self.profile_id = uuid.uuid4()
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(self, sql: str, *args: Any):
        return 1  # existence probes (_exists)

    async def fetch(self, sql: str, *args: Any):
        return []

    async def execute(self, sql: str, *args: Any):
        self.executed.append((sql, args))
        return "UPDATE 1"

    async def fetchrow(self, sql: str, *args: Any):
        if "FROM profiles WHERE name" in sql:
            return None  # POST /profiles: no stored row -> plain upsert
        if "INSERT INTO profiles" in sql:
            return {
                "id": self.profile_id,
                "name": args[0],
                "model_order": args[1],
                "defaults_json": args[2],
                "offpeak_fraction": args[3],
                "routing_policy": args[4],
                "routing_min_model": args[5],
                "tool_relay_budget": args[6],
            }
        if "UPDATE api_keys SET" in sql:
            return {
                "id": self.key_id,
                "user_id": self.user_id,
                "name": "renamed",
                "scopes": ["proxy"],
                "allowed_models": [],
                "rate_limit_rpm": 60,
                "rate_limit_tpm": 100_000,
                "max_concurrent": 0,
                "expires_at": None,
                "relay_default": False,
                "stream_pcai_events": True,
                "mcp_admin": False,
            }
        if "UPDATE users SET profile_id" in sql:
            return {"id": args[0], "tenant_id": uuid.uuid4(), "name": "u", "profile_id": args[1]}
        return None


@pytest.fixture
def admin_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    admin_db = _AdminFakeDB()

    async def _fake_audit(request: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(routes_admin, "_audit", _fake_audit)
    monkeypatch.setattr(routes_admin, "db", admin_db)
    app = FastAPI()
    app.include_router(routes_admin.router)
    return TestClient(app, raise_server_exceptions=False), admin_db


# ---------------------------------------------------------------------------
# B2: authenticate() cache contract
# ---------------------------------------------------------------------------


async def test_authenticate_success_is_cached_by_hash(auth_db) -> None:
    token = "hllm-test-plaintext"
    fake = auth_db(_row())
    first = await keys.authenticate(token)
    second = await keys.authenticate(token)
    assert first is not None and second is not None
    assert first.id == second.id and second.scopes == ["proxy", "mcp"]
    assert fake.fetches == 1, "the second authenticate must be served from the cache"
    assert keys.hash_key(token) in keys._auth_cache
    assert token not in keys._auth_cache, "the PLAINTEXT must never be a cache key"
    assert token not in repr(keys._auth_cache), "the plaintext must never be stored in the cache"


async def test_authenticate_cache_returns_caller_owned_copies(auth_db) -> None:
    """A cache hit must not hand two requests the SAME mutable lists."""
    fake = auth_db(_row())
    first = await keys.authenticate("tok")
    assert first is not None
    first.scopes.append("admin")
    first.allowed_models.append("llm-0")
    second = await keys.authenticate("tok")
    assert second is not None
    assert second.scopes == ["proxy", "mcp"]
    assert second.allowed_models == []
    assert fake.fetches == 1


async def test_invalidate_auth_cache_forces_reauth(auth_db) -> None:
    fake = auth_db(_row())
    await keys.authenticate("tok")
    await keys.authenticate("tok")
    assert fake.fetches == 1
    keys.invalidate_auth_cache()
    await keys.authenticate("tok")
    assert fake.fetches == 2


async def test_authenticate_failures_are_never_cached(auth_db) -> None:
    # Unknown key.
    unknown = auth_db(None)
    assert await keys.authenticate("unknown") is None
    assert await keys.authenticate("unknown") is None
    assert unknown.fetches == 2
    assert keys._auth_cache == {}
    # Revoked row.
    revoked = auth_db(_row(revoked_at=datetime.now(UTC)))
    assert await keys.authenticate("revoked") is None
    assert await keys.authenticate("revoked") is None
    assert revoked.fetches == 2
    # Expired row.
    expired = auth_db(_row(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    assert await keys.authenticate("expired") is None
    assert await keys.authenticate("expired") is None
    assert expired.fetches == 2
    assert keys._auth_cache == {}, "no failure may populate the cache"


async def test_expired_key_is_never_served_from_cache(auth_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monotonic_clock = [1000.0]
    wall_clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    _freeze_monotonic(monkeypatch, monotonic_clock)
    _freeze_now(monkeypatch, wall_clock)
    monkeypatch.setattr(settings, "auth_cache_ttl_s", 60.0)
    fake = auth_db(_row(expires_at=wall_clock[0] + timedelta(seconds=5)))

    assert await keys.authenticate("tok") is not None
    assert fake.fetches == 1
    entry = keys._auth_cache[keys.hash_key("tok")]
    assert entry[0] <= monotonic_clock[0] + 5.0, "the cached TTL must not be extended past expires_at"

    # Still well inside the 60s cache TTL, but the key has now passed expires_at:
    # the HIT re-checks expires_at, drops the entry, and refuses WITHOUT a DB read.
    monotonic_clock[0] += 1.0
    wall_clock[0] += timedelta(seconds=6)
    assert await keys.authenticate("tok") is None, "an expired key must never be served from cache"
    assert fake.fetches == 1, "the expiry re-check happens on the hit (no DB round-trip)"
    assert keys.hash_key("tok") not in keys._auth_cache, "the expired entry is dropped"


async def test_auth_cache_ttl_expiry_rereads(auth_db, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [500.0]
    _freeze_monotonic(monkeypatch, clock)
    fake = auth_db(_row())
    await keys.authenticate("tok")
    clock[0] += 1.9
    await keys.authenticate("tok")
    assert fake.fetches == 1, "still fresh at 1.9s of a 2.0s TTL"
    clock[0] += 0.2  # 2.1s > 2.0s
    await keys.authenticate("tok")
    assert fake.fetches == 2, "the expired entry must be re-read from the DB"


async def test_auth_cache_ttl_zero_bypasses_cache(auth_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "auth_cache_ttl_s", 0.0)
    fake = auth_db(_row())
    await keys.authenticate("tok")
    await keys.authenticate("tok")
    assert fake.fetches == 2
    assert keys._auth_cache == {}, "TTL 0 must not store anything"


async def test_auth_cache_is_keyed_by_db_handle_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    keys.invalidate_auth_cache()
    fake_a = FakeDB(_row(name="a"))
    fake_b = FakeDB(_row(name="b"))
    monkeypatch.setattr(keys, "db", fake_a)
    rec = await keys.authenticate("tok")
    assert rec is not None and rec.name == "a"
    monkeypatch.setattr(keys, "db", fake_b)
    rec = await keys.authenticate("tok")
    assert rec is not None and rec.name == "b"
    assert fake_a.fetches == 1 and fake_b.fetches == 1
    # fake_b's entry is the live one: a second read on fake_b hits it...
    rec = await keys.authenticate("tok")
    assert rec is not None and rec.name == "b"
    assert fake_b.fetches == 1
    # ...and switching back to fake_a re-reads (fake_b's entry must not serve it).
    monkeypatch.setattr(keys, "db", fake_a)
    rec = await keys.authenticate("tok")
    assert rec is not None and rec.name == "a"
    assert fake_a.fetches == 2


async def test_authenticate_does_not_store_a_pre_invalidation_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """An admin revoke landing mid-read must not let the in-flight read cache
    the pre-revoke record for a full TTL."""
    keys.invalidate_auth_cache()

    class _RevokedMidReadDB(FakeDB):
        async def fetchrow(self, sql: str, *args: Any):
            keys.invalidate_auth_cache()
            return await super().fetchrow(sql, *args)

    fake = _RevokedMidReadDB(_row())
    monkeypatch.setattr(keys, "db", fake)
    rec = await keys.authenticate("tok")
    assert rec is not None
    assert keys._auth_cache == {}, "the stale pre-invalidation record must not be cached"


async def test_revoke_key_invalidates_the_auth_cache(auth_db) -> None:
    """ANY revoke door (core.keys.revoke_key) must drop the local cache."""
    fake = auth_db(_row())
    await keys.authenticate("tok")
    await keys.authenticate("tok")
    assert fake.fetches == 1
    assert await keys.revoke_key(uuid.uuid4()) is True
    assert keys._auth_cache == {}
    await keys.authenticate("tok")
    assert fake.fetches == 2


# ---------------------------------------------------------------------------
# admin write-side invalidation hooks (routes_admin)
# ---------------------------------------------------------------------------


def test_admin_key_patch_invalidates_auth_cache(admin_env, monkeypatch: pytest.MonkeyPatch) -> None:
    tc, admin_db = admin_env
    auth_fake = FakeDB(_row())
    keys.invalidate_auth_cache()
    monkeypatch.setattr(keys, "db", auth_fake)
    token = "hllm-patch-me"
    assert asyncio.run(keys.authenticate(token)) is not None
    assert asyncio.run(keys.authenticate(token)) is not None
    assert auth_fake.fetches == 1

    r = tc.patch(f"/admin/keys/{admin_db.key_id}", json={"name": "renamed"}, headers=_ADMIN_H)
    assert r.status_code == 200, r.text
    assert keys._auth_cache == {}, "PATCH /admin/keys must drop the local auth cache"
    asyncio.run(keys.authenticate(token))
    assert auth_fake.fetches == 2, "the next authenticate re-reads the patched row"


def test_admin_key_delete_invalidates_auth_cache(admin_env, monkeypatch: pytest.MonkeyPatch) -> None:
    tc, admin_db = admin_env
    key_fake = FakeDB(_row())
    keys.invalidate_auth_cache()
    monkeypatch.setattr(keys, "db", key_fake)
    token = "hllm-revoke-me"
    assert asyncio.run(keys.authenticate(token)) is not None
    assert asyncio.run(keys.authenticate(token)) is not None
    assert key_fake.fetches == 1

    r = tc.delete(f"/admin/keys/{admin_db.key_id}", headers=_ADMIN_H)
    assert r.status_code == 200, r.text
    assert keys._auth_cache == {}, "DELETE /admin/keys must drop the local auth cache"


def test_admin_user_profile_write_invalidates_profile_order_cache(admin_env, monkeypatch: pytest.MonkeyPatch) -> None:
    tc, admin_db = admin_env
    order_db = _OrderFakeDB(["llm-0", "llm-1"])
    cascade_mod.invalidate_profile_order_cache()
    monkeypatch.setattr(cascade_mod, "db", order_db)
    key_id = uuid.uuid4()
    assert asyncio.run(cascade_mod.profile_order_for_key(key_id)) == ["llm-0", "llm-1"]
    assert asyncio.run(cascade_mod.profile_order_for_key(key_id)) == ["llm-0", "llm-1"]
    assert order_db.reads == 1

    r = tc.put(
        f"/admin/users/{admin_db.user_id}/profile",
        json={"profile_id": str(admin_db.profile_id)},
        headers=_ADMIN_H,
    )
    assert r.status_code == 200, r.text
    assert cascade_mod._order_cache == {}, "PUT /admin/users/{id}/profile must drop the ordering cache"
    asyncio.run(cascade_mod.profile_order_for_key(key_id))
    assert order_db.reads == 2


def test_admin_profile_upsert_invalidates_profile_order_cache(admin_env, monkeypatch: pytest.MonkeyPatch) -> None:
    tc, _admin_db = admin_env
    order_db = _OrderFakeDB(["llm-0"])
    cascade_mod.invalidate_profile_order_cache()
    monkeypatch.setattr(cascade_mod, "db", order_db)
    key_id = uuid.uuid4()
    asyncio.run(cascade_mod.profile_order_for_key(key_id))
    assert cascade_mod._order_cache

    r = tc.post("/admin/profiles", json={"name": "p-new", "model_order": ["llm-0", "llm-1"]}, headers=_ADMIN_H)
    assert r.status_code == 201, r.text
    assert cascade_mod._order_cache == {}, "POST /admin/profiles must drop the ordering cache"


def test_key_and_profile_write_endpoints_call_the_invalidator() -> None:
    """WIRING GUARD: every key/profile write path that can change a KeyRecord
    or a key's profile ordering must call the invalidation helper.

    Source assertion, same discipline as test_sticky_routing's invalidator
    wiring guards: the caches are worthless if a write path forgets to clear
    them. (The integration tests above cover representative paths end-to-end.)
    """
    from pathlib import Path

    src = Path("src/pcai_llm/api/routes_admin.py").read_text()
    for func in (
        "async def create_key_endpoint",
        "async def revoke_key_endpoint",
        "async def patch_key",
        "async def rotate_key",
        "async def set_self_mint_eligibility",
        "async def replace_budgets",
        "async def bind_sso_users",
        "async def put_mcp_grants",
        "async def patch_mcp_grants_server",
        "async def copy_mcp_grants_from",
        "async def apply_profile_to_key",
        "async def create_profile",
        "async def propagate_profile_limits",
        "async def propagate_profile_grants",
        "async def delete_profile",
        "async def assign_profile",
    ):
        start = src.index(func)
        end = src.find("\n\n\n", start)
        body = src[start : end if end != -1 else len(src)]
        assert "_invalidate_key_caches()" in body, f"{func} must drop the auth/ordering caches"

    # Self-mint rotate/revoke lives in routes_enroll (not routes_admin): it
    # revokes the OLD key with raw SQL and may re-scope the user's profile, so
    # it must drop both caches itself or the old plaintext keeps authenticating
    # on this pod for a full TTL.
    enroll_src = Path("src/pcai_llm/api/routes_enroll.py").read_text()
    start = enroll_src.index("async def create_key_for_me")
    end = enroll_src.find("\n\n\n", start)
    enroll_body = enroll_src[start : end if end != -1 else len(enroll_src)]
    assert "invalidate_auth_cache()" in enroll_body
    assert "invalidate_profile_order_cache()" in enroll_body

    # Team-leader PATCH mutates limits/expiry in place on its own router.
    leader_src = Path("src/pcai_llm/api/routes_team_leader.py").read_text()
    start = leader_src.index("async def patch_team_key")
    end = leader_src.find("\n\n\n", start)
    leader_body = leader_src[start : end if end != -1 else len(leader_src)]
    assert "invalidate_auth_cache()" in leader_body
