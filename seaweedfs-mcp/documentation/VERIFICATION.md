# SeaweedFS on HPE Private Cloud AI — Verification

Chart `seaweedfs` v0.4.0 (tree; live on SE G2: chart 0.3.1) · Image `chrislusf/seaweedfs:4.55` · Namespace `seaweedfs` · Site SE G2

How to prove this deployment works, layer by layer, in the order that isolates a failure fastest. Each step is a command plus the output that means "this layer is fine"; the ladder was run against the live deployment on 2026-11-24 (§ 10). A release that installed without error is not evidence that the stack works. Assumes a `kubectl` context on the cluster, namespace `seaweedfs`, release `seaweedfs` ([DEPLOYMENT.md](DEPLOYMENT.md) § 2), and the package root for the render check; steps 6 and 7 also need a copy of the AIE Root CA ([CLIENTS.md](CLIENTS.md) § 4).

## 1. Render check — the chart produces what you expect

Two read-only commands, safe before an upgrade. The `icon` line is an INFO, not a failure:

```bash
helm lint helm
# ==> Linting helm
# [INFO] Chart.yaml: icon is recommended
# 1 chart(s) linted, 0 chart(s) failed

helm template seaweedfs helm -n seaweedfs | grep -c '^kind:'
# 21
```

The 21 objects, by name:

| Kind | Name |
|---|---|
| Secret | `seaweedfs-s3-config`, `seaweedfs-filer-gate`, `seaweedfs-mcp` |
| Service | `seaweedfs-master`, `seaweedfs-volume`, `seaweedfs-filer`, `seaweedfs-filer-client`, `seaweedfs-s3`, `seaweedfs-filer-gate`, `seaweedfs-mcp` |
| StatefulSet | `seaweedfs-master`, `seaweedfs-volume`, `seaweedfs-filer` |
| Deployment | `seaweedfs-s3`, `seaweedfs-filer-gate`, `seaweedfs-mcp` |
| VirtualService | `seaweedfs-filer`, `seaweedfs-s3` |
| AuthorizationPolicy | `seaweedfs-auth-policy` — in `istio-system`, not the release namespace |
| PodDisruptionBudget | `seaweedfs-volume`, `seaweedfs-s3` |

The two new Deployments and their Secrets are chart-side services ([AUTH.md](AUTH.md), [MCP.md](MCP.md)); their images have not been built or pushed yet, so a real install renders 21 objects and then waits on `ImagePullBackOff` until the images exist.

**A count other than 21 is a values difference, not a broken chart:** `s3.existingConfigSecret` suppresses the Secret (−1) and, while `mcp.enabled`, requires `mcp.s3.existingSecret`; `filerGate.enabled=false` removes the gate Secret, Service and Deployment (−3); `mcp.enabled=false` removes the MCP Secret, Service and Deployment (−3); `mcp.virtualService.enabled=true` adds the MCP VirtualService (+1); `ezua.s3VirtualService.allowList.enabled=true` adds the DENY policy (+1); `s3.autoscaling.enabled=true` adds the HPA (+1); `metrics.serviceMonitor.enabled=true` adds the ServiceMonitor (+1); `networkPolicy.enabled=true` adds three policies (+3, +4 with allowlists); `backup.enabled=true` adds the CronJob (+1); `ezua.s3VirtualService.enabled=false` removes the S3 VirtualService and, with it, the DENY policy (−1); `s3.iam.enabled=true` adds **no objects** — it adds a mount and `-iam.config` to the existing s3 Deployment — but it also **fails the render without `s3.iam.existingSecret`**, so the count only holds when the Secret is named — [s3-secret.yaml](../helm/templates/s3-secret.yaml), [filer-gate.yaml](../helm/templates/filer-gate.yaml), [mcp.yaml](../helm/templates/mcp.yaml), [authorizationPolicy-s3-allowlist.yaml](../helm/templates/authorizationPolicy-s3-allowlist.yaml), [hpa-s3.yaml](../helm/templates/hpa-s3.yaml). The hosted-trial profiles render **18** (ingest window) and **17** (locked): autoscaling on, the chart Secret suppressed, `mcp.enabled: false`. The G2 lab file renders **21**: the chart Secret is suppressed (−1) and autoscaling is on (+1), and `mcp` is enabled there. The chart defaults also render 21.

Three values to spot-check in the same render: `grep -c 'timeout:'` must return `0` (both routes default to no timeout), `grep -A1 'retries:'` must show `attempts: 0` (a values edit can silently restore a route timeout or proxy retries — [virtualservice-s3.yaml](../helm/templates/virtualservice-s3.yaml)), and `helm template … --set ezua.virtualService.timeout=3600s | grep -A2 'uri:'` must show the UI route carrying `timeout: "3600s"` (the new UI-route knob, [virtualservice.yaml](../helm/templates/virtualservice.yaml); pinned by `test_ui_route_timeout_is_configurable_and_off_by_default`).

**A release installed from 0.1.6 reports `app.kubernetes.io/version: 4.23` while the pod runs `4.55`** — `appVersion` feeds that label (and is the fallback when `image.tag` is empty), while the image comes from `image.tag`. Both read `4.55` since chart 0.1.7, so after a reinstall the label and the image agree; on an older release read the running image in step 2, never the label.

## 2. Pods and PVCs

```bash
kubectl get pods -n seaweedfs -o wide
kubectl get pvc -n seaweedfs
# which image is actually running - the version label does not answer this
kubectl get pods -n seaweedfs -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.containers[0].image}{"\n"}{end}'
```

| Object | Expected |
|---|---|
| `seaweedfs-master-0`, `-filer-0`, `-s3-<hash>` | one pod each, `1/1 Running`, 0 restarts (site values set `s3.replicas: 1`; the chart default is 2) |
| `seaweedfs-volume-0`, `-1`, `-2` | three pods, each `1/1 Running`, 0 restarts |
| `seaweedfs-filer-gate-<hash>`, `-mcp-<hash>` | one pod each, `1/1 Running`, 0 restarts — **observed 2026-11-29**: 8/8 pods on the live deployment. `ImagePullBackOff` means the image tag for this chart version was never pushed (published by `./automation.sh <version>`) |
| `data-seaweedfs-master-0`, `-filer-0`, `-volume-0/1/2` | all `Bound` on `gl4f-filesystem`: 5Gi, 10Gi, and 1Ti each (100Gi at install; the volume claims were expanded in place on 2026-12-18 — § 11) |

A PVC stuck `Pending` with `Quota name must be unique per tenant` is the VAST CSI quota-name collision on reinstall, not a scheduling problem — use a fresh namespace or clear the stale quota ([DEPLOYMENT.md](DEPLOYMENT.md) § 6).

## 3. Services and ports

```bash
kubectl get svc -n seaweedfs
```

| Service | Type | Ports |
|---|---|---|
| `seaweedfs-master`, `-volume`, `-filer` | headless | 9333/19333, 8080/18080, 8888/18888 |
| `seaweedfs-filer-client` | ClusterIP | **8888 and 18888** |
| `seaweedfs-s3` | ClusterIP | 8333, plus 9327 named `metrics` when `metrics.enabled` |
| `seaweedfs-filer-gate` | ClusterIP | 8080 |
| `seaweedfs-mcp` | ClusterIP | 8080 |

**The check that matters is both ports on `seaweedfs-filer-client`:**

```bash
kubectl get svc -n seaweedfs seaweedfs-filer-client \
  -o jsonpath='{range .spec.ports[*]}{.name}={.port}{"\n"}{end}'
# http=8888
# grpc=18888
```

18888 is the filer gRPC port, which `weed s3` derives as the filer port + 10000 ([filer.yaml](../helm/templates/filer.yaml)). With only 8888 published the gateway dials `:18888`, blocks in IAM/bucket init before it ever binds 8333, logs nothing useful and exits 0 on SIGTERM — the failure that cost the most time in this port ([DEPLOYMENT.md](DEPLOYMENT.md) § 6). Prove the ports are reachable, not merely declared, with the in-cluster probe from that same section:

```bash
kubectl run netdiag -n seaweedfs --rm -it --restart=Never --image=busybox:1.36 -- \
  sh -c 'nc -z -w3 seaweedfs-filer-client 8888 && echo 8888 OK; \
         nc -z -w3 seaweedfs-filer-client 18888 && echo 18888 OK'
# 8888 OK
# 18888 OK
```

## 4. The filer metadata store is on the PVC

The filer keeps its namespace in an embedded LevelDB store on `/data`, enabled with `WEED_LEVELDB2_ENABLED=true` ([filer.yaml](../helm/templates/filer.yaml)). If that store lands on the container filesystem instead, the namespace disappears with the pod and every object becomes unreachable while the volume PVCs still look healthy.

```bash
kubectl exec -n seaweedfs seaweedfs-filer-0 -- ls -la /data    # a LevelDB store dir, under /data
kubectl exec -n seaweedfs seaweedfs-filer-0 -- du -sh /data
```

Expected: a store directory under `/data` holding `CURRENT`, `MANIFEST-*` and `*.ldb` files, and a size that grows after step 6 writes objects. If `/data` is empty while the filer has been up for minutes, pin the store with a `filer.toml` (`[leveldb2] enabled = true`, `dir = /data/filerldb2`) before putting data in ([helm/local/values.g2.yaml](../helm/local/values.g2.yaml) gotcha 2, [PORTING.md](../helm/PORTING.md) "First-deploy checks").

## 5. The S3 identity is what you think it is

The gateway authenticates against one JSON document in the `s3-config` Secret ([s3-secret.yaml](../helm/templates/s3-secret.yaml)). Read it back without printing the secret key:

```bash
kubectl get secret seaweedfs-s3-config -n seaweedfs \
  -o jsonpath='{.data.seaweedfs_s3_config}' | base64 -d \
  | jq '.identities[] | {name, accessKey: .credentials[0].accessKey, actions}'
# { "name": "admin", "accessKey": "seaweedfs", "actions": ["Admin","Read","Write"] }
```

Then compare the deployed key with the one your client uses, without echoing either:

```bash
kubectl get secret seaweedfs-s3-config -n seaweedfs \
  -o jsonpath='{.data.seaweedfs_s3_config}' | base64 -d \
  | jq -r '.identities[0].credentials[0].secretKey' | sha256sum
printf '%s' "$S3_SECRET_KEY" | sha256sum      # identical hash = identical key
```

A hash mismatch is the most common cause of `SignatureDoesNotMatch` against an otherwise healthy deployment. If `s3.auth.secretKey` was left empty at install, the key was generated and is regenerated on every upgrade ([values.yaml](../helm/values.yaml)).

## 6. End-to-end S3

```bash
cd seaweedfs
export S3_SECRET_KEY='<the key in the s3-config Secret>'
export S3_CA_BUNDLE=/home/andrew/.dsh/certs/pcai-aie-root-ca.crt   # public host, CLIENTS.md § 4
python3 test_s3_boto3.py
```

Seven steps, each one a different layer:

| Step | Operation | What it proves |
|---|---|---|
| 1 | `create_bucket` | the gateway writes namespace metadata through the filer |
| 2 | `put_object` | bytes reach a volume server and the fileID is registered |
| 3 | `get_object` + byte compare | the read path returns the same bytes, not just a 200 |
| 4 | `list_objects_v2` | the LevelDB namespace lists what was written |
| 5 | 12 MiB multipart (5 MiB threshold and chunk) + `head_object` length check | multipart create/upload/complete survives a multi-chunk upload through the no-timeout, no-retry route |
| 6 | presigned GET URL | the client can sign a URL against the public host |
| 7 | `delete_object` x2 + `delete_bucket` | cleanup works and the run is repeatable |

Observed on 2026-11-24 with `S3_CA_BUNDLE=/home/andrew/.dsh/certs/pcai-aie-root-ca.crt`: **all seven steps passed**, ending on the script's own success line, `ALL CHECKS PASSED` ([test_s3_boto3.py](../test_s3_boto3.py) line 126). Failures print a four-code decoder (lines 137-140); the full table is [CLIENTS.md](CLIENTS.md) § 8.

## 7. SSO on the UI host, and none on the S3 host

Two hosts, two policies, one request each:

```bash
CA=~/.dsh/certs/pcai-aie-root-ca.crt
curl -sS --cacert "$CA" -o /dev/null -w '%{http_code} %{redirect_url}\n' \
  https://seaweedfs.pcai-se-ai-application.hst.rdlabs.hpecorp.net
# 302 https://<keycloak>/realms/UA/...
# the S3 host must not redirect: unsigned means 403
curl -sS --cacert "$CA" -o /dev/null -w '%{http_code}\n' \
  https://seaweedfs-s3.pcai-se-ai-application.hst.rdlabs.hpecorp.net/
# 403
```

A `200` on the first means the oauth2-proxy policy is not being applied — it must sit in `istio-system` and name the UI host ([authorizationPolicy.yaml](../helm/templates/authorizationPolicy.yaml)). A `302` on the second is the reverse failure: SSO was put in front of the S3 host and every S3 client is now broken ([CLIENTS.md](CLIENTS.md) § 2.2).

## 8. Reachability from an app pod

The layer an application actually uses: the ClusterIP Services, from a pod, with no gateway and no CA.

```bash
kubectl run netdiag -n seaweedfs --rm -it --restart=Never --image=busybox:1.36 -- \
  sh -c 'nc -z -w3 seaweedfs-s3 8333 && echo "s3 8333 OK"; \
         nc -z -w3 seaweedfs-filer-client 8888 && echo "filer 8888 OK"; \
         nc -z -w3 seaweedfs-filer-client 18888 && echo "filer-grpc 18888 OK"'
# s3 8333 OK / filer 8888 OK / filer-grpc 18888 OK
```

Then run the same smoke test against the in-cluster endpoint from a pod that has boto3 — no CA bundle, because this path is plain HTTP:

```bash
S3_ENDPOINT=http://seaweedfs-s3.seaweedfs.svc.cluster.local:8333 \
S3_SECRET_KEY='<key>' python3 test_s3_boto3.py
```

## 9. What each check proves

| Check | Proves | A failure means |
|---|---|---|
| 1 render | the chart produces the intended 21 objects | the values or templates differ from this document; nothing below will match |
| 2 pods, PVCs | workloads scheduled, storage bound | scheduling, image pull or VAST quota problem, not an S3 problem ([DEPLOYMENT.md](DEPLOYMENT.md) § 6) |
| 3 services, ports | the gateway-to-filer contract exists and is reachable | the gateway cannot reach filer gRPC and hangs instead of erroring ([DEPLOYMENT.md](DEPLOYMENT.md) § 6) |
| 4 store on `/data` | the namespace survives a pod restart | the metadata store is ephemeral; a restart makes every object unreachable |
| 5 identity Secret | the credential the gateway actually loads | `SignatureDoesNotMatch` or `InvalidAccessKeyId` against a healthy deployment |
| 6 end-to-end S3 | the whole write path: gateway, filer, master, volume | the failing step number names the broken layer |
| 7 SSO split | both hosts carry the policies the chart intends | SSO missing on the UI, or SSO wrongly in front of S3 — every client breaks |
| 8 in-cluster | what an application sees | DNS or Service problem, or a NetworkPolicy the chart does not create |

Checks 1–8 describe the 2026-11-24 deployment and predate the gate, the MCP server and STS. Their checks are in § 12.

Deployment-side symptoms — a gateway that never binds 8333, unknown flags, PVCs pending — stay in [DEPLOYMENT.md](DEPLOYMENT.md) § 6 rather than being duplicated here.

## 10. What a green deployment looks like

Observed on **2026-11-24**, HPE PCAI SE G2. An observation for this cluster, not a guarantee for another.

| Item | Observed 2026-11-24 |
|---|---|
| Cluster / domain | `pcai-se-ai-application.hst.rdlabs.hpecorp.net` |
| Namespace / release / chart / image | `seaweedfs` / `seaweedfs` / `0.1.6` (at the time; the live release is `0.3.1` as of 2026-12-18) / `chrislusf/seaweedfs:4.55` |
| master, filer, s3 | one replica each, all Running on `scs05` |
| volume | 3 replicas: `volume-0` on `scs05`, `volume-1` and `volume-2` on `scs04` |
| Replication | `-defaultReplication=001` — one extra copy on a different volume server in the same rack, 2 copies total |
| PVCs | 5, all Bound on `gl4f-filesystem` (VAST-backed, ReadWriteOnce) |
| Filer UI | `https://seaweedfs.<domain>` returns `302` to keycloak `/realms/UA` |
| S3 host | `https://seaweedfs-s3.<domain>` returns `403 AccessDenied` on an unsigned GET; SigV4 only, path-style |
| Smoke test | `test_s3_boto3.py`: all seven steps passed |
| Chart metadata | installed from 0.1.6, so `appVersion` (label) reads `4.23` while the image runs `4.55`; chart 0.1.7 made both `4.55` |

**Not covered by this record:** the filer gate, the MCP server, the identity policy, `s3.identities`, `s3.iam` and the S3 metrics port. They did not exist when it was taken; § 12 carries the 2026-11-29 observations (the gate) and the checks still pending (MCP, STS, the identity policy).

## 11. Verify after a change

The full ladder is for a new deployment. After a change, re-run the subset that can be affected.

| Change | Re-run | Why |
|---|---|---|
| Values (replicas, sizes, resources, allowList) | 1, 2, 3, 6 | the rendered objects and the S3 path change; the CA and the SSO split do not. A `*.persistence.size` change is rejected on an existing StatefulSet: expand the claims in place instead (`kubectl patch pvc`, see the row below) or orphan-delete the affected StatefulSet before the upgrade ([OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling)) |
| PVC expansion (`kubectl patch pvc`) | 2, plus `df -h /data` in each affected pod and the master's `/dir/status` | `CAPACITY` and the PV capacity show the new size, the event is `VolumeResizeSuccessful`, `df` shows the new quota with used unchanged, and the master's `Max`/`Free` rise on the volume servers' next heartbeats (`maxVolumes: 0` auto-sizing). No pod restart is needed — [OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling) |
| Image bump (`image.tag`) | 2, 3, 6 | a new image can change the flag set and the filer gRPC behavior; that is what broke the gateway twice ([DEPLOYMENT.md](DEPLOYMENT.md) § 6) |
| Namespace move | 1-8 | every in-cluster DNS name embeds the namespace, and the AuthorizationPolicy is named after the release but lives in `istio-system` — the same release name in a second namespace collides on it ([authorizationPolicy.yaml](../helm/templates/authorizationPolicy.yaml)) |
| Key rotation | 5, 6, 7 | the identity is the change; clients and outstanding presigned URLs break at cutover. A Secret edit does not roll the s3 pod, so restart it and confirm the step 5 hashes match |
| `filerGate.*` values | 1, 2, 3, § 12 | new Deployment/Service/Secret and a new UI route destination. The `oidc` combinations fail the render by design, so a bad paste never reaches the cluster |
| `mcp.*` values | 1, 2, 3, § 12 | new Deployment/Service/Secret and, when enabled, a third VirtualService |
| `identityPolicy.*`, `mcp.groupKeys.*` | 1, 2, 3, § 12 | a new mounted ConfigMap (and a new Secret mount) both services re-read per request; the render guards reject the combinations that cannot work, so a bad paste never reaches the cluster. Rows 10-15 are the behavioural checks |
| `s3.identities`, `s3.iam.*` | 1, 5, § 12 | the identity document or the `-iam.config` mount changes; the STS script is the only check that proves federation works |
| Gate admin key / MCP key rotation | § 12 | both are file-mounted, so the expected result is the 401/200 flip **without** a pod restart |

**PVC expansion evidence (2026-12-18).** The three `data-seaweedfs-volume-*` claims went 100Gi → 1Ti in place on chart 0.3.1. Events: `ExternalExpanding → Resizing → VolumeResizeSuccessful` (`external-resizer csi.vastdata.com`). `df -h /data` in each pod: `1.0T`, used `5.4G` / `5.4G` / `5.3G` (unchanged), ~1018.6G available. Pods stayed `Running` with 0 restarts and the same age; filer and master were untouched. SeaweedFS master `/dir/status` moved `Max 303 → 3114` and `Free 171 → 2982` as each volume server recomputed its slots from statfs on the next heartbeat (`maxVolumes: 0` auto-sizing); `kubelet_volume_stats_capacity_bytes` and `kube_persistentvolume_capacity_bytes` reached `1.1e12` for all three. The 2026-11-16 `mlops-workspace` 10Gi → 20Gi and 2026-12-01 `logbook/storage-logbook-0` 100Gi → 250Gi resizes are the earlier evidence that `gl4f-filesystem` expands online.

**Template-alignment evidence (2026-12-18, later the same day).** The first PCAI apply (chart 0.3.1, 1Ti values) failed with `cannot patch "seaweedfs-volume" ... updates to statefulset spec ... are forbidden` because the StatefulSet still existed, and `--atomic` rolled the release back — PVCs, pods and data were untouched. After `k -n seaweedfs delete statefulset seaweedfs-volume --cascade=orphan`, the retry on chart 0.3.1 recreated `seaweedfs-volume` at `2026-12-18T21:47:33Z` with a 1Ti `volumeClaimTemplate` (`helm.sh/chart: seaweedfs-0.3.1`, revision `seaweedfs-volume-5fb8cb594f`), adopted the three existing pods (same 17d age, 0 restarts), and restored the volume PDB to 3/2 healthy (`UnmanagedPods` cleared). The chart remains 0.3.1 — the 0.4.0 chart upgrade is a separate step and, with the templates now matching, needs no orphan-delete.

## 12. Gate, MCP, STS and the identity policy — gate and MCP verified, browser scoping pending a non-admin account

The gate and the MCP server are now partly **observed**; STS is not, and the browser-scoping rows (4, 10–12) still need a sign-in as a non-admin user. Local coverage is `bash tests/run_all.sh` — helm lint, the render contract, the chart→service env contract, image parity with the fleet, the gate and MCP unit suites (including the policy: `gate/tests/test_identity_policy.py`, `gate/tests/test_access.py`, `mcp/tests/test_groupkeys.py`, `mcp/tests/test_scope.py`, `tests/test_identity_policy_parity.py`), and the STS script (which reports `SKIP` without a deployment). **A local suite is not a cluster observation.**

**Deployment evidence (2026-11-30, chart 0.3.0, gate and MCP images v0.3.0):** the whole release rolled together — the chart-version bump changes the `helm.sh/chart` label on every object, so all nine pods restart — **9/9 pods `1/1`, zero restarts**. The gate's startup line reported `auth_mode=oidc … identity_policy=/etc/seaweedfs-identity/policy.json` with no `policy-error`. Because `/readyz` answers `503 identity_policy_unavailable` when the document cannot load, and readiness gates `1/1`, the pod being Ready is itself evidence that the policy was read and validated. The MCP pod logged both `MCP_IDENTITY_POLICY_FILE` and `MCP_GROUP_KEYS_FILE`, answered `401` to every unauthenticated `POST /mcp`, and served its eight read tools to a valid group key. The SSO round trip through Keycloak completed (the browser was redirected out and back); the resolved claim was not captured, because every test account on this cluster is an admin — rows 4 and 10–12 need a non-admin sign-in, and that is the one part of the model still unobserved.

**Upgrade evidence (2026-11-29, chart 0.2.0 → 0.2.2, gate image v0.2.0 → v0.2.2):** 8/8 pods `1/1` with zero restarts; the volume StatefulSet rolled `0 → 1 → 2`; the PVCs are the pre-upgrade claims (age 4d20h) on the same PVs, so no data-bearing volume was replaced. The UI `VirtualService` routes to `seaweedfs-filer-gate:8080`.

| # | Check | Command | Expected | Status |
|---|---|---|---|---|
| 1 | Gate refuses a request with no valid credential | `kubectl port-forward -n seaweedfs svc/seaweedfs-filer-gate 8080:8080`, then `curl -i http://localhost:8080/` | `401` with `WWW-Authenticate: Basic realm="SeaweedFS"` | **verified 2026-11-29** — observed on the live UI host (gate image v0.2.0 and again on v0.2.1): the request carried the platform-injected `Bearer <id_token>`, which is not a gate credential, and the gate answered `401` + `WWW-Authenticate: Basic` |
| 2 | Gate admits the admin key | `curl -s -o /dev/null -w '%{http_code}' -u admin:"$KEY" http://localhost:8080/` | `200` (the filer's HTML, or its own redirect) | **verified 2026-11-29** — the admin key admitted the user |
| 3 | The UI loads through the gate | open `https://seaweedfs.<domain>` in a browser, complete SSO, then enter the admin key | the filer file browser renders | **verified 2026-11-29** — the browser reached the file browser; the UI `VirtualService` routes to `seaweedfs-filer-gate:8080` |
| 4 | `mode: oidc` denies an authenticated non-admin | sign in with an account that is **not** in `adminGroups`, or replay that session cookie with `curl -b` | `403` — not a `302` and not a basic-auth challenge | **not yet run** |
| 5 | MCP refuses a request with no bearer key | in-cluster: `curl -s -o /dev/null -w '%{http_code}' http://seaweedfs-mcp:8080/mcp` | `401` (a `421` here means the Host allowlist is wrong, not that auth works — the chart wires `MCP_EXTRA_ALLOWED_HOSTS` for exactly this) | **verified 2026-11-30** — the MCP pod logged `POST /mcp HTTP/1.1" 401 Unauthorized` for every unauthenticated call from the platform's MCP clients, and `GET /readyz` answered `200`; `/healthz` stays open |
| 6 | MCP presigned URL carries the bytes; `read_text` refuses binary | `presign_get` a known object, `curl -o /tmp/obj "$URL"`, compare the bytes; then `read_text` on a PNG | the fetch returns the exact bytes; `read_text` returns an error telling you to use `presign_get`, never partial data | **not yet run** |
| 7 | `s3.iam` renders `-iam.config` | `python3 -m pytest tests/test_chart_render.py -q -k iam` | passes; `-iam.config=/etc/sw-iam/iam.json` appears in the s3 argv only when `s3.iam.enabled` | **render-covered** (`test_iam_config_flag_only_when_enabled`) — not a cluster check |
| 8 | STS end to end | `python3 tests/oidc/verify_sts.py` with its five required env vars (`KEYCLOAK_TOKEN_URL`, `KEYCLOAK_CLIENT_ID`, `STS_ROLE_ARN`, `S3_ENDPOINT`, `S3_BUCKET`) | exit `0`: Keycloak token → `AssumeRoleWithWebIdentity` → temporary credentials → put/get/list/delete | **not yet run** |
| 9 | Browser behind oauth2-proxy that rewrites `Authorization` reaches the key-entry page | on a host behind the platform provider (it injects `Authorization: Bearer <id_token>`), open the UI in a browser with no session | `302` to `/__gate/login` and the page renders — not a `401` loop | **unit-tested in 0.2.2+, not yet run on a cluster**; on 0.2.1 the injected header produced the `401` in row 1 |
| 10 | Policy scopes a browser session to its team (a) | on a policy deployment (`identityPolicy.enabled`, `filerGate.auth.mode: oidc`), sign in via SSO as a user in `swfs-team-a`, then `curl -sI -b "$COOKIE" https://seaweedfs.<domain>/` and `curl -s -o /dev/null -w '%{http_code}' -b "$COOKIE" https://seaweedfs.<domain>/buckets/team-b/x` | `302` to `/buckets/team-a/` for `/`; `403` for `team-b`, and the denial page names the identity and the groups presented | **not yet run** |
| 11 | `/buckets` lists only the caller's grants (b) | `curl -s -b "$COOKIE" https://seaweedfs.<domain>/buckets` as the same user | the gate-rendered page shows the signed-in identity, the groups, and only the caller's concrete grants (`team-a`); a glob grant is enforced but not listed | **not yet run** |
| 12 | A `readonly` group is refused a write (c) | as a user whose group is in `identityPolicy.readonly`: `curl -s -o /dev/null -w '%{http_code}' -X POST -b "$COOKIE" https://seaweedfs.<domain>/dir/buckets/team-a/x`, then the same URL with `GET` | `403` for the POST (and for every method outside `GET`/`HEAD`/`OPTIONS`); `200` for the GET | **not yet run** |
| 13 | An MCP group key sees only its buckets, and `whoami` reports the group (d) | in-cluster, an MCP client presenting that team's group key (`mcp.groupKeys.existingSecret`) calls `whoami`, then `list_buckets`, then `stat_object`/`presign_get` on `team-b/...`, then a non-canonical key (`/logs/x`) inside its own grant | `whoami` reports `group: swfs-team-a` with `buckets: [team-a]` (plus `admin`/`readonly`/`prefixes`); `list_buckets` returns `team-a` only; the `team-b` call is refused with an error naming only the refused target; the non-canonical key is a tool error, not a normalised reinterpretation | **partially verified 2026-11-30** — through an MCP inspector: the `member` key's `list_buckets` returned **only** `member-bucket` while the `admin` key returned every bucket (`fe-team`, `member-bucket`, `rag-mcp-backups`, …), and `whoami` on the member key reported `group: "member"`, `admin: false`, `readonly: false`, `buckets: ["member-bucket"]`, `prefixes: []`, `write_enabled: false`. The refused out-of-scope call and the non-canonical-key refusal were not exercised |
| 14 | The admin key still sees everything — break-glass above the policy (e) | `curl -s -o /dev/null -w '%{http_code}' -u admin:"$KEY" https://seaweedfs.<domain>/buckets/team-b/x` | `200` — the admin key bypasses the policy entirely, including a bucket no group is granted, and `GET /` is proxied instead of redirected | **partially verified 2026-11-30** — with the policy live, the admin key reached `/__gate/status` (`200`, `method: admin-key-cookie`, `identity: admin`, `groups: []`), which is the break-glass path working above the policy; the explicit `200` on a non-granted bucket was not separately recorded |
| 15 | A broken policy fails closed with `503` (f) | make the mounted document invalid — `kubectl patch configmap <fullname>-identity-policy -n seaweedfs --type merge -p '{"data":{"policy.json":"{"}}'` (or edit your `identityPolicy.existingConfigMap`) — then `kubectl port-forward -n seaweedfs svc/seaweedfs-filer-gate 8080:8080` and `curl -s http://localhost:8080/readyz`, plus any browser request | `/readyz` → `503 {"status":"unavailable","reason":"identity_policy_unavailable"}`; every request `503` with the short reason, never a fall-through to "allow everything"; the admin key still works; restoring the document recovers on the next request with no restart. Same fail-closed check for the MCP side: empty the group-key Secret and `/mcp` must answer `503` (probes unaffected) rather than fall back to the deployment keys | **not yet run** |
| 16 | A configured group-key file is authoritative (revocation is monotonic) | with `mcp.groupKeys.existingSecret` set, call `whoami` with (i) a team key listed in it, (ii) the break-glass key **not** listed, (iii) the break-glass key added under the policy's `admins` group, then (iv) remove a team's line and call again with that key | (i) succeeds with that team's scope; (ii) `401` even though `MCP_API_KEYS` carries it; (iii) succeeds with the admin scope; (iv) `401` — removing a line can only take access away, never promote the caller to the deployment-wide fallback | **partially verified 2026-11-30** — case (ii) observed: the platform gateway's deployment key stopped authenticating the moment `mcp.groupKeys.existingSecret` was configured (`POST /mcp` → `401` from both gateway replicas), i.e. an unlisted key is refused rather than falling back. Cases (i), (iii) and (iv) were not exercised |

| 17 | Browser SSO completes on the gate's own sign-in page (chart 0.3.1) | open `https://seaweedfs.<domain>` in a browser, click **Sign in with SSO**, complete Keycloak | the filer file browser renders; no `/?sso=error`; the same page also offers `Use the admin key instead` | **verified 2026-12-01** — on chart 0.3.1 / gate image v0.3.1 the round trip completed and the user reached the filer, and the sign-in page rendered the SSO button together with the optional admin-key form. The exchange used the explicit `filerGate.auth.oidc.sso.tokenEndpoint` pin from `values.g2.yaml`; the automatic in-cluster pin (`oidc_sso._pin_to_provider_origin`, the fix for the 2026-12-01 `OIDC SSO code exchange failed (URLError: <urlopen error timed out>)` loop) is unit-tested, not itself observed live |

**Rows 10–12 are local-suite-covered only; rows 13, 14 and 16 are partially observed (see their status cells).** Every behaviour they assert is pinned by a hermetic test — `gate/tests/test_access.py` (target extraction, the decision order, the landing redirect, the `/buckets` page, `readonly`, `503`), `gate/tests/test_identity_policy.py` (the document, the matcher and its fail-closed cache), `mcp/tests/test_scope.py` (per-group scoping on every tool, `whoami`, `readonly`, the authoritative group-key file with its `401` for an unlisted key, the canonical key/prefix refusals, the fail-closed `503`), `mcp/tests/test_groupkeys.py` (the key file, its rotation window and the empty-file revocation) and `tests/test_identity_policy_parity.py` (both copies byte-identical) — and by nothing else: **no cluster run of the identity-policy layer exists.** They are listed here so the first policy deployment has a checklist, not because any of them has been observed.

**Reading the statuses.** *Verified* rows are observations from the live SE G2 deployment on 2026-11-29 (chart 0.2.0 → 0.2.2, gate image v0.2.0 → v0.2.2), plus row 17 on 2026-12-01 (chart 0.3.1, gate image v0.3.1). *Render-covered* and *unit-tested* mean a test proves the code path without a cluster and say nothing about running behaviour. *Not yet run* means exactly that — the check has been designed and no evidence exists. When a row is run, replace the status with the date and the observed output. The gate's `401`/`200` and the UI load are verified as of 2026-11-29 and must not be described as pending elsewhere; MCP, STS and the identity-policy rows remain unverified on a cluster.

**Rows 1–2 bypass the Istio gateway on purpose.** The `port-forward` tests the gate, not the SSO policy; against `https://seaweedfs.<domain>` with `ezua.authorizationPolicy.enabled: true` you get oauth2-proxy's redirect first and never reach the gate. Row 6's comparison must be byte-exact (`cmp`, not a size check) — the whole claim under test is that the caller received the file itself, not a rendering of it.

**The injected-`Authorization` quirk (row 9).** On this cluster oauth2-proxy replaces the client's `Authorization` header with `Bearer <id_token>` — the `oauth2-proxy-alpha` ConfigMap sets `injectResponseHeaders: Authorization`, and the Istio mesh config lists `authorization` in `headersToUpstreamOnAllow`. HTTP Basic therefore cannot reach the gate on a host behind that provider, and on gate 0.2.1 the gate saw a credential on every request and answered `401` instead of showing the key-entry page — which is exactly the `401` recorded in row 1. Gate 0.2.2 redirects a browser navigation to `/__gate/login` on a failed credential too, so the page is reachable; that fix is unit-tested but 0.2.2 is not deployed, which is why row 9 is not marked verified. The injected token is not the admin key and is never accepted as one.

