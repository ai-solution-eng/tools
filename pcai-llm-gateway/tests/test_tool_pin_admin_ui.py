"""Admin console: tool-definition pins card in the MCP tab (2026-12-18).

The durable tool_pins rows are the approvals that block an MCP tool whose
definition changed since an operator reviewed it. Before this card the only
lever was scripts/tool_pin_admin.py (needs a Postgres DSN + a restart); the
card makes the same re-approval resolvable from the console:

  * "Tool-definition pins" card AFTER the Registered servers table in
    #tab-mcp: hint, refresh, "check live definitions", "Re-approve all…",
    count/status line and the eight-column #tool-pins-table.
  * GET /admin/tool-pins (optionally ?check_live=1) through the shared
    api() helper; POST /admin/tool-pins/clear for one server__tool or
    {all: true, confirm: true}. Re-approving CLEARS the stored pin; the next
    observation approves the definition served then.
  * Lazy-loaded on MCP tab activation; an older backend 404s and the card
    degrades to a muted "tool pins unavailable — <msg>" row (never a banner on
    activation — a mixed-version fleet must not fail to open the tab).
  * Every dynamic value goes through esc(); the row action carries its target
    in data-* attributes and passes only this, never server/tool spliced into
    an inline onclick string (esc() is HTML escaping, not JS escaping).

Pinned the way this repo pins every UI contract (see tests/test_admin_ui.py):
static assertions keyed on ids / function names / structure, plus node-driven
tests for the pure row/notes/status helpers and for the load/clear wiring.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

ADMIN = Path(__file__).resolve().parents[1] / "src" / "pcai_llm" / "ui" / "admin.html"


def _read() -> str:
    return ADMIN.read_text(encoding="utf-8")


def _js_function(src: str, start: str) -> str:
    """Extract a JS function from start to its matching close (brace count).

    Same helper as tests/test_admin_ui_inspector.py: the bodies we extract hold
    balanced braces inside strings/templates by construction, so counting is
    enough and the test does not depend on the exact formatting inside.
    """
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


def _arrow_handler(src: str, selector: str) -> str:
    """Slice an assignment-arrow handler starting at selector through });."""
    i = src.index(selector)
    return src[i : src.index("});", i) + 3]


def _node(script: str, payload: dict, env_extra: dict[str, str] | None = None) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
        fh.write(script)
        path = fh.name
    try:
        env = dict(os.environ)
        env.update(env_extra or {})
        r = subprocess.run(
            ["node", path, json.dumps(payload)],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
    finally:
        os.unlink(path)
    assert r.returncode == 0, f"node harness failed:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    return json.loads(r.stdout)


# ---------------------------------------------------------------------------
# Static contract: card placement, columns, controls, semantics
# ---------------------------------------------------------------------------


def test_tool_pins_card_sits_after_registered_servers_in_mcp_tab() -> None:
    """The card lives INSIDE #tab-mcp, after the Registered servers table and
    before the Models section, with the contract's controls and eight columns."""
    s = _read()
    start = s.index('<section id="tab-mcp">')
    end = s.index("<!-- ============ MODELS ============ -->")
    tab = s[start:end]
    assert 'id="mcp-table"' in tab and 'id="tool-pins-card"' in tab
    assert tab.index('id="mcp-table"') < tab.index('id="tool-pins-card"'), (
        "the pins card must follow the Registered servers table"
    )
    assert "<h2>Tool-definition pins</h2>" in tab

    card = tab[tab.index('id="tool-pins-card"') :]
    # operator hint: approval semantics, block mode, next-observation meaning,
    # fleet-wide effect, no restart
    for phrase in (
        "Pins remember the definition each grant approved",
        "block",
        "withheld until an operator re-approves it",
        "clears the stored pin",
        "next observation",
        "never approves a future change",
        "On current builds the clear reaches every replica without a restart",
        "an older replica",
        "cached for up to ~2 min",
        "verify the re-approved tool in a new conversation",
    ):
        assert phrase in card, f"operator hint missing {phrase!r}"

    # controls + state slots
    for ident in ("tp-refresh", "tp-live", "tp-clear-all", "tp-status", "tp-notes", "tool-pins-table"):
        assert f'id="{ident}"' in card, f"missing #{ident}"
    assert "↻ refresh" in card
    assert "check live definitions" in card
    assert "Re-approve all…" in card
    assert 'class="danger mini" id="tp-clear-all"' in card, "Re-approve all must be a danger button"

    # the eight columns, in contract order
    table = card[card.index('id="tool-pins-table"') :]
    thead = table[table.index("<thead>") : table.index("</thead>")]
    heads = re.findall(r"<th[^>]*>(.*?)</th>", thead)
    assert heads == [
        "Server",
        "Tool",
        "Approved fingerprint",
        "First seen",
        "Last seen",
        "Served now",
        "State",
        "Actions",
    ], heads
    # pre-load body names the initial state; no external script or CDN added
    assert "not loaded yet" in table[: table.index("</table>")]
    assert re.search(r"<script[^>]+\bsrc\s*=", s) is None
    assert re.findall(r'(?:src|href)\s*=\s*["\']\s*https?://', s) == []


def test_mcp_nav_keywords_find_tool_pins() -> None:
    """Searching the rail for pin/fingerprint/reapprove/definition must land on
    MCP servers — the card is easy to miss under a tab labelled only 'MCP'."""
    s = _read()
    m = re.search(r'<button class="navitem" data-tab="mcp" data-kw="([^"]+)"', s)
    assert m, "MCP nav button with data-kw not found"
    kws = m.group(1).split()
    for kw in (
        "mcp",
        "servers",
        "federation",
        "tools",
        "acl",
        "grants",
        "register",
        "pin",
        "pins",
        "fingerprint",
        "reapprove",
        "definition",
    ):
        assert kw in kws, f"MCP nav keyword missing: {kw}"


# ---------------------------------------------------------------------------
# State + lazy load + graceful degradation
# ---------------------------------------------------------------------------


def test_state_tracks_tool_pins_and_loaded_flag() -> None:
    s = _read()
    m = re.search(r"const state = \{.*?\};", s, re.DOTALL)
    assert m, "state initializer not found"
    init = m.group(0)
    assert "toolPins: []" in init
    assert "toolPinsLoaded: false" in init
    assert "toolPinsLive: false" in init

    render = _js_function(s, "function tpRenderToolPins(d, live) {")
    assert "state.toolPins = pins;" in render
    assert "state.toolPinsLoaded = true;" in render
    assert "state.toolPinsLive = !!live;" in render
    assert "no tool-definition pins recorded" in render

    paint = _js_function(s, "function tpPaintUnavailable(e) {")
    assert "state.toolPins = [];" in paint
    assert "state.toolPinsLoaded = false;" in paint
    assert "state.toolPinsLive = false;" in paint


def test_activate_tab_lazy_loads_pins_and_degrades_muted() -> None:
    """MCP activation runs loadToolPins(false); an older backend 404 must land
    as a muted 'unavailable' row in the card — NEVER an error banner, because
    the same path fires on a boot/deep-link restore."""
    s = _read()
    act = _js_function(s, "function activateTab(name) {")
    line = "if (name === 'mcp') loadToolPins(false).catch(e => tpPaintUnavailable(e));"
    assert line in act
    # activation runs before the shared layout pass and keeps the return contract
    assert act.index(line) < act.index("layoutFormRowsNow();\n  return true;")
    # the activation line itself does not banner
    assert "banner" not in line
    # loadToolPins paints the muted state, then rethrows for manual callers
    load = _js_function(s, "async function loadToolPins(checkLive) {")
    assert "tpPaintUnavailable(e);" in load
    assert "throw e;" in load
    # the unavailable state is a muted table row (escaped), not a banner
    paint = _js_function(s, "function tpPaintUnavailable(e) {")
    assert "tool pins unavailable — " in paint
    assert "esc(msg)" in paint
    assert "banner(" not in paint, "the unavailable state must not pop a banner"
    assert 'class="muted"' in paint


# ---------------------------------------------------------------------------
# Endpoints, refresh/live controls, clear handlers
# ---------------------------------------------------------------------------


def test_load_tool_pins_endpoint_and_live_check() -> None:
    s = _read()
    load = _js_function(s, "async function loadToolPins(checkLive) {")
    # GET /admin/tool-pins (+ ?check_live=1) through the shared api() helper
    assert "api('/tool-pins' + (live ? '?check_live=1' : '')" in load
    # the live fan-out can outlast the default 20s api() budget (15s/server)
    assert "timeoutMs: 60000" in load
    assert "tpRenderToolPins(d, live);" in load
    assert "malformed payload" in load


def test_control_wiring_refresh_live_and_clear_all() -> None:
    s = _read()
    assert "$('tp-refresh').onclick = guarded('tp-refresh', async () => {" in s
    assert "$('tp-live').onclick = guarded('tp-live', async () => {" in s
    assert "$('tp-clear-all').onclick = () => clearAllToolPins($('tp-clear-all'));" in s

    ref = _arrow_handler(s, "$('tp-refresh').onclick")
    assert "loadToolPins(false)" in ref, "refresh must be the non-live GET"
    assert "banner(e.message, 'error'" in ref
    live = _arrow_handler(s, "$('tp-live').onclick")
    assert "loadToolPins(true)" in live, "live check must request check_live=1"
    assert "banner(e.message, 'error'" in live

    # inline handlers live in the ONE window registry
    reg = re.search(r"Object\.assign\(window, \{.*?\}\);", s, re.DOTALL)
    assert reg, "window handler registry missing"
    for name in ("reApproveToolPin", "clearToolPin", "clearAllToolPins"):
        assert name in reg.group(0), f"{name} missing from the window registry"


def test_clear_handlers_post_target_or_all_and_reload() -> None:
    s = _read()
    # dataset -> clearToolPin(server, tool, btn): no server/tool in inline JS
    row_handler = _js_function(s, "function reApproveToolPin(btn) {")
    assert "btn.dataset" in row_handler
    assert "clearToolPin(d.server || '', d.tool || '', btn)" in row_handler

    single = _js_function(s, "function clearToolPin(server, tool, btn) {")
    assert "withBtn(btn, async () => {" in single, "per-row clear must disable while in flight"
    assert "api('/tool-pins/clear', { method: 'POST', body: { server: s, tool: t } })" in single
    assert "s + '__' + t" in single, "the confirm must name server__tool"
    assert "confirm(" in single
    assert "NEXT observation" in single and "not a future change" in single
    assert "Applies to all replicas on current builds; no restart needed there." in single
    assert "await loadToolPins(false);" in single, "a clear must reload the table"
    assert "banner(e.message, 'error'" in single

    allfn = _js_function(s, "function clearAllToolPins(btn) {")
    assert "withBtn(btn || $('tp-clear-all'), async () => {" in allfn
    assert "api('/tool-pins/clear', { method: 'POST', body: { all: true, confirm: true } })" in allfn
    assert "confirm(" in allfn
    assert "Re-approve all " in allfn and "tool-definition pin" in allfn, "confirm must name the count"
    assert "NEXT observation" in allfn
    assert "Applies to all replicas on current builds; no restart needed there." in allfn
    assert "await loadToolPins(false);" in allfn, "a clear-all must reload the table"
    assert "banner(e.message, 'error'" in allfn


# ---------------------------------------------------------------------------
# Escaping discipline (static)
# ---------------------------------------------------------------------------


def test_row_escaping_and_data_attribute_action() -> None:
    """Every dynamic value is escaped; the re-approve target rides data-*
    attributes (esc()ed, attribute-safe) and the inline onclick passes only
    this — never a spliced server/tool string (esc() is not JS escaping)."""
    s = _read()
    row = _js_function(s, "function tpRowHtml(pin) {")
    assert row.count("onclick=") == 1
    assert 'onclick="reApproveToolPin(this)"' in row
    assert s.count('onclick="reApproveToolPin(this)"') == 1
    assert "reApproveToolPin('" not in s and 'reApproveToolPin("' not in s
    assert 'data-server="' in row and "esc(server)" in row
    assert 'data-tool="' in row and "esc(tool)" in row
    for expr in (
        "esc(server)",
        "esc(tool)",
        "tpFingerprintCell(p.approved_fingerprint)",
        "esc(tpFmtTs(p.first_seen))",
        "esc(tpFmtTs(p.last_seen))",
        "tpServedNow(p)",
        "tpStateBadge(p.state)",
        "tpLiveBadge(p)",
    ):
        assert expr in row, f"row renderer missing {expr}"
    # approved + current digests are mono with title=full
    fp = _js_function(s, "function tpFingerprintCell(fp) {")
    assert 'class="mono"' in fp and 'title="' in fp and "esc(String(fp))" in fp
    # no raw server/tool interpolation into a cell
    assert "'<td class=\"mono\">' + server" not in row
    assert "'<td class=\"mono\">' + tool" not in row


# ---------------------------------------------------------------------------
# Pure helpers under node: row/state/live/notes/status rendering + escaping
# ---------------------------------------------------------------------------

APPROVED = "f8cbed633b30d64d"
CURRENT = "0123456789abcdef"

_PINS = [
    {
        "server": "mm-rag",
        "tool": "recall_playbooks",
        "approved_fingerprint": APPROVED,
        "first_seen": "2026-12-17T10:00:00Z",
        "last_seen": "2026-12-18T09:30:00Z",
        "state": "synced",
        "current_fingerprint": APPROVED,
        "current_state": "match",
        "current_error": None,
    },
    {
        "server": "mm-rag",
        "tool": "recal_playbooks",
        "approved_fingerprint": APPROVED,
        "first_seen": "2026-12-17T10:00:00Z",
        "last_seen": "2026-12-18T09:30:00Z",
        "state": "diverged",
        "current_fingerprint": CURRENT,
        "current_state": "changed",
        "current_error": None,
    },
    {
        "server": "logsearch",
        "tool": "search_logs",
        "approved_fingerprint": APPROVED,
        "first_seen": None,
        "last_seen": None,
        "state": "memory_only",
        "current_fingerprint": None,
        "current_state": None,
        "current_error": None,
    },
    {
        "server": "k8s-ops",
        "tool": "list_pods",
        "approved_fingerprint": APPROVED,
        "first_seen": "2026-12-16T00:00:00Z",
        "last_seen": "2026-12-17T00:00:00Z",
        "state": "db_only",
        "current_fingerprint": None,
        "current_state": "unavailable",
        "current_error": "timeout <b>15s</b>",
    },
    {
        "server": "prometheus",
        "tool": "query",
        "approved_fingerprint": APPROVED,
        "state": "synced",
        "current_fingerprint": None,
        "current_state": "vanished",
        "current_error": None,
    },
    {
        "server": "gone",
        "tool": "old_tool",
        "approved_fingerprint": APPROVED,
        "state": "memory_only",
        "current_fingerprint": None,
        "current_state": "unregistered",
        "current_error": None,
    },
    {
        "server": 'mm-rag"><img src=x onerror=alert(1)>',
        "tool": "recall'<script>alert(2)</script>",
        "approved_fingerprint": '"><b>deadbeef</b>',
        "first_seen": "not-a-date",
        "last_seen": None,
        "state": '"><i>weird</i>',
        "current_fingerprint": '"><svg onload=alert(3)>',
        "current_state": '"><u>mystery</u>',
        "current_error": "boom<img src=x onerror=alert(4)>",
    },
]


def _pure_core(s: str) -> str:
    esc_fn = _js_function(s, "function esc(s) {")
    core = s[s.index("const TP_STATE_META") : s.index("function tpPaintUnavailable")]
    assert "function tpRowHtml(pin) {" in core
    assert "function tpNotesHtml(d) {" in core
    assert "function tpStatusText(d, live) {" in core
    return esc_fn + "\n" + core


_PURE_HARNESS = """
const P = JSON.parse(process.argv[2]);
const out = {
  rows: P.pins.map(tpRowHtml),
  states: P.states.map(tpStateBadge),
  live: P.live.map(tpLiveBadge),
  served: P.served.map(tpServedNow),
  fmt: P.fmt.map(tpFmtTs),
  notes: P.notes.map(tpNotesHtml),
  status: P.status.map(x => tpStatusText(x.d, x.live)),
};
console.log(JSON.stringify(out));
"""


def test_pure_helpers_under_node() -> None:
    """Drive the pure renderers with real payloads AND hostile strings:
    badges, live-check pills, served-now digest, empty cells, notes and the
    count/status line, with every dynamic value forced through esc()."""
    s = _read()
    payload = {
        "pins": _PINS,
        "states": ["synced", "memory_only", "db_only", "diverged", None, '"><img src=x onerror=alert(1)>'],
        "live": [
            {"current_state": "match"},
            {"current_state": "changed"},
            {"current_state": "vanished"},
            {"current_state": "unavailable", "current_error": "dns <b>fail</b>"},
            {"current_state": "unregistered"},
            {},
            {"current_state": '"><script>alert(1)</script>'},
        ],
        "served": [
            {"current_fingerprint": CURRENT},
            {"current_state": "unavailable", "current_error": "boom <x>"},
            {},
        ],
        "fmt": [None, "", "not-a-date", "2026-12-18T09:30:00Z"],
        "notes": [
            {"mode": "block", "persistence_ok": True, "db_ok": True, "db_error": None},
            {"mode": "warn", "persistence_ok": True, "db_ok": True},
            {"mode": "off", "persistence_ok": True, "db_ok": True},
            {
                "mode": "block",
                "persistence_ok": False,
                "db_ok": False,
                "db_error": "<img src=x onerror=alert(1)>",
            },
            {
                "mode": "block",
                "persistence_ok": True,
                "db_ok": False,
                "db_error": "permission denied <script>",
            },
        ],
        "status": [
            {"d": {"pins": _PINS[:3], "mode": "block"}, "live": False},
            {"d": {"pins": _PINS[:3], "mode": "block"}, "live": True},
            {"d": {"pins": [], "mode": "block"}, "live": True},
            {"d": {"pins": [_PINS[0]], "mode": "warn"}, "live": False},
            {"d": {"pins": _PINS[3:6], "mode": "block"}, "live": True},
        ],
    }
    got = _node(_pure_core(s) + "\n" + _PURE_HARNESS, payload, env_extra={"TZ": "UTC"})
    rows = got["rows"]

    # every row carries exactly one onclick, and it passes only this
    for r in rows:
        assert r.count("onclick=") == 1, r
        assert 'onclick="reApproveToolPin(this)"' in r
        assert "reApproveToolPin('" not in r

    # 0: synced + match, approved and current digest rendered mono with title=full
    r0 = rows[0]
    assert (
        '<span class="pill on" title="the durable pin and the in-process pin hold the same digest">synced</span>' in r0
    )
    assert '<span class="pill on" title="the live definition matches the approved fingerprint">match</span>' in r0
    assert r0.count(f'title="{APPROVED}">{APPROVED}</span>') == 2, "approved + served-now digests"
    assert 'data-server="mm-rag"' in r0 and 'data-tool="recall_playbooks"' in r0
    assert 'title="re-approve mm-rag__recall_playbooks —' in r0
    assert "2026" in r0, "first/last seen must be formatted timestamps"

    # 1: changed = red pill naming the action; served-now carries the NEW digest
    r1 = rows[1]
    assert (
        '<span class="pill off" title="the live definition differs from the approved fingerprint; in block mode this tool is withheld until the pin is cleared">changed — re-approve to accept</span>'
        in r1
    )
    assert (
        '<span class="pill off" title="durable and in-process pins disagree on the digest — the durable approval wins">diverged</span>'
        in r1
    )
    assert f'title="{CURRENT}">{CURRENT}</span>' in r1
    assert f'title="{APPROVED}">{APPROVED}</span>' in r1

    # 2: not live-checked => memory_only badge, no live badge, served-now muted dash
    r2 = rows[2]
    assert (
        '<span class="pill warn" title="no durable row — held only in this process and lost on restart">memory only</span>'
        in r2
    )
    assert "live definition" not in r2 and "re-approve to accept" not in r2
    assert '<span class="muted">—</span>' in r2
    assert r2.count("—") >= 3, "first/last seen and served now are absent"

    # 3: unavailable carries the escaped error; 4: vanished; 5: unregistered
    r3 = rows[3]
    assert (
        '<span class="pill warn" title="the live listing could not be fetched for this server — timeout &lt;b&gt;15s&lt;/b&gt;">unavailable</span>'
        in r3
    )
    assert "timeout <b>15s</b>" not in r3, "current_error must be escaped in the title"
    assert (
        '<span class="pill off" title="the server answered but this pinned tool is absent from its listing">vanished</span>'
        in rows[4]
    )
    assert (
        '<span class="pill warn" title="the server is not in the enabled MCP registry">unregistered</span>' in rows[5]
    )

    # 6: hostile server/tool/fingerprint/state/live values cannot break out
    r6 = rows[6]
    for raw in ("<img", "<script", "<svg", "<b>deadbeef", "<i>weird", "<u>mystery"):
        assert raw not in r6, f"unescaped {raw!r} in row: {r6}"
    assert "&lt;img" in r6 and "&lt;script" in r6 and "&lt;svg" in r6
    assert "&quot;&gt;&lt;b&gt;deadbeef&lt;/b&gt;" in r6
    assert 'data-server="mm-rag&quot;&gt;&lt;img src=x onerror=alert(1)&gt;"' in r6
    assert 'data-tool="recall&#39;&lt;script&gt;alert(2)&lt;/script&gt;"' in r6
    assert ">not-a-date</td>" in r6, "an unparseable timestamp renders verbatim (escaped)"
    onclick = re.search(r'onclick="([^"]*)"', r6)
    assert onclick and onclick.group(1) == "reApproveToolPin(this)"

    # state badges: all four labels + unknown fallback, hostile escaped
    states = got["states"]
    assert ">synced</span>" in states[0] and 'class="pill on"' in states[0]
    assert ">memory only</span>" in states[1] and 'class="pill warn"' in states[1]
    assert ">db only</span>" in states[2] and 'class="pill warn"' in states[2]
    assert ">diverged</span>" in states[3] and 'class="pill off"' in states[3]
    assert ">unknown</span>" in states[4]
    assert "<img" not in states[5] and "&lt;img" in states[5]

    # live badges: green match, red changed, vanished, amber unavailable with
    # the escaped error, unregistered, empty when not checked
    live = got["live"]
    assert 'class="pill on"' in live[0] and ">match</span>" in live[0]
    assert 'class="pill off"' in live[1] and ">changed — re-approve to accept</span>" in live[1]
    assert 'class="pill off"' in live[2] and ">vanished</span>" in live[2]
    assert 'class="pill warn"' in live[3] and ">unavailable</span>" in live[3]
    assert "dns &lt;b&gt;fail&lt;/b&gt;" in live[3] and "dns <b>fail</b>" not in live[3]
    assert 'class="pill warn"' in live[4] and ">unregistered</span>" in live[4]
    assert live[5] == ""
    assert "<script>" not in live[6] and "&lt;script&gt;" in live[6]

    # served now: current digest mono/title; unavailable error escaped; else dash
    served = got["served"]
    assert f'<span class="mono" title="{CURRENT}">{CURRENT}</span>' in served[0]
    assert 'title="boom &lt;x&gt;"' in served[1] and "boom <x>" not in served[1]
    assert served[2] == '<span class="muted">—</span>'

    # timestamps: null/empty -> dash, invalid -> verbatim, valid -> local string
    fmt = got["fmt"]
    assert fmt[0] == "—" and fmt[1] == "—"
    assert fmt[2] == "not-a-date"
    assert fmt[3] != "2026-12-18T09:30:00Z" and "2026" in fmt[3]

    # notes: block is silent; warn/off explain that changes are not blocked;
    # degraded persistence / unreadable DB warn loudly with escaped detail
    notes = got["notes"]
    assert notes[0] == ""
    assert "Mode: warn" in notes[1] and "NOT withheld" in notes[1] and "not being blocked" in notes[1]
    assert "Mode: off" in notes[2] and "pin enforcement is off" in notes[2]
    assert "Persistence degraded" in notes[3] and "in memory only" in notes[3]
    assert "&lt;img" in notes[3] and "<img" not in notes[3]
    assert "Durable pins unreadable" not in notes[3], "persistence_ok=false is the first warning"
    assert "Durable pins unreadable" in notes[4]
    assert "permission denied &lt;script&gt;" in notes[4] and "<script>" not in notes[4]

    # count/status line: pins, mode, and honest live state
    status = got["status"]
    assert status[0] == "3 pins · mode: block · live not checked"
    assert status[1] == "3 pins · mode: block · live: 1 match, 1 changed"
    assert status[2] == "0 pins · mode: block · live checked"
    assert status[3] == "1 pin · mode: warn · live not checked"
    assert status[4] == "3 pins · mode: block · live: 1 vanished, 1 unavailable, 1 unregistered"


# ---------------------------------------------------------------------------
# loadToolPins wiring under node: exact URL/opts, error path, sequence guard
# ---------------------------------------------------------------------------

_LOAD_HARNESS = """
const P = JSON.parse(process.argv[2]);
const calls = { api: [], renders: [], paints: [] };
const statusEl = { textContent: '' };
globalThis.$ = id => (id === 'tp-status' ? statusEl : null);
let apiImpl = null;
globalThis.api = async (path, opts) => {
  calls.api.push({ path: path, opts: opts || {} });
  return apiImpl(path, opts);
};
globalThis.tpRenderToolPins = (d, live) => {
  calls.renders.push({ d: d, live: live, statusBefore: statusEl.textContent });
};
globalThis.tpPaintUnavailable = e => {
  calls.paints.push(String((e && e.message) || e));
};
let tpLoadSeq = 0;

(async () => {
  const out = {};

  // 1. plain refresh: GET /tool-pins, render non-live
  statusEl.textContent = '';
  apiImpl = async () => P.payload;
  await loadToolPins(false);
  out.plain = { api: calls.api.slice(), renders: calls.renders.slice(), paints: calls.paints.slice() };

  // 2. live check: GET /tool-pins?check_live=1 with the longer client timeout
  calls.api.length = 0; calls.renders.length = 0; calls.paints.length = 0;
  statusEl.textContent = '';
  await loadToolPins(true);
  out.live = { api: calls.api.slice(), renders: calls.renders.slice() };

  // 3. failure: paints the muted unavailable state and rethrows for manual callers
  calls.api.length = 0; calls.renders.length = 0; calls.paints.length = 0;
  apiImpl = async () => { throw new Error('404 — Not Found'); };
  let threw = null;
  try { await loadToolPins(false); } catch (e) { threw = e.message; }
  out.fail = { threw: threw, renders: calls.renders.length, paints: calls.paints.slice() };

  // 4. sequence guard: a slower first request cannot overwrite the newer load
  calls.api.length = 0; calls.renders.length = 0; calls.paints.length = 0;
  let releaseFirst = null;
  const first = new Promise(res => { releaseFirst = res; });
  let n = 0;
  apiImpl = () => {
    n += 1;
    return n === 1 ? first : Promise.resolve(P.payload);
  };
  const p1 = loadToolPins(true);
  const p2 = loadToolPins(false);
  await p2;
  releaseFirst({ pins: [{ server: 'stale', tool: 'stale' }], mode: 'block' });
  await p1;
  out.race = { renders: calls.renders.map(r => ({ live: r.live, pins: (r.d.pins || []).length })) };

  console.log(JSON.stringify(out));
})();
"""


def test_load_tool_pins_under_node() -> None:
    """loadToolPins is the single fetch path: plain refresh uses GET
    /tool-pins with default opts; check-live adds ?check_live=1 + 60s timeout;
    failures paint unavailable and rethrow; overlapping loads resolve
    last-started-wins so a slow live check cannot overwrite a newer refresh."""
    s = _read()
    fn = _js_function(s, "async function loadToolPins(checkLive) {")
    payload = {"payload": {"pins": _PINS[:2], "mode": "block"}}
    got = _node(fn + "\n" + _LOAD_HARNESS, payload)

    plain = got["plain"]
    assert plain["api"] == [{"path": "/tool-pins", "opts": {}}]
    assert len(plain["renders"]) == 1 and plain["renders"][0]["live"] is False
    assert plain["renders"][0]["statusBefore"] == "loading…"
    assert plain["paints"] == []

    live = got["live"]
    assert live["api"] == [{"path": "/tool-pins?check_live=1", "opts": {"timeoutMs": 60000}}]
    assert len(live["renders"]) == 1 and live["renders"][0]["live"] is True

    fail = got["fail"]
    assert fail["threw"] == "404 — Not Found"
    assert fail["renders"] == 0
    assert fail["paints"] == ["404 — Not Found"]

    race = got["race"]["renders"]
    assert race == [{"live": False, "pins": 2}], f"stale load overwrote the newer one: {race}"


# ---------------------------------------------------------------------------
# DOM render + unavailable state under node (stub elements, real renderers)
# ---------------------------------------------------------------------------

_RENDER_HARNESS = """
const P = JSON.parse(process.argv[2]);
const body = { innerHTML: '' };
const statusEl = { textContent: '' };
const notesEl = { innerHTML: '' };
const tableEl = { querySelector: sel => (sel === 'tbody' ? body : null) };
globalThis.$ = id => {
  if (id === 'tool-pins-table') return tableEl;
  if (id === 'tp-status') return statusEl;
  if (id === 'tp-notes') return notesEl;
  return null;
};
globalThis.state = { toolPins: [], toolPinsLoaded: false, toolPinsLive: false };
const out = {};
tpRenderToolPins(P.block, false);
out.block = {
  body: body.innerHTML, status: statusEl.textContent, notes: notesEl.innerHTML,
  pins: state.toolPins.length, loaded: state.toolPinsLoaded, live: state.toolPinsLive,
};
tpRenderToolPins(P.warn, true);
out.warn = { body: body.innerHTML, status: statusEl.textContent, notes: notesEl.innerHTML };
tpRenderToolPins({ pins: [], mode: 'block', persistence_ok: true, db_ok: true }, false);
out.empty = { body: body.innerHTML, status: statusEl.textContent, notes: notesEl.innerHTML };
tpPaintUnavailable(new Error('404 — <b>Not Found</b>'));
out.gone = {
  body: body.innerHTML, status: statusEl.textContent, notes: notesEl.innerHTML,
  pins: state.toolPins.length, loaded: state.toolPinsLoaded, live: state.toolPinsLive,
};
console.log(JSON.stringify(out));
"""


def test_render_and_unavailable_state_under_node() -> None:
    """The DOM-facing half with stub elements: rows land in tbody, status and
    notes track the payload, empty renders the sentence, and a failed load
    wipes the table to the muted unavailable row (escaped) without a banner."""
    s = _read()
    core = _pure_core(s)
    paint = _js_function(s, "function tpPaintUnavailable(e) {")
    render = _js_function(s, "function tpRenderToolPins(d, live) {")
    payload = {
        "block": {
            "mode": "block",
            "pins": _PINS[:2],
            "persistence_ok": True,
            "db_ok": True,
            "durable": True,
            "db_error": None,
        },
        "warn": {
            "mode": "warn",
            "pins": [_PINS[0]],
            "persistence_ok": False,
            "db_ok": False,
            "durable": False,
            "db_error": "boot load <timeout>",
        },
    }
    got = _node(core + "\n" + paint + "\n" + render + "\n" + _RENDER_HARNESS, payload)

    block = got["block"]
    assert block["pins"] == 2 and block["loaded"] is True and block["live"] is False
    assert "mm-rag" in block["body"] and "recall_playbooks" in block["body"]
    assert block["body"].count("<tr>") == 2
    assert block["status"] == "2 pins · mode: block · live not checked"
    assert block["notes"] == "", "block mode + healthy persistence needs no note"

    warn = got["warn"]
    assert "Mode: warn" in warn["notes"] and "Persistence degraded" in warn["notes"]
    assert "boot load &lt;timeout&gt;" in warn["notes"] and "boot load <timeout>" not in warn["notes"]
    assert warn["status"] == "1 pin · mode: warn · live: 1 match"
    assert "changed — re-approve to accept" not in warn["body"]

    empty = got["empty"]
    assert empty["body"] == '<tr><td colspan="8" class="muted">no tool-definition pins recorded</td></tr>'
    assert empty["status"] == "0 pins · mode: block · live not checked"

    gone = got["gone"]
    assert (
        gone["body"]
        == '<tr><td colspan="8" class="muted">tool pins unavailable — 404 — &lt;b&gt;Not Found&lt;/b&gt;</td></tr>'
    )
    assert gone["status"] == "unavailable"
    assert gone["notes"] == ""
    assert gone["pins"] == 0 and gone["loaded"] is False and gone["live"] is False


# ---------------------------------------------------------------------------
# Clear handlers under node: confirm text, payloads, in-flight disable, reload,
# cancel / empty / error paths
# ---------------------------------------------------------------------------

_CLEAR_HARNESS = """
const calls = { confirms: [], fetches: [], banners: [], loads: [], disabledDuring: [] };
let confirmAnswer = true;
let apiError = null;
let apiResp = { ok: true, cleared: true, target: 'x', db_rows_deleted: 1, memory_removed: 1, note: 'n' };
let currentBtn = null;
let state = { toolPins: [], toolPinsLoaded: false, toolPinsLive: false };

function reset() {
  calls.confirms.length = 0; calls.fetches.length = 0; calls.banners.length = 0;
  calls.loads.length = 0; calls.disabledDuring.length = 0;
  confirmAnswer = true; apiError = null; currentBtn = null;
  apiResp = { ok: true, cleared: true, target: 'x', db_rows_deleted: 1, memory_removed: 1, note: 'n' };
}
globalThis.confirm = msg => { calls.confirms.push(String(msg)); return confirmAnswer; };
globalThis.banner = (msg, cls, timeout) => calls.banners.push({ msg: String(msg), cls: cls || '', timeout: timeout || 0 });
globalThis.api = async (path, opts) => {
  calls.fetches.push({ path: path, opts: opts || {} });
  calls.disabledDuring.push(!!(currentBtn && currentBtn.disabled));
  if (apiError) throw new Error(apiError);
  return apiResp;
};
globalThis.withBtn = async (btn, fn) => {
  if (btn && btn.disabled) return;
  if (btn) btn.disabled = true;
  try { return await fn(); } finally { if (btn) btn.disabled = false; }
};
globalThis.loadToolPins = async live => { calls.loads.push(live); };
globalThis.$ = id => ({ id: id, disabled: false });

const mkBtn = dataset => ({ dataset: dataset || {}, disabled: false });
const snap = extra => Object.assign({ confirms: calls.confirms.slice(), fetches: calls.fetches.slice(),
  banners: calls.banners.slice(), loads: calls.loads.slice(), disabledDuring: calls.disabledDuring.slice() }, extra || {});

(async () => {
  const out = {};

  // A. single re-approve, happy path
  reset();
  state = { toolPins: [{ server: 'mm-rag', tool: 'recall_playbooks' }], toolPinsLoaded: true, toolPinsLive: false };
  const btnA = mkBtn({ server: 'mm-rag', tool: 'recall_playbooks' });
  currentBtn = btnA;
  await reApproveToolPin(btnA);
  out.singleOk = snap({ disabledAfter: btnA.disabled });

  // B. single re-approve, operator cancels -> nothing sent
  reset();
  confirmAnswer = false;
  const btnB = mkBtn({ server: 'mm-rag', tool: 'recall_playbooks' });
  currentBtn = btnB;
  await reApproveToolPin(btnB);
  out.singleCancel = snap({ disabledAfter: btnB.disabled });

  // C. single re-approve, API failure -> error banner, no reload, button restored
  reset();
  apiError = '503 — durable delete failed';
  const btnC = mkBtn({ server: 'mm-rag', tool: 'recall_playbooks' });
  currentBtn = btnC;
  await reApproveToolPin(btnC);
  out.singleFail = snap({ disabledAfter: btnC.disabled });

  // D. missing target -> error banner, no confirm, no fetch
  reset();
  const btnD = mkBtn({});
  await clearToolPin('', '', btnD);
  out.missing = snap({ disabledAfter: btnD.disabled });

  // E. re-approve all, happy path
  reset();
  state = { toolPins: [{ server: 'a', tool: 'x' }, { server: 'b', tool: 'y' }, { server: 'c', tool: 'z' }],
            toolPinsLoaded: true, toolPinsLive: false };
  apiResp = { ok: true, cleared: true, target: 'all', db_rows_deleted: 3, memory_removed: 2, note: 'n' };
  const btnE = mkBtn({});
  currentBtn = btnE;
  await clearAllToolPins(btnE);
  out.allOk = snap({ disabledAfter: btnE.disabled });

  // F. re-approve all, operator cancels -> nothing sent
  reset();
  confirmAnswer = false;
  state = { toolPins: [{ server: 'a', tool: 'x' }, { server: 'b', tool: 'y' }], toolPinsLoaded: true };
  const btnF = mkBtn({});
  await clearAllToolPins(btnF);
  out.allCancel = snap({ disabledAfter: btnF.disabled });

  // G. re-approve all with an empty loaded list -> informational banner, no POST
  reset();
  state = { toolPins: [], toolPinsLoaded: true };
  await clearAllToolPins(mkBtn({}));
  out.allEmpty = snap();

  // H. re-approve all before the list loaded -> count unknown, POST still allowed
  reset();
  state = { toolPins: [], toolPinsLoaded: false };
  await clearAllToolPins(mkBtn({}));
  out.allUnloaded = snap();

  // I. re-approve all, API failure -> error banner, no reload
  reset();
  apiError = '503 — db down';
  state = { toolPins: [{ server: 'a', tool: 'x' }, { server: 'b', tool: 'y' }], toolPinsLoaded: true };
  const btnI = mkBtn({});
  currentBtn = btnI;
  await clearAllToolPins(btnI);
  out.allFail = snap({ disabledAfter: btnI.disabled });

  // J. hostile target name travels verbatim in the payload/confirm (plain text,
  //    never HTML) — escaping is the banner's job, not the payload's
  reset();
  state = { toolPins: [], toolPinsLoaded: true };
  const btnJ = mkBtn({ server: 'a<b>', tool: 'c"d' });
  currentBtn = btnJ;
  await reApproveToolPin(btnJ);
  out.hostile = snap();

  console.log(JSON.stringify(out));
})();
"""


def test_clear_handlers_under_node() -> None:
    """Exercise the real clear handlers with stubs: confirm naming
    server__tool/count, POST bodies, in-flight button disable, reload on
    success, cancel/empty/error paths and free-text banners."""
    s = _read()
    funcs = "\n".join(
        [
            _js_function(s, "function reApproveToolPin(btn) {"),
            _js_function(s, "function clearToolPin(server, tool, btn) {"),
            _js_function(s, "function clearAllToolPins(btn) {"),
        ]
    )
    got = _node(funcs + "\n" + _CLEAR_HARNESS, {})

    # A. single happy path: names server__tool, warns about next observation,
    #    disables the button while in flight, posts {server,tool}, reloads
    a = got["singleOk"]
    assert len(a["confirms"]) == 1
    msg = a["confirms"][0]
    assert "mm-rag__recall_playbooks" in msg
    assert "NEXT observation" in msg and "not a future change" in msg
    assert "Applies to all replicas on current builds; no restart needed there." in msg
    assert a["fetches"] == [
        {
            "path": "/tool-pins/clear",
            "opts": {"method": "POST", "body": {"server": "mm-rag", "tool": "recall_playbooks"}},
        }
    ]
    assert a["loads"] == [False], "must reload after a clear"
    assert a["disabledDuring"] == [True], "button must be disabled while the POST is in flight"
    assert a["disabledAfter"] is False
    assert a["banners"] and a["banners"][-1]["cls"] == ""
    assert "cleared mm-rag__recall_playbooks" in a["banners"][-1]["msg"]

    # B. cancel: nothing sent, no reload, button restored
    b = got["singleCancel"]
    assert len(b["confirms"]) == 1 and "mm-rag__recall_playbooks" in b["confirms"][0]
    assert b["fetches"] == [] and b["loads"] == [] and b["banners"] == []
    assert b["disabledAfter"] is False

    # C. API failure: error banner, no reload, button restored
    c = got["singleFail"]
    assert len(c["fetches"]) == 1
    assert c["loads"] == []
    assert c["banners"] and c["banners"][-1]["cls"] == "error"
    assert "503 — durable delete failed" in c["banners"][-1]["msg"]
    assert c["disabledAfter"] is False

    # D. missing target: error banner, no confirm, no fetch
    d = got["missing"]
    assert d["confirms"] == [] and d["fetches"] == [] and d["loads"] == []
    assert d["banners"] and d["banners"][-1]["cls"] == "error"
    assert "target missing" in d["banners"][-1]["msg"]

    # E. all happy path: confirm names the count; body is {all:true, confirm:true}
    e = got["allOk"]
    assert len(e["confirms"]) == 1
    assert "Re-approve all 3 tool-definition pins?" in e["confirms"][0]
    assert "NEXT observation" in e["confirms"][0]
    assert e["fetches"] == [
        {"path": "/tool-pins/clear", "opts": {"method": "POST", "body": {"all": True, "confirm": True}}}
    ]
    assert e["loads"] == [False]
    assert e["disabledDuring"] == [True] and e["disabledAfter"] is False
    assert "re-approved all — cleared 3 durable pin row(s) and 2 in-memory pin(s)" in e["banners"][-1]["msg"]

    # F. all cancel: nothing sent
    f = got["allCancel"]
    assert len(f["confirms"]) == 1 and "Re-approve all 2 tool-definition pins?" in f["confirms"][0]
    assert f["fetches"] == [] and f["loads"] == [] and f["disabledAfter"] is False

    # G. loaded empty list: informational banner, no confirm, no POST
    g = got["allEmpty"]
    assert g["confirms"] == [] and g["fetches"] == []
    assert g["banners"][-1]["msg"] == "no tool-definition pins recorded — nothing to re-approve"

    # H. unloaded list: confirm says the count is unknown, POST still fires
    h = got["allUnloaded"]
    assert len(h["confirms"]) == 1 and "count is unknown" in h["confirms"][0]
    assert h["fetches"][0]["opts"]["body"] == {"all": True, "confirm": True}
    assert h["loads"] == [False]

    # I. all failure: error banner, no reload
    i = got["allFail"]
    assert len(i["fetches"]) == 1 and i["loads"] == []
    assert i["banners"][-1]["cls"] == "error" and "503 — db down" in i["banners"][-1]["msg"]
    assert i["disabledAfter"] is False

    # J. hostile target: verbatim in confirm + JSON body (never spliced into HTML)
    j = got["hostile"]
    assert 'a<b>__c"d' in j["confirms"][0]
    assert j["fetches"][0]["opts"]["body"] == {"server": "a<b>", "tool": 'c"d'}


# ---------------------------------------------------------------------------
# Script parse guard (the console is one IIFE with no build step)
# ---------------------------------------------------------------------------


def test_admin_script_blocks_still_parse() -> None:
    s = _read()
    blocks = re.findall(r"<script>(.*?)</script>", s, re.DOTALL)
    assert len(blocks) >= 1
    for i, block in enumerate(blocks):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write(block)
            path = fh.name
        try:
            r = subprocess.run(["node", "--check", path], capture_output=True, text=True, timeout=60)
        finally:
            os.unlink(path)
        assert r.returncode == 0, f"script block {i} does not parse:\n{r.stderr}"


def test_api_helper_does_not_mask_a_specific_503_detail() -> None:
    """The pin clear returns 503 on a DB fault; api() must not rewrite every 503
    to 'admin API disabled' before parsing the body (only the admin-gate text
    keeps that hint)."""
    s = _read()
    # _js_function cannot slice this signature (its `opts = {}` default closes the
    # brace count early); slice to the next section banner instead.
    i = s.index("async function api(path, opts = {}) {")
    api = s[i : s.index("// ---------- keys ----------", i)]
    assert "const detail = typeof j.detail === 'string' ? j.detail : '';" in api
    assert "if (r.status === 503 && detail === 'admin API disabled')" in api
    assert "if (r.status === 503) throw new Error('503 — admin API disabled" not in api
    assert "detail || JSON.stringify(j.detail || j)" in api
