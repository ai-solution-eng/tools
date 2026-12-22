"""Pin the static SQL<->schema release gate (automation.sh Gate 1).

The 2026-12-21 remediation's batched prunes select rows by PostgreSQL's
implicit `ctid` system column; SCHEMA_SQL cannot declare it, so the checker
must exempt the SYSTEM columns (and only those). These tests pin BOTH halves:
the gate passes on the current tree, and a genuinely missing column still fails.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_sql_schema.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_sql_schema", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_gate_passes_on_the_current_tree() -> None:
    r = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, timeout=120, cwd=ROOT)
    assert r.returncode == 0, f"check_sql_schema failed:\n{r.stdout}\n{r.stderr}"


def test_system_columns_are_exempt_in_alias_check() -> None:
    mod = _load()
    tables = {"canonical_conversations": {"key_id", "updated_at"}}
    sql = (
        "DELETE FROM canonical_conversations c WHERE c.ctid IN "
        "(SELECT c.ctid FROM canonical_conversations c WHERE c.xmin < 1) "
        "AND c.xmax = 0 AND c.cmin = 0 AND c.cmax = 0 AND c.tableoid <> 0"
    )
    assert mod.check_alias_columns(sql, tables) == []
    for col in ("ctid", "xmin", "xmax", "cmin", "cmax", "tableoid"):
        assert col in mod._SYSTEM_COLUMNS
    # `oid` is NOT a universal system column — only WITH OIDS tables have it.
    assert "oid" not in mod._SYSTEM_COLUMNS


def test_missing_alias_column_is_still_flagged() -> None:
    mod = _load()
    tables = {"canonical_conversations": {"key_id", "updated_at"}}
    problems = mod.check_alias_columns(
        "DELETE FROM canonical_conversations c WHERE c.ctid IN "
        "(SELECT c.ctid FROM canonical_conversations c WHERE c.bogus_column < 1)",
        tables,
    )
    assert len(problems) == 1
    assert "c.bogus_column" in problems[0] and "canonical_conversations" in problems[0]


def test_unaliased_ctid_is_not_flagged() -> None:
    mod = _load()
    tables = {"responses_store": {"key_id", "expires_at"}}
    sql = (
        "DELETE FROM responses_store WHERE ctid IN "
        "(SELECT ctid FROM responses_store WHERE expires_at < now() LIMIT $1)"
    )
    assert mod.check_unaliased_columns(sql, tables) == []
