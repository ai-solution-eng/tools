---
name: values-blueprint
description: Use when editing Helm values files, restructuring values keys, writing values headers/comments, deciding where secrets live (existingSecret vs values), packaging a site file, or porting the blueprint to another repo/chart. User-readable-first ideology ratified 2026-10 in MultimodalRAG (helm-scale-large/local/values.g2.yaml). NOT for chart template logic or release verification (release-verify).
---

# values-blueprint — Helm values ideology, the ratified way

## THE PRIME DIRECTIVE (read twice)

**Values files are the product's user interface.** The user reading the file matters as much as the chart consuming it. Every rule below serves two masters, in order:
1. **User-readable first** — a new operator can scan the file top-to-bottom and know what the deployment does
   and what they must supply, without opening a template.
2. **Configurable second** — every key that exists is one a user might actually set; every key that doesn't
   exist is one they'd have to set everywhere anyway.

## THE BLUEPRINT (ratified 2026-10; canonical: MultimodalRAG `helm-scale-large/local/values.g2.yaml`)

### Layout and spacing

- **Section headers** group the file:

  ```
  # ============================================================================
  # SECTION NAME
  # (a CRITICAL note ONLY if needed — one or two lines, never an essay)
  # ============================================================================

  key:
    ...
  ```

- **Exactly one blank line** between every top-level block and between sibling
  subsections the user added. No runs of 2+ blank lines, no trailing whitespace.
- Top-level keys read like a deployment tour: Image/Scaling → Resources → App Parallelism → Secrets → App Defaults → Security → S3 Related → Networking.

### Flattening (trivial dicts and lists)

- Flatten a dict to flow style when it is small and boring — **up to ~120 chars on
  the fixed line**:

  ```yaml
  resources:
    app:
      requests: {cpu: 2, memory: 4Gi}
      limits: {cpu: 4, memory: 8Gi}
  ```

  **CPU first, then memory.** Preserve quoting exactly (`cpu: '4'` stays quoted —
  a quote-losing rewrite changes the rendered value).
- Single-item lists go flow-style: `prefixes: [s3://bucket/prefix/]`.
- Anything with real structure (models.*, oidc.*, sources:) stays block-style.

### Comments

- **One line per knob, or none.** The name + section header usually suffice.
- **Never** date-stamped history essays ("2026-09: …", "fixed 2026-10: …").
  Changelog material belongs in CHANGELOG.md / documentation, not values.
- **Banned marker species** (ratified 2026-10 after the example-file cleanup):
  `# SITE:` fill-in markers (state the fact as a plain one-liner), decision/audit
  IDs (`D15`, `D25`, `P0-7` — fleet shorthand meaningless to a fresh reader), and
  dashed sub-headers (`# -- Foo ---` — they fight the banner sections; use a
  banner or nothing).
- Keep pointers to docs (`— DEPLOYMENT.md §2`), and CRITICAL warnings in the
  section-header block only when misconfiguration is loud or irreversible.
- Do not rewrite the user's own comments — delete a note once it is resolved;
  don't convert it to commentary.
- Explain non-obvious SEMANTICS inline (e.g. "url is read from the Secret first"),
  not mechanics the chart already guarantees.

### REQUIRED header (the secrets-first ideology)

Every chart `values.yaml` and every example opens with the REQUIRED contract (`reference.md` has the exact
copy-paste text — do not paraphrase it): key material lives in Secrets the owner manages, **not** in values,
and the header names the toggles a deploy cannot start without. **Exactly ONE startup section per file** —
title (+ sanitized/derivation note for examples) + REQUIRED + OPTIONAL, closed by one banner; never stack a
second header block when merging or relocating styles. After any header touch, count: title ×1,
`### REQUIRED` ×1 (overlay fragments exempt), banner pairs balanced.

### Secret ideology (the existingSecret ladder)

- **Key material never transits values.** Values keys for secrets are SEEDS or
  fallbacks only, rendered blank in real site files.
- **Precedence** (per key): user Secret > values seed > sticky stored value —
  implemented by wiring order (user Secret LAST in `envFrom` and in the
  `CONFIG_DIR` chain), never by copying Secret material into rendered manifests.
- **Hard-wire** `existingSecret` references (missing Secret = CreateContainerError,
  loud) rather than soft-fallback; a values fallback is not a substitute.
- **One broad Secret can carry everything** — model keys + endpoint overrides + S3 + Redis (+ optionally the
  REST key / media token / MCP keys). Chart-managed sticky Secrets (`<deployment.name>-model-keys`) are
  load-bearing even when shadowed: never delete the object, blank shadowed values instead.
- Site secret manifests: `helm/local/secrets.template.yaml` (placeholders) →
  `secrets.<site>.yaml` (real material, gitignored, mode 0600, generated
  programmatically with a byte-identical round-trip — NEVER hand-copy long tokens).
  The broad-secret documentation flow (`kubectl apply` caveat included) is in
  `reference.md`.

### Site-file conventions

- `values.example.yaml` — tracked, sanitized, `<FILL:...>` placeholders, full key parity. `values.<site>.yaml` —
  gitignored (`helm*/local/*`), mode 0600, one per site per chart tree (trees differ; never cross-copy). The
  **active** deploy files are `helm*/local/values.g2.yaml`; for RAG that is ONLY `helm-scale-large/local/values.g2.yaml`
  (G2 deploys from the base/medium charts were retired after the 2026-09-11 qdrant-replicas incident).
- User annotations on a site file are theirs: keep them, fix only what's broken
  (invalid kubectl, dead config, drift from the chart).
- **An example documents the knobs; the live site file demonstrates the blueprint applied.** Do NOT mirror live
  values into examples — keep their own tuned numbers, filler seeds (`<FILL:>`, `existingSecret: ""`). The only
  values an example inherits from live are STALENESS fixes (a posture live disproved).
- **Tracked files are shared and re-imported.** A purge applied only to the gitignored site file leaves dead names
  in tracked `values.yaml` comments and `values-examples/` — the files that get hardlinked and re-imported. Purge
  all three and grep the tracked files, not just the site file (Qwen3.8-27B survived exactly this way).

## THE EDITING WORKFLOW (always — no exceptions)

1. **Capture the baseline**: `helm template` render per chart + a flattened
   key→value JSON of every values file you will touch.
2. Edit (anchored replacements; assert `count == 1` on every anchor).
3. **Verify zero unintended change**: re-run the key diff — removed/added/changed
   sets must match intent EXACTLY (watch for anchor-merge artifacts like stray
   `""`). Re-render and `diff` against baseline for comment-only changes.
4. Run the chart test suite + `helm lint` for touched charts.
5. Remove the baselines.
6. **Report per-file scope honestly**: which files got the full restructure, which
   a mechanical pass, which were skipped — "applied to all files" without depth is
   an overstatement this blueprint has already punished once.

## PORTING TO ANOTHER REPO

Order: (1) pick the chart's `values.yaml`, apply layout/spacing/flattening and the REQUIRED header; (2) map its
secret keys onto the ladder (add `existingSecret` knobs if missing — wire LAST in envFrom/CONFIG_DIR,
hard-wired); (3) create `helm/local/secrets.template.yaml` + update the tracked README section; (4) port
examples + docs; (5) run the same baseline→verify workflow. Do NOT port site-file material — each site
regenerates its own.

## GOTCHAS

The incident log is in `reference.md` beside this skill — read it before a structural pass. Two rules bite most:
**diff the RENDER, not just the YAML**; and a moved block's span ends at the next block's ATTACHED-COMMENT
start, never the next key line.
