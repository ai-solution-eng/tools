# values-examples — paste-ready values documents (secret-free)

Complete, sanitized values documents for this chart: full copies of `helm/values.yaml`
with the site decisions filled in — **not** overlay snippets, because on PCAI the values
pasted into the *Helm Values* editor **replace** the chart's `values.yaml` entirely.

Nothing here is a credential. The only secret is the `<S3_SECRET_KEY>` filler; real
per-site values live in [`helm/local/`](../local/README.md) (gitignored, excluded from
packaged charts).

Every example is rendered as a paste document by `tests/test_chart_render.py::test_every_values_example_renders_as_a_paste_document` — that test exists because a hand-written document can omit a key the chart always carries, and the failure is a Go nil pointer rather than a sentence. It caught exactly that in `mcp.extraAllowedHosts` while `values.oidc-identity.yaml` was being written.

Both files carry the 0.2.0 blocks: **`filerGate`** (enabled, admin-key mode),
**`s3.identities` / `s3.iam`** (present but empty / disabled) and **`mcp`** (present but
`enabled: false` — see [Why `mcp.enabled: false`](#why-mcpenabled-false) below).

## Files

| File | Target |
|---|---|
| `values.hosted-trial-ingest.yaml` | Hosted trial, **ingest window**: public S3 host open, gateway HPA armed, 3 × 250Gi with `001` replication (750Gi raw, ~375Gi usable). Filer gate on, MCP off. |
| `values.hosted-trial-locked.yaml` | The same deployment after ingest: identical except `ezua.s3VirtualService.enabled: false`. Filer gate on, MCP off. |
| `values.oidc-identity.yaml` | **OIDC + identity policy.** The locked profile with `filerGate.auth.mode: oidc`, `ezua.authorizationPolicy.enabled: false`, the MCP server on, and an `identityPolicy` that scopes a person to their team's bucket. Needs three things created before the upgrade — the registered callback, `seaweedfs-filer-gate-oidc`, and `seaweedfs-mcp-group-keys`; the file's header lists them. |

| 0.2.0 block | In both profiles | Why |
|---|---|---|
| `filerGate` | `enabled: true`, `auth.mode: key`, chart-generated admin key | the filer UI has no user model; the gate is its only authentication. The trial's external UI exposure is the gate, not the platform SSO |
| `s3.identities` | `[]` | the trial runs on one identity; add entries per consumer when the customer needs scoped keys |
| `s3.iam` | `enabled: false`, no Secret | STS needs a site-specific IAM document and a Keycloak client; the trial uses static keys |
| `mcp` | `enabled: false`, everything else at chart defaults | needs a discrete-keys Secret this profile does not create ([below](#why-mcpenabled-false)) |

**The two files are byte-identical except one line.** That is a rule, not a coincidence:
the flip must be a single values edit so it cannot carry an accidental revert of
`s3.auth.secretKey` or `volume.persistence.size` with it. It is still true after the 0.2.0
blocks were added to both files — the one line is `enabled: true` / `enabled: false` under
`ezua.s3VirtualService`. Verify before applying:

```bash
diff helm/values-examples/values.hosted-trial-ingest.yaml \
     helm/values-examples/values.hosted-trial-locked.yaml   # one changed line, no more
```

## Before you install (a new cluster)

Six checks, ordered so the cheapest failure surfaces first. Every one of them has
bitten a deployment of this chart at least once — the sixth is new in 0.2.0 and has
not been run yet.

```bash
# 1. Will the pods be able to write their claims as uid 1000? (securityContext is on)
kubectl get csidriver -o custom-columns=NAME:.metadata.name,FSGROUP:.spec.fsGroupPolicy
#    File / ReadWriteOnceWithFSType -> works for these RWO filesystem claims.
#    None -> set securityContext.enabled=false in the values, or the pods will never be Ready.

# 2. Does the storage class in the values exist here?
kubectl get storageclass | grep -i vast
#    No gl4f-filesystem? Change storageClass: to a class that exists.

# 3. Is there room for the claims? (3 x 250Gi = 750Gi raw, ~375Gi usable with 001)
kubectl get resourcequota -A | grep -i -e storage -e requests.storage

# 4. Does the HPA have metrics to read? (autoscaling is on, 2 -> 4)
kubectl top pods -A | head -1     # empty or error = no metrics-server; the HPA parks at 2

# 5. Does the identity Secret exist? The profiles point at it, they do not create it.
kubectl get secret seaweedfs-s3-identity -n <ns>

# 6. Does the filer gate image exist? Both profiles leave the gate ENABLED, so without it
#    the UI route has no backend (the pod sits in ImagePullBackOff).
docker manifest inspect ghcr.io/ai-solution-eng/seaweedfs-filer-gate:v<chart-version>
#    Published per chart version by ./automation.sh (helm/PORTING.md section 7). If the
#    tag is not in your registry, set filerGate.enabled: false and accept the
#    unauthenticated UI route, or build and mirror the image first.
```

Two DNS names are needed as well: `seaweedfs.<domain>` (filer UI, behind SSO) and
`seaweedfs-s3.<domain>` (S3 API, not behind SSO). If only one can exist, set
`ezua.s3VirtualService.enabled: false` and use the in-cluster endpoint instead.

## Using them on PCAI

1. Import the packaged chart once.
2. Open the release's **Helm Values** editor and paste the whole file.
3. Replace the `# SITE:` lines — at minimum `storageClass` and `s3.auth.secretKey`.
4. Apply. PCAI substitutes `${DOMAIN_NAME}` before rendering.

Render-check without installing:

```bash
helm template seaweedfs helm -f helm/values-examples/values.hosted-trial-ingest.yaml
helm template seaweedfs helm -f helm/values-examples/values.hosted-trial-locked.yaml
```

## Why `mcp.enabled: false`

The MCP server needs the S3 credentials as two **discrete** keys (`accessKey`, `secretKey`),
because a JSON blob cannot be referenced by `secretKeyRef`. Both profiles set
`s3.existingConfigSecret` and create that Secret out of band, so the chart does not own it and
cannot publish the discrete keys. The render enforces the consequence: `mcp.enabled: true`
with `s3.existingConfigSecret` set requires `mcp.s3.existingSecret`.

To turn it on for a trial:

```bash
kubectl create secret generic seaweedfs-mcp-s3 -n <ns> \
  --from-literal=accessKey=seaweedfs \
  --from-literal=secretKey="$(kubectl get secret seaweedfs-s3-identity -n <ns> \
      -o jsonpath='{.data.seaweedfs_s3_config}' | base64 -d \
      | jq -r '.identities[0].credentials[0].secretKey')"
```

then set `mcp.enabled: true` and `mcp.s3.existingSecret: seaweedfs-mcp-s3` in **both** files
(they must stay one line apart). The MCP image is published per chart version by `./automation.sh` — [../PORTING.md](../PORTING.md)
§ 7.

## Placeholder convention

Everything you must replace is in angle brackets and named for its role —
`<S3_SECRET_KEY>`. The one exception is `${DOMAIN_NAME}`, which PCAI substitutes; leave
it verbatim.

## What these are not

`helm/local/values.g2.yaml` is the SE G2 **lab** deployment (3 × 1Ti since 2026-12-18,
expanded in place from 100Gi; `001`, one S3 replica). It is gitignored and never
packaged, and it is not a profile to copy.
