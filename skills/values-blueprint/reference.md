# values-blueprint — reference

Supporting detail for `SKILL.md` beside this file: the copy-paste REQUIRED header,
the secret ladder in full, and the incident gotchas.

## REQUIRED header (copy-paste contract)

Every chart `values.yaml` and every example opens with this contract:

```
# ### REQUIRED ### — key material lives in Secrets you own, NOT in values
# (build from helm/local/secrets.template.yaml; missing Secret = CreateContainerError;
# every key the Secret carries overrides the values seeds below it).
#   1. modelSecrets.existingSecret — the broad secret: MODEL_*_API_KEY per enabled
#      role, optionally MODEL_*_URL / S3_* / REDIS_PASSWORD (one object, everything)
#   2. models.embedder.url — reachable endpoint (startup ABORTS if unreachable)
#      unless the Secret carries MODEL_EMBEDDER_URL
#   3. security.existingSecret — RAG_API_KEY + MEDIA_TOKEN_SECRET …
#   4. ezua.virtualService.endpoint — RENDER FAILS without it …
```

The one-startup-section rule (title ×1, `### REQUIRED` ×1, banner pairs balanced)
is in `SKILL.md`.

## Secret ladder — the full wiring rules

- **Precedence ladder** (per key): user Secret > values seed > sticky stored value.
  Implement via wiring order — user Secret LAST in `envFrom` and LAST in the
  `CONFIG_DIR` chain; never copy Secret material into rendered manifests.
- **Hard-wire** `existingSecret` references (missing Secret = CreateContainerError,
  loud) rather than soft-fallback. A values fallback is not a substitute for a
  missing Secret.
- **The broadest-secret pattern**: one Secret can carry every deployment credential
  — model API keys + endpoint overrides + S3 + Redis (+ optionally the REST key /
  media token / MCP keys). Document the build-from-template + `kubectl apply` +
  blank-the-seeds flow in DEPLOYMENT.md, with the **`kubectl apply` does NOT
  envsubst** caveat (bake real domains into URL literals; keep `${DOMAIN_NAME}`
  forms in values as the documented fallback).
- Chart-managed sticky Secrets (`<deployment.name>-model-keys`) are load-bearing
  plumbing even when fully shadowed — never delete the object; blank shadowed
  values instead.
- Site secret manifests: `helm/local/secrets.template.yaml` (placeholders) →
  `secrets.<site>.yaml` (real material, gitignored, mode 0600, generated
  programmatically with a byte-identical round-trip — NEVER hand-copy long tokens).

## Incident gotchas (each bit a real incident)

- `kubectl apply` does NOT envsubst — `${DOMAIN_NAME}` in a Secret literal deploys
  literally; PCAI's values-editor pipeline is the only envsubst path.
- CronJob bucket names go RAW to boto3 (`upload_file(bucket=…)`): bare name only,
  and the bucket must pre-exist (MinIO does not auto-create). Never point a backup
  bucket at a watched-sources prefix — weekly tarballs re-ingest as documents.
- `ssoGate`-style dead config: a values key indented one level too deep silently
  configures nothing. After restructuring, diff the RENDER, not just the YAML.
- Old `sh.helm.release.v1.*` Secrets embed the user-supplied values OF THAT DEPLOY —
  they keep pre-migration key material alive at rest. Prune history
  (`helm upgrade --history-max 3` or delete old revisions) after secret migrations.
- A shared ConfigMap feeding multiple containers means some values groups cannot be
  split by consumer without template churn — annotate the consumer in a comment
  instead of restructuring values.
- **Stale posture comments**: a comment asserting a deployment posture ("gateway
  applies SSO centrally, oidc off") can be disproved by the live cluster while the
  YAML stays untouched. Before keeping/porting such a comment — especially into an
  example claiming to be "derived from" a site file — check the live objects; if
  stale, replace with the active config + a one-liner, not a shorter essay.
- **Dead roster / dead config in tracked files**: a purge applied only to the
  gitignored `values.g2.yaml` left a retired model name in tracked
  `helm/values.yaml` comments and `helm/values-examples/values.g2.yaml`; tracked
  files are the shareable, hardlinked, re-imported ones. Purge all three and grep
  the tracked files.
- **Restructuring comments is where verifiers go blind** (2026-10 incident):
  key-value parity and byte-identical renders BOTH stay green while comments are
  duplicated or misfiled. When moving blocks: (a) a block's span must end at the
  next block's ATTACHED-COMMENT start, never the next key line — otherwise attached
  comment groups land in two spans and get duplicated; (b) the first key's comment
  walk-up will swallow the whole file header if they are contiguous — treat
  everything before the first key as the header; (c) after any structural pass,
  diff the COMMENT structure (per-key attached groups vs `git show HEAD:<file>`,
  duplicate-group scan, banner placement) — not just the values.
