# Upgrading in place — what happens to the data on the PVCs

Short answer: **an in-place `helm upgrade` reuses the existing PVCs.** There is no data migration, no re-provisioning, and the upgrade itself does not resize anything. The volume servers keep their needles, the filer keeps its LevelDB namespace on `/data`, and the buckets stay addressable. (Claim sizes *can* be expanded in place — see [OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling); that is a separate `kubectl patch pvc` step, not a Helm value change.)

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

**Do not change a `*.persistence.size` value and run `helm upgrade` without preparing the StatefulSet.** `volumeClaimTemplates` are immutable, so the API server rejects the StatefulSet update outright when `volume.persistence.size`, `filer.persistence.size` or `master.persistence.size` differs from what is installed:

```
StatefulSet.apps "seaweedfs-volume" is invalid: spec: Forbidden: updates to statefulset spec for fields other than 'replicas', 'ordinals', 'template', 'updateStrategy', 'revisionHistoryLimit', 'persistentVolumeClaimRetentionPolicy' and 'minReadySeconds' are forbidden
```

The **claims** are not immutable. On `gl4f-filesystem` (`allowVolumeExpansion: true`; VAST NFS4 via `csi.vastdata.com`), a bound PVC expands **online**: `kubectl patch pvc` raises the VAST quota in place, the same PV keeps the data, the pod does not restart, and the event chain is `ExternalExpanding → Resizing → VolumeResizeSuccessful`. Verified on this cluster:

- `mlops-workspace` 10Gi → 20Gi (2026-11-16) — the pod stayed Running throughout.
- `logbook/storage-logbook-0` 100Gi → 250Gi (2026-12-01) — same PV, StatefulSet template left at 100Gi.
- `seaweedfs` volume claims 100Gi → 1Ti (2026-12-18) — `df -h /data` at `1.0T` with used unchanged (~5.4G/server), no pod restarts, master `Max` recomputed `303 → 3114` on the next heartbeats.

So there are two supported paths, and they compose:

1. **Expand the claims in place and leave the values alone.** `kubectl patch pvc` each claim; the claims are independent objects and the StatefulSet controller never shrinks them. A later upgrade with the old `*.persistence.size` value still succeeds. The cost is drift: a later scale-up or reinstall from those values would create the old size.
2. **Align the values and the template.** Set the new `*.persistence.size` in the values, then — *before* the upgrade — delete the affected StatefulSet(s) with `--cascade=orphan`:

   ```fish
   k -n seaweedfs delete statefulset seaweedfs-volume --cascade=orphan
   ```

   Pods and PVCs stay: the claims have no ownerReferences and the StatefulSets' PVC retention policy is `Retain/Retain`, so deleting the StatefulSet does not delete them — the PVs themselves are `persistentVolumeReclaimPolicy: Delete`, so never delete a claim. The upgrade recreates the StatefulSet with the new `volumeClaimTemplates` and adopts the existing pods and claims by name. With the pod template unchanged (same chart and image, only the size value changed) the pods are adopted without a restart; a chart-version bump changes the `helm.sh/chart` label and rolls them one at a time as usual. If you are also raising `volume.replicas`, expand the existing claims in place first and then apply both changes in this one update — a new replica added under the old template is created at the old size. Delete only the StatefulSet whose size actually changed, and do not leave the gap long — the pods keep serving, but nothing restarts them until the StatefulSet is back.

**Current G2 state (2026-12-18):** the three volume claims are 1Ti, `helm/local/values.g2.yaml` carries `volume.persistence.size: 1Ti`, and after a values-only apply on chart 0.3.1 the live `seaweedfs-volume` StatefulSet also carries a 1Ti template — it was recreated via `--cascade=orphan` and adopted its three pods without a restart. A further deploy that keeps 1Ti therefore needs **no** orphan-delete: the 0.3.1 → 0.4.0 chart upgrade patches the (unchanged) template and rolls the pods. Orphan-delete only when a `*.persistence.size` value actually changes. The filer and master claims were left at 10Gi and 5Gi, so their StatefulSets are not affected.

Full procedure, verification and capacity arithmetic: [OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling). Evidence: [VERIFICATION.md § 11](VERIFICATION.md#11-verify-after-a-change).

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
5. **Only if a `*.persistence.size` value changed since the installed release, orphan-delete the affected StatefulSet(s) first** — `kubectl -n <ns> delete statefulset <name> --cascade=orphan`. Pods and PVCs stay; the upgrade recreates the StatefulSet with the new template. On G2 this was done on 2026-12-18: the claims were expanded in place, `seaweedfs-volume` was orphan-deleted, and a values-only apply on chart 0.3.1 recreated it with the 1Ti template. The current `volume.persistence.size: 1Ti` therefore matches the installed template, so the next chart upgrade needs **no** orphan-delete. See *The one rule that will bite you* above.

### The next G2 chart upgrade (0.3.1 → 0.4.0, 1Ti volume claims)

The live release is chart `0.3.1`; the tree is `0.4.0`. The claims are 1Ti, `helm/local/values.g2.yaml` carries `volume.persistence.size: 1Ti`, and the live `seaweedfs-volume` StatefulSet already has the 1Ti template (aligned by the 2026-12-18 values-only apply, pods adopted without a restart). The 0.4.0 upgrade therefore leaves `volumeClaimTemplates` unchanged and needs **no** orphan-delete:

```fish
k -n seaweedfs get sts
# expect: filer, master, volume; the volume template is already 1Ti; all Ready

k -n seaweedfs get sts seaweedfs-volume -o jsonpath='{.spec.volumeClaimTemplates[0].spec.resources.requests.storage}{"\n"}'
# expect: 1Ti (if this says 100Gi, stop and use the orphan-delete in the rule above first)

k -n seaweedfs get pvc
# expect: volume-0/1/2 Bound 1Ti on the same PVs; filer 10Gi; master 5Gi

helm history seaweedfs -n seaweedfs | tail -3     # note the current revision (rollback target)

# deploy chart 0.4.0 with helm/local/values.g2.yaml
# (helm upgrade --install ... -f <rendered values>  /  PCAI app/chart upgrade)

k -n seaweedfs rollout status statefulset/seaweedfs-volume
k -n seaweedfs rollout status statefulset/seaweedfs-filer
k -n seaweedfs rollout status statefulset/seaweedfs-master
k -n seaweedfs get sts
# expect chart=seaweedfs-0.4.0 on all three; the volume template is still 1Ti
k -n seaweedfs get pvc
# expect same PVs, 3x 1Ti; filer 10Gi; master 5Gi
k -n seaweedfs get pods -o wide
# expect 9/9 Running; data pods rolled one at a time (RESTARTS shows the rollout)
```

Because 0.4.0 changes the `helm.sh/chart` label, the data pods roll one at a time (volume 0→1→2, filer, master; brief filer/master blip) — do it in a quiet window; with `001` the surviving copy serves reads, and writes to volumes that expected the restarting server can fail transiently. `seaweedfs-filer` and `seaweedfs-master` keep their 10Gi/5Gi templates. A later change to a `*.persistence.size` value *does* need the orphan-delete from the rule above — run the `kubectl diff` preview (step 4) before deleting anything.

**What happened on 2026-12-18 (for the record):** the three claims were expanded in place; the first PCAI apply then failed with `cannot patch "seaweedfs-volume" ... updates to statefulset spec ... are forbidden` because the StatefulSet still existed, and `--atomic` rolled the release back (nothing was lost). After `k -n seaweedfs delete statefulset seaweedfs-volume --cascade=orphan`, the retry recreated `seaweedfs-volume` at 1Ti and adopted the existing pods without a restart. Helm creates a missing StatefulSet but patches an existing one — which is why the orphan-delete turns the immutable-field rejection into a clean recreate.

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

- a **PVC resize** (`kubectl patch pvc`; claims only grow — rollback does not shrink them),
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
