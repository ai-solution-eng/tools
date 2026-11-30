"""The identity policy module must stay byte-identical in both service images.

gate/ and mcp/ are separate build contexts, so the module is duplicated rather
than shared.  Two copies of a security decision drift silently unless something
asserts they are the same file - this is that assertion.  It also pins the
module to the standard library, because neither image may grow a dependency for
a policy parser (the gate image is deliberately tiny and the MCP image is the
fleet base).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COPIES = {
    "gate": ROOT / "gate" / "src" / "filer_gate" / "identity_policy.py",
    "mcp": ROOT / "mcp" / "src" / "seaweedfs_mcp" / "identity_policy.py",
}

ALLOWED_IMPORTS = {
    "fnmatch",
    "json",
    "os",
    "threading",
    "collections.abc",
    "dataclasses",
    "pathlib",
    "typing",
    "urllib.parse",
    "__future__",
}


def test_both_copies_exist() -> None:
    for component, path in COPIES.items():
        assert path.is_file(), f"{component}: missing {path}"


def test_copies_are_byte_identical() -> None:
    gate_bytes = COPIES["gate"].read_bytes()
    mcp_bytes = COPIES["mcp"].read_bytes()
    assert gate_bytes == mcp_bytes, (
        "gate/src/filer_gate/identity_policy.py and "
        "mcp/src/seaweedfs_mcp/identity_policy.py have diverged; "
        "edit one and copy it over the other"
    )


def test_module_imports_only_the_standard_library() -> None:
    tree = ast.parse(COPIES["gate"].read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    unexpected = {name for name in imported if name not in ALLOWED_IMPORTS and name.split(".")[0] not in {"urllib"}}
    assert not unexpected, f"identity_policy.py grew imports: {sorted(unexpected)}"


@pytest.mark.parametrize(
    "symbol",
    [
        "Policy",
        "PolicyError",
        "PolicyCache",
        "allows",
        "grant_matches",
        "is_admin",
        "is_denied",
        "is_readonly",
        "load_policy",
        "may_write",
        "normalize_target",
        "parse_policy",
        "visible_paths",
    ],
)
def test_public_api_is_present(symbol: str) -> None:
    """A copy that lost a symbol would import fine and fail at request time."""
    source = COPIES["gate"].read_text(encoding="utf-8")
    assert f"def {symbol}(" in source or f"class {symbol}" in source
