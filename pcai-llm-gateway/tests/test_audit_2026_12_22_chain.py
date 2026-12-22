"""Regression cover for the 2026-12-22 residual wave — audit chain integrity.

  CORE-13  anchor-at-tip: every chained write (write_mcp_call + audit_action,
           own-pool AND caller-connection shapes) inserts the chain row and
           upserts audit_chain_anchor at its tip in the SAME transaction, so
           no unanchored tail is left behind for a DB-write attacker to delete
           invisibly. An anchor fault rolls back only the anchor (savepoint),
           never the chain row; the fork-guard retry wraps the whole tx and
           re-anchors to the winner; degraded/unchained rows never advance the
           anchor.
  CORE-4   v2 details digest downgrade: with the anchor at the chain tip, a
           v2 -> bare-hex downgrade requires rewriting the row_hash chain,
           which fails as anchor-mismatch (ok:false). Genuine legacy rows keep
           verifying ok with details_unverified counted.

The fake DB models both chained tables, audit_chain_anchor, the partial
UNIQUE index on prev_hash (fork guard), and transaction/savepoint rollback.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from itertools import pairwise
from typing import Any, Self

import pytest

from pcai_llm.config import settings
from pcai_llm.core import audit as audit_mod
from pcai_llm.core import chain_audit
from pcai_llm.core.chain_audit import (
    ADMIN_AUDIT_CHAIN_FIELDS,
    MCP_CALL_CHAIN_FIELDS,
    chain_hash,
    write_mcp_call,
)

MASTER = "anchor-at-tip-test-master"


class _Tx:
    """Transaction / nested savepoint over one FakeChainDB connection."""

    def __init__(self, conn: _Conn, nested: bool) -> None:
        self._conn = conn
        self._db = conn.db
        self._nested = nested
        self._log_start = 0

    async def __aenter__(self) -> Self:
        self._log_start = len(self._conn.undo)
        self._conn.tx_depth += 1
        self._db.events.append(("tx_begin", self._conn.name, self._nested))
        return self

    async def __aexit__(self, *exc: object) -> bool:
        self._conn.tx_depth -= 1
        if exc and exc[0] is not None:
            self._db._undo_to(self._conn, self._log_start)
            self._db.events.append(("tx_rollback", self._conn.name, self._nested))
        else:
            if not self._nested:
                self._conn.undo.clear()  # top-level commit: changes are durable
            self._db.events.append(("tx_commit", self._conn.name, self._nested))
        return False


class _Conn:
    """One acquired connection: execute/fetchrow/fetch + transactions."""

    def __init__(self, db: FakeChainDB, name: str = "writer") -> None:
        self.db = db
        self.name = name
        self.tx_depth = 0
        self.undo: list[tuple[Any, ...]] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def transaction(self) -> _Tx:
        # asyncpg: transaction() inside an open tx is a SAVEPOINT.
        return _Tx(self, nested=self.tx_depth > 0)

    async def execute(self, sql: str, *args: Any) -> str:
        return await self.db._execute(self, sql, args)

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        return await self.db._fetchrow(self, sql, args)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return await self.db._fetch(self, sql, args)


class FakeChainDB:
    """In-memory model of admin_audit + mcp_call_audit + audit_chain_anchor.

    Models the partial UNIQUE index on prev_hash WHERE prev_hash <> '' (the
    fork guard), the prev-coalesce read happening inside the inserting
    statement, RETURNING id/row_hash, and transaction/savepoint rollback via a
    per-connection undo log (identity-sequence values are not rolled back,
    like Postgres).
    """

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {"admin_audit": [], "mcp_call_audit": []}
        self.anchors: dict[str, dict[str, Any]] = {}
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.fetches: list[tuple[str, tuple[Any, ...]]] = []
        self.events: list[tuple[Any, ...]] = []
        self.next_id: dict[str, int] = {"admin_audit": 1, "mcp_call_audit": 1}
        self.unique_violations = 0
        self.fail_anchor_ddl = False
        self.fail_anchor_upsert = False
        self.fail_chained_insert = False
        self.race_prev: dict[str, str | None] = {"admin_audit": None, "mcp_call_audit": None}
        self.interleave_reads = False
        self.bounded_acquires = 0
        self._default_conn = _Conn(self, "pool")

    # -- pool seam ---------------------------------------------------------
    def acquire(self) -> _Conn:
        return _Conn(self, "writer")

    def acquire_bounded(self) -> _Conn:
        # The real Database exposes BOTH; _chained_tx must prefer the bounded
        # acquire (request-path pool wait) when it is present.
        self.bounded_acquires += 1
        return _Conn(self, "writer")

    async def execute(self, sql: str, *args: Any) -> str:
        return await self._execute(self._default_conn, sql, args)

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        return await self._fetchrow(self._default_conn, sql, args)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return await self._fetch(self._default_conn, sql, args)

    # -- undo log ----------------------------------------------------------
    def _undo_to(self, conn: _Conn, start: int) -> None:
        for entry in reversed(conn.undo[start:]):
            if entry[0] == "row":
                _, table, row_id = entry
                self.rows[table] = [r for r in self.rows[table] if int(r["id"]) != int(row_id)]
            elif entry[0] == "anchor":
                _, table, previous = entry
                if previous is None:
                    self.anchors.pop(table, None)
                else:
                    self.anchors[table] = dict(previous)
        del conn.undo[start:]

    @staticmethod
    def _table(sql: str) -> str:
        return "admin_audit" if "admin_audit" in sql else "mcp_call_audit"

    # -- statement handlers ------------------------------------------------
    async def _execute(self, conn: _Conn, sql: str, args: tuple[Any, ...]) -> str:
        self.executed.append((sql, args))
        if "CREATE TABLE IF NOT EXISTS audit_chain_anchor" in sql:
            if self.fail_anchor_ddl:
                self.events.append(("ddl_anchor_failed",))
                raise RuntimeError("anchor DDL denied (simulated)")
            self.events.append(("ddl_anchor",))
            return "CREATE TABLE"
        if f"INSERT INTO {chain_audit.ANCHOR_TABLE}" in sql:
            return self._anchor_upsert(conn, args)
        if "INSERT INTO admin_audit" in sql or "INSERT INTO mcp_call_audit" in sql:
            table = self._table(sql)
            if "SELECT" in sql:  # chained insert (execute-shaped fallback)
                await self._chained_insert(conn, table, args)
                return "INSERT 0 1"
            self._degraded_insert(conn, table, args)
            return "INSERT 0 1"
        return "OK"

    async def _fetchrow(self, conn: _Conn, sql: str, args: tuple[Any, ...]) -> dict[str, Any] | None:
        self.executed.append((sql, args))
        if ("INSERT INTO admin_audit" in sql or "INSERT INTO mcp_call_audit" in sql) and "RETURNING" in sql:
            return await self._chained_insert(conn, self._table(sql), args)
        raise AssertionError(f"unexpected fetchrow SQL: {sql[:80]}")

    async def _chained_insert(self, conn: _Conn, table: str, args: tuple[Any, ...]) -> dict[str, Any]:
        if self.fail_chained_insert:
            raise RuntimeError("no sha256(bytea) here (simulated)")
        race = self.race_prev[table]
        self.race_prev[table] = None
        prev = race if race is not None else (self.rows[table][-1]["row_hash"] if self.rows[table] else "")
        if self.interleave_reads:
            # Let a concurrent writer read the same prev before this one
            # inserts — the TOCTOU the prev_hash partial unique index catches.
            await asyncio.sleep(0)
        if prev and any(r["prev_hash"] == prev for r in self.rows[table]):
            self.unique_violations += 1
            raise RuntimeError('duplicate key value violates unique constraint "uq_audit_prev"')
        row_id = self.next_id[table]
        self.next_id[table] += 1
        if table == "mcp_call_audit":
            row: dict[str, Any] = {name: args[i] for i, name in enumerate(MCP_CALL_CHAIN_FIELDS)}
            material = prev + str(args[9])
        else:
            row = {
                "actor_key_id": args[0],
                "actor_subject": args[1],
                "actor_source": args[2],
                "action": args[3],
                "resource_type": args[4],
                "resource_id": args[5],
                "details_sha256": args[9],
                "request_id": args[7],
                "source_ip": args[8],
                "details": args[6] if isinstance(args[6], str) else json.dumps(args[6]),
            }
            material = prev + str(args[10])
        row.update(
            {
                "id": row_id,
                "prev_hash": prev,
                "row_hash": hashlib.sha256(material.encode("utf-8")).hexdigest(),
            }
        )
        self.rows[table].append(row)
        self.events.append(("insert", table, row_id))
        if conn.tx_depth > 0:
            conn.undo.append(("row", table, row_id))
        return {"id": row_id, "row_hash": row["row_hash"]}

    def _degraded_insert(self, conn: _Conn, table: str, args: tuple[Any, ...]) -> None:
        row_id = self.next_id[table]
        self.next_id[table] += 1
        if table == "mcp_call_audit":
            row: dict[str, Any] = {name: args[i] for i, name in enumerate(MCP_CALL_CHAIN_FIELDS)}
        else:
            row = {
                "actor_key_id": args[0],
                "actor_subject": args[1],
                "actor_source": args[2],
                "action": args[3],
                "resource_type": args[4],
                "resource_id": args[5],
                "details": args[6] if isinstance(args[6], str) else json.dumps(args[6]),
                "request_id": args[7],
                "source_ip": args[8],
                "details_sha256": "",
            }
        row.update({"id": row_id, "prev_hash": str(args[-2]), "row_hash": str(args[-1])})
        self.rows[table].append(row)
        self.events.append(("insert_degraded", table, row_id))
        if conn.tx_depth > 0:
            conn.undo.append(("row", table, row_id))

    def _anchor_upsert(self, conn: _Conn, args: tuple[Any, ...]) -> str:
        table, last_id, last_hash, mac = (str(args[0]), int(args[1]), str(args[2]), str(args[3]))
        self.events.append(("anchor_attempt", table, last_id))
        if self.fail_anchor_upsert:
            raise RuntimeError("anchor upsert failed (simulated)")
        if conn.tx_depth > 0:
            previous = dict(self.anchors[table]) if table in self.anchors else None
            conn.undo.append(("anchor", table, previous))
        self.anchors[table] = {
            "table_name": table,
            "last_id": last_id,
            "last_row_hash": last_hash,
            "mac": mac,
        }
        self.events.append(("anchor", table, last_id))
        return "INSERT 0 1"

    async def _fetch(self, conn: _Conn, sql: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
        self.fetches.append((sql, args))
        if "FROM audit_chain_anchor" in sql:
            anchor = self.anchors.get(str(args[0])) if args else None
            return [dict(anchor)] if anchor else []
        if "SELECT row_hash FROM" in sql:
            table = self._table(sql)
            row_id = int(args[0])
            return [{"row_hash": r["row_hash"]} for r in self.rows[table] if int(r["id"]) == row_id]
        if "ORDER BY id DESC LIMIT 1" in sql:
            table = self._table(sql)
            rows = self.rows[table]
            if "row_hash <> ''" in sql:
                rows = [r for r in rows if r["row_hash"] and not str(r["row_hash"]).startswith("unchained-")]
            return [dict(rows[-1])] if rows else []
        if "WHERE id > $1" in sql:
            table = self._table(sql)
            last = int(args[0])
            limit = int(args[1]) if len(args) > 1 else chain_audit._VERIFY_PAGE
            return [dict(r) for r in self.rows[table] if int(r["id"]) > last][:limit]
        return []


async def _write_mcp(server: str = "srv", tool: str = "tool", outcome: str = "ok") -> None:
    await write_mcp_call(
        key_id="11111111-1111-1111-1111-111111111111",
        server=server,
        tool=tool,
        arguments={"q": "x"},
        outcome=outcome,
        model="m",
        request_id="req",
    )


async def _write_admin(action: str = "key.create", resource_id: str = "abc") -> None:
    await audit_mod.audit_action(
        actor_key_id=7,
        actor_subject="svc",
        actor_source="admin-key",
        action=action,
        resource_type="key",
        resource_id=resource_id,
        details={"name": "k", "n": 1},
        request_id="req",
        source_ip="10.0.0.1",
    )


def _writer_and_verifier(table: str):
    if table == "mcp_call_audit":
        return _write_mcp, chain_audit.verify_mcp_call_chain
    return _write_admin, chain_audit.verify_admin_audit_chain


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test runs with a master key and a fresh lazy anchor-table flag."""
    monkeypatch.setattr(settings, "secrets_master_key", MASTER)
    monkeypatch.setattr(chain_audit, "_anchor_ensured", False)


# ---------------------------------------------------------------------------
# ANCHOR-AT-TIP — ordering / atomicity
# ---------------------------------------------------------------------------


async def test_mcp_write_anchors_tip_in_one_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    await _write_mcp()
    rows = db.rows["mcp_call_audit"]
    assert len(rows) == 1
    anchor = db.anchors["mcp_call_audit"]
    assert anchor["last_id"] == rows[0]["id"]
    assert anchor["last_row_hash"] == rows[0]["row_hash"]
    assert anchor["mac"] == chain_audit._anchor_mac("mcp_call_audit", rows[0]["id"], rows[0]["row_hash"])
    assert db.bounded_acquires == 1, "the write path takes the bounded pool acquire when available"
    # INSERT and anchor upsert both live inside ONE outer transaction; the
    # anchor sits in a nested savepoint (an anchor fault cannot roll back the
    # chain row).
    assert db.events == [
        ("ddl_anchor",),
        ("tx_begin", "writer", False),
        ("insert", "mcp_call_audit", 1),
        ("tx_begin", "writer", True),
        ("anchor_attempt", "mcp_call_audit", 1),
        ("anchor", "mcp_call_audit", 1),
        ("tx_commit", "writer", True),
        ("tx_commit", "writer", False),
    ]
    result = await chain_audit.verify_mcp_call_chain()
    assert result["ok"] is True and result["checked"] == 1
    assert result["anchored"] is True and result["anchor_status"] == "anchored"


async def test_admin_write_anchors_tip_in_one_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    await _write_admin()
    rows = db.rows["admin_audit"]
    assert len(rows) == 1
    anchor = db.anchors["admin_audit"]
    assert anchor["last_id"] == rows[0]["id"]
    assert anchor["last_row_hash"] == rows[0]["row_hash"]
    assert anchor["mac"] == chain_audit._anchor_mac("admin_audit", rows[0]["id"], rows[0]["row_hash"])
    assert db.events == [
        ("ddl_anchor",),
        ("tx_begin", "writer", False),
        ("insert", "admin_audit", 1),
        ("tx_begin", "writer", True),
        ("anchor_attempt", "admin_audit", 1),
        ("anchor", "admin_audit", 1),
        ("tx_commit", "writer", True),
        ("tx_commit", "writer", False),
    ]
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is True and result["checked"] == 1
    assert result["anchored"] is True and result["anchor_status"] == "anchored"


@pytest.mark.parametrize("table", ["mcp_call_audit", "admin_audit"])
async def test_anchor_fault_keeps_chain_row_and_verify_reports_stale(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, table: str
) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    writer, verify = _writer_and_verifier(table)
    await writer()
    first_tip = db.anchors[table]["last_row_hash"]
    db.fail_anchor_upsert = True
    with caplog.at_level(logging.WARNING, logger="pcai_llm.core.chain_audit"):
        await writer()
    db.fail_anchor_upsert = False
    rows = db.rows[table]
    assert len(rows) == 2, "the chain row must survive an anchor fault"
    assert rows[1]["prev_hash"] == rows[0]["row_hash"], "the surviving row is properly chained"
    assert len(rows[1]["row_hash"]) == 64, "the row is chained, not degraded"
    assert db.anchors[table]["last_id"] == 1
    assert db.anchors[table]["last_row_hash"] == first_tip, "anchor must not advance on a failed upsert"
    fault_logs = [r for r in caplog.records if "anchor upsert failed" in r.getMessage()]
    assert len(fault_logs) == 1, "an anchor fault is logged exactly once"
    result = await verify()
    assert result["ok"] is True
    assert result["anchored"] is True and result["anchor_status"] == "stale"
    assert result["checked"] == 2
    # Once the fault clears, the next write re-anchors at the new tip.
    await writer()
    assert db.anchors[table]["last_id"] == 3
    assert db.anchors[table]["last_row_hash"] == db.rows[table][-1]["row_hash"]
    result = await verify()
    assert result["ok"] is True and result["anchor_status"] == "anchored"


@pytest.mark.parametrize("table", ["mcp_call_audit", "admin_audit"])
async def test_anchor_ddl_failure_keeps_chain_row_and_recovers(
    monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    writer, verify = _writer_and_verifier(table)
    db.fail_anchor_ddl = True
    await writer()
    rows = db.rows[table]
    assert len(rows) == 1, "anchor-table failure must not lose the chain row"
    assert len(rows[0]["row_hash"]) == 64, "the chain row itself is complete"
    assert db.anchors == {}
    assert not any(f"INSERT INTO {chain_audit.ANCHOR_TABLE}" in sql for sql, _ in db.executed)
    result = await verify()
    # With a master key configured and no anchor row, verify fails closed.
    assert result["ok"] is False and result["kind"] == "anchor-missing"
    assert result["anchor_status"] == "unavailable" and result["anchored"] is False
    # The lazy ensure is retried: once the DDL works, the next write anchors.
    db.fail_anchor_ddl = False
    await writer()
    assert db.anchors[table]["last_id"] == 2
    assert db.anchors[table]["last_row_hash"] == db.rows[table][-1]["row_hash"]
    result = await verify()
    assert result["ok"] is True and result["anchor_status"] == "anchored" and result["checked"] == 2


@pytest.mark.parametrize("table", ["mcp_call_audit", "admin_audit"])
async def test_fork_retry_wraps_whole_tx_and_reanchors_to_winner(
    monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    writer, verify = _writer_and_verifier(table)
    await writer()
    await writer()  # rows 1, 2; anchor at row 2
    row1, row2 = db.rows[table]
    # The loser had read prev before row 2 committed: its INSERT reuses
    # row1.hash as prev_hash and hits the partial unique index.
    db.race_prev[table] = row1["row_hash"]
    await writer()
    assert db.unique_violations == 1
    rows = db.rows[table]
    assert [r["id"] for r in rows] == [1, 2, 3]
    assert rows[2]["prev_hash"] == row2["row_hash"], "the retry re-read the winner tip"
    assert db.anchors[table]["last_id"] == 3
    assert db.anchors[table]["last_row_hash"] == rows[2]["row_hash"]
    rollbacks = [e for e in db.events if e[0] == "tx_rollback"]
    assert rollbacks == [("tx_rollback", "writer", False)], "the failed attempt rolled back the WHOLE tx"
    assert not any(e[0] == "anchor" and e[2] not in (1, 2, 3) for e in db.events)
    result = await verify()
    assert result["ok"] is True and result["checked"] == 3
    assert result["anchored"] is True and result["anchor_status"] == "anchored"


async def test_caller_conn_rollback_rolls_back_row_and_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)

    class _Boom(RuntimeError):
        pass

    with pytest.raises(_Boom):
        async with db.acquire() as conn:
            async with conn.transaction():
                await audit_mod.audit_action(
                    conn=conn,
                    actor_key_id=1,
                    actor_source="admin-key",
                    action="key.create",
                    resource_type="key",
                    resource_id="r1",
                    details={"name": "r1"},
                )
                await audit_mod.audit_action(
                    conn=conn,
                    actor_key_id=1,
                    actor_source="admin-key",
                    action="key.patch",
                    resource_type="key",
                    resource_id="r2",
                    details={"name": "r2"},
                )
                # both rows and both anchor stamps are inside the caller tx
                assert [r["id"] for r in db.rows["admin_audit"]] == [1, 2]
                assert db.anchors["admin_audit"]["last_id"] == 2
                raise _Boom()
    assert db.rows["admin_audit"] == [], "a rolled-back caller tx rolls back its audit row"
    assert db.anchors == {}, "and its anchor: no anchor may point past the real trail"

    # The committed caller-transaction shape persists both row and anchor.
    async with db.acquire() as conn, conn.transaction():
        await audit_mod.audit_action(
            conn=conn,
            actor_key_id=1,
            actor_source="admin-key",
            action="key.create",
            resource_type="key",
            resource_id="r3",
            details={"name": "r3"},
        )
    rows = db.rows["admin_audit"]
    assert len(rows) == 1
    assert db.anchors["admin_audit"]["last_id"] == rows[0]["id"]
    assert db.anchors["admin_audit"]["last_row_hash"] == rows[0]["row_hash"]
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is True and result["anchor_status"] == "anchored"


async def test_caller_autocommit_conn_anchor_fault_is_best_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    await _write_admin()  # own-pool write: row 1 + anchor at 1
    db.fail_anchor_upsert = True
    async with db.acquire() as conn:  # no transaction(): autocommit shape
        await audit_mod.audit_action(
            conn=conn,
            actor_key_id=1,
            actor_source="admin-key",
            action="key.patch",
            resource_type="key",
            resource_id="abc",
            details={"name": "k2"},
        )
    rows = db.rows["admin_audit"]
    assert len(rows) == 2, "autocommit row persists even when the anchor upsert faults"
    assert rows[1]["prev_hash"] == rows[0]["row_hash"]
    assert db.anchors["admin_audit"]["last_id"] == 1
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is True and result["checked"] == 2
    assert result["anchored"] is True and result["anchor_status"] == "stale"


async def test_caller_conn_tx_anchor_fault_keeps_row_and_commits(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    await _write_admin()  # row 1 + anchor at 1
    db.fail_anchor_upsert = True
    async with db.acquire() as conn, conn.transaction():
        await audit_mod.audit_action(
            conn=conn,
            actor_key_id=1,
            actor_source="admin-key",
            action="key.patch",
            resource_type="key",
            resource_id="abc",
            details={"name": "k2"},
        )
        # The failed anchor savepoint rolled back ONLY the anchor: the caller
        # transaction is still healthy and both chain rows are visible in it.
        assert [r["id"] for r in db.rows["admin_audit"]] == [1, 2]
        assert db.anchors["admin_audit"]["last_id"] == 1
    rows = db.rows["admin_audit"]
    assert len(rows) == 2, "an anchor fault inside a caller tx must not lose the chain row"
    assert rows[1]["prev_hash"] == rows[0]["row_hash"]
    assert db.anchors["admin_audit"]["last_id"] == 1, "anchor stayed at the previous tip"
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is True and result["checked"] == 2
    assert result["anchored"] is True and result["anchor_status"] == "stale"


@pytest.mark.parametrize("table", ["mcp_call_audit", "admin_audit"])
async def test_two_concurrent_writers_end_with_anchor_at_tip(
    monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    writer, verify = _writer_and_verifier(table)
    await writer()  # seed row 1 so prev_hash is non-empty (the unique index applies)
    db.interleave_reads = True
    await asyncio.gather(writer(), writer())
    rows = db.rows[table]
    assert [r["id"] for r in rows] == [1, 2, 3]
    for earlier, later in pairwise(rows):
        assert later["prev_hash"] == earlier["row_hash"], "the trail has no fork"
    assert db.unique_violations == 1, "the loser hit the prev_hash partial unique index and retried"
    assert db.anchors[table]["last_id"] == 3
    assert db.anchors[table]["last_row_hash"] == rows[-1]["row_hash"]
    result = await verify()
    assert result["ok"] is True and result["checked"] == 3
    assert result["anchored"] is True and result["anchor_status"] == "anchored"


async def test_refresh_anchor_restamps_from_tail_and_skips_degraded_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    await _write_mcp()
    await _write_mcp()  # rows 1, 2 anchored at 2
    # Simulate an OLD-image rolling-deploy row: properly chained, not anchored.
    row2 = db.rows["mcp_call_audit"][-1]
    fields = ["key-old", "srv", "tool", f"{3:064x}", 13, "ok", "m", "r3", ""]
    row3 = {name: value for name, value in zip(MCP_CALL_CHAIN_FIELDS, fields)}
    row3.update({"id": 3, "prev_hash": row2["row_hash"], "row_hash": chain_hash(row2["row_hash"], fields)})
    db.rows["mcp_call_audit"].append(row3)
    db.next_id["mcp_call_audit"] = 4
    result = await chain_audit.verify_mcp_call_chain()
    assert result["ok"] is True and result["checked"] == 3
    assert result["anchored"] is True and result["anchor_status"] == "stale"
    assert db.anchors["mcp_call_audit"]["last_id"] == 2
    # refresh_anchor(force=True) re-stamps from the tail on demand.
    await chain_audit.refresh_anchor("mcp_call_audit", force=True)
    assert db.anchors["mcp_call_audit"]["last_id"] == 3
    assert db.anchors["mcp_call_audit"]["last_row_hash"] == row3["row_hash"]
    result = await chain_audit.verify_mcp_call_chain()
    assert result["ok"] is True and result["anchor_status"] == "anchored"
    # force is a compatibility no-op: refreshes are unthrottled now.
    upserts_before = len([e for e in db.executed if f"INSERT INTO {chain_audit.ANCHOR_TABLE}" in e[0]])
    await chain_audit.refresh_anchor("mcp_call_audit")
    upserts_after = len([e for e in db.executed if f"INSERT INTO {chain_audit.ANCHOR_TABLE}" in e[0]])
    assert upserts_after == upserts_before + 1
    # A degraded tail row never becomes the anchor.
    degraded = {name: "" for name in MCP_CALL_CHAIN_FIELDS}
    degraded.update(
        {"id": 4, "prev_hash": chain_audit.unchained_tombstone(), "row_hash": chain_audit.unchained_tombstone()}
    )
    db.rows["mcp_call_audit"].append(degraded)
    db.next_id["mcp_call_audit"] = 5
    await chain_audit.refresh_anchor("mcp_call_audit", force=True)
    assert db.anchors["mcp_call_audit"]["last_id"] == 3, "the anchor never advances onto a degraded row"
    assert db.anchors["mcp_call_audit"]["last_row_hash"] == row3["row_hash"]
    result = await chain_audit.verify_mcp_call_chain()
    assert result["ok"] is False and result["kind"] == "unchained"
    assert result["anchored"] is True and result["anchor_status"] == "stale"
    assert result["unchained"] == 1 and result["checked"] == 4


@pytest.mark.parametrize("table", ["mcp_call_audit", "admin_audit"])
async def test_degraded_write_does_not_advance_the_anchor(
    monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    writer, verify = _writer_and_verifier(table)
    await writer()  # row 1 + anchor at 1
    db.fail_chained_insert = True
    await writer()  # chained insert fails -> degraded row 2; anchor stays at 1
    db.fail_chained_insert = False
    rows = db.rows[table]
    assert len(rows) == 2
    assert str(rows[1]["row_hash"]).startswith("unchained-")
    assert db.anchors[table]["last_id"] == 1
    assert db.anchors[table]["last_row_hash"] == rows[0]["row_hash"]
    result = await verify()
    assert result["ok"] is False and result["kind"] == "unchained"
    assert result["first_bad_id"] == 2 and result["unchained"] == 1
    assert result["checked"] == 2
    assert result["anchored"] is True and result["anchor_status"] == "stale"


# ---------------------------------------------------------------------------
# CORE-4 — v2 details-digest downgrade vs anchored tip
# ---------------------------------------------------------------------------


async def test_core4_v2_digest_downgrade_with_recomputed_chain_fails_anchor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    await _write_admin("key.create", "r1")
    await _write_admin("key.patch", "r2")
    await _write_admin("key.revoke", "r3")
    rows = db.rows["admin_audit"]
    assert all(str(r["details_sha256"]).startswith("v2:") for r in rows)
    assert db.anchors["admin_audit"]["last_id"] == 3
    # Attacker with DB write access, no master key: downgrade row 2 from a v2
    # digest to bare hex over a forged details payload, then rewrite row 2's
    # row_hash and every following row_hash so the chain is self-consistent.
    forged = {"actor": "evil", "action_ok": False, "n": 999}
    forged_sha = hashlib.sha256(json.dumps(forged, default=str).encode("utf-8")).hexdigest()
    rows[1]["details"] = json.dumps(forged, sort_keys=True, separators=(",", ":"))
    rows[1]["details_sha256"] = forged_sha
    for i in range(1, len(rows)):
        rows[i]["prev_hash"] = rows[i - 1]["row_hash"]
        rows[i]["row_hash"] = chain_hash(rows[i]["prev_hash"], [rows[i][f] for f in ADMIN_AUDIT_CHAIN_FIELDS])
    # Chain-only verification (no master key) cannot see the downgrade: the
    # forged chain is self-consistent and bare hex is counted unverified.
    monkeypatch.setattr(settings, "secrets_master_key", "")
    chain_only = await chain_audit.verify_admin_audit_chain()
    assert chain_only["ok"] is True and chain_only["details_unverified"] == 1
    assert chain_only["anchor_status"] == "no-master-key"
    # With the master key, the rewritten tail no longer matches the anchored
    # tip -> TAMPER (ok:false): the CORE-4 downgrade is caught by CORE-13.
    monkeypatch.setattr(settings, "secrets_master_key", MASTER)
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is False
    assert result["kind"] == "anchor-mismatch"
    assert result["anchor_status"] == "anchor-mismatch" and result["anchored"] is False
    assert result["checked"] == 3
    assert result["details_unverified"] == 1


async def test_core4_genuine_legacy_rows_verify_ok_with_anchored_tip(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    prev = ""
    for i in (1, 2):
        details = {"actor": f"legacy-{i}", "action_ok": True, "n": i}
        # Pre-v2 digest: sha256 over the writer's insertion-order JSON (not
        # reproducible from the JSONB column) — a genuine legacy row.
        legacy_sha = hashlib.sha256(json.dumps(details, default=str).encode("utf-8")).hexdigest()
        fields = [
            i,
            f"user-{i}",
            "admin-key",
            f"legacy.action.{i}",
            "key",
            f"res-{i}",
            legacy_sha,
            f"req-{i}",
            "10.0.0.1",
        ]
        row = dict(zip(ADMIN_AUDIT_CHAIN_FIELDS, fields))
        row.update(
            {
                "id": i,
                "prev_hash": prev,
                "row_hash": chain_hash(prev, fields),
                "details": json.dumps(details, sort_keys=True, separators=(",", ":")),
                "details_sha256": legacy_sha,
            }
        )
        db.rows["admin_audit"].append(row)
        prev = row["row_hash"]
    db.next_id["admin_audit"] = 3
    await chain_audit.refresh_anchor("admin_audit", force=True)
    assert db.anchors["admin_audit"]["last_id"] == 2
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is True
    assert result["anchored"] is True and result["anchor_status"] == "anchored"
    assert result["checked"] == 2
    assert result["details_unverified"] == 2
    assert result.get("kind", "") == ""
    # A NEW v2 row chained onto the legacy tail anchors the new tip; the
    # legacy rows stay counted-not-tamper and the whole trail verifies.
    await _write_admin("key.create", "after-legacy")
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is True
    assert result["anchored"] is True and result["anchor_status"] == "anchored"
    assert result["checked"] == 3 and result["details_unverified"] == 2
    assert db.anchors["admin_audit"]["last_id"] == 3


@pytest.mark.parametrize("table", ["mcp_call_audit", "admin_audit"])
async def test_core4_tail_rows_deleted_is_anchor_mismatch(
    monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    writer, verify = _writer_and_verifier(table)
    await writer()
    await writer()
    await writer()
    # CORE-13 attack shape: delete the rows appended after the previous
    # anchor. With anchor-at-tip the anchor covers row 3, so the walk ending
    # at row 2 is anchor-mismatch (a_id > last_id), not an anchored ok.
    db.rows[table].pop()
    result = await verify()
    assert result["ok"] is False
    assert result["kind"] == "anchor-mismatch"
    assert result["anchor_status"] == "anchor-mismatch" and result["anchored"] is False
    assert result["checked"] == 2
    # Deleting the remaining appended rows still cannot pass: the anchor
    # vouches for a tip the trail no longer reaches.
    db.rows[table].pop()
    result = await verify()
    assert result["ok"] is False and result["kind"] == "anchor-mismatch"
    assert result["anchor_status"] == "anchor-mismatch" and result["checked"] == 1


@pytest.mark.parametrize("table", ["mcp_call_audit", "admin_audit"])
async def test_core4_anchor_row_deleted_fails_closed(
    monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    writer, verify = _writer_and_verifier(table)
    await writer()
    await writer()
    db.anchors.pop(table)
    result = await verify()
    assert result["ok"] is False
    assert result["kind"] == "anchor-missing"
    assert result["anchor_status"] == "anchor-missing" and result["anchored"] is False
    assert result["checked"] == 2


async def test_core4_no_master_key_skips_anchor_writes_and_reports_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "secrets_master_key", "")
    db = FakeChainDB()
    monkeypatch.setattr(chain_audit, "db", db)
    monkeypatch.setattr(audit_mod, "db", db)
    await _write_mcp()
    await _write_admin()
    assert len(db.rows["mcp_call_audit"]) == 1 and len(db.rows["admin_audit"]) == 1
    assert db.anchors == {}, "no master key -> no anchor writes at all"
    assert [sql for sql, _ in db.executed if "audit_chain_anchor" in sql] == [], (
        "without a master key not even the anchor-table DDL/upsert is attempted"
    )
    assert not any(e[0] in ("ddl_anchor", "anchor", "anchor_attempt") for e in db.events)
    await chain_audit.refresh_anchor("admin_audit", force=True)  # operator helper is a no-op
    assert db.anchors == {}
    mcp_result = await chain_audit.verify_mcp_call_chain()
    assert mcp_result["ok"] is True and mcp_result["anchored"] is False
    assert mcp_result["anchor_status"] == "no-master-key"
    admin_result = await chain_audit.verify_admin_audit_chain()
    assert admin_result["ok"] is True and admin_result["anchored"] is False
    assert admin_result["anchor_status"] == "no-master-key"
    assert "details_unverified" not in admin_result
