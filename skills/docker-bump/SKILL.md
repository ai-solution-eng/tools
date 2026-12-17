---
name: docker-bump
description: Use when a chart revision ships and the user asks "just a docker bump?" — can the latest g2 values be pasted into the PCAI values editor as-is, or must the helm side be fixed first. Decides paste-only vs chart-work by diffing g2 values against what the deployed chart consumes. NOT for authoring values (values-blueprint), packaging (pcai-app-import), or release verification (release-verify).
---

# docker-bump — "Just a docker bump?" for PCAI deploys

## The question being answered

A new chart revision exists. The user wants to know:

> Can I paste the latest g2 values into the PCAI values editor, or does the helm
> side need fixing first?

Answer it with a diff + a consumer check. Never answer from vibes — the failure
mode is pasting values that reference keys the deployed chart ignores, then
wondering why the deployment didn't change.

## The grounded PCAI deploy reality (do not re-litigate)

- Deploys are **import-chart → edit values**; end users have no helm/kubectl.
- PCAI substitutes a **fixed, documented placeholder set** in pasted values —
  **not** just `${DOMAIN_NAME}`. A `${VAR}` outside that set is left
  literal and breaks the deployment. See **Placeholder substitution** below.
- **Values re-apply only takes effect on chart re-apply.** A rollout restart
  re-renders nothing. After pasting new values, trigger the chart re-apply.
- After chart template edits, the archive must be **re-packaged on the host with
  `helm-p`** (host-only wrapper at `~/.local/bin/helm-p`; writes
  `<chart>-<version>.tar.gz`, mode 775) or by `./automation.sh <version>`, then
  re-imported. PCAI's Linux import path wants `.tar.gz`; plain `helm package`
  writes `.tgz`. Never hand-build, rename, chmod or delete a chart archive, and
  never run `automation.sh` from an agent shell — values can never carry template
  logic.
- **Where the new values live.** The active site file is
  `helm*/local/values.g2.yaml` (gitignored; for RAG only
  `helm-scale-large/local/values.g2.yaml`). Never diff against a tracked
  `values-example.yaml` — it is the sanitized reference, not the live file.
- **Hotfix images need a NEW tag every time.** Pasting values that pin the same
  tag redeploys the same image.
- **Generated-EzAppConfig repos.** If the repo carries
  `deploy/ezapp/make_ezappconfig.py` (Aegis) or `ezapp/make_ezappconfig.py`
  (MooncakePCAI), the CR embeds the chart version + full values and is regenerated
  from the chart + `values-override.yaml` at release — a UI paste is not the
  mechanism there, regeneration/re-apply is (and `--force` refreshes
  `values-override.yaml`, so re-apply site edits before importing).

## Placeholder substitution — the actual rule

PCAI substitutes a **fixed, documented placeholder set** — `DOMAIN_NAME`, `AIRGAP_REGISTRY`,
`OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_DOMAIN`, `NAMESPACE`, `RELEASE_NAME`, `CHART_VERSION` —
and **only** placeholders defined in `EzAppConfig.Spec.Values`: a `${VAR}` outside that set lands
literally. The full table, mechanics, the docs' own example and the source-of-truth query are in
`reference.md` beside this skill. Re-query the `pcai-documentation` dataset in mm-rag
(`mm-rag__search_dataset`, a direct top-level relay call) when it matters — do not re-derive the list from
memory.

**What this means when reviewing a paste:** documented placeholders such as `${OIDC_CLIENT_SECRET}` are
**expected and correct** in pasted g2 values — do not flag them as "lands literally and breaks the
deployment". Whether the *value* behind one is populated depends on the cluster (OIDC disabled = empty or
placeholder value); that is a cluster-configuration question, not a paste-mechanism failure — say which one
you mean.

## The decision procedure

### Step 1 — Diff the new g2 values against live pasted values

Diff `values.g2.yaml` (new) against the values currently in the EzAppConfig
(decode the release secret to see what PCAI actually stored — don't trust the
editor's rendering). Classify every hunk:

- **Image-only**: `image.repository` / `image.tag` (and nothing else).
- **Value-only**: existing keys, new literals (replicas, resources, feature flags).
- **Key-shape**: keys added, removed, renamed, or re-nested.
- **Non-values**: anything that needs template logic (new env wiring, new
  containers, ports, VirtualService/ezua block changes, new subchart).

### Step 2 — Check the deployed chart consumes the changed keys

For every changed key, confirm the **deployed** chart (the one already imported
into PCAI) references it in its templates. Keys present in g2 values but absent
from the deployed chart's templates are inert — pasting them does nothing.

### Step 3 — Apply the decision table

| Diff classification | Deployed chart consumes keys? | Verdict |
|---|---|---|
| Image-only (new tag) | yes | **Just a docker bump.** Paste. |
| Value-only | yes | **Just a values paste.** Paste + re-apply. |
| Key-shape | new keys yes, deployed chart knows them | Paste, but check chart defaults cover removals. |
| Key-shape | new keys the deployed chart ignores | **Helm side first**: update chart, re-package with `helm-p`, re-import, then paste. |
| Non-values | — | **Helm side.** Values cannot carry template logic. |

### Step 4 — If paste-only, do it right

1. Paste the full latest g2 values — never a partial merge by hand; the g2 file
   is the source of truth and partial merges drift.
2. Mind the paste mechanics: preserve quoting exactly (`cpu: '4'` stays
   quoted); keep `${…}` references **to the documented placeholder set** only.
3. Trigger the chart re-apply — pasted values are inert until then.
4. Verify the new tag actually went live (`release-verify` skill): decode the
   rendered workload, confirm image digest changed.

## Common failure modes

- **Pasting keys the deployed chart doesn't know.** New g2 keys + old imported
  chart = silent no-op. The chart must be re-packaged and re-imported first.
- **Same-tag hotfix.** The pod redeploys with the cached old image. Hotfix = new tag.
- **Template changes smuggled into values.** A new sidecar, port, or ezua block
  edit is chart work; no values paste can express it.
- **Forgetting re-apply.** Values saved in the editor change nothing until the
  chart re-applies. A rollout restart is not a re-apply.
- **Undocumented `${…}`.** Substitution covers the documented set (see
  **Placeholder substitution**); anything else lands literally. Verify by
  decoding the release secret after paste.
- **Over-correcting the other way.** Do not reject a values file *because* it
  contains `${OIDC_CLIENT_SECRET}` — that is the documented mechanism. Check
  the name against the table, not your memory.
- **Tracked example instead of the site file.** A stale example carries a dead
  value and gets pasted; the live file is `helm*/local/values.g2.yaml` (RAG:
  `helm-scale-large/local/values.g2.yaml`).
- **Stale release artifact.** An archive built before the last template edit, or
  an un-regenerated EzAppConfig, re-imports the old chart/values — check the
  archive/CR version, not just the tag (`release-verify`).

## Relationship to other skills

- `values-blueprint` — how g2 values files are authored; this skill consumes them.
- `pcai-app-import` — when the verdict is "helm side": the `helm-p` archive and
  the EzAppConfig/CR deploy path.
- `release-verify` — after any paste, this confirms the deployed image/tag moved.
