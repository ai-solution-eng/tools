#!/usr/bin/env python3
"""Add directForeignTools: true to the ptc preset's tool-registry-ptc row.

WHY THIS IS A SCRIPT AND NOT AN EDIT: $DSH_HOME/profiles/web/cordis.patch.yml is
bind-mounted READ-ONLY into the agent sandbox (and the running host shares that
sandbox), so the only place this file can be changed is a host shell.

WHAT IT ADDS (harness patch dsh-relay-direct-foreign-tools.patch, already applied
and built): the PTC registry stops telling the model that run_code is the ONLY
directly callable tool. On this deployment the PCAI gateway relay offers
pcai_tools / pcai__retrieve / <server>__<tool> in the same request, so the
program-only rule is false and models wrap relay calls inside run_code
("TypeError: tools.prometheus__prom_query is not a function").

USAGE (host shell, fish or bash):
    python3 ~/Code/HPE/PCAI_LLM/apply-direct-foreign-tools.py

Then restart the harness (launcher: 'dsh web' via your sandboxed launcher).
Idempotent: a second run reports "already applied" and changes nothing.
"""

from __future__ import annotations

import difflib
import shutil
import sys
import time
from pathlib import Path

PROFILE = Path.home() / ".dsh" / "profiles" / "web" / "cordis.patch.yml"
ANCHOR = (
    "      - id: tool-registry-ptc\n"
    "        name: '@deepseek-ai/dsh-tool-registry-ptc'\n"
)
ADDED = (
    "      - id: tool-registry-ptc\n"
    "        name: '@deepseek-ai/dsh-tool-registry-ptc'\n"
    "        config:\n"
    "          # This route is the PCAI gateway relay (the provider sends\n"
    "          # X-PCAI-Execute-Tools: 1), so gateway-relayed tools ARE directly\n"
    "          # callable and the program-only instruction is false here.\n"
    "          # Requires the directForeignTools patch; see\n"
    "          # dsh-relay-direct-foreign-tools.md. 2026-12-01.\n"
    "          directForeignTools: true\n"
)


def _parses(text: str) -> tuple[bool, str]:
    """Structural YAML parse: the file uses !!js tags, which must not be a
    parse error, while structure/indentation errors still must be."""
    try:
        import yaml
    except ImportError:  # pragma: no cover - PyYAML ships in this fleet's env
        return True, "PyYAML not installed; skipped the structural check"

    # compose() builds the NODE GRAPH only — no constructor ever runs, so a
    # crafted tag cannot instantiate a Python object and the check is
    # structural by construction. Unknown tags (!!js) are carried as plain
    # nodes, so the profile's tag mix stays parseable.
    try:
        yaml.compose(text, Loader=yaml.SafeLoader)
        return True, "ok"
    except Exception as exc:  # noqa: BLE001 - report, never crash the edit
        return False, f"{type(exc).__name__}: {exc}"


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else PROFILE
    if not path.exists():
        print(f"FAIL: {path} does not exist", file=sys.stderr)
        return 1
    original = path.read_text()

    if "directForeignTools: true" in original:
        print(f"already applied: {path} already sets directForeignTools: true")
        return 0
    count = original.count(ANCHOR)
    if count != 1:
        print(
            f"FAIL: expected exactly one tool-registry-ptc row, found {count}. "
            "Nothing was written; edit the file by hand.",
            file=sys.stderr,
        )
        return 1

    updated = original.replace(ANCHOR, ADDED, 1)
    ok, why = _parses(updated)
    if not ok:
        print(f"FAIL: the edited YAML would not parse ({why}). Nothing was written.", file=sys.stderr)
        return 1

    backup = path.with_suffix(path.suffix + f".bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, backup)
    path.write_text(updated)

    print(f"backup: {backup}")
    print(f"wrote : {path}\n")
    sys.stdout.writelines(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=str(path) + " (before)",
            tofile=str(path) + " (after)",
            n=3,
        )
    )
    print("\nnext: restart the harness from a host shell so the preset re-mounts.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
