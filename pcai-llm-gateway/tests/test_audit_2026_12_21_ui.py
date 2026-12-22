"""AUDIT-2026-12-21 zone z8-ui — remediation pins.

Pins the UI findings from documentation/Audits/AUDIT-2026-12-21.md against the
two self-contained console pages (admin.html, team_leader.html). House style:
string assertions over the checked-in HTML (the same technique as
tests/test_admin_ui.py) — no browser is required.

Finding map:
  P2-22  [P2] five guarded mutation handlers never caught their API call —
              a non-2xx rejected behind the modal backdrop (guarded()
              rethrows; the global unhandledrejection strip sits at the top of
              the page). Each primary write must be inside try/catch that
              banners e.message and keeps the dialog open.
  P3     chain-verify console read j.checked / j.first_bad_id from the TOP
              level, but /admin/audit/chain nests the per-trail detail under
              admin_audit / mcp_call_audit — the diagnostics never rendered.
  P3     audit action filter omitted 'tool_pin.clear' (server
              AUDIT_ACTIONS_DOC carries it; the pin-clear route emits it). The
              self-service trio (mcp.creds.self, mcp.creds.self.delete,
              mcp.grants.self) is deliberately NOT in either list — it never
              audits with an admin actor.
  P3     distiller panel was the one tab with no activateTab case — a fresh
              boot (keyless fetch -> 'unavailable') stayed wrong after Connect.
  P3     team_leader console had no deep-link/hash routing (admin.html gained
              it): hash is not honoured on boot, replaceState never written.

Existing UI invariant tests (test_admin_ui.py, test_admin_ui_cache.py,
test_admin_ui_inspector.py, test_team_leader_ui.py, test_admin_help.py) are
left untouched.
"""

from __future__ import annotations

import os
import re

ADMIN = os.path.join("src", "pcai_llm", "ui", "admin.html")
TEAM = os.path.join("src", "pcai_llm", "ui", "team_leader.html")
ROUTES_ADMIN = os.path.join("src", "pcai_llm", "api", "routes_admin.py")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _js_function(src: str, start: str) -> str:
    """Extract a JS function from `start` to its matching close (brace
    count — every function extracted here has balanced braces in strings /
    templates by construction)."""
    i = src.index(start)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i : k + 1]
    raise AssertionError(f"unclosed function from {start!r}")


# ---------------------------------------------------------------------------
# P2-22 — the five guarded mutation handlers catch their primary write
# ---------------------------------------------------------------------------


def _guarded_handler(src: str, handler_id: str) -> str:
    marker = f"guarded('{handler_id}'"
    i = src.index(marker)
    # the handler is the arrow passed as the second argument; brace-match
    # from the first "{" after the marker (the arrow body)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i : k + 1]
    raise AssertionError(f"unclosed handler {handler_id!r}")


_PRIMARY_WRITE = {
    "rp-save": "api('/users/' + userId + '/profile'",
    "ek-save": "api(`/keys/${id}`, { method: 'PATCH'",
    "tl-save": "api(`/mcp-servers/${encodeURIComponent(name)}`, { method: 'PATCH'",
    "sso-prof-save": "api(`/tenants/${tid}/sso-default-profile`, { method: 'PUT'",
    "tu-go": "api('/topup-requests/' + id + '/approve'",
}


def test_guarded_mutation_handlers_catch_their_primary_write() -> None:
    s = _read(ADMIN)
    for handler_id, call in _PRIMARY_WRITE.items():
        body = _guarded_handler(s, handler_id)
        assert call in body, f"{handler_id}: primary write not found"
        try_idx = body.index("try {")
        call_idx = body.index(call)
        catch_idx = body.index("} catch (e) { banner(e.message, 'error', 6000); return; }")
        assert try_idx < call_idx < catch_idx, (
            f"{handler_id}: primary write is not inside a try/catch that "
            "banners and returns (dialog stays open on failure)"
        )


def test_ek_save_profile_clear_put_is_also_caught() -> None:
    """The ek-save profile-apply block used to leave the profile_id=null PUT
    UNguarded (a failure rejected behind the backdrop, same P2-22 class). It
    must now mirror the sibling apply-profile failure branch: banner + return,
    dialog stays open, success behaviour (profNote set only on success)."""
    s = _read(ADMIN)
    body = _guarded_handler(s, "ek-save")
    assert "else if (!chosen && changed)" in body
    # the apply-profile branch and the profile-clear branch each banner once
    assert body.count("banner(`key fields saved, but ") == 2
    assert "clearing the profile failed" in body


def test_ek_save_apply_profile_inner_try_untouched() -> None:
    """The apply-profile failure branch keeps its existing semantics: it already
    caught and bannered (do not double-banner). Pin the original message."""
    s = _read(ADMIN)
    body = _guarded_handler(s, "ek-save")
    assert "profile apply failed: ${e.message}" in body
    # …and it returns rather than falling through to close the dialog
    i = body.index("profile apply failed")
    assert "return;" in body[i : i + 120]


# ---------------------------------------------------------------------------
# P3 — chain-verify reads the nested per-trail diagnostics
# ---------------------------------------------------------------------------


def _a_verify_block(src: str) -> str:
    start = src.index("$('a-verify').addEventListener")
    end = src.index("$('a-csv').addEventListener", start)
    return src[start:end]


def test_chain_verify_reads_nested_trail_fields() -> None:
    s = _read(ADMIN)
    block = _a_verify_block(s)
    # the per-trail diagnostics nest under admin_audit / mcp_call_audit
    assert "j.admin_audit" in block
    assert "j.mcp_call_audit" in block
    assert "details_unverified" in block
    # …and the top-level reads that never rendered are gone
    assert "j.checked" not in block
    assert "j.first_bad_id" not in block


def test_chain_verify_verdict_still_uses_top_level_ok_and_anchor() -> None:
    """The ✓/✗ verdict must stay anchored to the top-level worst-of roll-up
    (ok + anchor_status), NOT to the per-trail detail."""
    s = _read(ADMIN)
    block = _a_verify_block(s)
    assert "j.anchor_status" in block
    assert "j && j.ok" in block
    for failure in ("anchor-mismatch", "anchor-invalid", "trail-wiped"):
        assert failure in block


# ---------------------------------------------------------------------------
# P3 — the audit action filter can select tool_pin.clear
# ---------------------------------------------------------------------------


def _audit_actions(src: str) -> list[str]:
    m = re.search(r"const AUDIT_ACTIONS = \[(.*?)\];", src, re.DOTALL)
    assert m, "AUDIT_ACTIONS list not found"
    return re.findall(r"'([^']+)'", m.group(1))


def _server_audit_doc() -> set[str]:
    s = _read(ROUTES_ADMIN)
    m = re.search(r"AUDIT_ACTIONS_DOC = \((.*?)\)", s, re.DOTALL)
    assert m, "AUDIT_ACTIONS_DOC not found"
    return set(m.group(1).replace('"', " ").split())


def test_audit_actions_filter_includes_tool_pin_clear() -> None:
    s = _read(ADMIN)
    assert "tool_pin.clear" in _audit_actions(s)


def test_audit_actions_filter_covers_server_vocab() -> None:
    """Every action the server documents as admin-emittable must be selectable
    in the filter (drift = the operator cannot audit the pin-clear trail)."""
    s = _read(ADMIN)
    ui = set(_audit_actions(s))
    doc = _server_audit_doc()
    missing = sorted(doc - ui)
    assert not missing, f"server-documented actions missing from the filter: {missing}"


def test_audit_actions_filter_omits_self_service_trio() -> None:
    """The self-service vocabulary never audits with an admin actor, so it must
    not be in the admin filter (it is not in the server doc either)."""
    s = _read(ADMIN)
    ui = set(_audit_actions(s))
    for action in ("mcp.creds.self", "mcp.creds.self.delete", "mcp.grants.self"):
        assert action not in ui


# ---------------------------------------------------------------------------
# P3 — the distiller tab re-loads on activation
# ---------------------------------------------------------------------------


def test_activate_tab_has_distiller_case() -> None:
    s = _read(ADMIN)
    body = _js_function(s, "function activateTab(name) {")
    assert "if (name === 'distiller') loadDistiller()" in body


# ---------------------------------------------------------------------------
# P3 — team_leader console honours location.hash deep links
# ---------------------------------------------------------------------------


def test_team_leader_activate_tab_writes_hash() -> None:
    s = _read(TEAM)
    body = _js_function(s, "function activateTab(name) {")
    assert "history.replaceState(null, '', '#' + name)" in body


def test_team_leader_restore_saved_tab_prefers_hash() -> None:
    s = _read(TEAM)
    body = _js_function(s, "function restoreSavedTab() {")
    assert "location.hash" in body
    hash_idx = body.index("location.hash")
    storage_idx = body.index("sessionStore.get('pcai-team-leader-tab')")
    assert hash_idx < storage_idx, "hash deep link must outrank the remembered tab"


# ---------------------------------------------------------------------------
# Syntax guard: both pages still parse (one IIFE each, no build step)
# ---------------------------------------------------------------------------


def test_ui_script_blocks_parse() -> None:
    import subprocess
    import tempfile

    for path in (ADMIN, TEAM):
        s = _read(path)
        blocks = re.findall(r"<script>(.*?)</script>", s, re.DOTALL)
        assert blocks, f"no inline script blocks in {path}"
        for i, b in enumerate(blocks):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
                fh.write(b)
                tmp = fh.name
            try:
                r = subprocess.run(["node", "--check", tmp], capture_output=True, text=True, timeout=60)
                assert r.returncode == 0, f"{path} script block {i} does not parse:\n{r.stderr}"
            finally:
                os.unlink(tmp)
