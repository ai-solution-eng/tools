"""Ephemeral live-PostgreSQL harness for the integration tests (wave 2026-12-22).

WHY: the 2026-12-21 remediation closed the schema gate (P2-9), touch-throttle
CTEs (P2-6), the responses_store reaper (P2-4) and the canonical prunes
(P2-8) against FAKE connections only — "real-PG integration remains a
follow-up" (REMEDIATION 2026-12-21, accepted residual 6). This module starts
a throwaway PostgreSQL cluster in a tmpdir so tests/test_live_postgres.py
can prove that work against a real server, then throws the cluster away.

CONTRACT:
- `pg_dsn` (module-scoped fixture): a DSN of a RUNNING PostgreSQL. It starts
  an ephemeral cluster (initdb -A trust, fsync/synchronous_commit/
  full_page_writes OFF for speed, listen_addresses=127.0.0.1, free port) and
  SIGTERMs + removes it at teardown. When env `PCAI_TEST_PG_DSN` is set, that
  server is used instead and nothing is started/stopped.
- The fixture SKIPS (never errors) when the binaries are absent, initdb runs
  as root, or startup fails — the reason is reported in the skip message.
- Helpers build REAL `pcai_llm.db.Database` instances against explicit pools
  (no Settings/DSN plumbing), create/drop per-test databases on the cluster,
  and truncate the public schema for isolation.

Runtime discipline: the whole file must stay small (tens of seconds) — the
cluster is shared per module, per-test state is a fresh DATABASE or a
TRUNCATE, never a cluster restart.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import urllib.parse
import uuid as _uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from pcai_llm.db import Database
from pcai_llm.db import schema as db_schema

# Where the 2026-12-22 sandbox ships the PG 18.7 binaries; shutil.which covers
# PATH installs everywhere else. First hit wins per binary.
_PG_BIN_DIRS = ("/usr/bin", "/usr/pgsql-18/bin", "/usr/lib/postgresql/18/bin")
_BIN_NAMES = ("initdb", "postgres", "psql", "pg_isready")

# Hard bound on the readiness wait: a healthy local cluster answers SELECT 1
# within ~1-2 s even with fsync off; anything past this is a broken start.
_STARTUP_WAIT_S = 30.0
_STOP_WAIT_S = 15.0


class ClusterStartError(RuntimeError):
    """The ephemeral cluster could not be started (message carries the log tail)."""


def find_pg_binaries() -> dict[str, str] | None:
    """Resolve the four binaries we need, or None when any is missing."""
    found: dict[str, str] = {}
    for name in _BIN_NAMES:
        path = shutil.which(name)
        if path is None:
            for directory in _PG_BIN_DIRS:
                candidate = Path(directory) / name
                if candidate.exists() and os.access(candidate, os.X_OK):
                    path = str(candidate)
                    break
        if path is None:
            return None
        found[name] = path
    return found


def _free_port() -> int:
    """A port the kernel says is free (bind :0, read it, release it).

    The release-before-use window is the classic race; the caller retries a
    full start on failure, so a stolen port costs one retry, never a silent
    flaky success.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


class EphemeralCluster:
    """One throwaway PostgreSQL server in a tmpdir (start once, stop once)."""

    def __init__(self, binaries: Mapping[str, str]) -> None:
        self._binaries = dict(binaries)
        self._root: Path | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._log_path: Path | None = None
        self.port = 0
        self.dsn = ""

    def start(self) -> None:
        """initdb + postgres in a fresh tmpdir; raises ClusterStartError.

        Any failure after mkdtemp (initdb, the 3-attempt server-start retry, or
        an unexpected exception) removes the tmpdir before propagating: this
        object owns the directory and nothing else can clean it up (CV wave-1
        P3 — previously only the initdb-failure branch called _cleanup_dir).
        """
        self._root = Path(tempfile.mkdtemp(prefix="pcai-livepg-"))
        try:
            data_dir = self._root / "data"
            sock_dir = self._root / "sock"
            sock_dir.mkdir()
            self._log_path = self._root / "postgres.log"
            initdb = subprocess.run(
                [self._binaries["initdb"], "-D", str(data_dir), "-A", "trust", "-U", "postgres"],
                capture_output=True,
                timeout=120,
            )
            if initdb.returncode != 0:
                raise ClusterStartError(
                    f"initdb failed: {_tail(initdb.stderr) or _tail(initdb.stdout)}"
                )
            # initdb succeeded; only the SERVER start retries (a port stolen in the
            # _free_port window fails identically to a broken bind, and a fresh
            # port is the honest retry — the data dir restarts cleanly).
            last_error = ""
            for _attempt in range(3):
                self.port = _free_port()
                self.dsn = f"postgresql://postgres@127.0.0.1:{self.port}/postgres"
                try:
                    self._start_postgres(data_dir, sock_dir)
                    return
                except ClusterStartError as exc:
                    last_error = str(exc)
            raise ClusterStartError(last_error or "ephemeral cluster failed to start")
        except BaseException:
            # BaseException (not just Exception): a KeyboardInterrupt/SystemExit
            # mid-start must clean the tmpdir up too.
            self._cleanup_dir()
            raise

    def _start_postgres(self, data_dir: Path, sock_dir: Path) -> None:
        log = open(self._log_path, "wb")  # the child owns the fd; parent closes below
        try:
            self._proc = subprocess.Popen(
                [
                    self._binaries["postgres"],
                    "-D", str(data_dir),
                    "-k", str(sock_dir),
                    "-p", str(self.port),
                    "-c", "listen_addresses=127.0.0.1",
                    "-c", "fsync=off",
                    "-c", "synchronous_commit=off",
                    "-c", "full_page_writes=off",
                    "-c", "shared_buffers=64MB",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                # Own session/process group: a SIGKILL fallback can take the
                # whole tree (postgres + any children it spawned) down with
                # it instead of signalling the direct child only (CV wave-2 P3).
                start_new_session=True,
            )
        except BaseException:
            # Popen raised before the child owned the fd: close it here so a
            # failed start attempt does not leak the descriptor (CV wave-1 P3).
            log.close()
            raise
        try:
            self._wait_ready()
        except BaseException:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=_STOP_WAIT_S)
            except subprocess.TimeoutExpired:
                self._kill_hard(self._proc)
            log.close()
            raise
        log.close()

    @staticmethod
    def _kill_hard(proc: subprocess.Popen[bytes]) -> None:
        """SIGKILL the child AND its process group, then reap the child.

        The server runs in its own session (start_new_session=True), so any
        grandchild shares the group. A bare proc.kill() left the group alive
        and the direct child unreaped when SIGTERM was ignored (CV wave-2 P3:
        measured returncode None / state R / surviving grandchild)."""
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=_STOP_WAIT_S)
        except subprocess.TimeoutExpired:
            pass

    def _wait_ready(self) -> None:
        """Poll pg_isready (falling back to a psql SELECT 1) until accepting."""
        deadline = time.monotonic() + _STARTUP_WAIT_S
        isready = self._binaries.get("pg_isready")
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                raise ClusterStartError(f"postgres exited early: {self._log_tail()}")
            ready = False
            if isready is not None:
                probe = subprocess.run(
                    [isready, "-h", "127.0.0.1", "-p", str(self.port), "-U", "postgres"],
                    capture_output=True,
                    timeout=10,
                )
                ready = probe.returncode == 0
            else:
                probe = subprocess.run(
                    [self._binaries["psql"], self.dsn, "-tAc", "SELECT 1"],
                    capture_output=True,
                    timeout=10,
                )
                ready = probe.returncode == 0 and b"1" in probe.stdout
            if ready:
                return
            time.sleep(0.2)
        raise ClusterStartError(f"postgres not ready within {_STARTUP_WAIT_S}s: {self._log_tail()}")

    def stop(self) -> None:
        """SIGTERM the server, wait it out, then remove the whole tmpdir."""
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=_STOP_WAIT_S)
            except subprocess.TimeoutExpired:
                self._kill_hard(proc)
        self._cleanup_dir()

    def _cleanup_dir(self) -> None:
        if self._root is not None:
            shutil.rmtree(self._root, ignore_errors=True)
            self._root = None

    def _log_tail(self) -> str:
        if self._log_path is None or not self._log_path.exists():
            return "<no postgres log>"
        return self._log_path.read_text(errors="replace")[-2000:]


def _tail(stream: bytes | None) -> str:
    return (stream or b"").decode(errors="replace")[-800:].strip()


@pytest.fixture(scope="module")
def pg_dsn() -> Iterator[str]:
    """DSN of a running PostgreSQL for this module's tests (skip-safe).

    `PCAI_TEST_PG_DSN` wins when set (an operator/CI server is used as-is and
    torn down never). Otherwise an ephemeral cluster is started; any startup
    failure SKIPS the module with the reason instead of erroring the suite.
    """
    external = os.environ.get("PCAI_TEST_PG_DSN", "").strip()
    if external:
        _require_reachable(external)
        yield external
        return
    binaries = find_pg_binaries()
    if binaries is None:
        pytest.skip(
            "PostgreSQL binaries (initdb/postgres/psql/pg_isready) not found — "
            "live-PG integration tests need a PG server or PCAI_TEST_PG_DSN"
        )
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("initdb refuses to run as root — run the suite as an unprivileged user")
    cluster = EphemeralCluster(binaries)
    try:
        cluster.start()
    except (ClusterStartError, OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"ephemeral PostgreSQL cluster failed to start: {exc}")
    try:
        yield cluster.dsn
    finally:
        cluster.stop()


def _require_reachable(dsn: str) -> None:
    """Skip when an operator-provided PCAI_TEST_PG_DSN cannot be reached."""

    async def _probe() -> None:
        conn = await asyncpg.connect(dsn, timeout=5)
        await conn.close()

    try:
        asyncio.run(_probe())
    except Exception as exc:  # any fault is a skip reason, never a suite error
        pytest.skip(f"PCAI_TEST_PG_DSN is not reachable: {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# Database helpers — real pcai_llm.db.Database against explicit pools
# ---------------------------------------------------------------------------


async def open_database(dsn: str, *, min_size: int = 1, max_size: int = 4) -> Database:
    """A real Database bound to an explicit pool (no Settings/DSN plumbing).

    The task contract for these tests: `Database()` + a manual pool + the
    real `_ensure_schema()` / helper methods — nothing is faked.
    """
    database = Database()
    database.pool = await asyncpg.create_pool(
        dsn, min_size=min_size, max_size=max_size, command_timeout=30
    )
    return database


_DSN_NAME_RE = re.compile(r"[a-z0-9_]{1,63}")


def _dsn_with_database(base_dsn: str, database: str) -> str:
    if not _DSN_NAME_RE.fullmatch(database):
        raise ValueError(f"unsafe database name for DSN surgery: {database!r}")
    parts = urllib.parse.urlsplit(base_dsn)
    return urllib.parse.urlunsplit(parts._replace(path=f"/{database}"))


async def new_database(base_dsn: str, name: str) -> str:
    """CREATE DATABASE <name> on the cluster; returns the new DSN.

    Names are validated lowercase identifiers — the DDL interpolates them
    (CREATE/DROP DATABASE cannot be parameterized).
    """
    if not _DSN_NAME_RE.fullmatch(name):
        raise ValueError(f"unsafe database name: {name!r}")
    conn = await asyncpg.connect(base_dsn)
    try:
        await conn.execute(f"CREATE DATABASE {name}")
    finally:
        await conn.close()
    return _dsn_with_database(base_dsn, name)


async def drop_database(base_dsn: str, name: str) -> None:
    """DROP DATABASE IF EXISTS (terminating idle backends first)."""
    if not _DSN_NAME_RE.fullmatch(name):
        raise ValueError(f"unsafe database name: {name!r}")
    conn = await asyncpg.connect(base_dsn)
    try:
        await conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = $1 AND pid <> pg_backend_pid()",
            name,
        )
        await conn.execute(f"DROP DATABASE IF EXISTS {name}")
    finally:
        await conn.close()


async def truncate_public(database: Database) -> None:
    """Empty every table in public (FK-aware) — isolation on a shared DB."""
    await database.execute(
        """
        DO $$
        DECLARE t record;
        BEGIN
            FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
                EXECUTE format('TRUNCATE TABLE %I CASCADE', t.tablename);
            END LOOP;
        END $$
        """
    )


# ---------------------------------------------------------------------------
# Schema-gate instrumentation (the P2-9 replay counter + advisory locks)
# ---------------------------------------------------------------------------


class _CountingConnection:
    """asyncpg.Connection proxy counting FULL SCHEMA_SQL executions.

    The schema gate replays by executing the ENTIRE SCHEMA_SQL text through
    conn.execute() exactly once per replay — counting that exact string is
    the proof of "exactly one replay" for the concurrent-boot test and of
    "the second boot skipped" for the fingerprint test.
    """

    def __init__(self, conn: asyncpg.Connection, counter: dict[str, int]) -> None:
        self._conn = conn
        self._counter = counter

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def execute(self, query: str, *args: Any, **kwargs: Any) -> str:
        if isinstance(query, str) and query == db_schema.SCHEMA_SQL:
            self._counter["replays"] = self._counter.get("replays", 0) + 1
        return await self._conn.execute(query, *args, **kwargs)


def attach_schema_replay_counter(database: Database, counter: dict[str, int]) -> None:
    """Route database._ensure_schema()'s connection through the counting proxy.

    Instance-level seam: ONLY Database.acquire() is replaced (the schema
    gate's one connection path), so every other Database method keeps its
    real behaviour.
    """
    pool = database.pool
    if pool is None:
        raise RuntimeError("database not connected")

    @asynccontextmanager
    async def _counting_acquire() -> AsyncIterator[_CountingConnection]:
        conn = await pool.acquire()
        try:
            yield _CountingConnection(conn, counter)
        finally:
            await pool.release(conn)

    database.acquire = _counting_acquire  # type: ignore[method-assign]


@asynccontextmanager
async def hold_advisory_lock(dsn: str, lock_name: str) -> AsyncIterator[asyncpg.Connection]:
    """Hold a SESSION advisory lock on a raw connection for the block's
    duration — the "another replica holds the lock" stand-in for the
    lock-busy tests (pg_advisory_lock has no timeout by design, which is
    exactly why the gate polls pg_try_advisory_lock)."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("SELECT pg_advisory_lock(hashtext($1))", lock_name)
        yield conn
    finally:
        try:
            await conn.execute("SELECT pg_advisory_unlock(hashtext($1))", lock_name)
        except Exception:  # a broken connection releases the session lock anyway
            pass
        finally:
            await conn.close()


@asynccontextmanager
async def hold_advisory_xact_lock(dsn: str, lock_name: str) -> AsyncIterator[asyncpg.Connection]:
    """Hold a TRANSACTION-scoped advisory lock (open transaction) — the same
    namespace the canonical prunes' pg_try_advisory_xact_lock contends on;
    released by the ROLLBACK at teardown."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("BEGIN")
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", lock_name)
        yield conn
    finally:
        try:
            await conn.execute("ROLLBACK")
        except Exception:
            pass
        finally:
            await conn.close()


async def advisory_lock_free(dsn: str, lock_name: str) -> bool:
    """True when NO session holds the lock right now (try-acquire + release).

    Session- and transaction-scoped locks share one lock namespace, so this
    sees a holder of either flavor.
    """
    conn = await asyncpg.connect(dsn)
    try:
        got = await conn.fetchval("SELECT pg_try_advisory_lock(hashtext($1))", lock_name)
        if got:
            await conn.execute("SELECT pg_advisory_unlock(hashtext($1))", lock_name)
        return bool(got)
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Row fixtures shared by the integration tests
# ---------------------------------------------------------------------------


async def make_api_key(database: Database, *, name: str | None = None) -> Any:
    """Insert tenants -> users -> api_keys and return the key id (the FK root
    every store test needs). Fresh uuid-backed names keep the UNIQUE
    constraints happy across tests sharing one database."""
    suffix = _uuid.uuid4().hex[:12]
    key_name = name or f"livepg-key-{suffix}"
    tenant_id = await database.fetchval(
        "INSERT INTO tenants (name) VALUES ($1) RETURNING id", f"livepg-tenant-{suffix}"
    )
    user_id = await database.fetchval(
        "INSERT INTO users (tenant_id, name) VALUES ($1, $2) RETURNING id", tenant_id, key_name
    )
    key_id = await database.fetchval(
        "INSERT INTO api_keys (user_id, name, key_hash, key_prefix) "
        "VALUES ($1, $2, $3, $4) RETURNING id",
        user_id,
        key_name,
        f"hash-{suffix}",
        key_name[:10],
    )
    return key_id


@asynccontextmanager
async def fresh_schema_db(base_dsn: str, name: str) -> AsyncIterator[tuple[Database, str]]:
    """A FRESH database with SCHEMA_SQL applied, per test: total isolation.

    Creates the database, opens a real Database against it, runs the real
    `_ensure_schema()` (first boot -> the replay), yields
    ``(database, dsn_of_this_database)``, then closes the pool, drops the
    database and returns to the base DSN. The DSN matters beyond bookkeeping:
    advisory locks are DATABASE-scoped, so a lock-busy test must hold its
    stand-in lock on THIS database. With fsync off the whole cycle costs a
    fraction of a second, which keeps the module inside its runtime budget.
    """
    dsn = await new_database(base_dsn, name)
    database = await open_database(dsn)
    try:
        await database._ensure_schema()
        yield database, dsn
    finally:
        await database.close()
        await drop_database(base_dsn, name)

