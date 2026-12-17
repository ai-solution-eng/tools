# hpe-app-branding — reference

Supporting detail for `SKILL.md`. Sources are fleet repos; repo paths resolve from the
fleet code root. The ratified contract documents:

- **Wave spec**: `.scratch/theme-auto-20261105/THEME-SPEC.md` (fleet root) — the eight
  invariants, per-file map, palettes, verification, prohibitions. Wave `theme-auto-20261105`.
- **Drop-in pattern**: `MooncakePCAI/documentation/THEMING.md` + the theme region of
  `MooncakePCAI/helm/files/app.py` (grep `data-theme` / `applyTheme` — line numbers drift;
  the file has grown since the wave) — the ratified ~40-line implementation both point at.
- **DSH's own brand** (different surface, same language): `pcai-solutions/tools/deepseek-harness/
  custom-plugins/dsh-hpe-brand/README.md`.
- **Contract checker**: `.scratch/theme-auto-20261105/theme_contract_check.py`.

## 1. The eight invariants (every themed file must satisfy all eight)

**I1 — Attribute in the markup.** `<html lang="en" data-theme="auto">`. The attribute ships
in the HTML so the first paint is correct without JavaScript. Never leave it to JS alone.

**I2 — Pre-paint resolver in `<head>`.** Inline script before `</head>` that reads the saved
key and overrides the attribute. Wrapped in `try/catch` (blocked storage throws in iframes /
private mode). Coerce anything that is not exactly `"light"` or `"dark"` to `"auto"`.

**I3 — Three CSS states, each declaring `color-scheme`.** `color-scheme` is what makes
scrollbars, form controls and browser chrome follow the theme. A dark page with white
scrollbars is a bug.

**I4 — The auto media block and the explicit block carry identical declarations.** The same
var list appears twice (once inside `@media (prefers-color-scheme: …)` scoped to
`:root[data-theme="auto"]`, once for the explicit `[data-theme="light"|"dark"]`). Mark both
with `/* KEEP IN SYNC with the block above/below */`. Byte-identical declaration sets — the
wave's contract checker enforces this. **Partial overrides stay partial**: if the app's dark
block redefines only a subset of properties, the auto block duplicates exactly that subset.

**I5 — Three-way segmented control.**

```html
<div class="theme-seg" role="group" aria-label="Theme">
  <button type="button" data-theme-btn="auto">Auto</button>
  <button type="button" data-theme-btn="light">Light</button>
  <button type="button" data-theme-btn="dark">Dark</button>
</div>
```

Active button gets class `on` **and** `aria-pressed="true"`; the others `aria-pressed="false"`.
Style it with the app's OWN variables so it reads as part of that app.

**I6 — `applyTheme` JS contract.**

```js
var THEME_KEY = "<app>-theme";
function applyTheme(t) {
  if (t !== "light" && t !== "dark") t = "auto";
  document.documentElement.setAttribute("data-theme", t);
  try { localStorage.setItem(THEME_KEY, t); } catch (e) {}
  var btns = document.querySelectorAll("[data-theme-btn]");
  for (var i = 0; i < btns.length; i++) {
    var on = btns[i].getAttribute("data-theme-btn") === t;
    btns[i].classList.toggle("on", on);
    btns[i].setAttribute("aria-pressed", on ? "true" : "false");
  }
  // app-specific follow-ups (re-highlight, glyph, dispatch event) go here
}
```

Default when the key is unset is `auto`. Wire every `[data-theme-btn]` to `applyTheme`;
call `applyTheme(<saved or "auto">)` once on boot so the active button is marked.

**I7 — Keep each app's existing storage key.** `theme` (MM RAG) · `pcai-llm-theme` (PCAI GW,
all three files share it) · `sqlhandler-theme` (SQL) · `prometheus-theme` · `workbench-theme` ·
`applygate-theme` · `logsearch-theme`. New keys only for the two apps that never had one:
`k8s-mcp-theme`, `ezapp-deploy-theme`. Existing users keep their saved choice — do not
migrate or clear it.

**I8 — Every JS consumer resolves Auto to an effective scheme.** No consumer may treat
`data-theme` as binary:

```js
function effectiveTheme() {
  var t = document.documentElement.getAttribute("data-theme");
  if (t === "light" || t === "dark") return t;
  return (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches)
    ? "light" : "dark";
}
```

And re-run the app's follow-ups when the OS flips while in Auto:

```js
try {
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () {
    if (document.documentElement.getAttribute("data-theme") !== "auto") return;
    // re-run follow-ups (re-highlight / dispatch event / refresh glyphs)
  });
} catch (e) {}
```

## 2. Drop-in skeleton (MooncakePCAI pattern, generalized)

Markup: `<html lang="en" data-theme="auto">` + the I5 segmented control.

CSS (archetype A shown; archetype B swaps which state is on `:root` and flips the media query):

```css
:root {
  color-scheme: light;
  --green:#01a982; --green-strong:#007a5e; --green-soft:#e6f6f1;
  --bg:#f5f5f7; --panel:#ffffff; --ink:#1a1a1a; --muted:#6b7280; --line:#e4e4e8;
  --bar-bg:#ececf0; --danger:#c0392b; --danger-soft:#fdecea;
}
@media (prefers-color-scheme: dark) {
  :root[data-theme="auto"] {
    color-scheme: dark;
    --green:#2ed3a8; --green-strong:#4be3b8; --green-soft:#102b25;
    --bg:#0e0e10; --panel:#18181b; --ink:#f2f2f2; --muted:#9aa0a6; --line:#2b2b30;
    --bar-bg:#2a2a30; --danger:#ff9a90; --danger-soft:#3a1d1a;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  /* same declarations — KEEP IN SYNC with the block above */
}
.seg { display:flex; border:1px solid var(--line); border-radius:8px; overflow:hidden }
.seg button { background:transparent; color:var(--muted); border:0; padding:6px 11px;
              font-size:12.5px; cursor:pointer }
.seg button.on { background:var(--green-soft); color:var(--green-strong); font-weight:600 }
```

JS: the I6 `applyTheme` + boot block (read saved key in try/catch, apply, wire buttons).

Why not `@media (prefers-color-scheme)` alone: users want to override it. A media-only theme
cannot be pinned to light on a dark-OS machine. Keeping `auto` as an explicit state also means
the control shows which mode is active.

**CSP exception**: when the shell serves `script-src 'self'` (k8s-ops console does), the
resolver + applyTheme live in an **external** `theme.js` loaded synchronously in `<head>`, so
the saved choice still applies before first paint.

## 3. CSS archetypes

**A — light-default** (MM RAG index/access, k8s-ops, ModelDownloader, ModelBenchmarker webapp):

```css
:root, :root[data-theme="light"] { color-scheme: light; /* light vars */ }
@media (prefers-color-scheme: dark) {
  :root[data-theme="auto"] { color-scheme: dark; /* DARK VARS — KEEP IN SYNC with the block below */ }
}
:root[data-theme="dark"] { color-scheme: dark; /* DARK VARS — KEEP IN SYNC with the block above */ }
```

**B — dark-default** (PCAI GW ×3, SQLhandler, prometheus, workbench, applygate, logsearch,
ezapp-deploy, ModelBenchmarker generators):

```css
:root, :root[data-theme="dark"] { color-scheme: dark; /* dark vars */ }
@media (prefers-color-scheme: light) {
  :root[data-theme="auto"] { color-scheme: light; /* LIGHT VARS — KEEP IN SYNC with the block below */ }
}
:root[data-theme="light"] { color-scheme: light; /* LIGHT VARS — KEEP IN SYNC with the block above */ }
```

Specificity: `:root[data-theme="auto"]` and `:root[data-theme="light"]` both score (0,2,0)
and match mutually exclusive attribute values, so source order is not load-bearing — keep the
media block before the explicit block for readability.

## 4. Palette tokens

| Token | Light | Dark | Used for |
|---|---|---|---|
| `--green` / `--hpe` / `--accent` (app name varies) | `#01a982` | `#2ed3a8` | fills, mark, small controls, borders (≥3:1) |
| `--green-strong` (text-grade step) | `#007a5e` (DSH plugin: `#017a5e`) | `#4be3b8` | links, wordmark accent, text-bearing fills (≥4.5:1) |
| `--green-soft` | `#e6f6f1` | `#102b25` | selection wash, active-button background |
| DSH plugin dark brand | — | `#02c99a` | DSH-only dark accent (plugin token layer) |
| GreenLake green (k8s-ops family) | `#00c389` | `#2ed3a8` | the k8s-ops/ops-UI ramp; `--hpe-green-dark` `#01a982`/`#4be3b8` |
| Neutrals (ratified ramp) | bg `#f5f5f7` · panel `#ffffff` · ink `#1a1a1a` · muted `#6b7280` · line `#e4e4e8` | bg `#0e0e10` · panel `#18181b` · ink `#f2f2f2` · muted `#9aa0a6` · line `#2b2b30` | page surfaces |
| Danger | `#c0392b` / soft `#fdecea` | `#ff9a90` / soft `#3a1d1a` | errors |

Contrast checks the fleet made (MooncakePCAI THEMING.md): `#01a982` on `#0e0e10` ≈ 3.4:1 —
fine for large text and UI borders, thin for body copy, which is why dark lightens to
`#2ed3a8`. `#01a982` on white is 3:1 — a fill, not lettering; text-grade green is 5.3:1.

**New-mode palettes** (spec §4, for apps that must grow a missing mode): K8S-MCP dark adds
`--hpe-green:#2ed3a8; --hpe-green-dark:#4be3b8; --hpe-green-tint:rgba(46,211,168,.14)` + dark
neutrals — and watch `.brand-mark`: pin its text to `#101820` explicitly so the mark stays
legible in both modes. ezapp-deploy light adds `--bg:#f5f5f7; --panel:#ffffff; --line:#e4e4e8;
--text:#1a1a1a; --dim:#6b7280; --ok:#0f7a4d; --err:#c0392b; --warn:#8a6512; --info:#1f6fb2`.

## 5. Brand mark + wordmark

**The element** (SQLhandler, DSH plugin): a bar with
`background: var(--hpe)` and `clip-path: polygon(25% 0%, 100% 0%, 75% 100%, 0% 100%)`
(parallelogram leaning right), ~20px tall, `flex-shrink:0`. The DSH plugin draws the same
geometry on a 24-unit viewBox, inset one unit so ink weight matches what it replaces.

**The full lockup** (MM RAG): inline SVG, `viewBox="0 0 432 288"`, rendered 240×160, in
`.hpe-header`. This bundle carries it as `assets/hpe-logo.svg` (extracted 2026-12-17 from
`MultimodalRAG/src/multimodal_rag/templates/index.html` lines 407–466). Two fill families:
the element paths are `fill="#01a982"`; the letterforms are `fill="var(--text)"` — they
theme themselves when inlined. Standalone use (outside an app with `--text`): define
`--text` on a parent or swap the var for a concrete ink.

**The wordmark** (two-tone, per dsh-hpe-brand + PCAI GW + SQLhandler): company token **HPE**
in the green accent, product name in ink. Variants:
- PCAI GW: `<span class="brand-sm"><span class="hpe">HPE</span> PCAI LLM</span>` (`.hpe` =
  `var(--accent)`); shown small in the header when the rail is off-canvas (<900px).
- SQLhandler: stacked — `.brand-company` (10px, 600, uppercase, letter-spacing 1.4px, muted)
  over `.brand-product` (15px, 700, ink, with `<b>` in accent).
- DSH plugin: "AI Agent" neutral + "Harness" green; product names are proper nouns and stay
  untranslated in every locale.

**Legibility traps**: a brand mark that pairs green background with a theme-following ink can
go light-on-light in dark mode (K8S-MCP watch-item above) — pin mark text to a fixed dark ink
or use the soft-green wash variant. Two low-traffic links reading brand-primary at 3:1 are a
known DSH-plugin compromise, not a pattern to copy.

## 6. Verification (spec §5 — run all of it)

1. **No stale references.** Grep the files for every identifier you removed:
   `theme-toggle-track`, `theme-toggle-thumb`, `theme-label`, `toggleTheme`,
   `initThemeToggle`, `applyThemeToggle`. Nothing may reference them afterwards.
2. **Three states present.** `data-theme="auto"` in the `<html>` tag; three
   `data-theme-btn` values; `color-scheme` in every state block.
3. **The app's own test suite** — timeout-wrapped, from the repo root:
   `timeout 300 .venv/bin/python -m pytest <UI test files> -q` (add `-p no:cacheprovider`
   if the cache dir is read-only). Report exact pass/fail counts.
4. **Render smoke check.** Serve the page locally if the repo supports it and fetch the HTML;
   otherwise assert on the file with a short Python check. Do **not** claim "verified in a
   browser" — say exactly what you ran.
5. **Contract checker**: `python3 .scratch/theme-auto-20261105/theme_contract_check.py`
   against the changed files (I1–I8 + the KEEP-IN-SYNC declaration equality).
6. **Formatting**: match surrounding style (2-space indent in most fleet UI files); do not
   reformat untouched lines — these are large files with uncommitted work in them.

## 7. Per-file map (wave spec §3 + Part 2)

| Zone | File | Archetype | Key |
|---|---|---|---|
| rag | `MultimodalRAG/src/multimodal_rag/templates/index.html` | A | `theme` |
| rag | `MultimodalRAG/src/multimodal_rag/templates/access.html` | A | `theme` (keep identical to index) |
| gw | `PCAI_LLM/src/pcai_llm/ui/index.html` | B | `pcai-llm-theme` (keep `id="theme"`) |
| gw | `PCAI_LLM/src/pcai_llm/ui/admin.html` | B | `pcai-llm-theme` |
| gw | `PCAI_LLM/src/pcai_llm/ui/team_leader.html` | B | `pcai-llm-theme` |
| sql | `SQLhandler/src/sqlhandler/ui/index.html` | B | `sqlhandler-theme` (keep `sv-theme-change`) |
| mcp | `pcai-solutions/mcp-servers/prometheus_mcp/ui/index.html` | B | `prometheus-theme` |
| mcp | `pcai-solutions/mcp-servers/workbench_mcp/ui/index.html` | B | `workbench-theme` |
| mcp | `pcai-solutions/mcp-servers/applygate_mcp/ui/index.html` | B | `applygate-theme` |
| mcp | `pcai-solutions/mcp-servers/logsearch_mcp/ui/index.html` | B | `logsearch-theme` |
| mcp2 | `pcai-solutions/mcp-servers/K8S-MCP/ui/{index.html,style.css}` | A | `k8s-mcp-theme` (grew dark 2026-11-05; external theme.js for CSP) |
| mcp2 | `pcai-solutions/mcp-servers/ezapp-deploy/ui/{index.html,style.css}` | B | `ezapp-deploy-theme` (grew light 2026-11-05) |
| mdl | `ModelDownloader/src/model_downloader/app/templates/{index,catalog}.html` + `app/static/style.css` | A | `md-theme` (dark block is a partial override — keep it partial) |
| mbui | `ModelBenchmarker/src/model_benchmarker/webapp/ui/*.html` + `shared.js` + `{tokens,app}.css` | A | `theme` (header + control injected from shared.js; tokens.css and app.css carry the same palette) |
| mbgen | `ModelBenchmarker/src/model_benchmarker/_html_template.py`, `memory_model/html.py` | B | `bench-theme`, `memcalc-theme` |

Prohibitions (spec §6, non-negotiable): no git state ops; stay inside your write zone; do not
touch `pcai-solutions/` mirrors (the maintainer owns them — report drift instead); no version
bumps / chart repackaging / `.tgz` edits; no whole-file reformats; no build step, framework,
or external asset; timeout-wrap every test run.

## 8. Sources (as verified 2026-12-17)

- Wave spec + checker + per-app impl notes: `.scratch/theme-auto-20261105/` (THEME-SPEC.md,
  theme_contract_check.py, impl-rag/gw/sql/mcp/mcp2/mbui/mbgen/mdl.md, review-*.md).
- Ratified drop-in: `MooncakePCAI/documentation/THEMING.md` (100 lines) + the theme region of
  `MooncakePCAI/helm/files/app.py` (grep `data-theme`; ~l.769–990 as of 2026-12-17, drifting).
- DSH brand plugin: `pcai-solutions/tools/deepseek-harness/custom-plugins/dsh-hpe-brand/`
  (README.md, client.js, icon.svg) — token-layer + brand-mark-slot mechanics, two-green
  contrast rationale.
- Live brand markup: MM RAG `index.html` `.hpe-header` (SVG lockup, lines 407–466);
  SQLhandler `index.html` (element clip-path ~l.127, `.brand-company`/`.brand-product`
  ~l.132, `--hpe` at l.30/60/87); PCAI GW `admin.html` `.brand-sm` (l.148, l.746);
  k8s-ops `ui/style.css` (GreenLake ramp l.5–7, dark l.36–38) + `ui/theme.js`.
