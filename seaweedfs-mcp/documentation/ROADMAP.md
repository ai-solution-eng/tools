# Roadmap — candidate work, in the order it would pay off

What this package deliberately does not do yet, why it matters, and what each item would take. Nothing here is committed work; it is the queue, ranked by risk removed per unit of effort.

---

## 1. Backup and restore

**The gap:** nothing snapshots the volume or filer PVCs, and the filer claim is a single point of total loss — losing it makes every needle unaddressable even though the bytes are intact. [OPERATIONS.md § 6](OPERATIONS.md#6-backup-and-restore) documents what to snapshot today and admits it is manual.

**What it takes:** a CronJob that either (a) drives `VolumeSnapshot` objects against the filer and volume claims from the same instant, or (b) runs an S3-to-S3 sync to a second target. Option (a) is the only one that is consistent by construction; option (b) is the only one that works without CSI snapshot support. Either way the restore runbook is the deliverable that matters, and it needs to be rehearsed once against a scratch namespace before anyone believes it.

**Why first:** every other item on this list is a feature. This one is the difference between an incident and a loss.

## 2. A filer that can survive its own PVC

**The gap:** the filer runs with embedded LevelDB at one replica. The metadata store is the namespace; there is no second copy and no way to run two filers against it.

**What it takes:** point the filer at an external store (`WEED_*_ENABLED` / `filer.toml` for Postgres, Redis, etcd or TiKV — upstream supports all of them), add the connection values and a Secret, then raise `filer.replicas` above 1. The chart currently hardcodes the LevelDB path via `WEED_LEVELDB2_ENABLED=true` and has no values surface for a store backend.

**Why second:** it removes the largest single-object risk in the release and is the prerequisite for any HA story.

## 3. Master quorum

**The gap:** one master. It holds no irreplaceable data (volume servers re-register), so its loss is a write pause rather than data loss — but a pause is still an outage.

**What it takes:** `master.replicas: 3` already renders a correct `-peers` list automatically, so the chart side is done. What is missing is the operational proof: raft election on a real 3-master set, a documented quorum-loss behaviour, and a PDB so a drain cannot take two masters at once (see § 6).

## 4. Metrics that are actually scrapeable — **shipped, gateway included**

**Shipped:** `metrics.enabled` publishes `-metricsPort` (9327) on the master, volume, filer **and S3 gateway** Services. The gateway was the last component without a listener; 4.55's `weed s3` gained `-metricsPort` and `s3.metricsPort` passes it. `metrics.serviceMonitor.enabled` renders a ServiceMonitor, gated because it needs the Prometheus Operator CRDs.

**Still missing:** a dashboard (volume fill, write errors, filer latency, gateway request rate) and alert rules. The exporter exists; the thing that makes it useful does not. The two chart-side services (gate, MCP) expose no metrics at all — only probe routes — which is acceptable for stateless proxies but worth knowing before you go looking for them.

## 5. Real identity: STS and per-bucket access — **policy UX shipped**, cluster proof missing

**Shipped:** `s3.identities[]` renders extra static identities beside the generated admin one, one consumer per entry, scoped per bucket with action strings (`Read:<bucket>`, `Write:<bucket>`, `List:<bucket>`, `Tagging:<bucket>`). `s3.iam.enabled` + `s3.iam.existingSecret` mounts an IAM document and starts the gateway with `-iam.config=`, which enables STS `AssumeRoleWithWebIdentity` (Keycloak token → temporary, role-scoped S3 credentials). The static admin identity remains the break-glass path. [AUTH.md](AUTH.md) is the model; `tests/oidc/verify_sts.py` is the end-to-end check.

**Also shipped — group-scoped access for the two chart-side surfaces.** `identityPolicy.*` renders one group → bucket/prefix document, mounted read-only into both the filer gate and the MCP server: the gate enforces it per browser path (landing redirect, a gate-rendered `/buckets` page, every extracted target checked, every method outside `GET`/`HEAD`/`OPTIONS` refused for a `readonly` group) and the MCP server enforces it per tool call, with `mcp.groupKeys.existingSecret` mapping a team key to its group. That closes both gaps this entry used to carry: **(a) the per-bucket policy UX** — a team's reach is now a values entry (`identityPolicy.groups`) rather than a hand-written IAM document, and the browser, which previously had no per-bucket notion at all, is scoped by the same rules; **(b) the folder ACL in the UI** — the gate admits a *prefix*, not just a person, so a team granted `shared/team-a*` cannot browse outside it. Model: [IDENTITY.md](IDENTITY.md); enforcement: `gate/src/filer_gate/access.py` and `mcp/src/seaweedfs_mcp/s3store.py`; the document is `identityPolicy` in [CONFIGURATION.md](CONFIGURATION.md) § 1.

**Remaining:** (a) **verification** — neither the STS work nor the identity-policy layer has been run against a cluster yet; the evidence is local suites and render tests only, and every relevant row in [VERIFICATION.md](VERIFICATION.md) § 12 is still *not yet run*; (b) **role isolation** — 4.55's only certifiable web-identity trust principal is `Federated: "*"` and `roleMapping` does not gate which role ARN a caller may request, so the shipped example's roles are reachable by any accepted token until a claim-based trust condition is found and the negative test passes; (c) **no policy editor and no per-object ACL** — the document is a values block an operator edits, grants stop at bucket/prefix granularity, and there is no UI or API to change them at runtime; (d) **the S3 API is still outside it** — SigV4 clients are scoped by `s3.identities[]`/`s3.iam`, not by the identity policy, which governs only the browser and the agent.

**Why it is not higher:** the identity policy is a tenancy and UX boundary for the browser and the agent, not a data boundary — `filer-client:8888` is still unauthenticated inside the cluster, so one deployment per tenant remains the honest answer where the cluster network itself is not trusted. The config surface and the enforcement exist now; the cluster proof is what is missing.

## 6. Disruption and placement controls — **PDBs shipped**, spread still missing

**Shipped:** `podDisruptionBudget.volume` and `.s3` are on by default with `maxUnavailable: 1`, so a node drain takes one volume server at a time and cannot make `001` placement unsatisfiable. Master and filer are deliberately excluded — a PDB on a single replica blocks every drain.

**Still missing:** `topologySpreadConstraints` across nodes, and values for `volume.dataCenter` / `volume.rack` so `010` becomes meaningful on a multi-rack cluster.

## 7. Supply-chain and packaging hygiene

**Shipped:** `automation.sh` is the build/push/package step this item asked for — it bumps the chart version and the two chart-side image tags together (`Chart.yaml` + `values.yaml` + both profiles + any `helm/local` file), builds and pushes both images, packages the artifact, and runs the suite including the check that the tarball matches the tree. The `.helmignore` added in 0.1.7 keeps site values out of a packaged chart, and the render tests (`tests/test_chart_render.py`) pin the expected object set and counts.

**The gap that remains:** `image.tag` still floats on a mutable tag — there is no `image.digest` pinning for the upstream image, and `Chart.yaml` `appVersion` is still maintained by hand against it. Nothing runs `automation.sh` in CI either: it is a local release step, so a release still depends on someone remembering to run it.

**What it takes:** `image.digest` support, `appVersion` derived from `image.tag` (or a check that they agree), and CI wiring for `automation.sh --dry-run` plus the render tests.

## 8. Values schema and defaults

**Shipped:** `helm/values.schema.json` exists and enforces that the top-level blocks are present (`ezua`, `filer`, `filerGate`, `identityPolicy`, `master`, `mcp`, `s3`, `volume`). It runs **before** any template, which is the only way to fail a stale pasted values document with a sentence instead of a nil-pointer — Helm keeps rendering after a template-level `fail`, so a template guard cannot do this job.

**The gap that remains:** `resources: {}` for every component means a deployment with no requests or limits unless the site sets them, and the schema has no `properties` constraints, so a typo in a key is still silently ignored by Helm.

**What it takes:** `additionalProperties: false` with real property definitions for the component blocks, plus defensible default requests/limits derived from the G2 site file (master 100m/256Mi, volume 200m/512Mi, filer 200m/512Mi, s3 100m/256Mi).

## 9. Erasure coding

**The gap:** replication `001` doubles the bytes. SeaweedFS also supports erasure-coded volumes, which trade CPU for capacity and survive more failures per byte stored.

**What it takes:** EC volume creation (`ec.encode` in `weed shell`), a documented capacity model, and an honest statement about the read-path cost. Worth a decision document before any code — EC is not a values toggle.

## 10. An upgrade path to the upstream chart

**The gap:** this chart is scaffolded, not ported ([../helm/PORTING.md](../helm/PORTING.md) explains why). Anyone who later wants upstream's feature set faces a values migration with no map.

**What it takes:** a mapping table from this chart's values to upstream's, plus a note on what upstream provides that this one does not (EC, cloud tiers, filer sync, `weed mount`).

## Deliberately not planned

- **`weed mount` (POSIX filesystem in a pod).** It needs FUSE and privileged access; the platform answer is a CSI driver, not a sidecar in this chart.
- **A custom bucket browser (removed from this list in 0.2.0 — the need is covered).** The original entry said a bespoke browser meant forking the `go:embed`ed UI. Two things replaced it: the **filer gate** authenticates the existing browser instead of replacing it, and the **MCP server** gives an agent the browse/list/read path over S3 with presigned URLs for the bytes ([MCP.md](MCP.md)). What is still deliberately not built is a *new* browser surface — a custom uploader should use the filer HTTP contract (`POST /dir/` multipart with field `file`, `PUT /dir/name`, and `POST /dir/newdir/` with an empty body and no `Content-Type` to mkdir — there is no `?op=mkdir`), or the MCP tools.
- **Kafka/Hadoop/Cassandra integrations.** Upstream supports them; they are separate products, not this chart's scope.
- **Terminating TLS inside the gateway.** TLS ends at the Istio gateway; the backend is plain HTTP by design and stays that way.

## Suggested order

1. Backup + restore runbook (§ 1) — the only item that prevents a loss.
2. Verify what shipped (§ 5, and [VERIFICATION.md](VERIFICATION.md) § 12) — the gate, MCP, STS **and the identity-policy layer** are config-complete but unproven on a cluster; the images have to exist and the checks have to be run before any of it can be called done.
3. PDBs and topology spread (§ 6) — cheap, and it stops a drain from becoming an outage.
4. External filer store + master quorum (§ 2, § 3) — the HA story, in that order.
5. Everything else as demand appears.
