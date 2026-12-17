---
name: hpe-app-branding
description: 'Use when building or restyling the HTML UI of an HPE fleet app (admin panels, web consoles, dashboards) — the HPE logo/wordmark, the green color scheme, and the Auto/Light/Dark theme switcher. NOT for the DSH harness UI itself (that is the dsh-hpe-brand plugin) and NOT for cluster operations (cluster-triage).'
---

# HPE app branding — logo, palette, theme switcher

The fleet look is standardized and the contract is ratified: every app UI carries
(1) the HPE brand mark + two-tone wordmark, (2) the HPE green palette over the app's
own neutral ramp, (3) a three-state **Auto / Light / Dark** theme control that follows
the OS and remembers the choice. Do not invent a fourth variant — apply the contract.

Reference implementations (read one before you write): **MM RAG**, **PCAI LLM Gateway**,
**SQLhandler** are the ones the manager called out as having the idea down;
**MooncakePCAI** owns the ratified ~40-line drop-in pattern.

## The three pillars

1. **Brand mark + wordmark.** Either the HPE *element* — a bar clipped with
   `clip-path: polygon(25% 0%, 100% 0%, 75% 100%, 0% 100%)` filled with the app's
   `--hpe`/`--accent` token — or the full inline SVG lockup (`assets/hpe-logo.svg`
   in this bundle, extracted from MM RAG). Beside it, the two-tone wordmark:
   **HPE** in green + the app name in ink (SQLhandler adds a small uppercase muted
   company line over a bold product name). Wordmark text is never translated.
2. **Palette.** HPE green `#01a982` on light surfaces; the dark theme lightens the
   accent to `#2ed3a8` (contrast rule: ~3.4:1 on near-black is fine for fills and
   large text, thin for body copy). Text-bearing green uses the deeper step
   (`#007a5e`/`#017a5e`, 5.3:1). Neutrals stay the app's own ramp — the brand only
   owns the accent and the mark.
3. **Theme switcher.** Three-state segmented control (Auto/Light/Dark), `data-theme`
   shipped **in the markup** on `<html>`, a pre-paint resolver in `<head>`, three CSS
   states each declaring `color-scheme`, the auto media block and the explicit block
   carrying **identical** declarations, and a per-app localStorage key wrapped in
   try/catch. The eight invariants are in `reference.md` §1 — they are the contract.

## Procedure

1. **Audit the app.** Which archetype — A (light-default) or B (dark-default)?
   Existing storage key? Existing brand markup or a plain title? Existing toggle
   (two-state glyph/text buttons get replaced, not wrapped)?
2. **Retrofit or build the switcher** per the eight invariants (reference.md §1–§3).
   Retrofitting: replace the old control's markup, CSS and JS wholesale; keep the
   app's storage key; never migrate or clear saved choices.
3. **Brand the header.** Element mark or SVG lockup + two-tone wordmark. Route every
   green through the app's tokens (`--hpe` / `--accent` / `--green`) so both schemes
   follow; never a literal in component CSS. The SVG lockup's letterforms read
   `var(--text)` — they theme themselves when inlined.
4. **Resolve Auto in JS.** Every consumer that branches on the theme must call
   `effectiveTheme()` (reference.md §1, I8), never treat `data-theme` as binary, and
   re-run follow-ups (re-highlight, chart repaint, `sv-theme-change`-style events)
   when the OS flips while in Auto.
5. **Verify** (reference.md §6): the wave's contract checker, a stale-identifier
   grep, the app's own UI tests timeout-wrapped, and a render smoke check. Report
   exactly what you ran — never "verified in a browser" unless you were in a browser.

## Reference instantiations (fleet map)

| App | Archetype | Storage key | Trap to know |
|---|---|---|---|
| MM RAG — `MultimodalRAG/src/multimodal_rag/templates/{index,access}.html` | A | `theme` | Full SVG lockup in `.hpe-header`; index + access must stay identical |
| PCAI LLM Gateway — `PCAI_LLM/src/pcai_llm/ui/{index,admin,team_leader}.html` | B | `pcai-llm-theme` | All three share the key; keep `id="theme"` on the control (tests assert header order by it) |
| SQLhandler — `SQLhandler/src/sqlhandler/ui/index.html` | B | `sqlhandler-theme` | Must keep dispatching `sv-theme-change` on every change incl. OS flips |
| k8s-ops — `pcai-solutions/mcp-servers/k8s-ops/ui/{index.html,theme.js,style.css}` | A | `k8s-mcp-theme` | Console shell is CSP `script-src 'self'` — theme JS must be an **external file**, not inline |
| MooncakePCAI | — | `mooncake-theme` | The ratified drop-in: `MooncakePCAI/documentation/THEMING.md` + the theme region of `helm/files/app.py` (grep `data-theme`) |
| ModelDownloader / ModelBenchmarker | A / B | `md-theme` / `theme`, `bench-theme`, `memcalc-theme` | MD's dark block is a **partial** override (duplicate exactly that subset); MB injects its header from `shared.js` (control lives there, not in the pages) |

Full per-file map and palettes for apps that must grow a new mode: the theme-auto-20261105
wave spec (reference.md §7).

## Rules

- **Self-contained HTML/CSS/JS only** — no build step, no framework, no external asset
  fetch. The fleet apps are single-file on purpose.
- **Style the segmented control with the app's OWN variables.** Do not paste
  Mooncake's green palette into an app that uses `--accent`; it must read as part
  of that app.
- **Keep each app's existing storage key** (`theme`, `pcai-llm-theme`,
  `sqlhandler-theme`, `prometheus-theme`, `workbench-theme`, `applygate-theme`,
  `logsearch-theme`). New keys only for apps that never had one (`k8s-mcp-theme`,
  `ezapp-deploy-theme` are the sanctioned two).
- **I4 is byte-level**: the auto media block and the explicit block carry identical
  declaration sets, marked `/* KEEP IN SYNC */`. A "helpful" full copy of a partial
  override fails the gate (ModelDownloader).
- **Brand green ≠ success green.** Leave `state-success`-style semantics distinguishable;
  a disabled button stays visibly disabled.
- **No git state ops** (`checkout`/`restore`/`clean`/`stash`) — the repos carry
  uncommitted work (`guard-uncommitted-work`). `status`/`diff` are fine.
- **Timeout-wrap test runs** (`timeout 300 …`).

## Handoffs

- DSH's own UI brand: the `dsh-hpe-brand` plugin (token overrides + brand-mark slots),
  not this skill.
- Deploying a themed app to PCAI: `pcai-helm-port` → `pcai-app-import`.
- Verifying the themed build actually shipped: `release-verify`.
