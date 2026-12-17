"""Admin console: usage-over-time chart + MCP server inspector (2026-11-30).

Two operator-facing features landed in ONE hand-written single-file console,
so they are pinned the way this repo pins every UI contract (see
tests/test_admin_ui.py): static assertions over the checked-in HTML, keyed on
FUNCTION NAMES and structural ids rather than exact markup, so the next edit
to either feature does not have to rewrite the test.

  A  Usage -> "usage over time": a per-user token chart for the window the
     By-key table is showing. Solid = cache-free input tokens, dashed =
     output tokens, one colour per user. The card is click-generated (the
     series query is expensive) and the plot is hand-rolled inline SVG: the
     console is served from the gateway pod and must work fully offline, so a
     chart library is not an option.

  B  MCP -> the server NAME opens a two-pane inspector: the live tool catalog
     on the left, a schema-generated argument form + Execute + a raw-JSON
     escape hatch on the right. The name used to be inert, and the allowlist
     editor lived on a successful connection test — so the row gained an
     explicit allowlist button to keep that route reachable.

The two pure helpers (the axis humaniser and the schema->field mapper) are
exercised for real under node, the same way tests/test_admin_help.py drives
the help renderer: they touch no DOM, so no browser harness is needed.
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
    """Extract a JS function from `start` to its matching close (brace count).

    Same helper as tests/test_audit_20261110_ui.py: the bodies we extract hold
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


# ---------------------------------------------------------------------------
# Feature A — usage over time
# ---------------------------------------------------------------------------


def test_usage_chart_button_card_and_lazy_fetch() -> None:
    """The button rides the Usage header row and the card starts HIDDEN: the
    series buckets the whole ledger once per user, so it is click-generated.
    The card sits directly under #usage-summary (before By model), and it
    fetches through the shared window->args helper, never a second window."""
    s = _read()
    assert 'id="u-chart-btn"' in s
    assert "▤ usage over time" in s
    # the button lives in the header row ABOVE the summary table it belongs to
    assert s.index('id="u-chart-btn"') < s.index('id="usage-summary"')
    # ... and next to the page-wide refresh it is modelled on
    assert 'id="u-reload"' in s

    card = re.search(r'<div class="card" id="u-chart-card"[^>]*>', s)
    assert card, "the chart card is missing"
    assert "hidden" in card.group(0), "the chart card must start hidden"
    # directly below the summary table, before the By-model rollup
    assert s.index('id="usage-summary"') < s.index('id="u-chart-card"')
    assert s.index('id="u-chart-card"') < s.index("<h3>By model</h3>")

    # the fetch is in uChartLoad ONLY (one occurrence => no eager load) and it
    # reuses the tab's window helper instead of inventing a second window
    load = _js_function(s, "async function uChartLoad(force) {")
    assert "'/usage/timeseries'" in load
    assert "usageWindowArgs()" in load
    assert s.count("/usage/timeseries") == 1
    assert "function usageWindowArgs() {" in s
    # the by-key table and the chart read the SAME helper
    assert s.count("usageWindowArgs()") >= 2
    # click-generated: the toggle is what loads it
    assert "$('u-chart-btn').addEventListener('click'" in s
    assert "uChartLoad()" in s

    # controls: bucket select, render refresh, close
    assert 'id="u-chart-bucket"' in s
    for opt in ("auto", "hour", "day", "week"):
        assert f'<option value="{opt}"' in s
    assert 'id="u-chart-render"' in s and 'id="u-chart-close"' in s
    assert 'id="u-chart-plot"' in s and 'id="u-chart-legend"' in s
    assert 'id="u-chart-caption"' in s


def test_usage_chart_bucket_select_is_not_inside_the_window_select() -> None:
    """tests/test_usage_window.py slices from id="usage-window" to the NEXT
    </select> and requires the presets in that slice. The chart's bucket
    select must therefore keep its own id and sit outside that block."""
    s = _read()
    start = s.index('id="usage-window"')
    block = s[start : s.index("</select>", start)]
    assert 'id="u-chart-bucket"' not in block
    assert 'id="u-chart-bucket"' in s


def test_usage_chart_emits_two_stroke_styles_per_user() -> None:
    """Two lines per user, ONE colour: solid 2px = cache-free input tokens,
    dashed 2px = output tokens. The legend swatch carries both styles, or the
    dashed line is left unexplained."""
    s = _read()
    poly = _js_function(s, "function uChartPoly(vals, xAt, yAt, col, dash) {")
    assert 'stroke-width="2"' in poly
    assert "dash" in poly, "the dashed style is a parameter of the line builder"

    svg = _js_function(s, "function uChartSvg(d, W) {")
    # one call for the input series, one for the output series, per user
    # the call may be wrapped in a slice (the axis is trimmed to the data), so
    # match on the series name rather than the exact argument shape
    in_line = next(ln for ln in svg.splitlines() if "uChartPoly(" in ln and "input_uncached" in ln)
    out_line = next(ln for ln in svg.splitlines() if "uChartPoly(" in ln and "s.output" in ln)
    assert "stroke-dasharray" not in in_line, "input tokens are the SOLID line"
    assert "stroke-dasharray" in out_line, "output tokens are the DASHED line"
    # both ride the same colour per user
    assert "U_CHART_COLORS[i % U_CHART_COLORS.length]" in svg
    assert 'stroke-dasharray="6 4"' in out_line

    # legend: a checkbox per user and a swatch showing BOTH strokes
    leg = _js_function(s, "function uChartLegendHtml(d) {")
    assert 'data-u-chart-user="' in leg
    assert 'type="checkbox"' in leg
    assert leg.count("<i ") >= 2 and 'class="dash"' in leg
    assert "u-chart-sw" in leg
    # all / none
    assert 'data-u-chart-all="all"' in leg and 'data-u-chart-all="none"' in leg
    # toggling greys the row
    assert "u-chart-key" in s and ".u-chart-key.off { opacity" in s


def test_usage_chart_defaults_cap_and_caption() -> None:
    """Default visibility is the top 8 users by total tokens, and the caption
    owns up to the server-side cap when the series was truncated."""
    s = _read()
    assert "const U_CHART_MAX_USERS = 8;" in s
    defaults = _js_function(s, "function uChartDefaults(series) {")
    assert "total_input_uncached" in defaults and "total_output" in defaults
    assert "U_CHART_MAX_USERS" in defaults
    cap = _js_function(s, "function uChartCaption(d) {")
    assert "users_total" in cap and "users_shown" in cap
    assert "showing the top " in cap and "capped server-side at 50" in cap
    # the bucket is named in the caption
    assert "bucket: " in cap


def test_usage_chart_handles_degenerate_series() -> None:
    """1 bucket, all-zero data, one user, 40 users, a bucket change while the
    card is open — the shapes that break a naive chart. The single-bucket
    branch is explicit (there is no span to interpolate across), the axis
    ceiling is rounded so an all-zero series still has readable ticks, and the
    empty state is a sentence rather than a blank box."""
    s = _read()
    svg = _js_function(s, "function uChartSvg(d, W) {")
    assert "n === 1" in svg, "a single bucket has to be centred, not divided by zero"
    assert "uChartNiceMax(peak)" in svg
    nice = _js_function(s, "function uChartNiceMax(v) {")
    assert "if (!(v > 0)) return 1;" in nice, "an all-zero series still needs an axis"
    render = _js_function(s, "function uChartRender() {")
    assert "no usage in this window" in render, "the empty state must be a sentence"
    assert "if (!t.length || !series.length)" in render
    # x labels are thinned to ~8, never one per bucket
    assert "Math.ceil(n / 8)" in svg
    # a bucket change re-queries while the card is open
    assert "$('u-chart-bucket').addEventListener('change'" in s
    # responsive redraw, guarded against the observer feeding itself
    assert "ResizeObserver" in s and "uChartState.lastW" in s


# ---------------------------------------------------------------------------
# Feature B — MCP server inspector
# ---------------------------------------------------------------------------


def test_mcp_inspector_dialog_structure() -> None:
    """A top-level dialog (beside #dlg, OUTSIDE every tab section) with a
    fixed-width tool list that scrolls independently of the detail pane."""
    s = _read()
    assert 'id="mcp-inspect"' in s and 'class="mcp-insp"' in s
    # declared in the body, after </main> => not nested in a <section>
    assert s.index('id="mcp-inspect"') > s.index("</main>")
    # left pane: header count, filter, list. right pane: detail + form.
    assert 'id="mi-title"' in s and 'id="mi-count"' in s
    assert 'id="mi-filter"' in s and 'id="mi-list"' in s
    assert 'id="mi-pane"' in s
    assert 'id="mi-close"' in s
    # the two panes scroll independently: the LEFT list is the scroller
    rule = re.search(r"\.mcp-insp \.mi-list \{[^}]*\}", s)
    assert rule and "overflow-y: auto" in rule.group(0)
    right = re.search(r"\.mcp-insp \.mi-right \{[^}]*\}", s)
    assert right and "overflow-y: auto" in right.group(0)
    left = re.search(r"\.mcp-insp \.mi-left \{[^}]*\}", s)
    assert left and "min-height: 0" in left.group(0)
    # The tool list takes a SHARE of the panel (2026-11-30): a constant 280px
    # was a fifth of a maximised panel and half of a small one.
    assert "grid-template-columns: minmax(200px, 22%) minmax(0, 1fr)" in s


def test_mcp_inspector_is_resizable_and_closes_on_backdrop() -> None:
    """The panel must fit the screen it is on and get out of the way.

    It shipped as a fixed 1040x700 box: on a 2300px monitor half the screen sat
    empty while a long result still scrolled inside it, and the only way out was
    the close button. Now it is viewport-relative, drag-resizable, maximisable,
    remembers the session's size, and a click on the backdrop dismisses it.
    """
    s = _read()
    dialog_rule = re.search(r"dialog\.mcp-insp \{[^}]*\}", s)
    assert dialog_rule, "the dialog needs its own sizing rule"
    rule = dialog_rule.group(0)
    assert "resize: both" in rule, "the panel must be drag-resizable"
    assert "min-width:" in rule and "max-width:" in rule, "a drag needs bounds"
    assert "width: min(96vw" in rule, "the default size must follow the viewport"
    # The file's own `* { margin: 0 }` reset beats the UA's dialog:modal
    # centering, so the panel must restate it or it opens flush to the corner.
    assert "position: fixed" in rule and "margin: auto" in rule, "the panel must be centred"
    # `display: flex` on a CLOSED dialog would beat the UA's display:none and
    # leave the panel on screen, so the flex layout is scoped to [open].
    assert "dialog.mcp-insp[open] { display: flex" in s
    assert 'id="mi-max"' in s and "mi-max" in s
    # Size persists for the session. It is captured WHILE open: a closed
    # <dialog> is display:none, so measuring from the close event reads 0x0.
    # Two independent triggers, because a native drag has no event of its own
    # and ResizeObserver delivery is a frame late in some engines.
    assert "MI_SIZE_KEY" in s and "sessionStore.set(MI_SIZE_KEY" in s
    assert "new ResizeObserver(" in s and "function miPersistSize()" in s
    assert "addEventListener('mouseup'" in s, "a native resize drag ends with mouseup"
    assert "miRestoreSize()" in s, "the remembered size must be applied on open"
    # backdrop click: target is the dialog AND the pointer is outside its box
    listener = re.search(r"\$\('mcp-inspect'\)\.addEventListener\('click', ev => \{.*?\n\}\);", s, re.DOTALL)
    assert listener, "the backdrop needs a click listener"
    body = listener.group(0)
    assert "ev.target !== d" in body, "an inner click must never close the panel"
    assert "getBoundingClientRect" in body, "the native resize handle also targets the dialog"
    assert "d.close()" in body


def test_mcp_inspector_fetches_the_live_catalog_per_open() -> None:
    """The catalog is read once per open and never cached: the point is the
    surface as it is NOW."""
    s = _read()
    assert "window.inspectMcp = async el => {" in s
    opener = _js_function(s, "window.inspectMcp = async el => {")
    assert "'/mcp-servers/' + encodeURIComponent(name) + '/tools'" in opener
    # no cache: the open path always issues the GET
    assert "cache" not in opener.lower()
    assert "showModal()" in opener
    assert "loading" in opener, "the dialog opens in a loading state"


def test_mcp_name_is_a_button_and_the_allowlist_stays_reachable() -> None:
    """The name opens the inspector, so it must be a real focusable button —
    and the allowlist editor (which used to be reachable only through a
    successful connection test) gets its own row action."""
    s = _read()
    cell = _js_function(s, "function mcpNameCell(sv) {")
    assert 'class="linkish"' in cell
    assert 'type="button"' in cell
    assert 'onclick="inspectMcp(this)"' in cell
    # the description tooltip contract is untouched (tests/test_admin_ui.py
    # pins it with a non-greedy regex — keep this body flat)
    assert "tip-bubble" in cell and 'tabindex="0"' in cell and "esc(desc)" in cell
    # the button style the spec asks for
    link = re.search(r"\.linkish \{[^}]*\}", s)
    assert link, ".linkish needs its own rule"
    for decl in (
        "border: 0",
        "background: none",
        "padding: 0",
        "cursor: pointer",
        "font: inherit",
        "text-decoration: underline dotted",
    ):
        assert decl in link.group(0), f".linkish missing {decl}"
    assert "var(--accent, currentColor)" in link.group(0)
    # the allowlist editor stays one click away, in the SAME .rowacts grid
    acts = _js_function(s, "async function loadMcpServers() {")
    assert 'onclick="viewTools(this)"' in acts
    assert "allowlist" in acts
    assert s.count('<div class="rowacts">') >= 3
    assert "grid-template-columns: 1fr 1fr" in s


def test_mcp_inspector_schema_form_and_raw_escape_hatch() -> None:
    """The form is GENERATED from inputSchema (label = title || key, required
    marker, description as hint, defaults prefilled), and a raw-JSON textarea
    stays available for a shape the form cannot express."""
    s = _read()
    assert "function miSchemaFields(schema) {" in s
    assert "function miFormHtml(fields, schema) {" in s
    assert "function miFieldHtml(f, i) {" in s
    assert "function miArgsFromForm() {" in s
    pane = _js_function(s, "function miRenderPane() {")
    assert "miSchemaFields(schema)" in pane
    assert 'id="mi-form"' in pane
    # badges the operator needs: policy, admitted/not, annotations
    assert "policy: " in pane and "admitted" in pane and "not admitted" in pane
    for hint in ("readOnlyHint", "destructiveHint"):
        assert hint in pane
    # the description is rendered through the existing semi-trusted renderer,
    # never handed to innerHTML raw
    assert "renderToolDesc(t.description)" in pane
    # raw-JSON escape hatch: always rendered, one textarea
    assert '<details class="mi-json">' in pane
    assert 'id="mi-json"' in pane
    # ... plus the schemaless form: a single JSON textarea for the whole object
    form = _js_function(s, "function miFormHtml(fields, schema) {")
    assert 'id="mi-raw"' in form
    assert "declares no properties" in form and "declares no inputSchema" in form
    # empty optional fields are OMITTED, never sent as ''
    args = _js_function(s, "function miArgsFromForm() {")
    assert "if (raw === '') return;" in args
    # ... and when both sources are live, the FORM wins and the UI says so
    pick = _js_function(s, "function miArgs() {")
    assert "ignoredRaw" in pick
    assert "the generated form won" in s


def test_mcp_inspector_execute_contract() -> None:
    """Execute posts {arguments} to the invoke path, disables itself in flight,
    and an upstream error is an ANSWER with its text visible — never a silent
    failure."""
    s = _read()
    assert 'id="mi-run"' in s and ">Execute</button>" in s
    assert 'id="mi-status"' in s and 'id="mi-result"' in s
    ex = _js_function(s, "async function miExecute() {")
    assert "method: 'POST'" in ex
    assert "body: { arguments: got.args }" in ex
    assert "btn.disabled = true" in ex
    assert "finally {" in ex and "btn.disabled = false" in ex
    # an HTTP failure shows the detail api() folded into the message
    assert "esc(e.message)" in ex
    res = _js_function(s, "function miRenderResult(j, got, wallMs) {")
    assert "is_error" in res
    assert "b.type === 'text'" in res, "the human view joins the text blocks"
    assert "elapsed_ms" in res
    assert "Full JSON result" in res


def test_mcp_inspector_invoke_url_encodes_server_and_tool() -> None:
    """Every /mcp-servers path segment is encodeURIComponent-built (the pin
    tests/test_audit_20261110_ui.py enforces for the file). The invoke path
    adds a TOOL segment, and a tool name can carry a slash."""
    s = _read()
    assert "'/mcp-servers/' + encodeURIComponent(miState.server)" in s
    assert "'/tools/' + encodeURIComponent(String(t.tool || '')) + '/invoke'" in s
    # no unencoded mcp-servers path interpolation anywhere in the page
    for m in re.finditer(r"mcp-servers/\$\{", s):
        tail = s[m.end() :]
        assert tail.startswith("encodeURIComponent"), f"unencoded mcp path: {tail[:60]}"


# ---------------------------------------------------------------------------
# The page stays self-contained (no CDN, no external JS/CSS)
# ---------------------------------------------------------------------------


def test_console_introduces_no_external_script_or_stylesheet() -> None:
    """Both features are offline-only: the chart is inline SVG built by hand
    and the inspector is plain DOM. A chart library or a web font would break
    the page inside an air-gapped PCAI deployment."""
    s = _read()
    assert re.search(r"<script[^>]+\bsrc\s*=", s) is None, "no external <script src=>"
    assert re.search(r"<link[^>]+href\s*=\s*[\"']https?://", s) is None
    assert re.findall(r"(?:src|href)\s*=\s*[\"']\s*https?://", s) == []
    # the chart builds its own <svg> rather than pulling a renderer
    svg = _js_function(s, "function uChartSvg(d, W) {")
    assert "'<svg viewBox=\"0 0 '" in svg
    # ... and the inspector's form is assembled from plain elements
    form = _js_function(s, "function miFieldHtml(f, i) {")
    for el in ("<input", "<select", "<textarea"):
        assert el in form


# ---------------------------------------------------------------------------
# Pure helpers, for real, under node
# ---------------------------------------------------------------------------

_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "title": "PromQL query", "description": "short"},
        "limit": {"type": "integer", "description": "max rows"},
        "window": {"type": "number"},
        "stream": {"type": "boolean", "default": True},
        "mode": {"type": "string", "enum": ["fast", "exact"]},
        "labels": {"type": "array"},
        "meta": {"type": "object"},
        "body": {"type": "string", "description": "x" * 90},
    },
    "required": ["query", "limit"],
}

_HOSTILE = {
    "properties": {
        'x"><img src=x onerror=alert(1)>': {
            "type": "string",
            "title": '"><img src=x onerror=alert(1)>',
            "description": "<script>alert(1)</script>",
        }
    }
}

_HARNESS = """
const P = JSON.parse(process.argv[2]);
const fields = miSchemaFields(P.schema);
console.log(JSON.stringify({
  kinds: fields.map(f => f.kind),
  keys: fields.map(f => f.key),
  labels: fields.map(f => f.label),
  required: fields.filter(f => f.required).map(f => f.key),
  defaults: fields.map(f => f.def),
  options: fields[4].options,
  html: miFormHtml(fields, P.schema),
  hostile: miFormHtml(miSchemaFields(P.hostile), P.hostile),
  none: miFormHtml(miSchemaFields(null), null),
  fmt: [0, 999, 1200, 3400000, 1500000000].map(uFmtTok),
  nice: [0, 1, 7, 12, 4317].map(uChartNiceMax),
}));
"""


def test_pure_helpers_under_node() -> None:
    """The schema->field mapper and the axis humaniser are pure, so they are
    driven directly: the mapper has to translate every JSON-Schema flavour the
    MCP catalog carries, and a HOSTILE property name must come out escaped —
    inputSchema is upstream semi-trusted data like any tool description."""
    s = _read()
    esc_fn = _js_function(s, "function esc(s) {")
    schema_fn = _js_function(s, "function miSchemaFields(schema) {")
    field_fn = _js_function(s, "function miFieldHtml(f, i) {")
    form_fn = _js_function(s, "function miFormHtml(fields, schema) {")
    fmt_fn = _js_function(s, "function uFmtTok(v) {")
    nice_fn = _js_function(s, "function uChartNiceMax(v) {")

    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(f"{esc_fn}\n{schema_fn}\n{field_fn}\n{form_fn}\n{fmt_fn}\n{nice_fn}\n{_HARNESS}")
        path = fh.name
    try:
        r = subprocess.run(
            ["node", path, json.dumps({"schema": _SCHEMA, "hostile": _HOSTILE})],
            capture_output=True,
            text=True,
        )
    finally:
        os.unlink(path)
    assert r.returncode == 0, f"helpers failed under node:\n{r.stdout}\n{r.stderr}"
    got = json.loads(r.stdout)

    # one field per property, in schema order, labelled title || key
    assert got["keys"] == ["query", "limit", "window", "stream", "mode", "labels", "meta", "body"]
    assert got["kinds"] == ["text", "int", "num", "bool", "enum", "array", "object", "textarea"]
    assert got["labels"][0] == "PromQL query" and got["labels"][1] == "limit"
    assert got["required"] == ["query", "limit"]
    assert got["defaults"][3] is True and got["defaults"][0] is None
    assert got["options"] == ["fast", "exact"]

    html = got["html"]
    assert 'data-mi-key="query"' in html and 'data-mi-kind="int"' in html
    assert html.count('class="mi-req"') == 2, "one required marker per required key"
    assert 'type="checkbox"' in html and "checked" in html  # boolean default
    assert "<select" in html and 'value="fast"' in html
    assert html.count("<textarea") == 3, "array + object + the long-description string"
    assert 'placeholder="[]"' in html and 'placeholder="{}"' in html
    assert 'step="1"' in html, "integer fields step by 1"
    assert "max rows" in html, "the property description becomes the field hint"

    # a hostile schema cannot break out of the generated form
    assert "<img" not in got["hostile"] and "&lt;img" in got["hostile"]
    assert "<script>" not in got["hostile"]

    # no properties / no inputSchema => ONE JSON textarea for the whole object
    assert 'id="mi-raw"' in got["none"]
    assert "declares no inputSchema" in got["none"]

    # the axis humaniser: 1.2k / 3.4M / 1.5B, and never "1.0k"
    assert got["fmt"] == ["0", "999", "1.2k", "3.4M", "1.5B"]
    # the ceiling rounds up to a readable number, and an all-zero series still
    # gets a non-zero axis (0 would divide by zero in yAt)
    assert got["nice"] == [1, 1, 10, 20, 5000]


# ---------------------------------------------------------------------------
# Chart geometry, for real, under node (no DOM needed: uChartSvg is pure)
# ---------------------------------------------------------------------------

_CHART_HARNESS = """
const P = JSON.parse(process.argv[2]);
const out = {};
for (const name of Object.keys(P)) {
  const d = P[name];
  uChartDefaults(d.series || []);
  const svg = uChartSvg(d, 720);
  const polys = svg.match(/<polyline[^>]*points="([^"]*)"/g) || [];
  out[name] = {
    polylines: polys.length,
    dashed: (svg.match(/stroke-dasharray="6 4"/g) || []).length,
    grids: (svg.match(/class="u-chart-grid"/g) || []).length,
    bad: /NaN|undefined|Infinity/.test(svg),
    firstPoints: polys.length ? /points="([^"]*)"/.exec(polys[0])[1] : "",
    xlabels: Array.from(svg.matchAll(/text-anchor="middle">([^<]*)</g)).map(function (m) { return m[1]; }),
  };
}
console.log(JSON.stringify(out));
"""


def _series(name: str, n: int, inp: int, out: int) -> dict:
    return {
        "user_id": name,
        "user_name": name,
        "input_uncached": [inp] * n,
        "output": [out] * n,
        "total_input_uncached": inp * n,
        "total_output": out * n,
    }


def test_chart_geometry_under_node() -> None:
    """uChartSvg is pure (payload + width in, SVG string out), so the shapes
    that break a naive chart can be driven directly instead of guessed at from
    the source: ONE bucket (no span to interpolate across — the point is
    centred), ALL-ZERO data (the axis ceiling must not divide by zero), and 40
    users (the default view keeps the top 8)."""
    s = _read()
    esc_fn = _js_function(s, "function esc(s) {")
    # the whole pure chart core: constants + humaniser + geometry + line builder
    core = s[s.index("const U_CHART_COLORS") : s.index("function uChartLegendHtml")]
    assert "function uChartSvg(d, W) {" in core

    payload = {
        "one_bucket": {"t": ["2026-11-01T00:00:00Z"], "bucket": "day", "series": [_series("andrew", 1, 0, 3)]},
        "all_zero": {
            "t": [f"2026-11-0{i + 1}T00:00:00Z" for i in range(5)],
            "bucket": "day",
            "series": [_series("a", 5, 0, 0), _series("b", 5, 0, 0)],
        },
        "forty_users": {
            "t": [f"2026-11-0{i + 1}T00:00:00Z" for i in range(5)],
            "bucket": "day",
            "series": [_series(f"u{i:02d}", 5, 10 + i, i) for i in range(40)],
        },
        # usage starts on the 4th of five buckets: the axis must begin THERE,
        # not spend 60% of its width on three empty days
        "trimmed": {
            "t": [f"2026-11-0{i + 1}T00:00:00Z" for i in range(5)],
            "bucket": "day",
            "series": [
                {
                    "user_id": "a",
                    "user_name": "a",
                    "input_uncached": [0, 0, 0, 5, 7],
                    "output": [0, 0, 0, 1, 2],
                    "total_input_uncached": 12,
                    "total_output": 3,
                }
            ],
        },
    }
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(f"{esc_fn}\n{core}\n{_CHART_HARNESS}")
        path = fh.name
    try:
        r = subprocess.run(["node", path, json.dumps(payload)], capture_output=True, text=True)
    finally:
        os.unlink(path)
    assert r.returncode == 0, f"chart geometry failed under node:\n{r.stdout}\n{r.stderr}"
    got = json.loads(r.stdout)

    # one bucket: two lines for the one user, and the point is CENTRED in the
    # plot (x = 54 left pad + half of the 652px plot = 380), not on the y-axis
    one = got["one_bucket"]
    assert one["polylines"] == 2 and one["dashed"] == 1
    assert one["bad"] is False
    assert one["firstPoints"].startswith("380"), one["firstPoints"]

    # all-zero: still a chart — 5 gridlines, 2 users x 2 lines, no NaN
    zero = got["all_zero"]
    assert zero["polylines"] == 4 and zero["dashed"] == 2
    assert zero["grids"] == 5
    assert zero["bad"] is False, "an all-zero series must not produce NaN geometry"

    # 40 users: the default view is the top 8, so 8 users x 2 lines
    many = got["forty_users"]
    assert many["polylines"] == 16 and many["dashed"] == 8
    assert many["bad"] is False

    # the axis starts where the DATA starts: 5 buckets, usage on the last two
    # => a 2-point line and x labels that begin at the first non-empty bucket
    trim = got["trimmed"]
    assert trim["polylines"] == 2 and trim["dashed"] == 1
    assert len(trim["firstPoints"].split()) == 2, trim["firstPoints"]
    assert trim["xlabels"] == ["11-04", "11-05"], trim["xlabels"]
    # and the untrimmed cases keep the full window (a flat zero chart still
    # spans it, because "nothing happened" is an answer, not a blank axis)
    assert len(zero["xlabels"]) >= 2, zero["xlabels"]


def test_usage_chart_can_be_split_by_model() -> None:
    """The same endpoint answers a second question: 'split by' switches the
    SERIES identity from user (who spent it) to model (what spent it). One
    renderer serves both because the wire carries a dimension-agnostic label."""
    s = _read()
    sel = re.search(r'<select id="u-chart-dim">(.*?)</select>', s, re.DOTALL)
    assert sel, "the chart needs a breakdown select"
    options = sel.group(1)
    assert 'value="user"' in options and 'value="model"' in options
    assert 'value="user" selected' in options, "user stays the default"
    load = _js_function(s, "async function uChartLoad(force) {")
    assert "uChartDim()" in load
    assert "'&dimension=' + encodeURIComponent(dim)" in load
    assert "$('u-chart-dim').addEventListener('change'" in s
    # ONE label helper, read by the legend and the tooltip: the series is a
    # user or a model depending on the request, and neither caller should care
    assert "function uChartSeriesLabel(s)" in s
    assert "uChartSeriesLabel(s)" in _js_function(s, "function uChartLegendHtml(d) {")
    assert "uChartSeriesLabel(s)" in _js_function(s, "function uChartHover(ev) {")


def test_chart_observer_defers_its_redraw() -> None:
    """Chrome reports 'ResizeObserver loop completed with undelivered
    notifications' when a callback rewrites the box it observes (2026-11-30
    close/reopen report). The redraw therefore leaves the delivery phase, is
    skipped while the card is hidden, and a queued frame dies on close."""
    s = _read()
    watch = _js_function(s, "function uChartWatch() {")
    assert "requestAnimationFrame" in watch, "the redraw must not run inside the delivery"
    assert "if (uChartRoFrame) return;" in watch, "one pending frame, last measurement wins"
    assert "if (!w) return;" in watch, "a closed card measures 0"
    assert "uChartState.open" in watch, "a hidden card must not render at all"
    show = _js_function(s, "function uChartShow(on) {")
    assert "cancelAnimationFrame" in show, "a frame queued before close must not paint"
    assert "uChartState.lastW = 0" in show, "reopening at the same width must still redraw"


def test_usage_chart_can_split_by_the_user_model_pair() -> None:
    """The joint view: one series per (user, model) combination, labelled
    '<user> · <model>'. It is the only breakdown where 'who spent it' and 'on
    what' are answered by the same line — and the caption must stop saying
    'users' there, because the same rows are user·model pairs."""
    s = _read()
    sel = re.search(r'<select id="u-chart-dim">(.*?)</select>', s, re.DOTALL)
    assert sel, "the chart needs a breakdown select"
    assert 'value="pair"' in sel.group(1)
    assert "by user × model" in sel.group(1)
    dim = _js_function(s, "function uChartDim() {")
    # whitelisted, not passed through: a stale <option> must not 400 the chart
    assert "v === 'model' || v === 'pair'" in dim
    words = _js_function(s, "function uChartDimWords(d) {")
    assert "'user × model pairs'" in words
    cap = _js_function(s, "function uChartCaption(d) {")
    assert "uChartDimWords(d)" in cap
    assert "dimWords.many" in cap, "the cap note must name what a series IS"
