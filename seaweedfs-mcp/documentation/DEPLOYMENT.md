# SeaweedFS on HPE Private Cloud AI — Deployment Guide

Chart: `seaweedfs` v0.4.0 (tree; live on SE G2: chart 0.3.1) · Image: `chrislusf/seaweedfs:4.55` · Namespace: `seaweedfs` · Site: SE G2

Deploying, upgrading and uninstalling the release, plus the failure modes that were actually hit while bringing it up. For the *why* behind the objects, read [ARCHITECTURE.md](ARCHITECTURE.md); for day-2 procedures, [OPERATIONS.md](OPERATIONS.md); for the layer-by-layer proof that a deployment works, [VERIFICATION.md](VERIFICATION.md).

---

## 1. Architecture

Three StatefulSets own persistent storage; the S3 gateway, the filer gate and the MCP server are stateless Deployments. Three volume servers with `001` replication keep two copies of every volume, on two different servers in the same rack.

| Workload | Kind | Replicas | Ports | PVC | Holds |
|---|---|---|---|---|---|
| `seaweedfs-master` | StatefulSet | 1 | 9333 / 19333 | `data-seaweedfs-master-0` (5Gi) | Volume registry / raft metadata |
| `seaweedfs-volume` | StatefulSet | 3 | 8080 / 18080 | `data-seaweedfs-volume-{0,1,2}` (1Ti each; expanded from 100Gi in place 2026-12-18) | **The actual bytes** (needles) |
| `seaweedfs-filer` | StatefulSet | 1 | 8888 / 18888 | `data-seaweedfs-filer-0` (10Gi) | Namespace + LevelDB metadata |
| `seaweedfs-s3` | Deployment | 1 (chart default 2) | 8333 / 9327 | **none** | Nothing — stateless translator |
| `seaweedfs-filer-gate` | Deployment | 1 | 8080 | **none** | Nothing — authenticated proxy in front of the filer UI |
| `seaweedfs-mcp` | Deployment | 1 | 8080 | **none** | Nothing — metadata and presigned URLs for agents |

Request path for a single `put_object`:

```
client -> VirtualService seaweedfs-s3 -> Service :8333 -> s3 pod
   s3 -> filer-client :8888/:18888   (writes path->fileID into LevelDB)
   s3 -> master :9333                (which volume holds the fileID?)
   s3 -> volume :8080                (writes the bytes to /data)
```

**Durability.** The volume and filer PVCs are the two load-bearing claims. Losing the volume claims loses bytes (except where a replicated copy survives on another volume server); losing the filer claim loses the namespace, which makes every needle unaddressable even though the bytes are intact. The master PVC is the least critical — volume servers re-register on startup. With `001` there are two copies per volume, which protects against a volume *server* failure but not against losing the filer claim, and not against losing the namespace. The full failure matrix is in [ARCHITECTURE.md § 5](ARCHITECTURE.md#5-failure-matrix). Claims on `gl4f-filesystem` can be expanded online in place (`kubectl patch pvc`, no pod restart, no data moved); see [OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling).

---

## 2. Deploying

### Prerequisites

| Requirement | Detail |
|---|---|
| RWO storage class | `gl4f-filesystem` (VAST) is the PCAI default; override with `storageClass` |
| Istio gateway | `istio-system/ezaf-gateway` — both VirtualServices attach to it |
| oauth2-proxy provider | in `istio-system`; the UI `AuthorizationPolicy` names it |
| Write access to `istio-system` | the `AuthorizationPolicy` is created **there**, not in the release namespace |
| Kyverno | **not required.** The `hpe-ezua` vendor labels are applied by the chart's label helper; a platform ClusterPolicy that patches them is a no-op here |
| DNS + certificate for both hosts | `seaweedfs.<domain>` and `seaweedfs-s3.<domain>` (plus `seaweedfs-mcp.<domain>` only if `mcp.virtualService.enabled`) |
| The two chart-side images | `ghcr.io/ai-solution-eng/seaweedfs-filer-gate:v<chart-version>` and `ghcr.io/ai-solution-eng/seaweedfs-mcp:v<chart-version>` — published by `./automation.sh <version>` ([../helm/PORTING.md](../helm/PORTING.md) § 7). The images for the chart version you are deploying must exist in the registry (the GHCR packages are public, so the cluster needs no pull secret); a missing tag puts that Deployment in `ImagePullBackOff`, and `--set filerGate.enabled=false --set mcp.enabled=false` is the fallback |
| Keycloak client | only for `filerGate.auth.mode: oidc` — see *Keycloak client* below |

### Credentials: what the chart creates, and what you create

The default install needs **no new Secret** — the chart generates the gate admin key and the MCP bearer keys. You create Secrets only for the paths that hand a credential to something else.

**But prefer to own the gate key.** A chart-generated key is only stable across upgrades when Helm can read the live Secret through `lookup()`, i.e. on a real `helm upgrade`. A deployment path that renders the chart offline and applies the result (`helm template | kubectl apply`, a PCAI import that templates before applying) gets an EMPTY `lookup()` on every render, so `randAlphaNum` mints a **new admin key each time** — silently invalidating saved keys and every live session. Create the Secret yourself and point `filerGate.auth.existingSecret` at it; the chart then renders no key Secret at all:

```bash
kubectl create secret generic seaweedfs-filer-gate-admin -n <ns> \
  --from-literal=admin-key="$(openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | cut -c1-40)"
```

The same caveat applies to the MCP bearer keys (`mcp.apiKey.existingSecret`) if their value is not regenerated by your pipeline.

| Secret | Created by | Read it with | Notes |
|---|---|---|---|
| `<fullname>-filer-gate` | chart, `randAlphaNum 40`, stable across upgrades ONLY under a real `helm upgrade` (`lookup()`) — see the warning above, prefer `filerGate.auth.existingSecret` | `kubectl get secret seaweedfs-filer-gate -n seaweedfs -o jsonpath='{.data.admin-key}' \| base64 -d` | the gate's admin key; in `oidc` mode it also holds `clientSecret`. File-mounted, so rotation needs no restart |
| `<fullname>-mcp` | chart, `randAlphaNum 40`, stable | `… -o jsonpath='{.data.api-keys}' \| base64 -d` | bearer keys for MCP clients; file-mounted |
| `<fullname>-s3-config` | chart, unless `s3.existingConfigSecret` | `… -o jsonpath='{.data.seaweedfs_s3_config}' \| base64 -d` | the identity JSON, plus discrete `accessKey`/`secretKey` for the MCP server |
| `s3.iam.existingSecret` | **you**, when `s3.iam.enabled` | — | the IAM document (STS providers/roles/policies). **The render fails without it.** Schema: [AUTH.md § 5](AUTH.md) |
| `mcp.s3.existingSecret` | **you**, when `s3.existingConfigSecret` is set | — | `accessKey` and `secretKey` for the MCP server. **The render fails without it** in that combination |
| `mcp.groupKeys.existingSecret` | **you**, when `identityPolicy.enabled` and `mcp.enabled` | — | the per-team `group: key` document (one line per team; a duplicate group line is a rotation window). **Authoritative when set**: a presented key that is not listed is `401` even if the deployment key set carries it, so list the **break-glass key** here too (under the policy's `admins` group), and note that an emptied file is `503`, not "group keys off". **The render fails without it** in that combination, and fails with it when `identityPolicy.enabled: false`. Model: [IDENTITY.md](IDENTITY.md) § 5 |

The `NOTES.txt` printed by the release repeats the two read commands, so the first operator does not have to guess the Secret names.

### Keycloak client, for `filerGate.auth.mode: oidc`

Only needed when the UI should stop prompting for the admin key. The mode, the postures and the credential model are in [AUTH.md](AUTH.md); this is the setup sequence.

1. **Create (or reuse) a confidential client** in the `UA` realm. Prefer a client **for this deployment** over the shared platform `ua` client — the gate checks the token's audience, and a shared client means a token minted for any other `ua` app would also authenticate here.
2. **Add the redirect URI exactly:** `https://<ezua.virtualService.endpoint>/oauth/oidc/callback` — for the default host, `https://seaweedfs.<domain>/oauth/oidc/callback`. A mismatch is an `invalid_redirect_uri` at the Keycloak login page, not a gate error.
3. **Store the client secret** under key `clientSecret` in the gate Secret, or in your own Secret named by `filerGate.auth.oidc.sso.clientExistingSecret`. Never put it in the values.
4. **Set the values:** `filerGate.auth.mode: oidc`, `issuer` (public realm URL), `audience` (the client id from step 1 — **an empty `audience` makes the gate refuse to serve with 503**, fail-closed on purpose; see §6), `groupsClaim` if the realm does not use `groups`, and `sso.providerUrl` (the in-cluster discovery URL — the public issuer is only claim-compared, never fetched). Then the **admission list**: either `adminGroups` (at least one group — everyone in it sees the whole filer) **or** `identityPolicy.enabled` (the policy admits any user whose groups carry a grant and scopes each one to their buckets/prefixes; `adminGroups` is then not consulted and may be empty). The render fails only when **both** are absent, because that is a lockout. See [IDENTITY.md](IDENTITY.md).
5. **Turn the platform SSO off for this host:** `ezua.authorizationPolicy.enabled: false`. The render **fails** if both are on, because the browser would loop between two SSO flows.
6. **Upgrade and read the gate logs** for the OIDC banner; a misconfigured provider logs the reason rather than failing silently. The admin key still works as break-glass.

### STS / IAM (optional)

1. Write the IAM document (OIDC provider, roles, policies) following `tests/oidc/README.md`; store it in a Secret under the key named by `s3.iam.existingSecretKey` (default `iam.json`).
2. Set `s3.iam.enabled: true` and `s3.iam.existingSecret: <that Secret>`. The gateway restarts with `-iam.config=` and STS `AssumeRoleWithWebIdentity` becomes available; the static identities keep working.
3. Verify end to end with `python3 tests/oidc/verify_sts.py` — its module docstring lists the required environment (`KEYCLOAK_TOKEN_URL`, `KEYCLOAK_CLIENT_ID`, `STS_ROLE_ARN`, `S3_ENDPOINT`, `S3_BUCKET`). It exits 0 on pass or on skip, 1 on failure.

**The document schema lives in [`tests/oidc/README.md`](../tests/oidc/README.md)**, with a fill-in example at [`tests/oidc/iam-keycloak.example.json`](../tests/oidc/iam-keycloak.example.json). It is deliberately not reproduced in this guide: the schema is site-specific and a second copy would drift.

### CLI

```bash
cd helm
export DOMAIN_NAME=pcai-se-ai-application.hst.rdlabs.hpecorp.net
export S3_SECRET_KEY=$(openssl rand -hex 32)
envsubst '${DOMAIN_NAME}' < local/values.g2.yaml > /tmp/values.g2.rendered.yaml
helm upgrade --install seaweedfs . -n seaweedfs --create-namespace \
  -f /tmp/values.g2.rendered.yaml --set-string s3.auth.secretKey="$S3_SECRET_KEY"
```

`envsubst` is restricted to `${DOMAIN_NAME}` on purpose — an unrestricted `envsubst` also substitutes every other `${...}` it finds. `--set-string` is deliberate: `--set` coerces and would mangle a numeric-looking key, and it keeps the real key out of any file.

### PCAI UI

Import the packaged chart via **AI Essentials → Tools & Frameworks → Import Framework**, then paste `local/values.g2.yaml` **as-is** — the PCAI values editor resolves `${DOMAIN_NAME}` itself. Do **not** `envsubst` for the UI path; only the CLI path needs it. Replace the `s3.auth.secretKey` placeholder by hand before pasting.

On PCAI the pasted values **replace** the chart's `values.yaml` entirely rather than overlaying it, which is why the site file is a complete document. Keep it complete: a paste that drops a key silently reverts that key to the chart default.

### Packaging the artifact

`./automation.sh <version>` is the only supported way to build a release. It is one command because a release is not just a tarball:

```bash
./automation.sh 0.4.0        # from the package root
```

It bumps `Chart.yaml` `version:` and the two **chart-side** image refs (`filerGate.image.*`, `mcp.image.*`) in `values.yaml`, both shipped profiles and any `helm/local` site file; builds and pushes `ghcr.io/ai-solution-eng/seaweedfs-{filer-gate,mcp}:v<version>`; packages the chart and normalises `seaweedfs-<version>.tgz` to `seaweedfs-<version>.tar.gz` at mode 775; runs the full suite, including the check that the packaged tarball matches the tree; and prunes older archives. **A hand-run `helm package` is not equivalent** — it emits a `.tgz` under whatever version `Chart.yaml` already carries, bumps nothing, builds and pushes no image, and runs no test, so the artifact can disagree with the tree it came from while the chart points at an image tag nobody published.

Options that matter: `--no-build` (images already published for this version), `--no-push`, `--no-prune`, `--skip-tests` (not recommended — the tarball check is part of the suite), `--dry-run` (show the bump diff, change nothing). `REGISTRY=` overrides the registry/org for an air-gapped mirror; `TAG_PREFIX=` drops the `v` from the image tag.

`helm/.helmignore` excludes `local/` and `PORTING.md`, so site values — including the S3 secret key — cannot enter the tarball. Verify after packaging, before the file leaves the machine:

```bash
tar tzf seaweedfs-<version>.tar.gz | grep -E 'local/|PORTING' || echo 'clean'
```

Package from this tree, always: `Chart.yaml` `version:` is the chart version the artifact carries, while `appVersion` stays on the upstream SeaweedFS release (`4.55`) and is **not** the chart version — it feeds the `app.kubernetes.io/version` label and is the fallback for an empty `image.tag`. That is also why `automation.sh` does its own targeted bump instead of calling `bump_version.sh`: the latter moves every `tag:` and `appVersion` to the release number, which would point the chart at a SeaweedFS image that does not exist.

### First-deploy checks

- **Filer LevelDB on the PVC.** Confirm the metadata store landed on the claim, not the container filesystem: `kubectl exec -n seaweedfs seaweedfs-filer-0 -- ls -la /data`. If the leveldb directory is not under `/data`, pin it with a `filer.toml` (`[leveldb2] enabled = true`, `dir = /data/filerldb2`) before putting data in.
- **Both filer ports published.** `kubectl get endpoints -n seaweedfs seaweedfs-filer-client` must show `8888` **and** `18888`. The second is what silently breaks the S3 gateway (§ 6).
- **The gate and MCP pods are Ready.** `kubectl get pods -n seaweedfs -l app.kubernetes.io/part-of=seaweedfs` must include `seaweedfs-filer-gate-*` and `seaweedfs-mcp-*` as `1/1 Running`. `ImagePullBackOff` there means the image for **this chart version** is not in the registry — run `./automation.sh <version>` or disable the component ([../helm/PORTING.md](../helm/PORTING.md) § 7).
- **Path-style addressing is mandatory.** The S3 endpoint is a single host with no wildcard DNS or certificate, so virtual-hosted-style (`bucket.host`) addressing cannot work: boto3 `Config(s3={'addressing_style': 'path'})`, rclone `force_path_style = true`, Spark `fs.s3a.path.style.access: true`. See [CLIENTS.md](CLIENTS.md).
- **Upload size.** Both route timeouts are disabled by default (`ezua.s3VirtualService.timeout` and `ezua.virtualService.timeout`), but confirm whatever sits in front of the ezua gateway (load balancer, proxy) does not impose its own body-size or idle-timeout limit before promising large uploads.

### Enabling the MCP server (opt-in)

`mcp.enabled` is `true` in `values.yaml` (the server is a chart-side image like the gate), and a site profile only turns it on together with the Secret below: `helm/local/values.g2.yaml` now carries `mcp.enabled: true` and `mcp.s3.existingSecret: seaweedfs-mcp-s3`. The steps are the same for any site.

1. **Create the discrete-keys Secret.** The MCP server reads its S3 credentials as two separate keys, `accessKey` and `secretKey`, from the Secret named by `mcp.s3.existingSecret`. That Secret is **required whenever `s3.existingConfigSecret` is set**, because the chart does not own your identity Secret and cannot publish flat keys from the JSON — the render fails without it. Extract the pair from the identity document you already deployed:

   ```bash
   kubectl create secret generic seaweedfs-mcp-s3 -n <ns> \
     --from-literal=accessKey="$(kubectl get secret seaweedfs-s3-identity -n <ns> \
         -o jsonpath='{.data.seaweedfs_s3_config}' | base64 -d \
         | jq -r '.identities[0].credentials[0].accessKey')" \
     --from-literal=secretKey="$(kubectl get secret seaweedfs-s3-identity -n <ns> \
         -o jsonpath='{.data.seaweedfs_s3_config}' | base64 -d \
         | jq -r '.identities[0].credentials[0].secretKey')"
   ```

   Use the identity Secret this deployment actually mounts — `seaweedfs-s3-identity` in the shipped profiles, `<fullname>-s3-config` for a chart-managed one.
2. **Know where the bearer key comes from.** `/mcp` requires `Authorization: Bearer <key>`. The chart generates one into `<fullname>-mcp` under key `api-keys` unless `mcp.apiKey.existingSecret` names your own Secret.
3. **Set the values and upgrade:** `mcp.enabled: true` and `mcp.s3.existingSecret: seaweedfs-mcp-s3` (plus `mcp.apiKey.existingSecret` if you own the key), then `helm upgrade`.
4. **Read the key:**

   ```bash
   kubectl get secret seaweedfs-mcp -n seaweedfs -o jsonpath='{.data.api-keys}' | base64 -d; echo
   ```
5. **Smoke-test it with a port-forward:**

   ```bash
   kubectl port-forward -n seaweedfs svc/seaweedfs-mcp 8080:8080
   curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8080/readyz   # 200 only when S3 is actually reachable
   curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8080/mcp      # 401 without the bearer key
   ```

   `/readyz` makes a real S3 call (`list_buckets`, or `head_bucket` on the first allowlisted bucket), so a `200` proves the server can see the store — not merely that the process is up. A `421` from `/mcp` is the Host allowlist, not an auth result.
6. **Choose the presign host, then decide whether to publish the route.** `mcp.presignEndpoint: cluster` signs URLs for the in-cluster Service (agents in this cluster); `public` signs for `ezua.s3VirtualService.endpoint` (laptops, gateways) and fails the render when that route is disabled. `mcp.virtualService.enabled: true` publishes `/mcp` outside the cluster — bearer key only, deliberately not behind oauth2-proxy.

Two limits worth stating. The S3 key's own rights are the ceiling: a bucket the identity cannot read is a tool error, not an empty result. And `mcp.allowWrite: false` only withholds the write tools — it does not stop `presign_put` from minting a write URL, so the key's rights, not that flag, are what bound the surface.

### Gate and MCP hardening knobs (the 2026-12 security wave)

Process-start environment knobs the two chart-side services now read. **The chart does not wire values for them as of this version** — the gate and the MCP server read them from the environment and ship the defaults in the table; chart wiring (values → env) is queued for the next packaging wave. Changing one means rolling the pod; nothing here is per-request. Until chart wiring lands, flipping one requires injecting the env yourself — do not hand-patch values that do not exist.

| Knob | Default | What it does |
|---|---|---|
| `GATE_ALLOW_QUERY_KEY` | `1` (on) | Keep honouring the legacy `?key=<key>` channel — `mode: key` only. `0`/`false` closes it: the parameter is then ignored entirely (it is **always** stripped before the filer sees it, regardless of this knob). Responses authenticated that way are `Cache-Control: no-store` + `Referrer-Policy: no-referrer`. A URL lands in browser history and access logs, which is why the channel exists for automation and nothing else. |
| `GATE_LOGIN_MAX_ATTEMPTS` | `5` | Failed admin-key attempts from one client host inside 60 s → **429 + `Retry-After`**, refusal doubling to a 5-minute cap. The login form and the header channels (Bearer / Basic / `?key=`) share one table keyed by the ASGI peer address. A live signed session cookie is honoured even while the host is throttled. |
| `GATE_BREAK_GLASS_USERNAME` | empty = any username | HTTP Basic break-glass requires this exact username (constant-time); pins the audit principal too. |
| `FILERGATE_OIDC_AUDIENCE` | chart renders `ua` | MUST be this deployment's own client id in `oidc` mode. An **empty** value makes the gate refuse to serve — see §6. Set via `filerGate.auth.oidc.audience`. |
| `MCP_REQUIRE_API_KEYS` | `on` in this server | Mandatory-auth: **no API keys configured → the server refuses to start and `/mcp` answers 503**. `0`/`false` restores the keyless development mode (local use only; the shared `mcp_auth.py` default stays open for the rest of the fleet). A configured group-key document is a gate of its own and is unaffected. The chart always wires the key Secret, so a chart deployment is unaffected. |
| `MCP_TRUST_FORWARDED_TOKEN` | `trusted` | `X-Auth-Request-Access-Token` (the oauth2-proxy-forwarded token) is honoured **only from a peer in `MCP_CALLER_TRUSTED_CIDRS`**. `any` restores the legacy unconditional behaviour (one loud warning per process); `none` ignores the header entirely; an unknown value is treated as `trusted`. |
| `MCP_CALLER_TRUSTED_CIDRS` | empty = trust nobody | Comma-separated CIDRs of trusted proxy peers. Gates `X-MCP-Caller` attribution and the forwarded token together. |
| `FILERGATE_OIDC_URL_HOST_ALLOWLIST` | unset | Comma-separated host suffixes for every outbound OIDC fetch (JWKS, discovery, token exchange, SSO callback server-side). A host outside the list is refused — fail closed. The scheme guard allows https anywhere and http **only** to private/in-cluster targets (`localhost` / `.svc*` / `.local` / RFC 1918 / loopback); `file://` and friends are refused outright. |

The full credential model — including why the login cookie is now a signed token (`v1.<issued_at>.<mac>`, HMAC-SHA256 keyed by the admin key) and no longer the key itself — is [AUTH.md](AUTH.md) §2. The MCP-side detail is [MCP.md](MCP.md) §4/§6.

---

## 3. Endpoints

| Purpose | URL | Auth | Observed |
|---|---|---|---|
| Filer UI (browser) | `https://seaweedfs.${DOMAIN_NAME}` | PCAI SSO (oauth2-proxy) **then** the filer gate: the key-entry page at `/__gate/login` (0.2.1+) — the admin key is entered once and a signed-token HttpOnly cookie carries the session for `filerGate.auth.sessionMaxAgeSeconds` (default 12 h) — or, in `oidc` mode, membership of an admin group. Non-browser clients get `401` + `WWW-Authenticate: Basic`. | **Verified 2026-11-29** (chart 0.2.0 → 0.2.2, gate image v0.2.0 → v0.2.2): no valid credential → `401` with `WWW-Authenticate: Basic realm="SeaweedFS"`; the admin key then admitted the user and the file browser loaded. The `302` → Keycloak `UA` realm was observed 2026-11-24. On 0.2.0 there is no `/__gate/login` — the browser gets the native Basic dialog |
| S3 API (external uploads) | `https://seaweedfs-s3.${DOMAIN_NAME}` | SigV4 access key, or STS temporary credentials once `s3.iam` is on | 2026-11-24: `403 AccessDenied` for an unsigned request |
| S3 API (in-cluster) | `http://seaweedfs-s3.seaweedfs.svc.cluster.local:8333` | SigV4 | — |
| Filer (in-cluster) | `http://seaweedfs-filer-client.seaweedfs.svc.cluster.local:8888` | — (no user model) | — |
| MCP server (in-cluster) | `http://seaweedfs-mcp.seaweedfs.svc.cluster.local:8080/mcp` | bearer key | not yet verified |
| MCP server (public, opt-in) | `https://seaweedfs-mcp.${DOMAIN_NAME}/mcp` | bearer key — deliberately not behind oauth2-proxy | only when `mcp.virtualService.enabled` |
| PCAI s3-proxy (apps) | `http://seaweed-fs-service.ezdata-system.svc.cluster.local:30000` | JWT (`AUTH_TOKEN`) | optional path, § 4 |

The S3 host is deliberately **not** behind oauth2-proxy: SigV4 clients cannot follow an OIDC redirect. Its only authentication is the access key in the `s3-config` Secret (or a role through STS). `ezua.s3VirtualService.allowList.enabled=true` narrows the source range with a host-scoped `DENY` policy when the client egress is known.

The UI host is the mirror image: SSO proves the person is a PCAI user, and the filer gate proves they may browse this store. Since gate 0.2.1 that second proof is a page (`/__gate/login`), not the browser's native Basic dialog — the dialog asks for a username nobody reads and, more importantly, a platform oauth2-proxy can rewrite the `Authorization` header before the gate ever sees it (see below). The MCP route, when enabled, is the third model — a bearer key, no SSO, because an MCP client cannot follow an OIDC redirect either. All three are laid out in [AUTH.md](AUTH.md).

**Platform quirk: oauth2-proxy rewrites `Authorization` on this cluster.** The `oauth2-proxy-alpha` ConfigMap sets `injectResponseHeaders: Authorization`, and the Istio mesh config lists `authorization` in `headersToUpstreamOnAllow`, so the provider replaces the client's `Authorization` header with `Bearer <id_token>` before the request reaches the gate. Two consequences. First, **HTTP Basic to the gate can never work on a host behind that provider** — the credential the gate receives is the injected one, not the one the browser sent. Second, on gate 0.2.1 the gate therefore saw a credential on every request and answered `401` instead of showing the key-entry page. Gate 0.2.2 fixes that: a browser navigation that fails authentication is redirected to `/__gate/login` too, so the page is reachable even when a header was injected. The injected `Bearer <id_token>` is not the admin key and is not accepted as one — it is a failed credential, not an authentication bypass.

---

## 4. Registering with PCAI as an Object Store data source

Data Sources registers **endpoints, not buckets**. Individual buckets are then granted per user.

1. **Data Engineering → Data Sources → Object Store Data → Add New Object Store**
2. Choose the **MinIO** tile (closest S3-compatible fit; there is no SeaweedFS tile).
3. Fill in:

| Field | Value |
|---|---|
| Name | `seaweed-fs` — no underscores, EzPresto rejects them |
| Endpoint | `http://seaweedfs-s3.seaweedfs.svc.cluster.local:8333` |
| Access Key | `seaweedfs` |
| Secret Key | the deployed key |
| Insecure | **tick** — the in-cluster endpoint is plain HTTP |

4. Click **Add**. A tile appears showing `<name>-service.ezdata-system.svc.cluster.local:30000`.
5. **Access model (admin vs member):**
   - **Admin** — unrestricted access to all data sources; no explicit grant needed. The IAM *Add Privileges* dialog states this directly: *"An admin user has unrestricted access to all data sources."*
   - **Member** — needs explicit per-bucket grants via Identity and Access Management → **Object Store Data** tab.

   There is **no bucket browser** in the Data Sources UI: the page lists endpoints only. A bucket therefore has no UI "home" even when you have full access to it. The real test of access is an API call through the proxy, not whether the bucket is listed anywhere.

### Consuming it from an app

```python
import os, boto3
from botocore.config import Config

s3 = boto3.client('s3',
    endpoint_url='http://seaweed-fs-service.ezdata-system.svc.cluster.local:30000',
    aws_access_key_id=os.environ['AUTH_TOKEN'],   # JWT, not a static key
    aws_secret_access_key='s3',
    region_name='us-east-1',
    config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}),
)
```

This is a **second auth path** to the same data: static SigV4 key for external uploads, JWT-proxied for in-cluster apps. Bucket access therefore has two control planes — the `s3-config` identity file, and PCAI IAM grants. Granting one does not grant the other. Treat the MinIO-tile registration as unvalidated until it has been exercised on a test install: SeaweedFS is not a documented data-source backend.

---

## 5. Verification

The full ladder — render check, pods, PVCs, ports, identity, end-to-end S3, SSO redirect — with expected outputs is in [VERIFICATION.md](VERIFICATION.md). The new components (gate, MCP, STS) have their own checks in [VERIFICATION.md § 12](VERIFICATION.md): the gate checks were observed on the live deployment on 2026-11-29, and the MCP/STS checks are still marked *not yet run*. The short version:

```bash
kubectl get pods -n seaweedfs
kubectl get pvc -n seaweedfs
kubectl get endpoints -n seaweedfs      # filer-client must show 8888 AND 18888
```

End-to-end with boto3 (exercises create_bucket, put/get with byte verification, list, a 12 MiB multipart upload, presigned URLs and cleanup):

```bash
cd <repo>
export S3_SECRET_KEY='<key>'
export S3_CA_BUNDLE=~/.dsh/certs/pcai-aie-root-ca.crt   # the gateway cert is signed by the AIE Root CA
python3 test_s3_boto3.py
```

---

## 6. Troubleshooting — issues actually hit

| Symptom | Cause | Fix |
|---|---|---|
| s3 pod runs, never binds 8333, **zero logs**, exit 0 on SIGTERM | Filer gRPC port 18888 not published on `filer-client`, so the gateway blocks in IAM/bucket init before binding | Publish `grpc` (18888) on the `filer-client` Service — **this was the real bug** |
| `flag provided but not defined: -logtostderr`, all pods crashloop, exit 2 | SeaweedFS is not glog-based; those flags do not exist | Never add glog flags. SeaweedFS logs to stdout normally |
| `flag provided but not defined: -ip.bind` on the s3 container | `-ip.bind` is a master/volume/filer flag; the `s3` subcommand has its own set | Do not pass `-ip.bind` to the gateway. 4.23 accepted only `-port`, `-filer`, `-config`; 4.55 also accepts `-metricsPort`, `-iam.config`, `-domainName`, … — re-check `s3 -h` after an image bump |
| `exec: no such file or directory` for the container binary | Overriding `command` with a path that may not exist | Do not set `command:`; the image ENTRYPOINT is already `weed` and appends args |
| `VirtualService ... timeout: must be a valid duration greater than 1ms` | `timeout: 0s` is rejected by Istio | Omit `timeout` entirely — omitted means disabled |
| PVCs stuck `Pending`, `Quota name must be unique per tenant` | VAST CSI truncates quota names at 64 chars; stale quotas collide on reinstall | Use a fresh namespace per cycle, or clear stale VAST quotas |
| `helm upgrade` fails with `StatefulSet.apps "seaweedfs-volume" is invalid: spec: Forbidden: updates to statefulset spec for fields other than ... are forbidden` | A `*.persistence.size` value changed in the values; `volumeClaimTemplates` are immutable | Either expand the claims in place instead (`kubectl patch pvc`; [OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling)) and leave the values, or `kubectl -n <ns> delete statefulset <name> --cascade=orphan` first and re-run the upgrade. Never delete the PVCs |
| Pod `Pending`, event `Multi-Attach error for volume ... already used by pod(s)` | The claim is ReadWriteOnce and the old node has not detached yet | Expected after a drain or node loss — wait for the detach; do not force-delete the pod |
| `SSL: CERTIFICATE_VERIFY_FAILED` from boto3 | PCAI gateway cert signed by the cluster-internal AIE Root CA | `verify=<ca.pem>` or `AWS_CA_BUNDLE=<ca.pem>` |
| boto3 DNS error / wrong host | Virtual-hosted-style addressing against a single-host endpoint | `Config(s3={'addressing_style': 'path'})` — mandatory |
| S3 key stopped working after an upgrade | `s3.auth.secretKey` was empty, so the chart generated a new key | Set the key explicitly, or manage the Secret with `s3.existingConfigSecret` — [OPERATIONS.md § 5](OPERATIONS.md#5-key-rotation) |
| `503 — OIDC audience not configured` on every request, break-glass included | `FILERGATE_OIDC_AUDIENCE` is EMPTY in `oidc` mode — the gate refuses to serve rather than fall back to the shared platform client id `ua` (deliberate fail-closed; one ERROR line per process names the fix) | Set `filerGate.auth.oidc.audience` to this deployment's own client id and roll the gate pod. A chart render always carries a value (default `ua`), so this only fires on a raw or hand-assembled document. Break-glass is blocked until fixed — by design. See [AUTH.md](AUTH.md) §3 |

### Diagnostic commands that paid off

```bash
# the flag set for a subcommand (settles most argument questions immediately)
kubectl run swdiag -n seaweedfs --rm -it --restart=Never \
  --image=chrislusf/seaweedfs:4.55 -- s3 -h 2>&1 | head -40

# port reachability between services, without guessing
kubectl run netdiag -n seaweedfs --rm -it --restart=Never --image=busybox:1.36 -- \
  sh -c 'nc -z -w3 seaweedfs-filer-client 8888 && echo 8888 OK; \
         nc -z -w3 seaweedfs-filer-client 18888 && echo 18888 OK'
```

Note the `-- s3 -h` form: the image ENTRYPOINT is `weed`, so args are appended to it. Passing `/usr/bin/weed s3 -h` yields `weed: unknown subcommand /usr/bin/weed`.

---

## 7. Known limitations

- **Single master and single filer.** One master is a write-path single point of failure (it holds no irreplaceable data — volume servers re-register). One filer with embedded LevelDB means the metadata store has no second copy: losing the filer claim makes every needle unaddressable. Both are the HA work in [ROADMAP.md](ROADMAP.md).
- **`001` is two copies, not two sites.** It survives losing one volume server. It does not survive losing the filer claim, and it does not survive a rack or data-center loss — `010`/`100` cannot be placed on a single-rack cluster.
- **Writes are `W = N`.** Both copies must be written for a write to succeed, so a lost volume server does not lose data but does fail writes to volumes that expected the missing copy until `volume.fix.replication` runs.
- **No backup.** Nothing snapshots the volume or filer PVCs. See [OPERATIONS.md § 6](OPERATIONS.md#6-backup-and-restore) for what to snapshot manually.
- **STS is now a config surface, not a missing feature — but it is unverified.** `s3.iam.enabled` mounts an IAM document and starts the gateway with `-iam.config=`, which enables `AssumeRoleWithWebIdentity` (Keycloak token → temporary, role-scoped credentials) alongside the static identities. The older failure (`no signing key found for STS service`, needing `jwt.filer_signing.key` in `security.toml`) may still apply to a given document; **nothing here has been run against a cluster**, and `tests/oidc/verify_sts.py` is the check that settles it.
- **Per-bucket *policy* UX does not exist.** Static identities can be scoped per bucket with `s3.identities[]` action strings (`Read:<bucket>`, …) and STS roles can be scoped by the IAM document, but there is no policy editor, no per-object ACL, and no way to grant one team one bucket through the PCAI IAM screens. That is values work, not a second deployment any more — but it is still work.
- **The public S3 endpoint is not SSO-protected.** That is deliberate (SigV4 cannot follow an OIDC redirect), so the access key is internet-facing credentials. Use `ezua.s3VirtualService.allowList.enabled=true` with known egress CIDRs, and rotate on exposure.
- **Metrics are published but not scraped by default.** `metrics.enabled` puts `-metricsPort=9327` on all four SeaweedFS processes (the gateway gained the flag in 4.55) and publishes a `metrics` port on each Service. What is still opt-in is the scraper: `metrics.serviceMonitor.enabled` needs the Prometheus Operator CRDs, so on a cluster without them you point an existing Prometheus at the Services. The gate and MCP server expose no metrics, only probe routes.
- **The two chart-side images are published per chart version, and the tag must match.** `ghcr.io/ai-solution-eng/seaweedfs-filer-gate:v<chart-version>` and `ghcr.io/ai-solution-eng/seaweedfs-mcp:v<chart-version>` are the values defaults, and `./automation.sh <version>` builds and pushes exactly those ([../helm/PORTING.md](../helm/PORTING.md) § 7). A chart whose image tag was never published deploys but does not start; the gate and MCP are the two components to check first on `ImagePullBackOff`.
- **The filer UI is branded by injection, not by a fork.** The assets are `go:embed`ed, so the gate injects a slim bar into `text/html` responses at the edge (`filerGate.branding.*`). Anything deeper than a top bar still means forking SeaweedFS. A custom uploader should drive the filer HTTP contract instead: `POST /dir/` multipart (field `file`) or `PUT /dir/name` to upload; `POST /dir/newdir/` with an **empty body and no Content-Type** to mkdir. There is no `?op=mkdir`.
- **A deployment installed from an older artifact reports an older `app.kubernetes.io/version`.** `appVersion` feeds that label and is the fallback for an empty `image.tag`; since 0.1.7 both read `4.55`, but a release installed from 0.1.6 still carries `4.23` on its pods. Read the running image, not the label.

---

## 8. Where to read next

| Question | Document |
|---|---|
| What is this package, in one page? | [../README.md](../README.md) |
| How do the components cooperate, and what does each failure cost? | [ARCHITECTURE.md](ARCHITECTURE.md) |
| What is this knob and what does it change? | [CONFIGURATION.md](CONFIGURATION.md) |
| How do I run it day 2? | [OPERATIONS.md](OPERATIONS.md) |
| How do I connect a client? | [CLIENTS.md](CLIENTS.md) |
| How do I prove it works? | [VERIFICATION.md](VERIFICATION.md) |
| What is not built yet? | [ROADMAP.md](ROADMAP.md) |
| Why is the chart scaffolded, and how were the flags verified? | [../helm/PORTING.md](../helm/PORTING.md) |
| Who can reach what, and how does each credential rotate? | [AUTH.md](AUTH.md) |
| What can an agent do, and why do tool results never carry bytes? | [MCP.md](MCP.md) |
