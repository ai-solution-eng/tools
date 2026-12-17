"""Admin console cache-aware UI contract (2026-12-16).

The admin API's Usage/Traces reads grew cached main windows (level=24h|7d|max,
refresh=1 on a live reload) and the Off-peak tab gained an on-demand 24h/7d
utilization history chart. These tests pin the UI half of that contract:

  * usageWindowArgs() maps the main window options to level= and keeps the
    legacy since/until wire shape for 30/90/365 and custom;
  * loadUsage()/uChartLoad() carry level + refresh=1 and render the cache note;
  * loadTraces() sends level/refresh and the #t-window select drives it;
  * the off-peak history card is click-generated (never fetched on tab load or
    by the 30s poll), renders hand-rolled inline SVG, and escapes server text.

Like the rest of the admin UI tests these are mostly static pins over the
checked-in HTML, with the pure/param-building functions executed under node
(no browser): the same extraction pattern as test_admin_ui_inspector.py.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ADMIN = Path(__file__).resolve().parents[1] / "src" / "pcai_llm" / "ui" / "admin.html"


def _read() -> str:
    return ADMIN.read_text(encoding="utf-8")


def _js_function(src: str, start: str) -> str:
    """Extract a top-level JS function from start to its matching close brace.

    Same helper as tests/test_admin_ui_inspector.py: the extracted bodies keep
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


def _run_node(script: str, timeout: int = 30) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(script)
        path = f.name
    r = subprocess.run(["node", path], capture_output=True, text=True, timeout=timeout)
    assert r.returncode == 0, f"node harness failed:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    return r.stdout


def _node_json(script: str) -> dict:
    return json.loads(_run_node(script))


# ---------------------------------------------------------------------------
# Usage tab: level mapping, refresh flag, cache note, chart force
# ---------------------------------------------------------------------------


def test_usage_window_args_maps_main_levels_and_keeps_legacy_windows() -> None:
    """1/7/max -> level=24h|7d|max; 30/90/365 + custom keep since/until.

    The three main windows are the server-cached tiers and the server normalizes
    the span, so the UI must NOT also send since/until (the API 400s mixed
    bounds). The max option's value is rewritten to the real retention cap at
    runtime, so the mapping follows the element's value rather than '366'.
    """
    s = _read()
    fn = _js_function(s, "function usageWindowArgs() {")
    assert "?level=" in fn
    assert "toISOString()" in fn
    assert "&until=" in fn
    lines = [
        "const els = {",
        "  'usage-window': { value: '1' },",
        "  'usage-window-max': { value: '366' },",
        "  'usage-custom-start': { value: '' },",
        "  'usage-custom-end': { value: '' },",
        "};",
        "const $ = id => els[id] || null;",
        fn,
        "const out = {};",
        "const set = v => { els['usage-window'].value = v; };",
        "set('1'); out.one = usageWindowArgs();",
        "set('7'); out.seven = usageWindowArgs();",
        "set('366'); out.max = usageWindowArgs();",
        "set('30'); out.thirty = usageWindowArgs();",
        "set('90'); out.ninety = usageWindowArgs();",
        "set('365'); out.yearly = usageWindowArgs();",
        "set('custom'); out.customIncomplete = usageWindowArgs();",
        "els['usage-custom-start'].value = '2026-12-01T00:00';",
        "els['usage-custom-end'].value = '2026-12-10T00:00';",
        "out.custom = usageWindowArgs();",
        "out.customExpected = { since: new Date('2026-12-01T00:00').toISOString(), until: new Date('2026-12-10T00:00').toISOString() };",
        "els['usage-window-max'].value = '120';",
        "set('120'); out.maxDynamic = usageWindowArgs();",
        "set('60'); out.sixty = usageWindowArgs();",
        "process.stdout.write(JSON.stringify(out));",
    ]
    script = "\n".join(lines)
    out = _node_json(script)

    for key, level in (("one", "24h"), ("seven", "7d"), ("max", "max")):
        got = out[key]
        assert got["ok"] is True and got["isCustom"] is False, (key, got)
        assert got["level"] == level, (key, got)
        assert got["qs"] == "?level=" + level, (key, got)
        assert "since=" not in got["qs"] and "until=" not in got["qs"]
    for key, days in (("thirty", 30), ("ninety", 90), ("yearly", 365)):
        got = out[key]
        assert got["ok"] is True and got["isCustom"] is False, (key, got)
        assert not got.get("level"), f"{key} must stay on the since= wire shape"
        assert "level=" not in got["qs"] and got["qs"].startswith("?since=")
        since = datetime.fromisoformat(unquote(got["qs"][len("?since=") :]))
        assert since.tzinfo is not None
        age = (datetime.now(UTC) - since).total_seconds() / 86400
        assert abs(age - days) < 0.1, (key, age)

    assert out["customIncomplete"]["ok"] is False
    assert out["customIncomplete"]["isCustom"] is True
    assert "qs" not in out["customIncomplete"]
    custom = out["custom"]
    assert custom["ok"] is True and custom["isCustom"] is True
    assert not custom.get("level")
    assert custom["qs"].startswith("?since=") and "&until=" in custom["qs"]
    q = parse_qs(custom["qs"].lstrip("?"))
    assert q["since"] == [out["customExpected"]["since"]]
    assert q["until"] == [out["customExpected"]["until"]]
    assert custom["customMs"] > 0
    # The max option's value is rewritten to the real retention cap; the
    # mapping must follow it instead of hard-coding '366'.
    assert out["maxDynamic"]["level"] == "max"
    assert out["maxDynamic"]["qs"] == "?level=max"
    assert not out["sixty"].get("level") and out["sixty"]["qs"].startswith("?since=")


def test_load_usage_carries_level_force_and_cache_note() -> None:
    """Behavioral: loadUsage() over fake DOM/api for hit/live/force/legacy/custom.

    Pins the wire shape (summary + ledger), the force flag capture/clear (a
    manual refresh must not leak into the next window change), the open chart
    following the same force flag, and the textContent cache note.
    """
    s = _read()
    assert "async function loadUsage() {" in s, "tests extract loadUsage by exact signature"
    assert "let usageForceRefresh = false;" in s
    load = _js_function(s, "async function loadUsage() {")
    usage_fn = _js_function(s, "function usageWindowArgs() {")
    # captured-and-cleared at entry, before any await/fetch
    cap = load.index("const force = usageForceRefresh;")
    clr = load.index("usageForceRefresh = false;")
    assert cap < load.index("await api("), "force must be captured before the first await"
    assert cap < clr < load.index("await api(")
    # summary + ledger + chart carry the flag / level
    assert "'/usage/summary' + win.qs + (force ? '&refresh=1' : '')" in load
    assert "win.level ? '&level=' + encodeURIComponent(win.level) : ''" in load
    assert "'limit=100'" in load
    assert "force ? '&refresh=1' : ''" in load
    assert "$('u-csv').dataset.qs = ledgerQs + '&format=csv'" in load
    assert "if (uChartState.open) uChartLoad(force)" in load
    # cache note: appended via textContent only when cache.enabled
    assert "sum.cache && sum.cache.enabled" in load
    assert "sum.cache.hit" in load
    assert "' · cached '" in load and "toLocaleTimeString()" in load
    assert "s old; ↻ refresh for live)" in load
    assert "' · live'" in load
    assert "winNote.textContent +=" in load
    assert "winNote.innerHTML" not in load, "the cache note must stay textContent (no XSS)"

    lines = [
        "const els = {};",
        "function mk(id, extra) {",
        "  return Object.assign({ id: id, innerHTML: '', textContent: '', value: '', dataset: {}, style: {},",
        "    addEventListener: function () {}, querySelector: function () { return { innerHTML: '' }; } }, extra || {});",
        "}",
        "els['usage-window'] = mk('usage-window', { value: '366' });",
        "els['usage-window-max'] = mk('usage-window-max', { value: '366' });",
        "els['usage-custom'] = mk('usage-custom');",
        "els['usage-custom-start'] = mk('usage-custom-start');",
        "els['usage-custom-end'] = mk('usage-custom-end');",
        "els['usage-window-note'] = mk('usage-window-note');",
        "els['usage-summary'] = mk('usage-summary');",
        "els['costs-table'] = mk('costs-table');",
        "els['usage-table'] = mk('usage-table');",
        "els['u-user'] = mk('u-user');",
        "els['u-csv'] = mk('u-csv');",
        "const $ = id => els[id] || null;",
        "const calls = [];",
        "let summary = null;",
        "let chartCalls = [];",
        "const uChartState = { open: false };",
        "function uChartLoad(force) { chartCalls.push(force === undefined ? 'undefined' : force); return Promise.resolve(); }",
        "async function api(path) {",
        "  calls.push(path);",
        "  if (path.indexOf('/usage/summary') === 0) return summary;",
        "  if (path === '/costs') return { costs: [], unpriced: [], unit_mismatch: [] };",
        "  if (path.indexOf('/usage?') === 0) return [];",
        "  throw new Error('unexpected api path: ' + path);",
        "}",
        "const sessionStore = {",
        "  _v: { 'pcai-admin-usage-window': '1' },",
        "  get: function (k) { return Object.prototype.hasOwnProperty.call(this._v, k) ? this._v[k] : null; },",
        "  set: function (k, v) { this._v[k] = v; },",
        "};",
        "const state = {};",
        "let usageSummary = null;",
        "let usageForceRefresh = false;",
        "function renderUsageByModel() {}",
        "function renderUsageByKey() {}",
        "function renderCostsTable() { return ''; }",
        "function paintUnpricedModels() {}",
        "function refreshFilterSelects() {}",
        "function shadeFor() { return ''; }",
        "function banner() {}",
        "function fmtInt(v) { return String(v == null ? 0 : v); }",
        "function fmtUSD(v) { return String(v == null ? 0 : v); }",
        usage_fn,
        load,
        "(async () => {",
        "  const out = {};",
        "  const win = els['usage-window'];",
        "  const summaryFor = function (extra) {",
        "    return Object.assign({",
        "      totals: { requests: 1, input_tokens: 2, output_tokens: 3, cached_tokens: 0, cache_hit_rate_pct: null, cost_usd: 0, billed_tokens: 2, billed_cost_usd: 0 },",
        "      window: { since: '2026-12-15T10:00:00+00:00', until: '2026-12-16T10:00:00+00:00', max_days: 366, oldest_ts: null },",
        "    }, extra || {});",
        "  };",
        "  out.cachedTime = new Date('2026-12-16T10:00:00Z').toLocaleTimeString();",
        "  // A: saved 24h window, cache hit",
        "  summary = summaryFor({ cache: { enabled: true, level: '24h', hit: true, refreshed: false, cached_at: '2026-12-16T10:00:00Z', age_s: 12, ttl_s: 300 } });",
        "  await loadUsage();",
        "  out.levelHit = { calls: calls.slice(), note: els['usage-window-note'].textContent, csv: els['u-csv'].dataset.qs };",
        "  // B: live forced read on the 7d level",
        "  win.value = '7';",
        "  usageForceRefresh = true;",
        "  calls.length = 0;",
        "  summary = summaryFor({ cache: { enabled: true, level: '7d', hit: false, refreshed: true, cached_at: null, age_s: null, ttl_s: 300 } });",
        "  await loadUsage();",
        "  out.forceLive = { calls: calls.slice(), note: els['usage-window-note'].textContent, flagAfter: usageForceRefresh };",
        "  // C: an open chart follows the same force flag",
        "  uChartState.open = true;",
        "  chartCalls = [];",
        "  win.value = '1';",
        "  usageForceRefresh = true;",
        "  summary = summaryFor({ cache: { enabled: true, level: '24h', hit: true, cached_at: '2026-12-16T10:00:00Z', ttl_s: 300 } });",
        "  await loadUsage();",
        "  out.chartForce = chartCalls.slice();",
        "  chartCalls = [];",
        "  usageForceRefresh = false;",
        "  summary = summaryFor({ cache: { enabled: true, level: '24h', hit: true, cached_at: '2026-12-16T10:00:00Z', ttl_s: 300 } });",
        "  await loadUsage();",
        "  out.chartNormal = chartCalls.slice();",
        "  uChartState.open = false;",
        "  // D: 30d window stays on the legacy since= wire shape and is not cached",
        "  win.value = '30';",
        "  calls.length = 0;",
        "  summary = summaryFor({});",
        "  await loadUsage();",
        "  out.thirty = { calls: calls.slice(), note: els['usage-window-note'].textContent };",
        "  // E: user filter rides the same level'd ledger query",
        "  win.value = '1';",
        "  els['u-user'].value = 'user-123';",
        "  calls.length = 0;",
        "  summary = summaryFor({ cache: { enabled: true, level: '24h', hit: false, cached_at: null, ttl_s: 300 } });",
        "  await loadUsage();",
        "  out.user = { calls: calls.slice(), csv: els['u-csv'].dataset.qs };",
        "  els['u-user'].value = '';",
        "  // F: custom keeps since+until and never gets a level or cache note",
        "  win.value = 'custom';",
        "  els['usage-custom-start'].value = '2026-12-01T00:00';",
        "  els['usage-custom-end'].value = '2026-12-10T00:00';",
        "  calls.length = 0;",
        "  summary = summaryFor({ window: { since: new Date('2026-12-01T00:00').toISOString(), until: new Date('2026-12-10T00:00').toISOString(), max_days: 366, oldest_ts: null } });",
        "  await loadUsage();",
        "  out.custom = {",
        "    calls: calls.slice(),",
        "    note: els['usage-window-note'].textContent,",
        "    expectedSince: new Date('2026-12-01T00:00').toISOString(),",
        "    expectedUntil: new Date('2026-12-10T00:00').toISOString(),",
        "  };",
        "  // G: cache disabled -> no cache suffix at all",
        "  win.value = '1';",
        "  calls.length = 0;",
        "  summary = summaryFor({ cache: { enabled: false, level: '24h', hit: false, cached_at: null, ttl_s: 300 } });",
        "  await loadUsage();",
        "  out.disabled = { note: els['usage-window-note'].textContent };",
        "  process.stdout.write(JSON.stringify(out));",
        "})().catch(e => { console.error(e && e.stack || e); process.exit(1); });",
    ]
    script = "\n".join(lines)
    out = _node_json(script)

    # A: cache hit on the 24h level
    a = out["levelHit"]
    assert a["calls"] == ["/usage/summary?level=24h", "/costs", "/usage?limit=100&level=24h"], a["calls"]
    assert a["csv"] == "limit=100&level=24h&format=csv"
    assert (" · cached " + out["cachedTime"]) in a["note"], a["note"]
    assert "(≤300s old; ↻ refresh for live)" in a["note"]
    assert " · live" not in a["note"]
    assert a["note"].startswith("showing "), "the cache note must append to the window note"
    # B: manual refresh forces both the summary and the ledger; live note
    b = out["forceLive"]
    assert b["calls"] == [
        "/usage/summary?level=7d&refresh=1",
        "/costs",
        "/usage?limit=100&level=7d&refresh=1",
    ], b["calls"]
    assert b["note"].endswith(" · live"), b["note"]
    assert " · cached " not in b["note"]
    assert b["flagAfter"] is False, "the force flag must be consumed by the load"
    # C: an open chart follows the same force flag
    assert out["chartForce"] == [True], out["chartForce"]
    assert out["chartNormal"] == [False], out["chartNormal"]
    # D: 30d keeps since= and no cache note
    d = out["thirty"]
    assert d["calls"][0].startswith("/usage/summary?since=")
    assert "level=" not in d["calls"][0] and "refresh=" not in d["calls"][0]
    assert d["calls"][2] == "/usage?limit=100"
    assert " · cached " not in d["note"] and " · live" not in d["note"]
    # E: user-scoped ledger rides the level and the refresh
    e = out["user"]
    assert e["calls"][2] == "/usage?limit=100&level=24h&user_id=user-123"
    assert e["csv"] == "limit=100&level=24h&user_id=user-123&format=csv"
    # F: custom keeps since+until, no level, no cache note
    f = out["custom"]
    assert f["calls"][0].startswith("/usage/summary?since=")
    assert "&until=" in f["calls"][0] and "level=" not in f["calls"][0]
    q = parse_qs(urlsplit(f["calls"][0]).query)
    assert q["since"] == [f["expectedSince"]] and q["until"] == [f["expectedUntil"]]
    assert f["calls"][2] == "/usage?limit=100"
    assert " · cached " not in f["note"] and " · live" not in f["note"]
    # G: cache disabled -> no suffix
    assert " · cached " not in out["disabled"]["note"]
    assert " · live" not in out["disabled"]["note"]


def test_usage_refresh_button_sets_and_clears_force_flag() -> None:
    """The ↻ refresh handler flags the next loadUsage() as a LIVE read and
    resets the flag on failure so a later tab switch cannot inherit it."""
    s = _read()
    # the exact chain the pricing-layout / tab-restore tests assert must stay
    assert "loadCostsEditor().then(() => loadUsage())" in s
    block = s[s.index("$('u-reload').addEventListener('click'") :]
    block = block[: block.index("\n});") + 4]
    assert "usageForceRefresh = true;" in block
    assert block.index("usageForceRefresh = true;") < block.index("loadCostsEditor().then(() => loadUsage())")
    assert "usageForceRefresh = false;" in block
    catch = block[block.index(".catch(") :]
    assert "usageForceRefresh = false;" in catch, "the catch must reset the flag"
    # the tab-activation path must NOT force a refresh
    act = s[s.index("if (name === 'usage') loadCostsEditor().then(() => loadUsage())") :]
    act = act[: act.index("\n")]
    assert "usageForceRefresh" not in act


def test_usage_chart_force_param_and_cache_caption() -> None:
    """uChartLoad(force) sends refresh=1; the render button forces, bucket/dim
    and first-open stay cache-eligible, page refresh forwards loadUsage's force,
    and the caption notes a cache hit without losing its existing text."""
    s = _read()
    assert s.count("/usage/timeseries") == 1, "the chart has ONE fetch site"
    load = _js_function(s, "async function uChartLoad(force) {")
    assert "'/usage/timeseries'" in load
    assert "usageWindowArgs()" in load
    assert "'&dimension=' + encodeURIComponent(dim)" in load
    assert "(force ? '&refresh=1' : '')" in load
    assert "$('u-chart-render').addEventListener('click', () => { uChartLoad(true)" in s
    assert "$('u-chart-bucket').addEventListener('change', () => { uChartLoad()" in s
    assert "$('u-chart-dim').addEventListener('change', () => { uChartLoad()" in s
    assert "if (uChartState.open) uChartLoad(force)" in s
    assert "uChartLoad()" in s, "the first open path stays cache-eligible"

    usage_fn = _js_function(s, "function usageWindowArgs() {")
    lines = [
        "const els = {};",
        "function mk(id, extra) { return Object.assign({ id: id, innerHTML: '', textContent: '', value: '', dataset: {}, style: {} }, extra || {}); }",
        "els['usage-window'] = mk('usage-window', { value: '1' });",
        "els['usage-window-max'] = mk('usage-window-max', { value: '366' });",
        "els['usage-custom-start'] = mk('usage-custom-start');",
        "els['usage-custom-end'] = mk('usage-custom-end');",
        "els['u-chart-plot'] = mk('u-chart-plot');",
        "els['u-chart-caption'] = mk('u-chart-caption');",
        "els['u-chart-legend'] = mk('u-chart-legend');",
        "els['u-chart-bucket'] = mk('u-chart-bucket', { value: 'auto' });",
        "els['u-chart-dim'] = mk('u-chart-dim', { value: 'user' });",
        "const $ = id => els[id] || null;",
        "const urls = [];",
        "async function api(url) { urls.push(url); return { t: [], series: [], window: { since: '2026-12-15T10:00:00Z', until: '2026-12-16T10:00:00Z' }, cache: { enabled: true, hit: true, cached_at: '2026-12-16T10:00:00Z', ttl_s: 300 } }; }",
        "const uChartState = { bucket: 'auto', dimension: 'user', data: null, open: true };",
        "function uChartDim() { return 'user'; }",
        "function uChartDefaults() {}",
        "function uChartRender() {}",
        usage_fn,
        load,
        "(async () => {",
        "  const out = {};",
        "  await uChartLoad(); out.plain = urls.slice();",
        "  await uChartLoad(true); out.forced = urls.slice();",
        "  urls.length = 0;",
        "  els['u-chart-bucket'].value = 'day';",
        "  await uChartLoad(); out.bucketed = urls.slice();",
        "  els['u-chart-bucket'].value = 'auto';",
        "  els['usage-window'].value = 'custom';",
        "  els['usage-custom-start'].value = '2026-12-01T00:00';",
        "  els['usage-custom-end'].value = '2026-12-02T00:00';",
        "  urls.length = 0;",
        "  await uChartLoad(true); out.customForced = urls.slice();",
        "  out.customExpected = { since: new Date('2026-12-01T00:00').toISOString(), until: new Date('2026-12-02T00:00').toISOString() };",
        "  out.dataCache = uChartState.data.cache;",
        "  process.stdout.write(JSON.stringify(out));",
        "})().catch(e => { console.error(e && e.stack || e); process.exit(1); });",
    ]
    script = "\n".join(lines)
    out = _node_json(script)
    assert out["plain"] == ["/usage/timeseries?level=24h&dimension=user"], out["plain"]
    assert out["forced"] == [
        "/usage/timeseries?level=24h&dimension=user",
        "/usage/timeseries?level=24h&dimension=user&refresh=1",
    ], out["forced"]
    assert out["bucketed"] == ["/usage/timeseries?level=24h&dimension=user&bucket=day"]
    cf = out["customForced"]
    assert len(cf) == 1 and cf[0].startswith("/usage/timeseries?"), cf
    assert "&refresh=1" in cf[0] and "level=" not in cf[0]
    q = parse_qs(urlsplit(cf[0]).query)
    assert q["since"] == [out["customExpected"]["since"]]
    assert q["until"] == [out["customExpected"]["until"]]
    assert q["dimension"] == ["user"] and q["refresh"] == ["1"]
    assert out["dataCache"]["hit"] is True

    # Caption: a cache hit appends ' · cached <time>' while every existing
    # caption string stays intact (the inspector tests pin those too).
    cap_fn = _js_function(s, "function uChartCaption(d) {")
    assert "d.cache && d.cache.hit" in cap_fn
    assert "cached " in cap_fn and "toLocaleTimeString()" in cap_fn
    dim_fn = _js_function(s, "function uChartDimWords(d) {")
    trim_fn = _js_function(s, "function uChartTrim(d) {")
    label_fn = _js_function(s, "function uChartBucketLabel(iso, bucket) {")
    lines = [
        "const uChartState = { bucket: 'auto' };",
        label_fn,
        dim_fn,
        trim_fn,
        cap_fn,
        "const base = {",
        "  dimension: 'user', bucket: 'day',",
        "  window: { since: '2026-12-15T10:00:00Z', until: '2026-12-16T10:00:00Z' },",
        "  t: ['2026-12-15T00:00:00Z', '2026-12-16T00:00:00Z'],",
        "  series: [{ input_uncached: [5, 7], output: [1, 2] }],",
        "  users_shown: 2, users_total: 2,",
        "  cache: { enabled: true, hit: true, cached_at: '2026-12-16T10:00:00Z', ttl_s: 300 },",
        "};",
        "const out = {};",
        "out.cachedTime = new Date('2026-12-16T10:00:00Z').toLocaleTimeString();",
        "out.hit = uChartCaption(base);",
        "out.miss = uChartCaption(Object.assign({}, base, { cache: { enabled: true, hit: false } }));",
        "out.nocache = uChartCaption(Object.assign({}, base, { cache: null }));",
        "out.cap = uChartCaption(Object.assign({}, base, { users_shown: 8, users_total: 40, cache: { enabled: true, hit: false } }));",
        "out.pair = uChartCaption(Object.assign({}, base, { dimension: 'pair', users_shown: 8, users_total: 40, cache: null }));",
        "process.stdout.write(JSON.stringify(out));",
    ]
    script = "\n".join(lines)
    cap = _node_json(script)
    assert (" · cached " + cap["cachedTime"]) in cap["hit"], cap["hit"]
    assert "split by user" in cap["hit"] and "bucket: day" in cap["hit"]
    assert "cached " not in cap["miss"] and "cached " not in cap["nocache"]
    assert "showing the top 8 of 40 users" in cap["cap"]
    assert "capped server-side at 50" in cap["cap"]
    assert "showing the top 8 of 40 user × model pairs" in cap["pair"]


# ---------------------------------------------------------------------------
# Traces tab: window select + level/refresh params
# ---------------------------------------------------------------------------


def test_traces_window_select_and_level_params() -> None:
    """#t-window offers 24h (default) / 7d / max / custom; the since input shows
    only for custom; loadTraces(force) maps main windows to level=, custom to
    since=, appends refresh=1 only when forced, and names the window in t-meta."""
    s = _read()
    sel = re.search(r'<select id="t-window">(.*?)</select>', s, re.DOTALL)
    assert sel, "#t-window select missing"
    opts = sel.group(1)
    assert 'value="24h" selected' in opts, "24h must be the default traces window"
    assert 'value="7d"' in opts and 'value="max"' in opts and 'value="custom"' in opts
    assert "Last 24 hours" in opts and "Last 7 days" in opts
    assert "Max" in opts and "Custom" in opts
    for keep in ('id="t-user"', 'id="t-key"', 'id="t-limit"', 'id="t-reload"', 'id="t-meta"', 'id="t-since"'):
        assert keep in s, keep
    wrap = re.search(r'<label id="t-since-wrap"[^>]*>', s)
    assert wrap and "display:none" in wrap.group(0), "the since input starts hidden (Custom shows it)"
    assert s.index('id="t-window"') < s.index('id="t-since"') < s.index('id="t-reload"')

    fn = _js_function(s, "async function loadTraces(force = false) {")
    assert "params.set('level', win)" in fn
    assert "params.set('since', d.toISOString())" in fn
    assert "if (force) params.set('refresh', '1');" in fn
    assert "api('/traces' + (params.toString() ? '?' + params.toString() : ''))" in fn
    assert "const lim = Math.min(Math.max(+($('t-limit') ? $('t-limit').value : 50) || 50, 1), 200);" in fn
    assert "winLabel + ' · ' + rows.length + ' request(s) · ' + display.length + ' conversation(s)'" in s
    assert "cached views may be up to 5 min old — Reload is live" in s
    # wiring: window change reloads (cache), since change only for custom,
    # Reload is the live read, tab activation stays cache-eligible
    assert "syncTraceWindowInput();" in s
    assert "$('t-window').addEventListener('change'" in s
    assert "$('t-since').addEventListener('change'" in s
    assert "$('t-reload').addEventListener('click', () => loadTraces(true)" in s
    assert "if (name === 'traces') loadTraces().catch" in s

    sync_fn = _js_function(s, "function syncTraceWindowInput() {")
    esc_fn = _js_function(s, "function esc(s) {")
    lines = [
        "const els = {};",
        "function mk(id, extra) { return Object.assign({ id: id, innerHTML: '', textContent: '', value: '', dataset: {}, style: {} }, extra || {}); }",
        "els['traces-list'] = mk('traces-list');",
        "els['t-user'] = mk('t-user', { value: '' });",
        "els['t-key'] = mk('t-key', { value: '' });",
        "els['t-window'] = mk('t-window', { value: '24h' });",
        "els['t-since'] = mk('t-since', { value: '' });",
        "els['t-since-wrap'] = mk('t-since-wrap');",
        "els['t-limit'] = mk('t-limit', { value: '50' });",
        "els['t-meta'] = mk('t-meta');",
        "const $ = id => els[id] || null;",
        "const urls = [];",
        "async function api(url) { urls.push(url); return [ { request_id: 'r1', thread_id: 't1', started_ts: '2026-12-16T09:00:00Z', last_ts: '2026-12-16T09:00:01Z', user_name: 'u', key_name: 'k', totals: {}, steps: [] } ]; }",
        "const state = {};",
        "function mergeTraceUsers() { return []; }",
        "function refreshFilterSelects() {}",
        "function traceThread() { return '<thread>'; }",
        "function traceCard() { return '<card>'; }",
        esc_fn,
        sync_fn,
        fn,
        "(async () => {",
        "  const out = {};",
        "  await loadTraces();",
        "  out.main = { url: urls[urls.length - 1], meta: els['t-meta'].textContent, list: els['traces-list'].innerHTML };",
        "  els['t-window'].value = 'custom'; syncTraceWindowInput(); out.wrapCustom = els['t-since-wrap'].style.display;",
        "  els['t-window'].value = '24h'; syncTraceWindowInput(); out.wrapMain = els['t-since-wrap'].style.display;",
        "  els['t-window'].value = '7d';",
        "  await loadTraces();",
        "  out.seven = { url: urls[urls.length - 1], meta: els['t-meta'].textContent };",
        "  els['t-window'].value = 'max';",
        "  await loadTraces();",
        "  out.max = { url: urls[urls.length - 1] };",
        "  els['t-window'].value = '7d';",
        "  els['t-user'].value = 'u-1';",
        "  els['t-key'].value = 'k-2';",
        "  els['t-limit'].value = '25';",
        "  await loadTraces(true);",
        "  out.forced = { url: urls[urls.length - 1], meta: els['t-meta'].textContent };",
        "  els['t-user'].value = ''; els['t-key'].value = ''; els['t-limit'].value = '50';",
        "  els['t-window'].value = 'custom';",
        "  els['t-since'].value = '2026-12-01T00:00';",
        "  await loadTraces();",
        "  out.custom = { url: urls[urls.length - 1], sinceISO: new Date('2026-12-01T00:00').toISOString(), meta: els['t-meta'].textContent };",
        "  els['t-since'].value = '';",
        "  await loadTraces();",
        "  out.customEmpty = { url: urls[urls.length - 1] };",
        "  delete els['t-window'];",
        "  els['t-since'].value = '2026-12-01T00:00';",
        "  await loadTraces();",
        "  out.noWindow = { url: urls[urls.length - 1], meta: els['t-meta'].textContent };",
        "  process.stdout.write(JSON.stringify(out));",
        "})().catch(e => { console.error(e && e.stack || e); process.exit(1); });",
    ]
    script = "\n".join(lines)
    out = _node_json(script)
    m = out["main"]
    assert m["url"] == "/traces?level=24h&limit=50", m["url"]
    mq = parse_qs(urlsplit(m["url"]).query)
    assert "level" in mq and "since" not in mq and "refresh" not in mq
    assert m["meta"].startswith("24h · 1 request(s) · 1 conversation(s)"), m["meta"]
    assert "cached views may be up to 5 min old — Reload is live" in m["meta"]
    assert m["list"] == "<card>"
    assert out["wrapCustom"] == "", "Custom must reveal the since input"
    assert out["wrapMain"] == "none", "main windows must hide the since input"
    assert out["seven"]["url"] == "/traces?level=7d&limit=50"
    assert out["seven"]["meta"].startswith("7d · ")
    assert out["max"]["url"] == "/traces?level=max&limit=50"
    # filters + window + live refresh combine
    f = out["forced"]
    assert f["url"] == "/traces?user_id=u-1&key_id=k-2&level=7d&limit=25&refresh=1", f["url"]
    assert f["meta"].startswith("7d · ")
    # custom sends since= (ISO) only, never level, and is never cached
    c = out["custom"]
    cq = parse_qs(urlsplit(c["url"]).query)
    assert "level" not in cq and "refresh" not in cq
    assert cq["since"] == [c["sinceISO"]] and cq["limit"] == ["50"]
    assert c["meta"].startswith("custom · ")
    assert "cached views" not in c["meta"], "custom windows are not cached"
    assert out["customEmpty"]["url"] == "/traces?limit=50"
    # a page with no #t-window falls back to the legacy since= behaviour
    n = out["noWindow"]
    nq = parse_qs(urlsplit(n["url"]).query)
    assert "level" not in nq and nq["since"] == [c["sinceISO"]]
    assert n["meta"].startswith("since · ")


# ---------------------------------------------------------------------------
# Off-peak tab: on-demand 24h/7d utilization history (inline SVG)
# ---------------------------------------------------------------------------


def test_offpeak_history_card_exists_and_is_on_demand_only() -> None:
    """The history card sits between Cache utilization and Per-model utilization,
    starts with a muted prompt, and is fetched ONLY by the two window buttons:
    never on tab load, never by the 30s status poll."""
    s = _read()
    panel = s[s.index('<section id="tab-offpeak"') : s.index("</section>", s.index('<section id="tab-offpeak"'))]
    assert panel.count('<div class="card">') == 4, "off-peak must be four cards"
    for eid in ("op-hist-24h", "op-hist-7d", "op-hist-meta", "op-hist-plot", "op-hist-legend"):
        assert ('id="' + eid + '"') in panel, eid
    assert "Utilization history" in panel
    assert ">24 hours</button>" in panel and ">7 days</button>" in panel
    assert "pick 24 hours or 7 days to plot utilization history" in panel
    # order: cache summary < history card < per-model card (so the existing
    # op-cache < op-models / op-cache > op-table assertions keep holding)
    assert panel.index('id="op-cache"') < panel.index('id="op-hist-plot"') < panel.index("Per-model utilization")
    assert panel.index('id="op-hist-plot"') < panel.index('id="op-models"')
    # the history card is a SIBLING of #op-models, not inside it (loadOffpeak's
    # 30s innerHTML repaint of #op-models must not wipe the chart)
    assert panel.index('id="op-hist-legend"') < panel.index('id="op-models"')
    assert '<div id="op-models"></div>' in panel, "the per-model block must stay an empty repaint target"

    hist = _js_function(s, "async function loadOpHistory(win) {")
    assert "let opHistWindow = null;" in s and "let opHistBusy = false;" in s
    assert "api('/offpeak/history?window=' + encodeURIComponent(win))" in hist
    assert s.count("/offpeak/history") == 1, "exactly ONE fetch site for history"
    assert s.count("'/offpeak/history?window='") == 1
    # eager paths must not mention history/loadOpHistory at all
    load_offpeak = s[s.index("async function loadOffpeak(force) {") : s.index("function stopOffpeakAuto() {")]
    assert "loadOpHistory" not in load_offpeak and "/offpeak/history" not in load_offpeak
    for start in ("function startOffpeakAuto() {", "function stopOffpeakAuto() {"):
        fn = _js_function(s, start)
        assert "loadOpHistory" not in fn, f"{start} must not fetch utilization history"
        assert "/offpeak/history" not in fn, f"{start} must not fetch utilization history"
    # the poll only drives loadOffpeak (unchanged contract)
    auto = _js_function(s, "function startOffpeakAuto() {")
    assert "setInterval(() => loadOffpeak().catch(() => {}), 30000)" in auto
    assert "if (name === 'offpeak') startOffpeakAuto();" in s
    # only the two click listeners call loadOpHistory (definition + 2 calls)
    assert s.count("loadOpHistory(") == 3, "loadOpHistory must only be called from its two click handlers"
    assert "$('op-hist-24h').addEventListener('click', () => loadOpHistory('24h'))" in s
    assert "$('op-hist-7d').addEventListener('click', () => loadOpHistory('7d'))" in s
    # active styling + disabled-while-busy + named empty/error states
    assert ".op-hist-btn.active" in s
    assert "classList.toggle('active'" in _js_function(s, "function opHistButtons(win, busy) {")
    assert "b.disabled = busy === true;" in s
    assert "no samples in this window" in hist
    assert "utilization history unavailable" in hist
    assert "Promise" not in hist and "setInterval" not in hist


def test_offpeak_history_svg_builder_escapes_and_draws() -> None:
    """Pure helpers under node: escaping of hostile labels/promql/errors/source,
    one polyline per series (global first), dashed enter(--ok)/exit(--warn)
    thresholds, y axis 0..100 / rounded ceiling, single-point and all-zero
    safety, and the ACTIVE/error/normal legend states."""
    s = _read()
    esc_fn = _js_function(s, "function esc(s) {")
    err_fn = _js_function(s, "function opHistErrorText(d) {")
    total_fn = _js_function(s, "function opHistPointTotal(d) {")
    stats_fn = _js_function(s, "function opHistStats(d) {")
    abbrev_fn = _js_function(s, "function opHistAbbrev(v) {")
    svg_fn = _js_function(s, "function opHistSvg(d) {")
    leg_fn = _js_function(s, "function opHistLegendHtml(d) {")
    meta_fn = _js_function(s, "function opHistMetaHtml(d) {")
    lines = [
        esc_fn,
        err_fn,
        total_fn,
        stats_fn,
        abbrev_fn,
        svg_fn,
        leg_fn,
        meta_fn,
        "const hostile = {",
        "  window: '24h', since: '2026-12-15T10:00:00Z', until: '2026-12-16T10:00:00Z',",
        "  enabled: true, available: true, error: null,",
        "  source: { mcp_server: 'prom\"<x>', tool: 't<&>' },",
        "  enter_pct: 20, exit_pct: 80, fraction: 0.5, default_fraction: 0.5,",
        "  global: {",
        "    label: 'Global <img src=x onerror=alert(1)>',",
        "    promql: 'avg(gpu) by (node) <script>',",
        "    points: [['2026-12-15T11:00:00Z', 10], ['2026-12-15T17:00:00Z', 35], ['2026-12-16T09:00:00Z', 95]],",
        "    series_count: 1, last_value_pct: 42, active: true, fraction: 0.5, error: null,",
        "  },",
        "  models: {",
        "    'm\"<x>': {",
        "      label: 'Model <svg onload=1>', promql: 'gpu<1>',",
        "      points: [['2026-12-15T11:00:00Z', 50], ['2026-12-16T09:00:00Z', 70]],",
        "      series_count: 1, last_value_pct: 70, active: false, fraction: 0.5, error: null,",
        "    },",
        "    broken: {",
        "      label: 'Broken & <b>', promql: 'bad', points: [], last_value_pct: null,",
        "      active: false, error: 'query <bad> & \"boom\"',",
        "    },",
        "  },",
        "};",
        "const out = {};",
        "out.svg = opHistSvg(hostile);",
        "out.legend = opHistLegendHtml(hostile);",
        "out.meta = opHistMetaHtml(hostile);",
        "out.points = opHistPointTotal(hostile);",
        "out.err = {",
        "  avail: opHistErrorText({ available: false }),",
        "  top: opHistErrorText({ available: false, error: 'prom down <x>' }),",
        "  glob: opHistErrorText({ available: false, global: { error: 'range <bad>' } }),",
        "  ok: opHistErrorText({ available: true, error: null }),",
        "  bad: opHistErrorText(null),",
        "};",
        "const single = {",
        "  window: '24h', since: '2026-12-16T00:00:00Z', until: '2026-12-16T01:00:00Z',",
        "  enter_pct: 20, exit_pct: 80,",
        "  global: { label: 'global', points: [['2026-12-16T00:30:00Z', 42]], last_value_pct: 42 },",
        "  models: {},",
        "};",
        "out.single = opHistSvg(single);",
        "out.singlePoints = opHistPointTotal(single);",
        "const zero = {",
        "  window: '7d', since: '2026-12-09T00:00:00Z', until: '2026-12-16T00:00:00Z',",
        "  enter_pct: 20, exit_pct: 80,",
        "  global: { label: 'global', points: [['2026-12-10T00:00:00Z', 0], ['2026-12-11T00:00:00Z', 0]] },",
        "  models: { m: { label: 'm', points: [['2026-12-10T00:00:00Z', 0]] } },",
        "};",
        "out.zero = opHistSvg(zero);",
        "out.zeroPoints = opHistPointTotal(zero);",
        "const high = {",
        "  window: '24h', since: '2026-12-16T00:00:00Z', until: '2026-12-16T01:00:00Z',",
        "  enter_pct: 20, exit_pct: 80,",
        "  global: { label: 'global', points: [['2026-12-16T00:10:00Z', 250], ['2026-12-16T00:20:00Z', 5000]] },",
        "  models: {},",
        "};",
        "out.high = opHistSvg(high);",
        "const outlier = {",
        "  window: '7d', since: '2026-12-09T20:23:00Z', until: '2026-12-16T20:23:00Z',",
        "  enter_pct: 20, exit_pct: 35,",
        "  global: { label: 'global', points: [['2026-12-10T00:00:00Z', 20], ['2026-12-11T00:00:00Z', 30]], last_value_pct: 21.9958 },",
        "  models: { Inkling: { label: 'Inkling', points: [['2026-12-12T05:23:00Z', 7272000], ['2026-12-13T00:00:00Z', 0]], last_value_pct: 0 } },",
        "};",
        "out.outlier = opHistSvg(outlier);",
        "out.outlierMeta = opHistMetaHtml(outlier);",
        "out.outlierLegend = opHistLegendHtml(outlier);",
        "out.emptyPoints = opHistPointTotal({ global: { points: [] }, models: {} });",
        "process.stdout.write(JSON.stringify(out));",
    ]
    script = "\n".join(lines)
    out = _node_json(script)
    svg = out["svg"]
    # one polyline per series in order: global first, then each model
    assert svg.count("<polyline") == 3, svg[:300]
    assert svg.index('data-op-series="global"') < svg.index('data-op-series="m&quot;&lt;x&gt;"'), svg[:400]
    assert 'data-op-series="m&quot;&lt;x&gt;"' in svg, "a hostile model key must be attribute-escaped"
    assert 'data-op-series="broken"' in svg
    # dashed thresholds: enter in --ok, exit in --warn
    assert svg.count('stroke-dasharray="5 4"') == 2
    assert 'stroke="var(--ok)"' in svg and 'stroke="var(--warn)"' in svg
    assert "enter 20%" in svg and "exit 80%" in svg
    # y axis 0..100 + 6 x labels + 5 grid lines; nothing NaN
    assert ">100%<" in svg and ">0%<" in svg
    assert svg.count('fill="var(--muted)"') == 11, "5 y ticks + 6 x labels"
    assert "NaN" not in svg
    assert "var(--border)" in svg and "var(--accent)" in svg
    # all server text that reaches the SVG/legend/meta is escaped
    assert "<img" not in svg and "<script" not in svg and "<svg onload" not in svg
    leg = out["legend"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in leg
    assert "<img" not in leg and "<svg onload" not in leg and "<script" not in leg
    assert "&lt;script&gt;" in leg, "promql must be escaped in the title attribute"
    assert "ACTIVE" in leg, "an active series must show the ACTIVE pill"
    assert "pill off" in leg, "a series with an error must show the error pill"
    assert "query &lt;bad&gt; &amp; &quot;boom&quot;" in leg, "per-series error text must be escaped and shown"
    assert "last 42 %" in leg and "last 70 %" in leg
    assert "border-top:2.5px solid var(--accent)" in leg
    meta = out["meta"]
    assert "window 24h" in meta
    assert "prometheus prom&quot;&lt;x&gt;/t&lt;&amp;&gt;" in meta, "mcp_server/tool must be escaped"
    assert "<x>" not in meta and "<&>" not in meta
    assert "enter < 20% · exit > 80%" in meta
    assert out["points"] == 5, out["points"]
    # error text selection: top-level error > global.error > generic
    assert out["err"]["top"] == "prom down <x>"
    assert out["err"]["glob"] == "range <bad>"
    assert out["err"]["avail"] == "Prometheus range query unavailable"
    assert out["err"]["ok"] == "" and out["err"]["bad"] == "malformed history payload"
    # single point: a polyline AND a dot, no divide-by-zero
    assert out["single"].count("<polyline") == 1 and out["single"].count("<circle") == 1
    assert "NaN" not in out["single"] and out["singlePoints"] == 1
    assert ">100%<" in out["single"]
    # all-zero samples and an all-out-of-range query: no NaN; when EVERY sample
    # is outside 0-100 (a custom query in other units) the axis falls back to a
    # rounded ceiling (250 -> 250%, 5000 clamped to 1000%).
    assert out["zero"].count("<polyline") == 2 and "NaN" not in out["zero"]
    assert ">100%<" in out["zero"] and out["zeroPoints"] == 3
    assert ">250%<" in out["high"], out["high"][:400]
    assert "NaN" not in out["high"] and out["emptyPoints"] == 0
    # ONE pathological scrape (7,272,000% from a bad DCGM sample) must NOT blow
    # the 0-100% contract axis out to 1000%: the axis stays 0-100, the sample is
    # clamped to the top, and the meta line names its real magnitude.
    assert ">100%<" in out["outlier"] and ">1000%<" not in out["outlier"], out["outlier"][:500]
    assert out["outlier"].count("<polyline") == 2 and "NaN" not in out["outlier"]
    assert "1 sample above 100% clamped (max 7.27M%)" in out["outlierMeta"], out["outlierMeta"]
    assert "window 7d" in out["outlierMeta"]
    assert "last 22 %" in out["outlierLegend"], "last value rounds to one decimal"
    assert "last 0 %" in out["outlierLegend"]


def test_offpeak_history_load_renders_and_handles_failures() -> None:
    """Behavioral loadOpHistory under node: request URL, active button, plot/
    legend/meta rendering, and every failure shape (API error, available=false,
    empty points, per-series error, malformed payload)."""
    s = _read()
    esc_fn = _js_function(s, "function esc(s) {")
    err_fn = _js_function(s, "function opHistErrorText(d) {")
    total_fn = _js_function(s, "function opHistPointTotal(d) {")
    stats_fn = _js_function(s, "function opHistStats(d) {")
    abbrev_fn = _js_function(s, "function opHistAbbrev(v) {")
    svg_fn = _js_function(s, "function opHistSvg(d) {")
    leg_fn = _js_function(s, "function opHistLegendHtml(d) {")
    meta_fn = _js_function(s, "function opHistMetaHtml(d) {")
    btn_fn = _js_function(s, "function opHistButtons(win, busy) {")
    load_fn = _js_function(s, "async function loadOpHistory(win) {")
    decl = re.search(r"let opHistWindow = null;.*?let opHistData = null;[^\n]*", s, re.DOTALL)
    assert decl, "opHistWindow / opHistBusy / opHistData declarations missing"
    lines = [
        "const els = {};",
        "function mk(id) {",
        "  const e = { id: id, innerHTML: '', textContent: '', value: '', disabled: false, active: false, style: {}, dataset: {} };",
        "  e.classList = { toggle: function (c, on) { if (c === 'active') e.active = !!on; } };",
        "  return e;",
        "}",
        "for (const id of ['op-hist-24h', 'op-hist-7d', 'op-hist-plot', 'op-hist-meta', 'op-hist-legend']) els[id] = mk(id);",
        "const $ = id => els[id] || null;",
        "const urls = [];",
        "let nextPayload = null;",
        "let failNext = false;",
        "async function api(url) { urls.push(url); if (failNext) { failNext = false; throw new Error('boom <x>'); } return nextPayload; }",
        esc_fn,
        err_fn,
        total_fn,
        stats_fn,
        abbrev_fn,
        svg_fn,
        leg_fn,
        meta_fn,
        decl.group(0),
        btn_fn,
        load_fn,
        "const pay = {",
        "  window: '24h', since: '2026-12-15T10:00:00Z', until: '2026-12-16T10:00:00Z', step: '5m',",
        "  enabled: true, available: true, error: null,",
        "  source: { mcp_server: 'prom', tool: 'prom_query_range' },",
        "  enter_pct: 20, exit_pct: 80, fraction: 0.5, default_fraction: 0.5,",
        "  global: { label: 'global', promql: 'avg(gpu)', points: [['2026-12-15T11:00:00Z', 10], ['2026-12-16T09:00:00Z', 30]], series_count: 1, last_value_pct: 30, active: true, fraction: 0.5, error: null },",
        "  models: { m1: { label: 'Model <1>', promql: 'gpu<1>', points: [['2026-12-15T11:00:00Z', 50], ['2026-12-16T09:00:00Z', 70]], series_count: 1, last_value_pct: 70, active: false, fraction: 0.5, fraction_override: null, error: null } },",
        "};",
        "(async () => {",
        "  const out = {};",
        "  // 1) happy path on 24h",
        "  nextPayload = pay;",
        "  await loadOpHistory('24h');",
        "  out.ok = {",
        "    urls: urls.slice(),",
        "    plot: els['op-hist-plot'].innerHTML,",
        "    legend: els['op-hist-legend'].innerHTML,",
        "    meta: els['op-hist-meta'].innerHTML,",
        "    win: opHistWindow, busy: opHistBusy,",
        "    active24: els['op-hist-24h'].active, active7: els['op-hist-7d'].active,",
        "    disabled24: els['op-hist-24h'].disabled,",
        "  };",
        "  // 2) switching windows re-queries and moves the active button",
        "  await loadOpHistory('7d');",
        "  out.seven = { urls: urls.slice(), win: opHistWindow, active24: els['op-hist-24h'].active, active7: els['op-hist-7d'].active };",
        "  // 3) top-level available=false + error: named failure in plot AND meta",
        "  nextPayload = { window: '24h', available: false, error: 'prometheus down <x>', source: { mcp_server: 'prom\"<x>', tool: 't' }, global: { error: 'range failed' }, models: {} };",
        "  await loadOpHistory('24h');",
        "  out.avail = { plot: els['op-hist-plot'].innerHTML, meta: els['op-hist-meta'].innerHTML, legend: els['op-hist-legend'].innerHTML };",
        "  // 4) no points across all series",
        "  nextPayload = { window: '7d', available: true, error: null, enter_pct: 20, exit_pct: 80, global: { label: 'global', points: [], error: null }, models: { m1: { label: 'm1', points: [], error: null } } };",
        "  await loadOpHistory('7d');",
        "  out.empty = { plot: els['op-hist-plot'].innerHTML, legend: els['op-hist-legend'].innerHTML };",
        "  // 5) per-series error with one healthy series -> chart + error in legend",
        "  nextPayload = { window: '24h', available: true, error: null, enter_pct: 20, exit_pct: 80, global: { label: 'global', points: [['2026-12-16T00:00:00Z', 10]], last_value_pct: 10, error: null }, models: { m1: { label: 'broken', points: [], error: 'query <bad>', last_value_pct: null, active: false } } };",
        "  await loadOpHistory('24h');",
        "  out.partial = { plot: els['op-hist-plot'].innerHTML, legend: els['op-hist-legend'].innerHTML };",
        "  // 6) the API call itself throws (network/HTTP failure)",
        "  failNext = true;",
        "  await loadOpHistory('7d');",
        "  out.fail = { plot: els['op-hist-plot'].innerHTML, meta: els['op-hist-meta'].innerHTML, busy: opHistBusy, disabled: els['op-hist-24h'].disabled };",
        "  // 7) malformed payload (not an object)",
        "  nextPayload = null;",
        "  await loadOpHistory('24h');",
        "  out.malformed = { plot: els['op-hist-plot'].innerHTML, meta: els['op-hist-meta'].innerHTML };",
        "  process.stdout.write(JSON.stringify(out));",
        "})().catch(e => { console.error(e && e.stack || e); process.exit(1); });",
    ]
    script = "\n".join(lines)
    out = _node_json(script)
    # 1) happy path: exact endpoint, inline SVG, legend + meta, active styling
    ok = out["ok"]
    assert ok["urls"] == ["/offpeak/history?window=24h"], ok["urls"]
    assert "<svg" in ok["plot"] and ok["plot"].count("<polyline") == 2, ok["plot"][:300]
    assert "ACTIVE" in ok["legend"] and "last 30 %" in ok["legend"]
    assert "Model &lt;1&gt;" in ok["legend"] and "<1>" not in ok["legend"]
    assert "window 24h" in ok["meta"] and "prometheus prom/prom_query_range" in ok["meta"]
    assert ok["win"] == "24h" and ok["busy"] is False
    assert ok["active24"] is True and ok["active7"] is False
    assert ok["disabled24"] is False, "buttons re-enable after the fetch settles"
    # 2) window switch
    seven = out["seven"]
    assert seven["urls"] == ["/offpeak/history?window=24h", "/offpeak/history?window=7d"]
    assert seven["win"] == "7d" and seven["active7"] is True and seven["active24"] is False
    # 3) available=false: named error in plot AND meta, escaped, no legend
    avail = out["avail"]
    assert "utilization history unavailable — prometheus down &lt;x&gt;" in avail["plot"], avail["plot"]
    assert "<x>" not in avail["plot"]
    assert "unavailable — prometheus down &lt;x&gt;" in avail["meta"], avail["meta"]
    assert "prom&quot;&lt;x&gt;/t" in avail["meta"], "the source must be escaped in the meta line too"
    assert "<x>" not in avail["meta"] and avail["legend"] == ""
    # 4) zero samples -> the sentence, not a blank box
    assert "no samples in this window" in out["empty"]["plot"], out["empty"]["plot"]
    assert "m1" in out["empty"]["legend"], "the legend still names the series that yielded no samples"
    # 5) per-series error: the healthy series plots; the error is escaped in the legend
    partial = out["partial"]
    assert "<svg" in partial["plot"] and "query &lt;bad&gt;" in partial["legend"]
    assert "query <bad>" not in partial["legend"] and "pill off" in partial["legend"]
    # 6) API failure: named error, busy reset, buttons re-enabled
    fail = out["fail"]
    assert "could not be loaded — boom &lt;x&gt;" in fail["plot"], fail["plot"]
    assert "<x>" not in fail["plot"] and "<x>" not in fail["meta"]
    assert fail["busy"] is False and fail["disabled"] is False
    # 7) malformed payload is named, never a blank card or a throw
    assert "malformed history payload" in out["malformed"]["plot"]
    assert "malformed history payload" in out["malformed"]["meta"]
