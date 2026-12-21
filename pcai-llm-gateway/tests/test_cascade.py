"""Budget-driven cascade resolution tests.

Pure-logic + mocked-db coverage of the profile ordering semantics: pinned
never cascades, exhausted falls through in order, ACL boundary holds, and
full-exhaustion produces a per-candidate breakdown.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from pcai_llm.config import settings
from pcai_llm.core import cascade as cascade_mod
from pcai_llm.core.cascade import classify_request, resolve_cascade

REGISTERED = {"llm-0", "llm-1", "llm-2"}


class FakeDB:
    def __init__(self, order: list[str], budget_ok: dict[str, bool] | None = None) -> None:
        self.order = order
        self.budget_ok = budget_ok or {}
        self.order_reads = 0  # profile_order_for_key reads (the B2 hot-path query)

    async def fetchrow(self, sql: str, *args: Any):
        if "profiles" in sql:
            self.order_reads += 1
            return {"model_order": self.order} if self.order else None
        return None

    async def fetch(self, sql: str, *args: Any):
        return []


@pytest.fixture
def patch_db(monkeypatch: pytest.MonkeyPatch):
    def _install(order: list[str], budget_ok: dict[str, bool] | None = None):
        fake = FakeDB(order, budget_ok)
        # The profile-order TTL cache is module-global: clear it on every
        # install so a test's ordering can never be served from another's
        # entry (the db-handle identity check protects too; this is belt and
        # braces, matching the model_fallbacks test fixture).
        cascade_mod.invalidate_profile_order_cache()
        monkeypatch.setattr(cascade_mod, "db", fake)
        # check_budgets (imported by value into cascade) uses core.budgets'
        # own module-level db handle — patch it to the same fake so the
        # no-budgets-configured path (all headroom) resolves in-memory.
        import pcai_llm.core.budgets as budgets_mod

        monkeypatch.setattr(budgets_mod, "db", fake)
        return fake

    return _install


# --- classification (pure) ---


def test_classify_pinned() -> None:
    assert classify_request("llm-1", REGISTERED, []) == "pinned"


def test_classify_alias() -> None:
    assert classify_request("auto", REGISTERED, []) == "alias"


def test_classify_forbidden() -> None:
    assert classify_request("llm-0", REGISTERED, ["llm-1"]) == "forbidden"


def test_classify_unregistered_is_alias() -> None:
    # classifier is ordering-agnostic; unregistered → alias (caller decides
    # 404 when no ordering exists)
    assert classify_request("ghost", REGISTERED, []) == "alias"


# --- resolution (mocked db) ---


async def test_pinned_no_ordering_serves_direct(patch_db) -> None:
    patch_db(order=[])
    res = await resolve_cascade(uuid.uuid4(), "llm-0", REGISTERED, [], 100)
    assert res.ok and res.model == "llm-0"


async def test_pinned_ignores_ordering(patch_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pinned request NEVER cascades, even when the profile has an order."""
    patch_db(order=["llm-2", "llm-1"])
    res = await resolve_cascade(uuid.uuid4(), "llm-1", REGISTERED, [], 100)
    assert res.ok and res.model == "llm-1"  # served directly, no budget walk


async def test_alias_walks_ordering(patch_db, monkeypatch: pytest.MonkeyPatch) -> None:
    patch_db(order=["llm-0", "llm-1"])

    # first candidate exhausted → falls to second
    async def exhausted(key_id, model, est=0):
        class R:
            ok = False
            reason = "monthly budget exceeded"

        return R()

    monkeypatch.setattr(cascade_mod, "check_budgets", exhausted)
    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, [], 100)
    assert not res.ok and res.attempts and res.attempts[0]["model"] == "llm-0"


async def test_alias_first_with_headroom_wins(patch_db) -> None:
    patch_db(order=["llm-0", "llm-1"])  # no budgets configured → all ok
    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, [], 100)
    assert res.ok and res.model == "llm-0"


async def test_acl_boundary_holds_in_cascade(patch_db) -> None:
    """The ordering is a preference; allowed_models is a hard boundary."""
    patch_db(order=["llm-0", "llm-2"])
    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, ["llm-2"], 100)
    assert res.ok and res.model == "llm-2"  # llm-0 skipped (not allowed)


async def test_all_exhausted_gives_breakdown(patch_db, monkeypatch: pytest.MonkeyPatch) -> None:
    patch_db(order=["llm-0", "llm-1"])

    async def exhausted(key_id, model, est=0):
        class R:
            ok = False
            reason = f"{model} monthly budget exceeded"

        return R()

    monkeypatch.setattr(cascade_mod, "check_budgets", exhausted)
    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, [], 100)
    assert not res.ok
    assert res.attempts is not None
    assert [a["model"] for a in res.attempts] == ["llm-0", "llm-1"]
    assert all(a["status"] == "budget_exhausted" for a in res.attempts)


# --- B2: pinned resolve_cascade skips the profile-order read when allowed ---


async def test_pinned_need_order_false_skips_order_read(patch_db) -> None:
    """Hot-path perf contract (B2): a pinned request with budget headroom and
    ``need_order=False`` never reads the key's profile ordering, and returns
    an empty order (there is nothing to carry)."""
    fake = patch_db(order=["llm-2", "llm-1"])
    res = await resolve_cascade(uuid.uuid4(), "llm-0", REGISTERED, [], 100, need_order=False)
    assert res.ok and res.model == "llm-0"
    assert res.order == [], "no ordering was read, so none is carried"
    assert res.gate is not None and res.gate.ok, "the pinned gate still rides the Resolution"
    assert fake.order_reads == 0, "pinned headroom fast path must not query the profile"


async def test_pinned_need_order_default_reads_order_once(patch_db) -> None:
    """Default ``need_order=True`` preserves every existing caller: a pinned
    resolution still carries the ordering (relay mid-loop budget failover
    walks it)."""
    fake = patch_db(order=["llm-2", "llm-1"])
    res = await resolve_cascade(uuid.uuid4(), "llm-1", REGISTERED, [], 100)
    assert res.ok and res.model == "llm-1" and res.order == ["llm-2", "llm-1"]
    assert fake.order_reads == 1


async def test_pinned_budget_exhausted_promotes_even_with_need_order_false(
    patch_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """need_order only skips the HEADROOM fast path: when the pinned gate
    refuses, the ordering is fetched lazily and the budget promotion walk
    runs unchanged (even though need_order=False)."""
    fake = patch_db(order=["llm-2", "llm-1"])

    async def exhausted_for_pinned(key_id, model, est=0):
        class R:
            ok = model != "llm-0"
            reason = "llm-0 monthly budget exceeded"

        return R()

    monkeypatch.setattr(cascade_mod, "check_budgets", exhausted_for_pinned)
    res = await resolve_cascade(uuid.uuid4(), "llm-0", REGISTERED, [], 100, need_order=False)
    assert res.ok and res.model == "llm-2", "budget exhaustion on the pin promotes to the ordering head"
    assert res.order == ["llm-2", "llm-1"]
    assert fake.order_reads == 1, "the refusal forces the one lazy ordering read"


async def test_pinned_budget_exhausted_no_ordering_keeps_legacy_direct(
    patch_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused pin on an UNPROFILED key still serves as-is: the legacy
    0.1 direct branch (``if not order: if pinned: return True``) ran before
    the budget check, and the restructure preserves that outcome."""
    fake = patch_db(order=[])

    async def exhausted(key_id, model, est=0):
        class R:
            ok = False
            reason = "monthly budget exceeded"

        return R()

    monkeypatch.setattr(cascade_mod, "check_budgets", exhausted)
    res = await resolve_cascade(uuid.uuid4(), "llm-0", REGISTERED, [], 100, need_order=False)
    assert res.ok and res.model == "llm-0" and res.order == []
    assert res.gate is None, "the legacy no-profile direct return carries no gate"
    assert fake.order_reads == 1, "the refusal reads the ordering to discover there is none"


async def test_forbidden_model_does_not_read_order(patch_db) -> None:
    """A forbidden model is refused WITHOUT reading the profile ordering
    (classification now runs first)."""
    fake = patch_db(order=["llm-0", "llm-1"])
    res = await resolve_cascade(uuid.uuid4(), "llm-0", REGISTERED, ["llm-1"], 100)
    assert not res.ok and "not allowed" in res.reason
    assert fake.order_reads == 0


async def test_alias_still_reads_order_with_need_order_false(patch_db) -> None:
    """need_order only applies to the PINNED fast path: an alias always needs
    the ordering for its walk (and for the plain-path ordering tail)."""
    fake = patch_db(order=["llm-0", "llm-1"])
    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, [], 100, need_order=False)
    assert res.ok and res.model == "llm-0" and res.order == ["llm-0", "llm-1"]
    assert fake.order_reads == 1


async def test_unregistered_ordering_entry_skipped(patch_db) -> None:
    patch_db(order=["ghost", "llm-1"])
    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, [], 100)
    assert res.ok and res.model == "llm-1"


async def test_no_ordering_alias_404(patch_db) -> None:
    patch_db(order=[])
    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, [], 100)
    assert not res.ok and "not registered" in res.reason


async def test_unprofiled_key_direct_path(patch_db) -> None:
    """No profile at all → identical to 0.1 behavior (direct resolution)."""
    patch_db(order=[])
    res = await resolve_cascade(uuid.uuid4(), "llm-2", REGISTERED, [], 100)
    assert res.ok and res.model == "llm-2"


async def test_resolution_carries_order(patch_db) -> None:
    """The resolved ordering rides the Resolution — the relay's mid-loop
    budget failover walks it for PINNED requests too (the 'GLM budget dies
    mid-turn → flow into Qwen' fix). Zero extra queries: resolve_cascade
    already fetched the order for its own walk."""
    patch_db(order=["llm-0", "llm-1"])
    res = await resolve_cascade(uuid.uuid4(), "llm-0", REGISTERED, [], 100)  # pinned, headroom
    assert res.ok and res.model == "llm-0" and res.order == ["llm-0", "llm-1"]

    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, [], 100)  # alias cascade
    assert res.ok and res.model == "llm-0" and res.order == ["llm-0", "llm-1"]

    patch_db(order=[])
    res = await resolve_cascade(uuid.uuid4(), "llm-0", REGISTERED, [], 100)
    assert res.ok and res.order == []


# --- chat-only walk (2026-10-29: "auto -> only chat models") -----------------
#
# REGRESSION CLASS: a profile's model_order is BOTH the chat cascade AND the
# source of every enrolled key's allowed_models, so it legitimately carries
# embedding/reranker pools (the seeder's default profile ships the embedding
# model in it). Before this, ``auto`` walked the whole list, could resolve
# onto an embedding pool, and the chat path then refused the request
# ("is a embedding endpoint, not chat") instead of falling through to the next
# chat model with headroom.


@pytest.fixture
def chat_and_embed_router(monkeypatch: pytest.MonkeyPatch):
    """llm-1 serves CHAT, llm-2 serves EMBEDDING — one registry, two types."""
    from pcai_llm.routing.router import Endpoint, Router

    r = Router()
    r.set_endpoints("llm-1", [Endpoint(id="e1", model_name="llm-1", base_url="http://a/v1", model_type="chat")])
    r.set_endpoints("llm-2", [Endpoint(id="e2", model_name="llm-2", base_url="http://b/v1", model_type="embedding")])
    monkeypatch.setattr(cascade_mod, "model_router", r)
    return r


async def test_auto_skips_non_chat_ordering_entry(patch_db, chat_and_embed_router) -> None:
    """The embedding pool sits at the HEAD of the ordering (the seeder's
    shape). ``auto`` must skip it and serve the chat pool behind it."""
    patch_db(order=["llm-2", "llm-1"])
    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, [], 100)
    assert res.ok and res.model == "llm-1"
    # the skip is REPORTED, not silent — same discipline as not_registered
    assert res.attempts == [{"model": "llm-2", "status": "not_chat"}]
    # the ACL ordering itself is untouched (enrolled keys still get llm-2)
    assert res.order == ["llm-2", "llm-1"]


async def test_auto_with_only_non_chat_entries_refuses_loudly(patch_db, chat_and_embed_router) -> None:
    """A profile whose whole ordering is non-chat has no chat cascade at all:
    refuse with a reason that names the skipped entries, never a bare 404."""
    patch_db(order=["llm-2"])
    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, [], 100)
    assert not res.ok
    assert "no CHAT models" in res.reason and "llm-2" in res.reason
    assert res.attempts == [{"model": "llm-2", "status": "not_chat"}]


async def test_unknown_pool_is_not_treated_as_non_chat(patch_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """UNKNOWN IS KEPT: a name with no pool in the snapshot keeps today's
    behaviour (the walk's own not_registered attempt, then the caller's pool
    checks). Only a pool we can SEE serving non-chat is skipped."""
    from pcai_llm.routing.router import Router

    monkeypatch.setattr(cascade_mod, "model_router", Router())
    patch_db(order=["ghost", "llm-1"])
    res = await resolve_cascade(uuid.uuid4(), "auto", REGISTERED, [], 100)
    assert res.ok and res.model == "llm-1"
    assert res.attempts == [{"model": "ghost", "status": "not_registered"}]


def test_serves_chat_ignores_endpoint_health(monkeypatch: pytest.MonkeyPatch) -> None:
    """TYPE is not AVAILABILITY: a cooled-down chat endpoint is still a chat
    pool (the walk's own health/breaker handling is a separate axis, and
    folding it in here would change which candidates the budget walk sees)."""
    from pcai_llm.routing.router import Endpoint, Router

    r = Router()
    r.set_endpoints("c", [Endpoint(id="e1", model_name="c", base_url="http://a/v1", model_type="chat")])
    monkeypatch.setattr(cascade_mod, "model_router", r)
    assert cascade_mod.serves_chat("c") is True
    assert cascade_mod.serves_chat("absent") is True  # unknown kept


# --- B1: profile_order TTL cache (perf round 2, 2026-12-20) -----------------


async def test_profile_order_cache_serves_second_read(patch_db) -> None:
    """Same key twice -> ONE DB read; the second call is a cache hit."""
    fake = patch_db(order=["llm-0", "llm-1"])
    key_id = uuid.uuid4()
    first = await cascade_mod.profile_order_for_key(key_id)
    second = await cascade_mod.profile_order_for_key(key_id)
    assert first == second == ["llm-0", "llm-1"]
    assert fake.order_reads == 1, "the second read must be served from the TTL cache"


async def test_profile_order_cache_returns_a_fresh_list_copy(patch_db) -> None:
    """Callers extend/filter the returned ordering: a shared cached list would
    corrupt every later hit."""
    fake = patch_db(order=["llm-0", "llm-1"])
    key_id = uuid.uuid4()
    first = await cascade_mod.profile_order_for_key(key_id)
    first.append("mutated-by-caller")
    second = await cascade_mod.profile_order_for_key(key_id)
    assert second == ["llm-0", "llm-1"], "a caller mutation must not poison the cache"
    assert fake.order_reads == 1


async def test_profile_order_cache_caches_the_empty_ordering(patch_db) -> None:
    """'No profile ordering' is a common case and the read worth skipping."""
    fake = patch_db(order=[])
    key_id = uuid.uuid4()
    assert await cascade_mod.profile_order_for_key(key_id) == []
    assert await cascade_mod.profile_order_for_key(key_id) == []
    assert fake.order_reads == 1, "the empty ordering must be cached too"


async def test_profile_order_cache_invalidate_all_and_one(patch_db) -> None:
    """invalidate_profile_order_cache() (None) clears all; a key id clears one."""
    fake = patch_db(order=["llm-0", "llm-1"])
    key_a, key_b = uuid.uuid4(), uuid.uuid4()
    await cascade_mod.profile_order_for_key(key_a)
    await cascade_mod.profile_order_for_key(key_b)
    assert fake.order_reads == 2

    await cascade_mod.profile_order_for_key(key_a)  # hit
    assert fake.order_reads == 2

    cascade_mod.invalidate_profile_order_cache(key_a)  # one key
    await cascade_mod.profile_order_for_key(key_a)
    assert fake.order_reads == 3
    await cascade_mod.profile_order_for_key(key_b)  # still cached
    assert fake.order_reads == 3

    cascade_mod.invalidate_profile_order_cache()  # clear all
    await cascade_mod.profile_order_for_key(key_b)
    assert fake.order_reads == 4


async def test_profile_order_cache_ttl_expiry_rereads(patch_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once the monotonic TTL expires the next call re-reads from the DB."""
    monkeypatch.setattr(settings, "profile_order_cache_ttl_s", 30.0)
    clock = [1000.0]
    monkeypatch.setattr(cascade_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    fake = patch_db(order=["llm-0"])
    key_id = uuid.uuid4()

    await cascade_mod.profile_order_for_key(key_id)
    clock[0] += 29.0
    await cascade_mod.profile_order_for_key(key_id)
    assert fake.order_reads == 1, "still fresh at 29s of a 30s TTL"

    clock[0] += 2.0  # 31s > 30s
    await cascade_mod.profile_order_for_key(key_id)
    assert fake.order_reads == 2, "expired entry must be re-read"


async def test_profile_order_cache_ttl_zero_disables(patch_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """profile_order_cache_ttl_s=0 -> one SELECT per call, nothing stored."""
    monkeypatch.setattr(settings, "profile_order_cache_ttl_s", 0.0)
    fake = patch_db(order=["llm-0", "llm-1"])
    key_id = uuid.uuid4()
    await cascade_mod.profile_order_for_key(key_id)
    await cascade_mod.profile_order_for_key(key_id)
    assert fake.order_reads == 2
    assert key_id not in cascade_mod._order_cache


async def test_profile_order_cache_never_caches_a_db_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    """A DB fault propagates as before and is NOT cached: the next call retries."""

    class _FlakyDB:
        def __init__(self) -> None:
            self.calls = 0

        async def fetchrow(self, sql: str, *args: Any):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("db down")
            return {"model_order": ["llm-1"]}

    cascade_mod.invalidate_profile_order_cache()
    fake = _FlakyDB()
    monkeypatch.setattr(cascade_mod, "db", fake)
    key_id = uuid.uuid4()
    with pytest.raises(RuntimeError, match="db down"):
        await cascade_mod.profile_order_for_key(key_id)
    assert key_id not in cascade_mod._order_cache, "a fault must never be cached"
    assert await cascade_mod.profile_order_for_key(key_id) == ["llm-1"]
    assert await cascade_mod.profile_order_for_key(key_id) == ["llm-1"]
    assert fake.calls == 2, "the successful retry is cached; the fault was not"


async def test_profile_order_cache_is_keyed_by_db_handle_identity(patch_db) -> None:
    """Swapping the db handle (tests, embedders) must not serve the previous
    handle's cached ordering for the same key id."""
    fake_a = patch_db(order=["llm-0"])
    key_id = uuid.uuid4()
    assert await cascade_mod.profile_order_for_key(key_id) == ["llm-0"]
    fake_b = patch_db(order=["llm-1"])
    assert await cascade_mod.profile_order_for_key(key_id) == ["llm-1"]
    assert fake_a.order_reads == 1 and fake_b.order_reads == 1


async def test_profile_order_cache_does_not_store_a_pre_invalidation_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read that started before an admin invalidation must not store its
    (pre-write) ordering afterward and pin it for a full TTL."""

    class _AdminWritesMidReadDB:
        async def fetchrow(self, sql: str, *args: Any):
            cascade_mod.invalidate_profile_order_cache()  # admin write lands mid-read
            return {"model_order": ["old-order"]}

    cascade_mod.invalidate_profile_order_cache()
    monkeypatch.setattr(cascade_mod, "db", _AdminWritesMidReadDB())
    key_id = uuid.uuid4()
    assert await cascade_mod.profile_order_for_key(key_id) == ["old-order"]
    assert key_id not in cascade_mod._order_cache, "the stale pre-invalidation read must not be cached"
