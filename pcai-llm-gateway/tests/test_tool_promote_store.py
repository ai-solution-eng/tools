"""Durable promotion memory: SQL shape, TTL gate, and fail-open behaviour.

The relay-level wiring is pinned in test_toolrelay.py; THIS file pins the store
itself, because its two load-bearing properties are invisible from the caller:

  * the TTL is a WHERE clause, not a convention — a row that outlives its
    window must not extend a promotion;
  * a database fault degrades to "nothing remembered" (the pre-2026-12-01
    per-request behaviour) instead of failing the turn.
"""

from __future__ import annotations

import uuid

import pytest

from pcai_llm.core import tool_promote_store as store


class FakeDB:
    """Records every statement; answers with the canned rows it is given."""

    def __init__(self, row=None, fail: bool = False) -> None:
        self.row = row
        self.fail = fail
        self.calls: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if self.fail:
            raise RuntimeError("db down")
        return self.row

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        if self.fail:
            raise RuntimeError("db down")
        return "DELETE 3"


@pytest.fixture()
def fake(monkeypatch):
    def install(**kwargs) -> FakeDB:
        db = FakeDB(**kwargs)
        monkeypatch.setattr(store, "db", db)
        return db

    return install


@pytest.mark.asyncio
async def test_load_is_keyless_and_ttl_gated(fake) -> None:
    db = fake(row={"servers": ["logsearch"]})
    assert await store.load(None, "t", 900.0) == set()
    assert await store.load(uuid.uuid4(), "t", 0.0) == set()
    assert await store.load(uuid.uuid4(), "t", -5.0) == set()
    assert db.calls == []


@pytest.mark.asyncio
async def test_load_filters_by_age_and_refreshes_the_window(fake) -> None:
    """The read is an UPDATE ... RETURNING: an ACTIVE scope keeps its memory.

    The TTL must mean "this scope has been used recently", not "someone
    described a server recently" — a model that describes k8s-ops and then
    reads files for twenty minutes still needs k8s-ops on the next step.
    """
    key = uuid.uuid4()
    db = fake(row={"servers": ["logsearch", "prometheus"]})
    got = await store.load(key, "thread-1", 900.0)
    assert got == {"logsearch", "prometheus"}
    sql, args = db.calls[0]
    assert sql.lstrip().startswith("UPDATE tool_promotions"), sql
    assert "SET updated_at = now()" in sql
    # expiry is still enforced by the LOOKUP, not left to housekeeping
    assert "make_interval" in sql and "updated_at >" in sql
    assert args == (key, "thread-1", 900.0)


@pytest.mark.asyncio
async def test_load_tolerates_a_missing_or_null_row(fake) -> None:
    fake(row=None)
    assert await store.load(uuid.uuid4(), "t", 900.0) == set()
    fake(row={"servers": None})
    assert await store.load(uuid.uuid4(), "t", 900.0) == set()


@pytest.mark.asyncio
async def test_load_fails_open(fake) -> None:
    fake(fail=True)
    assert await store.load(uuid.uuid4(), "t", 900.0) == set()


@pytest.mark.asyncio
async def test_save_upserts_sorted_servers(fake) -> None:
    key = uuid.uuid4()
    db = fake()
    await store.save(key, "thread-1", {"prometheus", "logsearch"})
    sql, args = db.calls[0]
    assert "INSERT INTO tool_promotions" in sql
    assert "ON CONFLICT (key_id, thread) DO UPDATE" in sql
    assert args == (key, "thread-1", ["logsearch", "prometheus"])


@pytest.mark.asyncio
async def test_save_ignores_keyless_and_empty(fake) -> None:
    db = fake()
    await store.save(None, "t", {"logsearch"})
    await store.save(uuid.uuid4(), "t", set())
    assert db.calls == []


@pytest.mark.asyncio
async def test_save_fails_open(fake) -> None:
    fake(fail=True)
    await store.save(uuid.uuid4(), "t", {"logsearch"})  # must not raise


@pytest.mark.asyncio
async def test_prune_is_a_housekeeping_backstop(fake) -> None:
    db = fake()
    assert await store.prune(0) == 0
    assert db.calls == []
    assert await store.prune(900.0) == 3
    sql, _args = db.calls[0]
    assert sql.startswith("DELETE FROM tool_promotions")


@pytest.mark.asyncio
async def test_forget_deletes_one_conversation(fake) -> None:
    key = uuid.uuid4()
    db = fake()
    await store.forget(key, "thread-1")
    sql, args = db.calls[0]
    assert sql.startswith("DELETE FROM tool_promotions WHERE key_id = $1 AND thread = $2")
    assert args == (key, "thread-1")
