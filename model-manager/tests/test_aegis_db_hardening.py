"""AEGIS Zone B regression tests: AIOLI DB hardening (app/db.py).

Why these exist
---------------
The AEGIS scan flagged db.py twice for one root cause and once for privilege:

* AEGIS-SAST-001 (high) - "SQL injection via string-formatted query" at the
  existing-rows SELECT, because the statement was assembled inside the
  cursor.execute(...) call.  The interpolated text was a module constant, so it
  was not exploitable, but the pattern is exactly what the deterministic rule
  matches, and it must stay out of the codebase rather than be argued about.
* AEGIS-LLM-004 (low) - the same concatenation, reported as fragile SQL.
* AEGIS-LLM-003 (medium) - the write path connects as the AIOLI database
  superuser (default aioli.dbUser=postgres).

What is pinned here:

1. Both statements are module-level constants built ONCE at import from the
   frozen column tuples.  The only text interpolated into SQL is that tuple; the
   only value that reaches a statement travels as a %s bind parameter.
   test_the_module_has_no_formatted_execute_statement() walks the AST the same
   way AEGIS-SAST-001 does, so the finding cannot come back unnoticed.
2. A write that would run as a superuser is refused unless the operator sets
   AIOLI_DB_ALLOW_SUPERUSER=true; using the opt-out warns in the log.  The read
   paths never probe for privilege because they force a read-only session.

No cluster, no network, and no psycopg2 install: the driver is stubbed the way
the rest of the suite stubs it.
"""

from __future__ import annotations

import ast
import logging
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _install_psycopg2_shim() -> None:
    """db.py imports psycopg2 at module level; the tests must not need it.

    Mirrors the shims the rest of the suite installs, plus the exception types,
    so the least-privilege guard raises the same OperationalError the HTTP
    routes map to a 502.
    """
    if "psycopg2" in sys.modules:
        return

    def _no_db(*_args, **_kwargs):
        raise RuntimeError("tests must not open a real database connection")

    class Error(Exception):
        pass

    class OperationalError(Error):
        pass

    psycopg2 = types.ModuleType("psycopg2")
    psycopg2.__path__ = []  # mark as a package so psycopg2.extras resolves
    psycopg2.connect = _no_db  # type: ignore[attr-defined]
    psycopg2.Error = Error  # type: ignore[attr-defined]
    psycopg2.OperationalError = OperationalError  # type: ignore[attr-defined]

    extensions = types.ModuleType("psycopg2.extensions")
    extensions.ISOLATION_LEVEL_AUTOCOMMIT = 0  # type: ignore[attr-defined]
    extras = types.ModuleType("psycopg2.extras")
    extras.Json = lambda value: value  # type: ignore[attr-defined]

    sys.modules["psycopg2"] = psycopg2
    sys.modules["psycopg2.extensions"] = extensions
    sys.modules["psycopg2.extras"] = extras


_install_psycopg2_shim()
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from model_manager.app import db  # noqa: E402

# ---------------------------------------------------------------------------
# Fakes: one cursor that answers exactly the statements db.py is allowed to run
# ---------------------------------------------------------------------------


class FakeCursor:
    """Records every statement; serves the role probe, the SELECT and the INSERT."""

    def __init__(self, *, is_superuser: str = "off", existing: dict | None = None):
        self.is_superuser = is_superuser
        self.existing = existing or {}
        self.queries: list[tuple[str, object]] = []
        self.inserts: list[list] = []
        self.updates: list[list] = []
        self.rowcount = 0
        self._rows: list[tuple] = []

    def execute(self, sql, params=None):
        self.queries.append((sql, params))
        if sql == db._WRITE_ROLE_PROBE_SQL:
            self._rows = [(self.is_superuser,)]
        elif sql == db.EXISTING_ROWS_SQL:
            rows = self.existing.get(params[0], [])
            self._rows = [tuple(row.get(column) for column in db.EXISTING_COLUMNS) for row in rows]
        elif sql == db.INSERT_PACKAGED_MODEL_SQL:
            self.inserts.append(list(params))
            self._rows = [(4242,)]
        elif sql.lstrip().startswith("UPDATE packaged_models"):
            self.updates.append(list(params))
            self.rowcount = 1
            self._rows = []
        elif sql.lstrip().startswith("SELECT"):
            self._rows = []
        else:
            raise AssertionError(f"unexpected statement: {sql!r}")

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    """Connection stub: enough for 'with conn, conn.cursor()' and close()."""

    def __init__(self, cursor):
        self._cursor = cursor
        self.closed = False

    def cursor(self):
        return self._cursor

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        self.closed = True


def _service(**overrides):
    kwargs = {
        "k8s": None,
        "host": "",
        "port": 0,
        "dbname": "",
        "user": "postgres",
        "secret_name": "",
        "secret_ns": "",
        "secret_key": "",
    }
    kwargs.update(overrides)
    return db.AioliDB(**kwargs)


def _connect_to(monkeypatch, cursor):
    conn = FakeConn(cursor)
    monkeypatch.setattr(db.psycopg2, "connect", lambda **kwargs: conn)
    return conn


def _config():
    return {"name": "model-a", "image": "vllm/vllm-openai:v1"}


def _refused_error_type():
    """psycopg2.OperationalError with a real driver, AioliDBError without one."""
    return getattr(db.psycopg2, "OperationalError", db.AioliDBError)


# ---------------------------------------------------------------------------
# The statements are static module constants, values are bind parameters
# ---------------------------------------------------------------------------


def test_the_select_statement_is_a_module_constant_with_the_name_bound():
    assert isinstance(db.EXISTING_ROWS_SQL, str)
    assert db.EXISTING_ROWS_SQL == db._select_existing_rows_sql()
    assert db.EXISTING_ROWS_SQL.count("%s") == 1
    assert "WHERE name = %s" in db.EXISTING_ROWS_SQL
    for column in db.EXISTING_COLUMNS:
        assert column in db.EXISTING_ROWS_SQL


def test_the_insert_statement_is_a_module_constant_with_one_bind_per_column():
    assert isinstance(db.INSERT_PACKAGED_MODEL_SQL, str)
    assert db.INSERT_PACKAGED_MODEL_SQL == db._insert_packaged_model_sql()
    assert db.INSERT_PACKAGED_MODEL_SQL.count("%s") == len(db.COLUMNS)
    for column in db.COLUMNS:
        assert column in db.INSERT_PACKAGED_MODEL_SQL


def test_existing_rows_executes_the_constant_with_the_name_as_a_parameter():
    cursor = FakeCursor()
    assert db.AioliDB._existing_rows(cursor, "model-a") == []
    assert cursor.queries == [(db.EXISTING_ROWS_SQL, ("model-a",))]


def test_push_one_executes_the_insert_constant_and_binds_every_value():
    cursor = FakeCursor()
    result = db.AioliDB._push_one(cursor, _config())
    assert result["status"] == "pushed"
    assert cursor.queries[0] == (db.EXISTING_ROWS_SQL, ("model-a",))
    assert cursor.queries[1][0] == db.INSERT_PACKAGED_MODEL_SQL
    assert len(cursor.queries[1][1]) == len(db.COLUMNS)
    assert "id=4242" in result["detail"]


def test_a_non_identifier_column_name_cannot_reach_the_statement():
    # The guard is what keeps "the column list is a constant" true if somebody
    # ever derives it from config: a non-identifier stops at import time.
    with pytest.raises(RuntimeError, match="plain identifiers"):
        db._identifier_list(("name", "version); DROP TABLE packaged_models; --"))


def _formatted_execute_statements(source: str) -> list[str]:
    """Every execute(...) whose statement argument is built by formatting.

    This is the shape AEGIS-SAST-001 matches: an f-string, a '+' or '%'
    expression, or a .format() call passed straight to the cursor.
    """
    offenders: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in {"execute", "executemany", "executescript"}:
            continue
        statement = node.args[0]
        formatted = isinstance(statement, ast.BinOp | ast.JoinedStr)
        if isinstance(statement, ast.Call) and getattr(statement.func, "attr", "") == "format":
            formatted = True
        if formatted:
            offenders.append(ast.unparse(node))
    return offenders


def test_the_module_has_no_formatted_execute_statement():
    source = (REPO / "src" / "model_manager" / "app" / "db.py").read_text(encoding="utf-8")
    assert _formatted_execute_statements(source) == []


def test_every_execute_statement_is_a_literal_or_a_module_constant():
    source = (REPO / "src" / "model_manager" / "app" / "db.py").read_text(encoding="utf-8")
    statements = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "execute":
            statements.append(node.args[0])
    assert statements, "the AST walk should have found the execute calls"
    assert all(isinstance(statement, ast.Constant | ast.Name) for statement in statements)


# ---------------------------------------------------------------------------
# Least privilege on the write path
# ---------------------------------------------------------------------------


def test_a_superuser_write_is_refused_by_default(monkeypatch):
    monkeypatch.delenv(db.ALLOW_SUPERUSER_ENV, raising=False)
    cursor = FakeCursor(is_superuser="on")
    conn = _connect_to(monkeypatch, cursor)
    service = _service()
    assert service.allow_superuser is False
    with pytest.raises(_refused_error_type(), match="superuser"):
        service._push_sync([_config()], "pw")
    assert cursor.inserts == []
    assert conn.closed is True


def test_the_refusal_names_the_opt_out_instead_of_just_failing(monkeypatch):
    monkeypatch.delenv(db.ALLOW_SUPERUSER_ENV, raising=False)
    cursor = FakeCursor(is_superuser="on")
    _connect_to(monkeypatch, cursor)
    with pytest.raises(_refused_error_type()) as excinfo:
        _service()._push_sync([_config()], "pw")
    message = str(excinfo.value)
    assert db.ALLOW_SUPERUSER_ENV in message
    assert "INSERT/UPDATE on packaged_models" in message


def test_a_superuser_write_may_be_accepted_explicitly_and_is_logged(monkeypatch, caplog):
    monkeypatch.delenv(db.ALLOW_SUPERUSER_ENV, raising=False)
    caplog.set_level(logging.WARNING)
    cursor = FakeCursor(is_superuser="on")
    _connect_to(monkeypatch, cursor)
    results = _service(allow_superuser=True)._push_sync([_config()], "pw")
    assert results[0]["status"] == "pushed"
    assert len(cursor.inserts) == 1
    assert db.ALLOW_SUPERUSER_ENV in caplog.text
    assert "superuser" in caplog.text


def test_the_environment_opt_out_is_honoured(monkeypatch):
    # The chart can set AIOLI_DB_ALLOW_SUPERUSER without any main.py change.
    monkeypatch.setenv(db.ALLOW_SUPERUSER_ENV, "true")
    cursor = FakeCursor(is_superuser="on")
    _connect_to(monkeypatch, cursor)
    service = _service()
    assert service.allow_superuser is True
    assert service._push_sync([_config()], "pw")[0]["status"] == "pushed"
    assert len(cursor.inserts) == 1


def test_a_non_superuser_role_writes_without_an_opt_out(monkeypatch):
    monkeypatch.delenv(db.ALLOW_SUPERUSER_ENV, raising=False)
    cursor = FakeCursor(is_superuser="off")
    _connect_to(monkeypatch, cursor)
    assert _service()._push_sync([_config()], "pw")[0]["status"] == "pushed"
    assert len(cursor.inserts) == 1


def test_the_description_update_write_is_guarded_too(monkeypatch):
    monkeypatch.delenv(db.ALLOW_SUPERUSER_ENV, raising=False)
    cursor = FakeCursor(is_superuser="on")
    _connect_to(monkeypatch, cursor)
    with pytest.raises(_refused_error_type(), match="superuser"):
        _service()._update_description_sync("42", "new description", "pw")
    assert cursor.updates == []


def test_the_read_paths_are_read_only_and_never_probe_for_privilege(monkeypatch):
    cursor = FakeCursor()
    captured = {}

    def fake_connect(**kwargs):
        captured.update(kwargs)
        return FakeConn(cursor)

    monkeypatch.setattr(db.psycopg2, "connect", fake_connect)
    assert _service()._fetch_packaged_uris_sync("pw") == []
    assert captured["options"] == "-c default_transaction_read_only=on"
    assert all(sql != db._WRITE_ROLE_PROBE_SQL for sql, _params in cursor.queries)


def test_a_refused_write_still_raises_without_the_real_driver_errors(monkeypatch):
    # With psycopg2 stubbed (the suite's normal case) there is no OperationalError
    # to raise, and the refusal must not turn into an AttributeError.
    monkeypatch.delattr(db.psycopg2, "OperationalError", raising=False)
    assert isinstance(db._write_refused("no"), db.AioliDBError)
