# Upgrading in place — what happens to the data on the PVCs

Short answer: **an in-place `helm upgrade` reuses the existing PVCs.** There is no data migration, no re-provisioning and no resize. The volume servers keep their needles, the filer keeps its LevelDB namespace on `/data`, and the buckets stay addressable.

What *does* happen is that every pod rolls, because the chart-version label lives on the pod template. That is a restart, not a data event — but it is a real interruption, so it is worth knowing exactly what restarts and what to check afterwards.

## What 0.1.7 → 0.2.0 actually changes

Measured by rendering both charts and diffing the objects (`helm template` on the packaged 0.1.7 tarball vs the 0.2.0 tree):

| Object | 0.1.7 | 0.2.0 | Effect on upgrade |
|---|---|---|---|
| master / volume / filer StatefulSets | present | present | **pod spec byte-identical, `volumeClaimTemplates` identical** — only the `helm.sh/chart` label differs |
| s3 Deployment | present | present | new args (`-metricsPort`, `-iam.config` when enabled) → rolls |
| filer-gate Deployment/Service/Secret | — | **added** | created; the UI route moves to it |
| mcp Deployment/Service/Secret | — | **added** | created (set `mcp.enabled: false` to skip) |
| objects total | 15 | 21 | 6 added, none removed |

So the three data-holding StatefulSets change in exactly one way: the `helm.sh/chart` pod label. Kubernetes treats that as a new pod template and rolls them — `OrderedReady`, one pod at a time, waiting for each to become Ready. Their PVCs are re-attached by name (`<claim>-<statefulset>-<ordinal>`), so the data is where it was.

## The one rule that will bite you

**Never change a PVC size on an upgrade.** `volumeClaimTemplates` are immutable, so `helm upgrade` is rejected outright by the API server if `volume.persistence.size`, `filer.persistence.size` or `master.persistence.size` differs from what is installed. This chart's own trial profiles say the same thing: a fresh install is the only chance to size the claims.

If you genuinely need more space later, expand the PVCs out of band (`kubectl patch pvc`, if the storage class has `allowVolumeExpansion`) and only then align the values.

## Secrets: what you need before you start

**None, for the default g2 posture.** The chart creates the one Secret it needs; the only Secret it expects to already exist is the S3 identity you created for 0.1.7.

| Secret | Who creates it | Needed when |
|---|---|---|
| `seaweedfs-s3-identity` (`s3.existingConfigSecret`) | **you**, already done for 0.1.7 | always in this profile — unchanged by 0.2.0 |
| `seaweedfs-filer-gate` (`admin-key`) | **the chart** (`lookup()`-stable across upgrades) | `filerGate.enabled` with `auth.existingSecret: ""` |
| OIDC client secret | you | only if you switch `filerGate.auth.mode: oidc` |
| `iam.json` | you | only if you set `s3.iam.enabled: true` |
| MCP bearer key + discrete S3 keys | chart (key) / you (S3 pair) | only if you set `mcp.enabled: true` (off in this profile) |
| `imagePullSecrets` | nobody | the GHCR packages are public — anonymous pulls |

Read the generated admin key once the release is up:

```bash
kubectl -n <ns> get secret seaweedfs-filer-gate \
  -o jsonpath='{.data.admin-key}' | base64 -d; echo
```

With `ezua.authorizationPolicy.enabled: true` **and** `filerGate.auth.mode: key` (the g2 posture) the browser sees SSO first, then asks for that key. On chart 0.2.0 that is the browser's native basic-auth dialog (any username, the key as the password); from **0.2.1** it is the gate's own `/__gate/login` page, which sets a signed session cookie (not the key) so the key is entered once (`filerGate.auth.sessionMaxAgeSeconds`, default 12 h). One prompt instead of two is a values change: either `authorizationPolicy.enabled: false` (key only) or `auth.mode: oidc` (SSO, needs the Keycloak client — the admin key stays available as break-glass on the same sign-in page).

## What to do before the upgrade

1. **Push the two images first, and set the registry.** The gate and MCP images are chart-side, not upstream:
   ```
   REGISTRY=<mirror> ./automation.sh <version>      # builds, pushes, packages, tests
   ```
   The chart defaults to `ghcr.io/ai-solution-eng/seaweedfs-filer-gate:v<chart-version>`, so the image must actually be pushed there first (that is what `automation.sh` does). An air-gapped unit overrides `REGISTRY`. If the image is missing, the gate pod sits in `ImagePullBackOff` and the **UI host is down** (S3 data access is unaffected); the release NOTES print a warning when the registry is empty. To recover without a working image, set `filerGate.enabled: false` and the UI route goes back to the filer. The GHCR packages are public, so pulls are anonymous; `imagePullSecrets` is only needed if you mirror to a registry that authenticates.
2. **Re-paste the whole values file.** On PCAI the pasted values REPLACE `values.yaml`, so a profile written before 0.2.0 is missing `filerGate`, `mcp`, `s3.identities` and `s3.iam`. `helm/values.schema.json` now fails that render and names the missing block — but the fix is to re-paste the current profile, not to add keys by hand.
3. **Pause ingest.** The volume servers roll one at a time and `001` keeps serving, but a bulk ingest during a rolling restart is a needless risk. The hosted-trial profiles already lock the S3 host after ingest.
4. **Preview the diff** if you can:
   ```
   helm template seaweedfs seaweedfs-<version>.tar.gz -f <site-values> > /tmp/new.yaml
   kubectl diff -f /tmp/new.yaml      # or: helm diff upgrade (if the plugin is installed)
   ```

## What restarts, and what it costs

| Component | Restarts? | Blast radius |
|---|---|---|
| volume (3 replicas) | yes, one at a time | none expected with `001`: the other copy serves. Watch for a volume server that does not come back Ready — the rollout stops there and waits. |
| filer (1 replica) | yes | the filer is the namespace: **S3 and the UI return errors for the length of the restart** (seconds). LevelDB closes and reopens on the same PVC. |
| master (1 replica) | yes | a short write pause; it holds no irreplaceable data (volume servers re-register). |
| s3 gateway (2 replicas) | yes | rolling; no data. |
| filer-gate, mcp | new pods | none until they are Ready; the UI route only works once the gate is up. |

## What is preserved

- **All PVCs**, including the filer's LevelDB directory on `/data` — the namespace is the only irreplaceable object in this deployment.
- **Every needle/volume**, unchanged and still registered with the master after it restarts.
- **The S3 identity Secret.** When `s3.existingConfigSecret` is set (as in the G2 lab profile) the chart does not touch it. When the chart owns the Secret, `s3-secret.yaml` now uses `lookup()` and reuses the key already in the cluster (including a 0.1.x Secret that carried it only inside the JSON), so clients do not break.
- **Bucket contents and keys** — no bucket is recreated by an upgrade.

## Rollback

`helm rollback <release>` restores the previous templates. PVCs are untouched by a rollback, and the gate/MCP objects disappear with the release. Two things a rollback cannot undo:

- a **PVC resize** you applied out of band (claims only grow),
- a **Secret you deleted** — recreate it from your copy before rolling back.

## After the upgrade

1. `kubectl get pods -n <ns>` — expect master/volume/filer/s3 Ready, plus filer-gate (and mcp if enabled).
2. Read the generated admin key (see the release NOTES) and open the UI host: a login page (0.2.1+) or a `401`/basic-auth dialog (0.2.0) means the gate is in front, which is the point.
3. Prove the data survived, cheaply:
   ```
   aws --endpoint-url https://seaweedfs-s3.<domain> s3 ls          # buckets are still there
   kubectl exec -n <ns> seaweedfs-filer-0 -- ls -la /data          # the LevelDB dir is on the PVC
   ```
4. Run the not-yet-run rows of [VERIFICATION.md](VERIFICATION.md) § 12.
