# Configuration reference — every values key, its default, and what it changes

This chart has exactly one configuration surface: `helm/values.yaml`. Every site decision — hosts, storage, replicas, the S3 credential — is a value; there is no `extraEnv` hook and no tuning ConfigMap of the chart's own. The values are consumed either by the PCAI *Helm Values* editor or by `helm` on the CLI (procedure: [DEPLOYMENT.md](DEPLOYMENT.md)).

Two values describe files the services read at runtime, and they are not the same kind of object. The **identity policy** is a ConfigMap the chart renders from `identityPolicy.*` — or, with `identityPolicy.existingConfigMap`, one you own and manage by hand (the one caveat to "everything is a value"). The **MCP group keys** are a Secret you own: the chart never renders it and never invents a key, it only mounts the Secret you name in `mcp.groupKeys.existingSecret` (§ 1 `identityPolicy`, § 3).

Two reference points are used below. **Default** is the value in `helm/values.yaml`. **G2** is the site values in `helm/local/values.g2.yaml`, which is what the live SE G2 release runs — chart 0.3.1 rendering image tag `4.55` (the tree is chart 0.4.0; `appVersion` reads `4.55` since chart 0.1.7).

Read §1 for the knob, §2 for what the process actually receives, §4 before touching the credential, and [OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling) before resizing a claim on a live release.

---

## 1. The values surface

### ezua

| key | default | what it changes | when to change it |
|---|---|---|---|
| `ezua.domainName` | `${DOMAIN_NAME}` | Nothing rendered — no template reads it. It is the anchor that the PCAI import flow and the CLI `envsubst` step substitute into. | Only if the platform's expected `ezua` block shape changes. Changing this key alone changes no object. |
| `ezua.virtualService.endpoint` | `seaweedfs.${DOMAIN_NAME}` | Host on the filer-UI `VirtualService` **and** the host the oauth2-proxy `AuthorizationPolicy` matches. | When the UI hostname must differ; the new host needs DNS. |
| `ezua.virtualService.istioGateway` | `istio-system/ezaf-gateway` | Gateway the UI `VirtualService` attaches to. Rendered with `required`, so empty fails the render. | Only on a platform whose gateway is not `ezaf-gateway`. |
| `ezua.virtualService.timeout` | `""` (key omitted) | Route timeout on the UI route, which terminates at the gate. Empty renders no `timeout` key, which Istio treats as disabled — what large browser uploads and downloads need. | Set a duration such as `3600s` only to hard-cap browser transfers. Never `0s` (§5). |
| `ezua.s3VirtualService.enabled` | `true` | Creates the public S3 `VirtualService`. `false` leaves the S3 API cluster-internal only. | Turn off where S3 is only ever consumed in-cluster. |
| `ezua.s3VirtualService.endpoint` | `seaweedfs-s3.${DOMAIN_NAME}` | Host on the S3 `VirtualService` and in the optional DENY policy. This is also the URL clients sign against. | When the S3 hostname must differ; DNS and every client config must follow. |
| `ezua.s3VirtualService.istioGateway` | `istio-system/ezaf-gateway` | Gateway the S3 `VirtualService` attaches to; `required`. | Same as the UI gateway. |
| `ezua.s3VirtualService.timeout` | `""` (key omitted) | Route timeout on the S3 route. Empty renders no `timeout` key, which Istio treats as disabled. | Set a duration such as `3600s` only to hard-cap uploads. Never `0s` (§5). |
| `ezua.s3VirtualService.allowList.enabled` | `false` | Adds the `DENY` `AuthorizationPolicy` that rejects sources outside `cidrs` on the S3 host only. | Any internet-facing S3 host with a known client egress range. |
| `ezua.s3VirtualService.allowList.cidrs` | `[]` | Source ranges the DENY policy exempts, rendered literally. An empty list with `enabled: true` renders a DENY rule that exempts nothing, so no source reaches the S3 host. | Together with `enabled: true`, and always with at least one CIDR. |
| `ezua.authorizationPolicy.enabled` | `true` | Creates the `CUSTOM` policy that routes the UI host through `oauth2-proxy`. The S3 host is not covered. | Only where SSO is terminated somewhere else. |
| `ezua.authorizationPolicy.namespace` | `istio-system` | Namespace the policy is created in; it must be the gateway's namespace. | Never, on PCAI. |
| `ezua.authorizationPolicy.providerName` | `oauth2-proxy` | `provider.name` in the CUSTOM policy; must match the provider registered on the gateway. | Only if the platform renames the provider. |

### name, image and storage class

| key | default | what it changes | when to change it |
|---|---|---|---|
| `nameOverride` | `""` | Replaces the chart name in `app.kubernetes.io/name` and in the computed fullname. | Rarely — it renames every object. |
| `fullnameOverride` | `""` | Replaces the computed fullname outright; Services, StatefulSets, PVC prefixes and the S3 Secret name all follow. | Only before a first install. |
| `image.registry` | `""` | Prefixes the image reference as `<registry>/<repository>:<tag>`. Empty pulls from Docker Hub. | Air-gapped clusters: the internal mirror (e.g. `172.28.1.64/ezmeral-common`). |
| `image.repository` | `chrislusf/seaweedfs` | Image path. | Only when mirroring under a different repo path. |
| `image.tag` | `"4.55"` | Image tag. When empty the helper falls back to `Chart.AppVersion`. | When moving to a new SeaweedFS build; forces a rollout. |
| `image.pullPolicy` | `IfNotPresent` | Pull policy on every pod. | `Always` when a mutable tag must be re-pulled; `Never` on nodes with the image preloaded. |
| `imagePullSecrets` | `[]` | List of `{name: ...}` pull secrets applied to **every** pod in the release. A bare string fails the render, because Kubernetes would only reject it at apply time. The GHCR packages are **public**, so anonymous pulls need nothing here. | A mirror that authenticates: `- name: <pull-secret>`. |
| `storageClass` | `gl4f-filesystem` | `storageClassName` on all three `volumeClaimTemplates` (`ReadWriteOnce`, one PVC per replica). Empty leaves the cluster default. | Before first install; a claim's `storageClassName` cannot change afterwards. |

### master

| key | default | what it changes | when to change it |
|---|---|---|---|
| `master.enabled` | `true` | Renders the master headless Service and StatefulSet. | Never in a working install. |
| `master.replicas` | `1` | Master pods. Above 1 the template also renders a `-peers` list for every replica. | 3 for a real quorum; 1 is a single point of failure. |
| `master.port` | `9333` | HTTP port: `-port`, the Service `http` port, and the `-master=` address volume and filer dial. | Only to resolve a port conflict; the gRPC port must move with it (§2). |
| `master.grpcPort` | `19333` | Service `grpc` port and the port in the `-peers` list. Never passed as a flag. | Keep at `port + 10000` (§2). |
| `master.metricsPort` | `9327` | `-metricsPort` on the master process. Nothing scrapes it (§5). | Only if 9327 collides inside the pod network namespace. |
| `master.defaultReplication` | `"000"` | `-defaultReplication` on the master **and** `-defaultReplicaPlacement` on the filer: **how many copies of each volume** exist, and where. Independent of `volume.replicas`, which counts servers. | `001` with 3 volume servers in one rack. Digit order is load-bearing (§5). |
| `master.volumeSizeLimitMB` | `1000` | Size, in MB, at which the master stops filling a volume and allocates a new one. | Larger for fewer, bigger volumes. Existing volumes are not resized. |
| `master.persistence.size` | `5Gi` | Size of `data-seaweedfs-master-0`, which holds `-mdir=/data`. | Rarely needed (0 B used on G2). Expand the claim in place with `kubectl patch pvc`, or change this value with the StatefulSet orphan-deleted first — [OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling). |
| `master.resources` | `{}` | Container requests and limits. `{}` sets none. | Always, for anything beyond a smoke test. |

### volume

| key | default | what it changes | when to change it |
|---|---|---|---|
| `volume.enabled` | `true` | Renders the volume headless Service and StatefulSet. | Never in a working install. |
| `volume.replicas` | `3` | Volume servers, one PVC each. This is where the bytes live. **Not a replication factor**: the data is sharded across the servers, and the copies come from `master.defaultReplication` (see [ARCHITECTURE.md](ARCHITECTURE.md#3-where-the-bytes-live)). | Capacity and placement planning; new replicas get new PVCs, and scaling *down* removes a server's shard. |
| `volume.port` | `8080` | `-port` and the Service `http` port. | Only to resolve a port conflict; the gRPC port must move with it. |
| `volume.grpcPort` | `18080` | Service `grpc` port only; never a flag. | Keep at `port + 10000`. |
| `volume.metricsPort` | `9327` | `-metricsPort`. Nothing scrapes it (§5). | Rarely. |
| `volume.maxVolumes` | `0` | `-max`: volume slots per server. `0` auto-sizes from the disk (free space above the reserve ÷ volume size; recomputed on each heartbeat in 4.55), not a fixed cap; an explicit number is a hard cap. | Set an explicit cap on small PVCs; leave `0` so a PVC expansion is picked up without a restart. |
| `volume.minFreeSpacePercent` | `1` | `-minFreeSpacePercent`: a volume server stops accepting writes below this percentage of free space on `/data`. | Raise to leave headroom for compaction; too high strands capacity. |
| `volume.compactionMBps` | `50` | `-compactionMBps`: throughput cap for needle compaction. | Lower on shared storage so compaction does not starve writes. |
| `volume.readMode` | `"proxy"` | `-readMode`: how a volume server serves a read for data it does not hold — `proxy` forwards it internally instead of redirecting the client. | Only with a network reason; `proxy` keeps the client on one host. |
| `volume.dataCenter` | `""` | `-dataCenter`: topology coordinate used by replication placement. Omitted from argv when empty. | Set when the cluster spans data centers and `100`-class replication must place. |
| `volume.rack` | `""` | `-rack`: the rack coordinate. Omitted from argv when empty. | Set so `010`-class replication can place. |
| `volume.persistence.size` | `100Gi` | Size of each `data-seaweedfs-volume-N`. | Site G2 carries `1Ti` (claims expanded in place from 100Gi on 2026-12-18). Grow claims online with `kubectl patch pvc`; changing this value in a Helm upgrade needs the StatefulSet orphan-deleted first — [OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling). |
| `volume.resources` | `{}` | Requests and limits; `{}` sets none. | Always, beyond a smoke test. |

### filer

| key | default | what it changes | when to change it |
|---|---|---|---|
| `filer.enabled` | `true` | Renders both filer Services and the filer StatefulSet. | Never in a working install. |
| `filer.replicas` | `1` | Filer pods, each with its own PVC and its own embedded LevelDB. | Keep at 1 unless the metadata store moves to a shared backend (§5). |
| `filer.port` | `8888` | `-port`, the Service `http` port on both filer Services, and the `-filer=` address the S3 gateway dials. | Only to resolve a port conflict; the gRPC port must move with it. |
| `filer.grpcPort` | `18888` | `grpc` port on both filer Services — the one whose absence hangs the S3 gateway. Never a flag. | Keep at `port + 10000`; never remove it from `filer-client`. |
| `filer.metricsPort` | `9327` | `-metricsPort`. Nothing scrapes it (§5). | Rarely. |
| `filer.persistence.size` | `10Gi` | Size of `data-seaweedfs-filer-0`, which holds the LevelDB namespace. | Rarely needed (11 MiB used on G2; 50–100Gi is ample if metadata grows). Expand the claim in place with `kubectl patch pvc`, or change this value with the StatefulSet orphan-deleted first — [OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling). |
| `filer.resources` | `{}` | Requests and limits; `{}` sets none. | Always, beyond a smoke test. |

### filerGate

The gate is the authenticated proxy in front of the filer UI. The filer's own port 8888 has no user model, so this block is the whole of the UI's authorisation. The three deployment postures and the credential details are in [AUTH.md](AUTH.md); this table is the knob reference.

| key | default | what it changes | when to change it |
|---|---|---|---|
| `filerGate.enabled` | `true` | Renders the gate Deployment, Service and (unless you own it) the admin-key Secret, **and points the UI `VirtualService` at the gate instead of the filer**. `false` restores the direct route — and leaves the UI unauthenticated unless `ezua.authorizationPolicy.enabled` is on. | Only when another component authenticates the UI, or for a throwaway install. |
| `filerGate.image.registry` | `ghcr.io/ai-solution-eng` | Prefix for the chart-side image, same rule as `image.registry`. | Air-gapped clusters: the internal mirror. |
| `filerGate.image.repository` | `seaweedfs-filer-gate` | Image path. | Only when mirroring under a different path. |
| `filerGate.image.tag` | `"0.1.0"` | Image tag. | When a new gate build is pushed. |
| `filerGate.image.pullPolicy` | `IfNotPresent` | Pull policy. | `Always` for a mutable tag. |
| `filerGate.replicas` | `1` | Gate pods. Stateless — the browser session is an HttpOnly cookie — so more than one is safe. | Availability. |
| `filerGate.port` | `8080` | Container port, Service port, and the UI `VirtualService` destination port. | Only to resolve a port conflict. |
| `filerGate.auth.mode` | `key` | `key` = the admin key is the only credential (the browser gets `/__gate/login`, which plants a session cookie; non-browser clients get a Basic challenge). `oidc` = Keycloak authorization-code SSO, admitted only if the token's groups intersect `adminGroups` — or, when `identityPolicy.enabled`, by the identity policy instead (then `adminGroups` may be empty); the admin key still works as break-glass. **The render fails on any other value**, on `oidc` without `issuer` or with neither `adminGroups` nor `identityPolicy.enabled`, and on `oidc` with `authorizationPolicy.enabled`. | When the UI should stop prompting for a key. |
| `filerGate.auth.existingSecret` | `""` | Secret holding the admin key. Empty = the chart generates one (`randAlphaNum 40`) and `lookup()` keeps it stable across upgrades. | When you own the key. |
| `filerGate.auth.adminKeyKey` | `admin-key` | Key name inside that Secret, and the file name under `/etc/filer-gate`. | Rarely. |
| `filerGate.auth.oidc.issuer` | `""` | Realm issuer URL, e.g. `https://keycloak.<domain>/realms/UA`. **Required in `oidc` mode**; every token's `iss` is compared against it. | `oidc` only. |
| `filerGate.auth.oidc.audience` | `ua` | Expected token audience. **Prefer this deployment's own client id** — `ua` is a shared platform client, so a token minted for any other `ua` app would also authenticate. | `oidc` only. |
| `filerGate.auth.oidc.jwksUrl` | `""` | Optional explicit JWKS URL; empty derives it from the issuer. | `oidc` where discovery is unavailable. |
| `filerGate.auth.oidc.groupsClaim` | `groups` | The claim that carries group membership. | `oidc` with an IdP that uses another claim. |
| `filerGate.auth.oidc.adminGroups` | `[]` | Groups admitted through the gate. **Required in `oidc` mode unless `identityPolicy.enabled`**, which admits users from the policy instead: an empty list with no policy admits nobody, so the render fails rather than locking everyone out. **Not consulted at all when the identity policy is on.** | `oidc` only. |
| `filerGate.auth.oidc.sso.clientId` | `ua` | OAuth client id used for the code flow. | `oidc` only. |
| `filerGate.auth.oidc.sso.clientExistingSecret` | `""` | Secret holding the client secret. Empty = the chart-generated gate Secret (which then carries both `admin-key` and `clientSecret`). | `oidc` with a client you manage. |
| `filerGate.auth.oidc.sso.clientExistingSecretKey` | `clientSecret` | Key name in that Secret. | Rarely. |
| `filerGate.auth.oidc.sso.providerUrl` | `""` | In-cluster discovery URL (plain HTTP), e.g. `http://keycloak.<ns>.svc:8080/realms/UA`. The public issuer is only claim-compared, never fetched. | `oidc` on PCAI. |
| `filerGate.auth.oidc.sso.authorizationEndpoint` | `""` | Explicit authorization endpoint. Setting it **and** `tokenEndpoint` skips discovery entirely — the path for a non-Keycloak IdP. | An IdP whose discovery document is absent, wrong or unavailable. |
| `filerGate.auth.oidc.sso.tokenEndpoint` | `""` | Explicit token endpoint — the one the **gate pod** calls, not the browser. Set alone it pins just the server-side code exchange ([AUTH.md](AUTH.md) § 3). | An IdP that advertises a public origin from an in-cluster discovery URL. |
| `filerGate.auth.oidc.sso.redirectUri` | `""` | Empty derives `https://<ezua.virtualService.endpoint>/oauth/oidc/callback`. | `oidc` with a different UI host. |
| `filerGate.auth.oidc.sso.scopes` | `openid profile email` | Scopes requested. | `oidc` when groups need another scope. |
| `filerGate.auth.oidc.sso.cookieName` | `filer-gate-sso` | Session cookie name. | Rarely. |
| `filerGate.auth.oidc.sso.cookieSecure` | `true` | HTTPS-only cookie. | Only off for plain-HTTP development. |
| `filerGate.auth.oidc.sso.cookieMaxAgeSeconds` | `43200` | Session lifetime (12 h). | Per security policy. |
| `filerGate.branding.enabled` | `true` | Injects a slim HPE bar into HTML responses at the edge. No image fork: the filer UI assets are `go:embed`ed. Injection only touches `text/html` under `injectMaxBytes` and never uncompresses gzip/br bodies. | Off to see the unmodified UI. |
| `filerGate.branding.title` / `subtitle` / `logoUrl` / `accent` / `footer` | `HPE Private Cloud AI` / `SeaweedFS object storage` / `""` / `#01A982` / `""` | Bar content. `accent` accepts `#rgb`/`#rrggbb` only (anything else falls back to the default). | Site branding. |
| `filerGate.branding.injectMaxBytes` | `1048576` | Bodies at or above this size are streamed untouched instead of buffered for rewriting. | Raise only if a page legitimately exceeds 1 MiB. |
| `filerGate.branding.theme` | `auto` | Colour scheme for the filer UI: `off` (no payload, plain upstream look), `auto` (follow the OS/browser preference) or a fixed `light`/`dark` initial default. Injects one self-contained `<style>` + `<script>` before `</head>` plus Auto/Light/Dark buttons in the bar; the user's choice persists in `localStorage` under the key `theme` — the same contract the fleet's other UIs use. Only active when `branding.enabled` (the buttons live in the bar). | Dark mode without forking SeaweedFS: the upstream assets are `go:embed`ed. |
| `filerGate.resources` | `{}` | Requests and limits; `{}` sets none. | Always, beyond a smoke test. |

### s3

| key | default | what it changes | when to change it |
|---|---|---|---|
| `s3.enabled` | `true` | Renders the S3 Service, Deployment and config Secret; also gates the S3 `VirtualService`. | Only to run storage without an S3 gateway. |
| `s3.replicas` | `2` | Gateway pods. The gateway is stateless, so this is a plain Deployment scale. G2 runs `1`. **Ignored while `s3.autoscaling.enabled` is true** — the Deployment then omits `spec.replicas` so a `helm upgrade` cannot fight the HPA. | Scale with client concurrency, or turn on autoscaling instead. |
| `s3.autoscaling.enabled` | `false` | Renders an `autoscaling/v2` HorizontalPodAutoscaler for the S3 Deployment. Only the gateway is autoscalable: the volume servers own PVCs and the filer embeds its metadata store. | Ingest bursts, or read concurrency that varies by orders of magnitude. |
| `s3.autoscaling.minReplicas` | `2` | HPA floor. | Keep ≥ 2 so a node drain cannot take the front door to zero. |
| `s3.autoscaling.maxReplicas` | `8` | HPA ceiling. Past a point more gateways only queue: the single-replica filer and the volume servers' disks are the real ceiling. | Raise for many concurrent clients, not for more throughput. |
| `s3.autoscaling.targetCPUUtilizationPercentage` | `70` | CPU target as a percentage of `s3.resources.requests.cpu`. **A target with no CPU request fails the render** — utilisation of nothing is unmeasurable. | Lower for latency headroom, higher to keep pods hot. |
| `s3.autoscaling.targetMemoryUtilizationPercentage` | `""` | Optional second metric; requires `s3.resources.requests.memory`, else the render fails. | Workloads with large in-flight buffers. |
| `s3.autoscaling.scaleDownStabilizationSeconds` | `300` | How long the HPA waits before removing a pod. Scale-up is immediate (`0s` window, +100%/30s or +2 pods/30s). | Longer for spiky ingest, shorter to reclaim capacity. |
| `s3.port` | `8333` | `-port`, the Service port, and the `VirtualService` destination port. | Only to resolve a port conflict; every client must follow. |
| `s3.metricsPort` | `9327` | `-metricsPort` on the gateway — the flag exists since 4.55 — and the Service's `metrics` port when `metrics.enabled`. | Only if 9327 collides inside the pod network namespace. |
| `s3.domainName` | `""` | **Nothing.** Kept for documentation; `weed s3` has no `-domainName` and the value is never passed to the container (§5). | Never — it cannot take effect. |
| `s3.auth.accessKey` | `seaweedfs` | `accessKey` in the generated identity JSON, and a discrete `accessKey` key in the same Secret (the MCP server's `secretKeyRef` needs flat keys). | Per site. Changing it breaks clients that hold the old key. |
| `s3.auth.secretKey` | `""` | `secretKey` in the chart-generated identity JSON, and also as a discrete `secretKey` key in the same Secret (the MCP server needs flat keys — a JSON blob cannot be referenced by `secretKeyRef`). Empty means `randAlphaNum 32` at render time — a new key on every upgrade (§4). **Fallback path only:** prefer `s3.existingConfigSecret`. | Only when you cannot create a Secret yourself — and then set it explicitly, never leave it empty. |
| `s3.existingConfigSecret` | `""` | Suppresses the chart-created Secret and makes the s3 pod mount the Secret you name here, under that name. With it set, `s3.auth.*` renders nothing (§4). **The recommended path**: the credential never enters a values document and rotation needs no Helm. **Consequence:** the chart can no longer publish the discrete `accessKey`/`secretKey`, so `mcp.s3.existingSecret` becomes required while `mcp.enabled` (the render enforces it). | Always, except throwaway deployments. |
| `s3.identities` | `[]` | Extra `identities[]` entries rendered beside the generated `admin` one — one consumer per entry, scoped per bucket with action strings such as `Read:<bucket>`, `Write:<bucket>`, `List:<bucket>`, `Tagging:<bucket>` (literal string compare: a bare verb is cluster-wide, a prefix needs a trailing `*`, an unrecognised action is silently inert — see [AUTH.md § 5](AUTH.md)). **Pin `secretKey`**: an entry with an empty one gets a key generated at render time, i.e. rotated on every upgrade. | Per-consumer credentials; the first step away from one key for the whole store. |
| `s3.iam.enabled` | `false` | Mounts an IAM document at `/etc/sw-iam/<key>` and starts the gateway with `-iam.config=`, which enables STS `AssumeRoleWithWebIdentity` (Keycloak token → temporary, role-scoped S3 credentials) via OIDC providers, roles and policies. The static identities keep working as the break-glass path. **The render fails without `existingSecret`.** | OIDC-federated S3 access, or per-role scoping that a static key cannot express. |
| `s3.iam.existingSecret` | `""` | **Required when `s3.iam.enabled`.** Secret holding the IAM document. Site-specific, so the chart never invents one. Schema: [AUTH.md § 5](AUTH.md). | Always with `iam`. |
| `s3.iam.existingSecretKey` | `iam.json` | Key inside that Secret, and the file name the gateway reads under `/etc/sw-iam`. | Rarely. |
| `s3.probes.livenessInitialDelaySeconds` | `120` | Liveness probe delay. With `periodSeconds: 20` and the failure threshold, the first kill is about four minutes after start. | Lower only if you do not need to read startup logs first. |
| `s3.probes.livenessFailureThreshold` | `6` | Consecutive failures before the container is killed. | Lower for faster self-heal; higher to preserve evidence. |
| `s3.resources` | `{}` | Requests and limits; `{}` sets none. | Always, beyond a smoke test. |

### mcp

The MCP server is the agent surface: it exposes read tools plus presigned URLs, and returns file bytes to nobody. The tool list, the no-bytes contract and client configuration are in [MCP.md](MCP.md); this is the knob reference.

| key | default | what it changes | when to change it |
|---|---|---|---|
| `mcp.enabled` | `true` | Renders the MCP Deployment, Service and (unless you own it) the bearer-key Secret. Requires `s3.enabled` — **the render fails otherwise**, because the server is an S3 client. | Only when no agent should reach the store. |
| `mcp.image.registry` | `ghcr.io/ai-solution-eng` | Prefix for the chart-side image, same rule as `image.registry`. | Air-gapped clusters: the internal mirror. |
| `mcp.image.repository` | `seaweedfs-mcp` | Image path. | Only when mirroring under a different path. |
| `mcp.image.tag` | `"0.1.0"` | Image tag. | When a new MCP build is pushed. |
| `mcp.image.pullPolicy` | `IfNotPresent` | Pull policy. | `Always` for a mutable tag. |
| `mcp.replicas` | `1` | MCP pods; stateless, so any pod can serve any request. | Agent concurrency. |
| `mcp.port` | `8080` | Container and Service port; the public `VirtualService` destination when enabled. | Only to resolve a port conflict. |
| `mcp.apiKey.existingSecret` | `""` | Secret holding the bearer keys callers must present. Empty = the chart generates one and mounts it as a file. **Consulted only while no group-key Secret is configured**: with one, the group-key file is authoritative and this set is ignored. | When you own the keys. |
| `mcp.apiKey.existingSecretKey` | `api-keys` | Key name inside that Secret, and the file name under `/etc/mcp-keys`. | Rarely. |
| `mcp.groupKeys.existingSecret` | `""` | Secret **you create** (the chart mounts it but never renders it) holding the per-team `group: key` document (one line per team; a second line for the same group is a rotation window). Mounted read-only at `/etc/mcp-group-keys` and passed as `MCP_GROUP_KEYS_FILE`. **Authoritative when set**: a listed key authenticates by itself and is scoped by its group; a presented key that is not listed is `401` even when `mcp.apiKey` lists it; the break-glass key must be listed here too (under the policy's `admins` group); and an existing-but-empty file is `503` (an authoritative revocation, not "disabled"). **Required when `identityPolicy.enabled` and `mcp.enabled`**, and setting it with `mcp.enabled: false` **or** with `identityPolicy.enabled: false` fails the render (a standalone key with no policy would get the deployment-wide access instead of a team scope). | Multi-team agent access. |
| `mcp.groupKeys.existingSecretKey` | `keys` | Key name inside that Secret, and the file name under `/etc/mcp-group-keys`. | Rarely. |
| `mcp.s3.existingSecret` | `""` | Secret carrying the server's own S3 credentials as two discrete keys (`accessKey`, `secretKey`). Empty = the chart reuses the s3-config Secret. **Required when `s3.existingConfigSecret` is set** (the render enforces it). | Whenever the chart does not own the S3 identity. |
| `mcp.presignEndpoint` | `cluster` | Which host presigned URLs are signed for: `cluster` = the in-cluster Service (agents inside the cluster), `public` = `ezua.s3VirtualService.endpoint` (laptops, gateways). A URL signed for one host fails with `SignatureDoesNotMatch` on the other. `public` fails the render when the S3 VirtualService is off. | Wherever the agent runs. |
| `mcp.presignTtlSeconds` | `900` | Default presigned-URL lifetime. | Shorter for tighter exposure. |
| `mcp.presignMaxTtlSeconds` | `3600` | Ceiling on any requested TTL. Presigned URLs **cannot be revoked early**, so the TTL is the only control. | Per security policy. |
| `mcp.maxReadBytes` | `65536` | `read_text` window ceiling (the server clamps to 1 MiB). Text is returned with an explicit truncation marker and `next_offset`. | Raise only for a use case that genuinely needs more text in context. |
| `mcp.allowWrite` | `false` | Registers `put_text` and `delete_object`. Registration is decided at process start, so a client never sees a tool the operator disabled. | Only when an agent must write. |
| `mcp.allowedBuckets` | `[]` | Bucket allowlist (comma-joined into `MCP_ALLOWED_BUCKETS`); empty = every bucket these credentials can see. Applied to **every** caller, group-scoped ones included — it is the deployment-wide ceiling on top of the identity policy. | Restricting an agent to one bucket. |
| `mcp.virtualService.enabled` | `false` | Opt-in public route for MCP clients outside the cluster. Authentication is the bearer key, deliberately **not** oauth2-proxy. | Agents outside the cluster. |
| `mcp.virtualService.endpoint` | `seaweedfs-mcp.${DOMAIN_NAME}` | Host on that route. | When the MCP hostname must differ. |
| `mcp.virtualService.istioGateway` | `istio-system/ezaf-gateway` | Gateway it attaches to; `required`. | Same as the other routes. |
| `mcp.virtualService.timeout` | `""` (omitted) | Route timeout; empty renders no `timeout` key, which Istio treats as disabled. Never `0s` (§5). | Only to hard-cap a request. |
| `mcp.resources` | `{}` | Requests and limits; `{}` sets none. | Always, beyond a smoke test. |

### identityPolicy

One group → bucket/prefix document, rendered by the chart and mounted read-only
into **both** the gate and the MCP server, so a person browsing the UI and an
agent calling a tool are admitted by the same rules. Off by default: the gate
keeps admitting `filerGate.auth.oidc.adminGroups` and agents keep the global
`mcp.allowedBuckets` allowlist. The model, the grant grammar and the failure
modes are in [IDENTITY.md](IDENTITY.md).

| key | default | what it changes | when to change it |
|---|---|---|---|
| `identityPolicy.enabled` | `false` | Renders the `<fullname>-identity-policy` ConfigMap and sets `GATE_IDENTITY_POLICY_FILE` / `MCP_IDENTITY_POLICY_FILE`. With it on, the policy replaces `adminGroups` as the gate's admission list and scopes every browser path and every MCP tool call. **The render fails** when neither `filerGate.enabled` nor `mcp.enabled` is on (the document would be mounted nowhere), with the gate on but `filerGate.auth.mode` not `oidc`, with an empty document (no `groups`, no `admins`, no `existingConfigMap`), or — while `mcp.enabled` — without `mcp.groupKeys.existingSecret`. It can be enabled for the MCP server alone (`filerGate.enabled: false`), in which case no browser is scoped. | Multi-team deployments that need per-group buckets instead of one shared view. |
| `identityPolicy.existingConfigMap` | `""` | Use an operator-owned ConfigMap instead of rendering one. The key named by `configMapKey` must hold the policy JSON; mount path and env var are identical either way. | When the document is managed outside Helm. |
| `identityPolicy.configMapKey` | `policy.json` | Key inside that ConfigMap, and the file name under `/etc/seaweedfs-identity`. | Rarely. |
| `identityPolicy.groups` | `{}` | Group name (the claim value) → list of `bucket` or `bucket/prefix` grants. `*`, `?` and `[]` glob both parts; a bare bucket covers the whole bucket; a caller's grants are the union over its groups; a prefix grant does **not** imply its bucket root. | The main setting: one entry per team. |
| `identityPolicy.admins` | `[]` | Groups with unrestricted access. They ignore grants and `deny`, may write even when also listed in `readonly`, and are admitted with no grants at all. | The operator group. |
| `identityPolicy.readonly` | `[]` | Groups that may read: `GET`, `HEAD` and `OPTIONS` are allowed and **every other method** is `403` — an allowlist, so an unlisted WebDAV verb (`MKCOL`, `MOVE`, `COPY`, `PROPPATCH`, `LOCK`, `TRACE`) fails closed instead of being classified as a read. Being an admin wins. | View-only teams. |
| `identityPolicy.deny` | `[]` | Patterns that win over every grant, matched against the bucket name **and** the full path. Admins are not subject to it. | Carve-outs inside a shared bucket. |
| `identityPolicy.uiPaths` | `[]` | Extra static paths every admitted user may fetch (a trailing `/` makes it a prefix). `/seaweedfsstatic/`, `/favicon.ico` and `/robots.txt` are always allowed. `"/"` is ignored at request time (it cannot widen anything), and an entry that overlaps the data surface — equals, sits under, **or is a prefix of** `/buckets` or `/dir` — is a **policy error**: the static allowlist is decided before the bucket check, so such an entry would disable the policy. Only canonical request paths can match it (a `..`-bearing path never takes the static branch). | A filer UI asset the default allowlist misses. |

**`resources: {}` means the chart sets no requests and no limits.** `toYaml` of an empty map renders `{}`, so nothing reserves CPU or memory for the pod and there is no limit to hit. That is the default for every component — the four SeaweedFS processes and the two chart-side services. The G2 site values are the example to copy:

| component | requests | limits |
|---|---|---|
| master | `cpu: 100m`, `memory: 256Mi` | `memory: 512Mi` |
| volume | `cpu: 200m`, `memory: 512Mi` | `memory: 1Gi` |
| filer | `cpu: 200m`, `memory: 512Mi` | `memory: 1Gi` |
| s3 | `cpu: 100m`, `memory: 256Mi` | `memory: 512Mi` |

Source: `helm/local/values.g2.yaml`. Only memory is limited there — no CPU limit, so a busy component may use spare CPU but is never throttled. The G2 file predates the gate and MCP server, so it has no resources for them; they default to `{}` like everything else.

### securityContext

| key | default | what it changes | when to change it |
|---|---|---|---|
| `securityContext.enabled` | `true` | Applies the pod- and container-level blocks below to all four workloads (and the backup job). Every workload binds only unprivileged ports, so none of it needs root. **The one dependency is the storage driver applying `fsGroup`** — a driver that ignores it leaves the pods Running but never Ready, with `permission denied` writing `/data`. | Turn **off** only on a driver that does not support `fsGroup`. |
| `securityContext.pod.runAsNonRoot` | `true` | Sets `runAsNonRoot` on the pod. **The render fails if this is true and `runAsUser` is empty** — the image's default user is root, so the container would abort at start. | Rarely. |
| `securityContext.pod.runAsUser` / `runAsGroup` | `1000` | The uid/gid the process runs as. | Match the ownership of the files already on the PVCs. |
| `securityContext.pod.fsGroup` | `1000` | Makes the PVCs writable by `runAsUser`. Requires the CSI driver to apply it — check `kubectl get csidriver -o custom-columns=NAME:.metadata.name,FSGROUP:.spec.fsGroupPolicy`: `File` and `ReadWriteOnceWithFSType` both work for RWO filesystem claims (VAST on SE G2 is the latter), `None` does not. | Only on a driver that reports `None`. |
| `securityContext.pod.fsGroupChangePolicy` | `OnRootMismatch` | Chowns only when the volume root's group is wrong, instead of on every mount. | Never, unless a driver misbehaves. |
| `securityContext.pod.seccompProfile.type` | `RuntimeDefault` | The seccomp profile required by the `restricted` profile. | Never. |
| `securityContext.container.allowPrivilegeEscalation` | `false` | Blocks setuid escalation. | Never. |
| `securityContext.container.capabilities.drop` | `["ALL"]` | Drops every Linux capability. | Never — the processes bind high ports only. |
| `securityContext.container.readOnlyRootFilesystem` | `false` | Read-only container root. Left off because compaction may write scratch files outside `/data`. | Only after confirming the pods stay healthy with it on. |

### metrics

| key | default | what it changes | when to change it |
|---|---|---|---|
| `metrics.enabled` | `true` | Publishes `-metricsPort` (9327) on the master, volume, filer **and S3 gateway Services** and declares the container ports. Before this, the first three were bound inside the pods and reachable from nowhere, and the gateway had no listener at all. | Turn off only if something conflicts on 9327. |
| `metrics.serviceMonitor.enabled` | `false` | Renders a `monitoring.coreos.com/v1` ServiceMonitor. **Off because it needs the Prometheus Operator CRDs** — on a cluster without them the release fails to install. | Clusters running the Prometheus Operator. |
| `metrics.serviceMonitor.interval` | `30s` | Scrape interval. | Match your Prometheus. |
| `metrics.serviceMonitor.additionalLabels` | `{}` | Labels so an existing Prometheus selects the object (most operators select by label). | Almost always, on clusters that use one. |
| `metrics.serviceMonitor.namespace` | `""` | Namespace for the ServiceMonitor; empty = the release namespace. | When the Prometheus CR lives elsewhere. |

All four SeaweedFS processes are covered. The gateway's listener is new in 4.55 — `weed s3` gained `-metricsPort` — and `s3.metricsPort` publishes it. The two chart-side services (gate, MCP) have no metrics endpoint; their `/healthz` and `/readyz` probe routes are the only operational surface, and both are covered by the `metrics.serviceMonitor` selector only if they ever gain a port named `metrics`.

### podDisruptionBudget

| key | default | what it changes | when to change it |
|---|---|---|---|
| `podDisruptionBudget.volume.enabled` | `true` | A PDB for the volume servers. | Never — this is what keeps a node drain to one server at a time. |
| `podDisruptionBudget.s3.enabled` | `true` | A PDB for the S3 gateway. | Never. |
| `podDisruptionBudget.master.enabled` / `filer.enabled` | `false` | PDBs for the single-replica components. **Off on purpose**: with one replica a PDB blocks every drain and the node can never be emptied. | Only if you move the filer to a shared metadata store and raise its replicas. |
| `podDisruptionBudget.*.maxUnavailable` | `1` | How many pods may be evicted at once. `maxUnavailable` rather than `minAvailable` so the budget is safe at any replica count. | Rarely; `1` is the point. |

### networkPolicy

| key | default | what it changes | when to change it |
|---|---|---|---|
| `networkPolicy.enabled` | `false` | Renders a default-deny plus explicit allows for this release's pods. Off because it only helps in a namespace that already enforces default-deny, and enabling it in a permissive namespace adds a failure mode without removing one. | Namespaces with a default-deny posture. |
| `networkPolicy.ingressGatewayNamespace` | `istio-system` | Namespace allowed to reach the filer UI (8888) and the S3 API (8333). | If the ezua gateway lives elsewhere. |
| `networkPolicy.allowFromNamespaces` | `[]` | Extra namespaces allowed to reach the filer and S3 API (app namespaces, the backup job's callers). | Any in-cluster consumer outside this namespace. |
| `networkPolicy.allowFromCIDRs` | `[]` | Extra source ranges allowed to reach the S3 API. | A load balancer in front of the gateway, or a known client range. |
| `networkPolicy.nodeCIDRs` | `[]` | **Calico applies policy to kubelet health probes.** List the node subnet here if readiness probes go unhealthy after enabling. | When probes fail after turning the policy on. |
| `networkPolicy.allowMetricsFromNamespaces` | `[]` | Namespaces allowed to scrape 9327 — a narrower door than `allowFromNamespaces`. | The Prometheus namespace. |
| `networkPolicy.allowEgressNamespaces` | `[]` | Namespaces the release may reach on **TCP 443 and 8080** for OIDC/STS key fetching. The gate pulls JWKS and discovery from the IdP; the S3 gateway pulls the provider's signing keys. Under the default-deny this egress is blocked, so **authentication fails, not just data access**. | Any `filerGate.auth.mode: oidc` or `s3.iam.enabled` deployment inside a default-deny namespace. |
| `networkPolicy.allowEgressCIDRs` | `[]` | Same egress allowance expressed as CIDRs, for an IdP outside the cluster. | Keycloak behind a load balancer, or an external IdP. |
| `networkPolicy.dnsNamespace` | `kube-system` | Where DNS egress is allowed. | Unusual DNS layouts. |

The backup CronJob is the one pod allowed general egress when the policy is on, because its destination can be anywhere.

### backup

| key | default | what it changes | when to change it |
|---|---|---|---|
| `backup.enabled` | `false` | Renders a CronJob that runs `rclone sync` against this release's own S3 API, copying **every bucket** to a remote you configure. | Any deployment whose data must survive the PVCs. |
| `backup.schedule` | `0 2 * * *` | Cron schedule. `concurrencyPolicy: Forbid` means a slow run blocks the next tick rather than overlapping it. | Match your RPO. |
| `backup.suspend` | `false` | Suspends the CronJob without removing it. | Pausing backups during a migration. |
| `backup.source.existingSecret` | `""` | **Required when enabled.** A Secret with keys `accessKey` and `secretKey` for this release's S3 identity. The chart's own `s3-config` Secret stores them inside JSON and cannot be referenced key-by-key, hence a second Secret. | Always. |
| `backup.destination.configSecret` | `""` | **Required when enabled.** A Secret with key `rclone.conf` defining the destination remote. | Always. |
| `backup.destination.remote` | `""` | **Required when enabled.** The destination, e.g. `offsite:seaweedfs-backup`. Objects land under `<remote>/current`. | Always. |
| `backup.transfers` | `8` | rclone parallelism. | Raise for large links, lower to be kind to the source. |
| `backup.checksum` | `true` | Compare by checksum rather than size+mtime. | Never turn off for a backup. |
| `backup.versioning` | `true` | Keeps replaced and deleted objects under `<remote>/_versions/<timestamp>` instead of removing them, so a bad sync is recoverable. | Turn off only if the destination cannot afford the space. |
| `backup.activeDeadlineSeconds` | `21600` | Hard cap on one run. | Raise if a full sync of your data takes longer than six hours. |
| `backup.resources` | `{}` | Job container requests/limits. | Large syncs benefit from a memory request. |

---

## 2. The exact argv each component is launched with

Every pod is started by the image ENTRYPOINT `weed` plus the `args` list in its template; the chart sets no `command:`, so `argv[1]` is the subcommand. Passing a path (`/usr/bin/weed s3`) makes `weed` treat the path as the subcommand and fail. The lists below are the rendered argv at chart defaults, with `<ns>` for the release namespace. Each flag's meaning is the one `weed <component> -h` prints on the running image; [DEPLOYMENT.md](DEPLOYMENT.md) §6 has the one-liner that prints it.

### master — `helm/templates/master.yaml`

```
weed master \
  -ip.bind=0.0.0.0 \
  -port=9333 \
  -mdir=/data \
  -ip=$(POD_NAME).seaweedfs-master.<ns>.svc.cluster.local \
  -defaultReplication=000 \
  -volumeSizeLimitMB=1000 \
  -metricsPort=9327
# when master.replicas > 1, one additional argument:
#   -peers=seaweedfs-master-0.seaweedfs-master.<ns>.svc.cluster.local:19333,...
```

- **`-ip.bind` versus `-ip`** — the first is the listener, the second is the address the master advertises to volume servers and filers. Master and volume advertise pod DNS from `POD_NAME`; the filer advertises `POD_IP`. Changing the advertised address breaks registration and peer discovery.
- **`-mdir=/data`** — raft and volume-registry state on the PVC. Without it that state would live in the container filesystem and vanish on restart.
- **`-defaultReplication` and `-volumeSizeLimitMB`** — defaults applied when a new volume is created, not a description of existing volumes.
- **`-metricsPort`** — binds a metrics listener; see §5 for why it is not reachable.
- **`-peers`** — only at `replicas > 1`, and it must be the complete set. A partial peer list fails to elect and looks like a hang.

### volume — `helm/templates/volume.yaml`

```
weed volume \
  -ip.bind=0.0.0.0 \
  -port=8080 \
  -dir \
  /data \
  -max \
  0 \
  -minFreeSpacePercent=1 \
  -compactionMBps=50 \
  -readMode=proxy \
  -ip=$(POD_NAME).seaweedfs-volume.<ns>.svc.cluster.local \
  -master=seaweedfs-master:9333 \
  -metricsPort=9327
# -dataCenter=... and -rack=... are appended only when the values are set
```

- **`-dir /data` and `-max 0` are two argv items each** — the template passes `-dir` and `/data` separately, same for `-max`. Dropping the `/data` item points the volume store at the container filesystem, which is the one mistake that loses data silently.
- **`-master=` is the flag name** — not `-mserver=`. The value is the master Service, not a pod name.
- **`-max`** — quoted by the template, so `0` arrives as a string; SeaweedFS reads it as "auto-size from free disk ÷ volume size", not "unlimited" (see `volume.maxVolumes` in § 1).
- **`-dataCenter` / `-rack`** — omitted when empty. They are the coordinates the master needs to satisfy `100`- and `010`-class replication; leaving them empty is correct for a single rack and fatal for placement that needs them.

### filer — `helm/templates/filer.yaml`

```
weed filer \
  -ip.bind=0.0.0.0 \
  -port=8888 \
  -master=seaweedfs-master:9333 \
  -defaultReplicaPlacement=000 \
  -dirListLimit=100000 \
  -ip=$(POD_IP) \
  -metricsPort=9327
```

- **`-defaultReplicaPlacement` comes from `master.defaultReplication`** — one value, two flags, on two components. Changing the value rolls both.
- **`-dirListLimit=100000` is hardcoded**, not a value; it bounds one directory listing.
- **`-ip=$(POD_IP)`** — the filer advertises its pod IP, not a DNS name, unlike master and volume.
- **The LevelDB store is enabled by environment, not by a flag** (§3). There is no `-defaultStoreDir` on `weed filer`.
- **No gRPC flag exists here** — the process derives its gRPC listener as `port + 10000`, i.e. 18888. That is why `filer-client` must publish both ports, and why the S3 gateway hangs when only 8888 is published.

### s3 — `helm/templates/s3.yaml`

```
weed s3 \
  -port=8333 \
  -filer=seaweedfs-filer-client:8888 \
  -config=/etc/sw/seaweedfs_s3_config \
  -metricsPort=9327            # only when metrics.enabled
  # -iam.config=/etc/sw-iam/iam.json   # only when s3.iam.enabled
```

**The gateway's flag set is the 4.55 one, not the 4.23 one.** 4.23 accepted only `-port`, `-filer` and `-config`; 4.55 defines those plus `-metricsPort`, `-iam.config`, `-iam.readOnly`, `-domainName`, `-port.grpc`, `-externalUrl` and more, so the two extra args above are legal. What has **not** changed: an unknown flag aborts the process during parsing (`flag provided but not defined`) before it binds a socket, which is why the gateway once ran, logged nothing and never listened on 8333. `-ip.bind` is still not an `s3` flag.

- **`-filer` points at the `-filer-client` Service**, not at the headless filer Service: the gateway needs both 8888 and 18888 reachable there.
- **`-config`** is the mounted Secret file, read when the process starts. Treat a credential change as needing an s3 restart ([OPERATIONS.md § 5](OPERATIONS.md#5-key-rotation)).
- **`-metricsPort` is conditional** — rendered only when `metrics.enabled`, because a listener on a port nothing publishes is a knob with no effect.
- **`-iam.config` is conditional** — rendered only when `s3.iam.enabled`, and it points at the mounted IAM document (`/etc/sw-iam/<s3.iam.existingSecretKey>`). The static identities in `-config` remain valid alongside it.

---

## 3. Environment variables and mount paths

Every environment variable the chart sets, and every mount path.

| variable | set on | source | why |
|---|---|---|---|
| `POD_NAME` | master, volume | `fieldRef: metadata.name` | feeds `-ip=$(POD_NAME).<service>.<ns>.svc.cluster.local`, so each replica advertises its own DNS name. |
| `POD_IP` | filer | `fieldRef: status.podIP` | feeds `-ip=$(POD_IP)`; the filer advertises the pod IP. |
| `WEED_LEVELDB2_ENABLED` | filer | literal `"true"` | enables the embedded LevelDB metadata store, which then lives on `/data`. |
| `UPSTREAM_URL` | filer-gate | literal, `http://<fullname>-filer-client.<ns>.svc.cluster.local:<filer.port>` | the proxy target. The gate fails to start without it rather than proxying somewhere unintended. |
| `GATE_AUTH_MODE` | filer-gate | `filerGate.auth.mode` | `key` or `oidc`. An unknown value makes the gate refuse to serve (503) — it never falls back to `key`. |
| `GATE_ADMIN_KEY_FILE` | filer-gate | literal `/etc/filer-gate/<adminKeyKey>` | the key is read from a **file** so a Secret rotation reaches a running pod without a restart. |
| `PCAI_OIDC_ENV_PREFIX` | filer-gate | literal `FILERGATE` | namespaces the fleet OIDC modules: their `OIDC_*` / `OIDC_SSO_*` names become `FILERGATE_OIDC_*` / `FILERGATE_OIDC_SSO_*`. |
| `FILERGATE_OIDC_ENABLED`, `FILERGATE_OIDC_ISSUER`, `FILERGATE_OIDC_AUDIENCE`, `FILERGATE_OIDC_JWKS_URL` | filer-gate | `filerGate.auth.oidc.*` | the fleet modules' names, prefixed by `PCAI_OIDC_ENV_PREFIX`. Rendered **only in `oidc` mode**. **An empty `FILERGATE_OIDC_AUDIENCE` in `oidc` mode makes the gate refuse to serve (503)** instead of falling back to the shared platform client id `ua` — see [AUTH.md](AUTH.md) §3. |
| `GATE_OIDC_GROUPS_CLAIM`, `GATE_OIDC_ADMIN_GROUPS` | filer-gate | `filerGate.auth.oidc.groupsClaim` / `.adminGroups` | the gate's **own** knobs stay unprefixed, like `GATE_AUTH_MODE`. The `FILERGATE_OIDC_*` forms are accepted by the app as a fallback, not rendered. |
| `FILERGATE_OIDC_SSO_*` | filer-gate | `filerGate.auth.oidc.sso.*` | rendered only in `oidc` mode. The client secret arrives via `secretKeyRef`, never as a literal. |
| `FILERGATE_OIDC_SSO_AUTHORIZATION_ENDPOINT`, `FILERGATE_OIDC_SSO_TOKEN_ENDPOINT` | filer-gate | `filerGate.auth.oidc.sso.authorizationEndpoint` / `.tokenEndpoint` | rendered **only when the value is non-empty** (both default `""`): an unset one leaves that endpoint to discovery, both set skips discovery, and the token one is the endpoint the pod itself calls. |
| `GATE_BRANDING_*` | filer-gate | `filerGate.branding.*` | rendered only when `branding.enabled`. |
| `GATE_ALLOW_QUERY_KEY` | filer-gate | env only (not chart-rendered), default `1` | keeps the legacy `?key=<key>` channel on `GET` (`mode: key` only). `0`/`false` closes it entirely — the parameter is then ignored (it is **always** stripped before the filer sees it regardless). Responses authenticated that way are `Cache-Control: no-store` + `Referrer-Policy: no-referrer`. See [AUTH.md](AUTH.md) §2. |
| `GATE_LOGIN_MAX_ATTEMPTS` | filer-gate | env only, default `5` | failed admin-key attempts per client host inside 60 s → **429 + `Retry-After`**, refusal doubling to a 5-minute cap; the login form and Bearer/Basic/`?key=` share one table. A live signed session cookie is honoured even while the host is throttled. See [AUTH.md](AUTH.md) §2. |
| `GATE_BREAK_GLASS_USERNAME` | filer-gate | env only, default empty | HTTP Basic break-glass pinned to this exact username (constant-time); empty = any username (the documented contract). See [AUTH.md](AUTH.md) §2. |
| `FILERGATE_OIDC_URL_HOST_ALLOWLIST` | filer-gate | env only, default unset | comma-separated host suffixes for **every** outbound OIDC fetch (JWKS, discovery, token exchange, SSO server-side exchange) — a host outside the list is refused; unset = scheme rules only (https anywhere; http only to private/in-cluster targets; `file://` refused). Applies to both vendored OIDC modules. See [AUTH.md](AUTH.md) §3. |
| `GATE_IDENTITY_POLICY_FILE` | filer-gate | literal `/etc/seaweedfs-identity/<identityPolicy.configMapKey>`, only when `identityPolicy.enabled` | the shared group → bucket/prefix document. A **file**, so an edited ConfigMap reaches the running pod with no restart; unset means the policy is disabled and `GATE_OIDC_ADMIN_GROUPS` remains the admission list. |
| `MCP_API_KEYS` | mcp | `secretKeyRef` → the bearer-key Secret | boot-time fallback for the deployment key set. Consulted **only while no group-key file is configured** (`MCP_GROUP_KEYS_FILE` is then authoritative). |
| `MCP_API_KEYS_FILE` | mcp | literal `/etc/mcp-keys/<existingSecretKey>` | the file copy of the deployment key set, re-read per request; wins over the env value. Ignored while a group-key file is configured. |
| `MCP_IDENTITY_POLICY_FILE` | mcp | literal `/etc/seaweedfs-identity/<identityPolicy.configMapKey>`, only when `identityPolicy.enabled` | the same document the gate reads, applied to each caller's tool calls. |
| `MCP_GROUP_KEYS_FILE` | mcp | literal `/etc/mcp-group-keys/<groupKeys.existingSecretKey>`, only when `mcp.groupKeys.existingSecret` | the `group: key` file: which team key resolves to which policy group. Re-read per request. |
| `S3_ENDPOINT` | mcp | literal, the in-cluster S3 Service URL | the gateway the tools call. |
| `S3_PUBLIC_ENDPOINT` | mcp | literal, only when `ezua.s3VirtualService.enabled` | the host public presigned URLs are signed for. |
| `S3_REGION` | mcp | literal `us-east-1` | SigV4 region for the gateway. |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | mcp | `secretKeyRef` (`accessKey`, `secretKey`) | the server's own S3 credentials — discrete keys, because the s3-config Secret keeps them inside JSON. |
| `MCP_PRESIGN_ENDPOINT`, `MCP_PRESIGN_TTL`, `MCP_PRESIGN_MAX_TTL`, `MCP_MAX_READ_BYTES`, `MCP_ALLOW_WRITE`, `MCP_ALLOWED_BUCKETS` | mcp | the matching `mcp.*` values | see [MCP.md](MCP.md) §4 and [../mcp/README.md](../mcp/README.md). |
| `MCP_HOSTNAME` | mcp | `mcp.virtualService.endpoint`, only when the public route is on | DNS-rebinding Host pinning for the public route. |
| `MCP_REQUIRE_API_KEYS` | mcp | env only, default **on** (this server) | mandatory-auth: no API keys configured → the server **refuses to start** and `/mcp` answers **503**; `0`/`false` restores the keyless development mode (local use only — the shared module's fleet-wide default stays open). The chart always wires the key Secret, so a chart deployment is unaffected. See [MCP.md](MCP.md) §4. |
| `MCP_CALLER_TRUSTED_CIDRS` | mcp | env only, default empty | comma-separated CIDRs of trusted proxy peers; unset = **trust nobody**. Gates `X-MCP-Caller` attribution and the forwarded token. |
| `MCP_TRUST_FORWARDED_TOKEN` | mcp | env only, default `trusted` | `X-Auth-Request-Access-Token` policy: `trusted` = honoured only from a peer in `MCP_CALLER_TRUSTED_CIDRS`; `any` = legacy unconditional (one loud warning per process); `none` = ignore the header; unknown value treated as `trusted`. |

Every knob above that says "env only" is read at process start by the service (changing one means rolling the pod); the chart renders none of them as of this version — chart wiring is queued for the next packaging wave. Beyond the table there is no `extraEnv` value: a tuning knob that is not a chart value cannot be injected without editing a template or patching the Deployment.

| path | component | backing | contents |
|---|---|---|---|
| `/data` | master, volume, filer | the `data` PVC claim (`ReadWriteOnce`, one per replica) | master: raft and volume registry (`-mdir`). volume: the needles (`-dir`). filer: the LevelDB namespace. |
| `/etc/sw` (readOnly) | s3 | Secret `<fullname>-s3-config`, key `seaweedfs_s3_config` | the identity JSON, addressed as `/etc/sw/seaweedfs_s3_config` by `-config`. |
| `/etc/sw-iam` (readOnly) | s3, when `s3.iam.enabled` | Secret `s3.iam.existingSecret` | the IAM document (STS providers/roles/policies), addressed as `/etc/sw-iam/<existingSecretKey>` by `-iam.config`. |
| `/etc/filer-gate` (readOnly) | filer-gate | Secret `<fullname>-filer-gate` (or `filerGate.auth.existingSecret`) | the admin key, plus the SSO client secret in `oidc` mode. |
| `/etc/mcp-keys` (readOnly) | mcp | Secret `<fullname>-mcp` (or `mcp.apiKey.existingSecret`) | the bearer keys, re-read per request. |
| `/etc/seaweedfs-identity` (readOnly) | filer-gate **and** mcp, when `identityPolicy.enabled` | ConfigMap `<fullname>-identity-policy` (or `identityPolicy.existingConfigMap`) | the identity policy JSON, addressed as `/etc/seaweedfs-identity/<configMapKey>`. Mounted **without** `subPath` so the kubelet refreshes an edited document in place. |
| `/etc/mcp-group-keys` (readOnly) | mcp, when `mcp.groupKeys.existingSecret` | Secret `mcp.groupKeys.existingSecret` | the `group: key` lines, addressed as `/etc/mcp-group-keys/<existingSecretKey>`. |

The S3 gateway has no PVC: it is stateless, and everything it stores goes through the filer to the volume servers. Confirm on first deploy that the filer's LevelDB directory really landed under `/data` — the check is in [DEPLOYMENT.md](DEPLOYMENT.md) §2.

---

## 4. The S3 identity config

The gateway's authentication is a JSON identity file. There is no user database and no per-object ACL. Since 0.2.0 the chart can render **extra identities** (`s3.identities[]`) and, opt-in, an **IAM document** that enables STS federation (`s3.iam`); both are described below, and the full identity model — including how it relates to the UI's admin key and OIDC — is in [AUTH.md](AUTH.md).

**Recommended pattern: you own the Secret, the chart only names it.** Set `s3.existingConfigSecret` and create the object out of band — the credential never appears in a values document (which is what gets pasted into an editor, attached to a ticket, or packaged into a chart), and rotation is `kubectl apply` + `kubectl rollout restart` with no Helm run at all. The chart-generated Secret below is the fallback for throwaway deployments.

### The JSON the chart writes

```json
{
  "identities": [
    {
      "name": "admin",
      "credentials": [
        { "accessKey": "seaweedfs", "secretKey": "<the key>" }
      ],
      "actions": ["Admin", "Read", "Write"]
    }
  ]
}
```

Schema: `identities[]` holds one object per credential set — `name` is a label, `credentials[]` holds `accessKey`/`secretKey` pairs, `actions[]` is what that identity may do. By default the chart writes exactly one identity named `admin` with exactly one credential: access key `s3.auth.accessKey`, secret `s3.auth.secretKey` or `randAlphaNum 32` when that value is empty (`helm/templates/s3-secret.yaml`). Each `s3.identities[]` entry appends one more identity in the same shape — `accessKey` defaults to the entry's `name`, `secretKey` is generated when empty (**pin it**), and `actions` defaults to `["Read", "Write", "List"]`.

### Where it lives

| item | value |
|---|---|
| Secret name | `<fullname>-s3-config` — for release `seaweedfs`, `seaweedfs-s3-config` |
| Key | `seaweedfs_s3_config` |
| Type | `Opaque`, written as `stringData` |
| Mount | `/etc/sw/seaweedfs_s3_config`, readOnly, from `/etc/sw` |
| Consumed by | `weed s3 -config=/etc/sw/seaweedfs_s3_config` |

### What the actions mean here

**The generated `admin` identity is granted `["Admin", "Read", "Write"]` and nothing else** — full control of the whole store, no bucket scoping. In this deployment that means:

- **`Read`** — object and bucket reads: `get_object`, `head_object`, `list_objects_v2`. The smoke test's read and list steps run under it.
- **`Write`** — `put_object`, multipart upload, delete. The test's create, put, multipart and cleanup steps run under it.
- **`Admin`** — the administrative surface (bucket-level and gateway-configuration operations) rather than per-object data access.
- **The practical consequence** — the admin credential reaches every bucket. A consumer that needs narrower rights gets its own `s3.identities[]` entry with bucket-scoped actions (`Read:team-a`, `Write:team-a`, …), or a role through the STS document below. The `actions[]` list is where the restriction goes; there is still no per-object ACL.

### Extra identities, scoped per bucket

`s3.identities[]` renders one additional identity per entry beside the generated `admin` one — one consumer per entry:

```yaml
s3:
  identities:
    - name: team-a
      accessKey: team-a
      secretKey: "<pin this>"
      actions: ["Read:team-a", "Write:team-a", "List:team-a"]
```

| field | default | meaning |
|---|---|---|
| `name` | — | label for the identity; also the default `accessKey` |
| `accessKey` | the entry's `name` | the access key the consumer signs with |
| `secretKey` | generated | **pin this.** An empty value is generated at render time, so every `helm upgrade` rewrites the Secret and breaks that consumer |
| `actions` | `["Read", "Write", "List"]` | action strings; scope to a bucket with `Read:<bucket>`, `Write:<bucket>`, `List:<bucket>`, `Tagging:<bucket>`, or use the unscoped forms for whole-store rights |

*Why bucket-scoped actions and not per-bucket ACLs:* SeaweedFS's identity file is the only authorisation surface the gateway has. Scoped actions are enough to give a team its own bucket; they cannot express "read this prefix and nothing else", and there is no UI or API for managing them — they are values, and a change is a Secret rewrite plus a gateway restart.

### STS and the IAM document

`s3.iam.enabled: true` mounts an IAM document from `s3.iam.existingSecret` (key `s3.iam.existingSecretKey`, default `iam.json`) at `/etc/sw-iam/` and starts the gateway with `-iam.config=`. That document declares OIDC providers, roles and policies, which enables STS `AssumeRoleWithWebIdentity`: a Keycloak token is exchanged for **temporary, role-scoped** S3 credentials, so the caller never holds a long-lived key.

- **The document is site-specific** and the render **fails** without `s3.iam.existingSecret`; the chart never invents one.
- **The static identities keep working.** `-config` is still passed, so the admin key (or a scoped identity) remains the break-glass path if the IAM document is wrong or Keycloak is unreachable.
- **Read at process start.** Like the identity config, an IAM-document edit needs a gateway restart ([OPERATIONS.md](OPERATIONS.md) §5).
- **Schema and Keycloak setup:** [AUTH.md § 5](AUTH.md) points at `tests/oidc/README.md` (marked gap — see that section) and at `tests/oidc/verify_sts.py` for the end-to-end check.

### Bringing your own identity file

Set `s3.existingConfigSecret` to a non-empty value and the chart stops rendering the Secret — `helm/templates/s3-secret.yaml` is gated on `not .Values.s3.existingConfigSecret`. Your Secret must use the key `seaweedfs_s3_config`, because the mount path and the `-config` flag are hardcoded, not values.

The name the pod mounts is resolved by the `seaweedfs.s3SecretName` helper in `helm/templates/_helpers.tpl` from **the same key**, so the Secret can be called whatever you set `s3.existingConfigSecret` to. (`s3.existingSecret` is still honoured as a legacy alias for the same purpose.)

**Pick a name that cannot collide with the chart's own.** The chart-managed Secret is `<fullname>-s3-config`, and for a release named `seaweedfs` that resolves to `seaweedfs-s3-config` — exactly the name people reach for. It works today (with `existingConfigSecret` set the chart renders no Secret at all), but it leaves a trap: if the release ever goes back to rendering its own Secret, Helm **creates or deletes that object by name** and your credential goes with it. Use a distinct name such as `seaweedfs-s3-identity`.

Verify the mount before you rely on it:

```bash
helm template seaweedfs helm -f /tmp/values.rendered.yaml | grep -A2 'secretName'
```

### The rotation consequence of an empty `s3.auth.secretKey`

