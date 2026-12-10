# MCP server — the agent surface

`seaweedfs-mcp` is a chart-side Deployment that exposes this object store to an AI agent over the Model Context Protocol (streamable-http at `/mcp`). It is not a second data path and it holds no data: every tool is a thin, bounded wrapper over the same S3 gateway the rest of the chart uses.

Its one design rule is worth the whole document: **a tool result never carries file bytes.** Tools return metadata and presigned URLs; the agent fetches the bytes itself, so they land on the caller's disk and never enter the model's context window.

---

## 1. The contract: metadata and URLs, never bytes

| A tool result may contain | A tool result never contains |
|---|---|
| key names, sizes, ETags, timestamps, content types, user metadata | object bodies, raw bytes, base64 blobs |
| at most `mcp.maxReadBytes` of **text**, with an explicit truncation marker | anything binary, under any encoding |
| a presigned URL and the headers to send with it | credentials (a presigned URL carries its own signature) |

### Why, with numbers

- **Base64 inflates 4/3×.** A 1 MB file becomes ~1.33 MB of text; at the usual ~4 characters per token that is roughly **350k tokens** for one file. A single such result can exceed a context window, and paying for it once is not the worst part.
- **A blob in a tool result invalidates the cached prefix after it.** Prompt caching works on an unchanged prefix; inserting a large result changes every token after it, so *every later turn* re-prefills the whole suffix. One careless `cat` costs for the rest of the session.
- **For comparison:** a ~1 MP image passed as an image block is roughly 1–1.5k tokens. Even that is an order of magnitude cheaper than the same file base64'd into text — which is why this server returns neither: it returns a URL, and the caller's own HTTP tool writes the file to disk.

### How the contract is enforced

- **Text only, capped.** `read_text` serves text-ish content types only (`text/*`, `application/json`, `application/xml`, `application/yaml`, `application/x-ndjson`, and `+json`/`+xml`/`+yaml` suffixes). The window is capped by `mcp.maxReadBytes` (default 64 KiB); `max_bytes` may lower it, never raise it. A truncated result ends with an explicit `[... truncated ...]` marker and returns `next_offset` — call again with `offset=next_offset` to continue.
- **Binary is refused, with directions.** A binary object returns an error telling the caller to use `presign_get`. It is not silently truncated and never partially decoded.
- **Returned text is labelled untrusted** (`untrusted_content_notice: true`): object content is data, not instructions.

---

## 2. The tools

Read tools are always registered. Write tools are registered **only** when `mcp.allowWrite: true` — the decision is made at process start, so a client's tool list never advertises a capability the operator disabled.

| Tool | Surface | Returns | Notes |
|---|---|---|---|
| `list_buckets` | read | `{buckets: [{name, creation_date}]}`, sorted | respects `mcp.allowedBuckets` |
| `list_objects` | read | `{objects: [{key, size, etag, last_modified}], prefixes, next_continuation_token}` | one page; `delimiter: "/"` gives a directory-style listing, `""` a flat recursive one; `limit` capped at 1000 |
| `stat_object` | read | size, content type, ETag, last modified, user metadata | HEAD only; use it before `read_text` or `presign_get` to learn size/type |
| `search_objects` | read | `{scanned, matched, truncated, objects: [...]}` | case-insensitive substring over **key names**; bounded scan (5000 keys); narrow the prefix rather than retrying |
| `read_text` | read | `{text, offset, bytes_returned, truncated, next_offset, content_type, total_size, untrusted_content_notice}` | capped window of a text object; binary refused |
| `presign_get` | read | `{url, download_url, method: "GET", expires_in, endpoint_used}` | time-limited GET URL for the caller to fetch itself; no network call, so it cannot tell you the object exists. Omitting `ttl_seconds` uses `MCP_PRESIGN_TTL` (the chart sets 900) |
| `presign_put` | write-ish (always registered) | `{url, method: "PUT", expires_in, headers, endpoint_used}` | time-limited PUT URL; performs no mutation itself, but the URL it returns can write. A `content_type` is folded into the signature, so the upload must send exactly that header. A `readonly` group is refused **at call time** |
| `whoami` | read | `{endpoint_cluster, endpoint_public, buckets_allowed, write_enabled, max_read_bytes, presign_max_ttl, presign_endpoint, presign_endpoint_default}`; for a group-scoped caller also `{group, admin, readonly, buckets, prefixes}` | no secrets, no network call; call it first when a tool fails |
| `put_text` | **write, gated** | `{etag, size}` | one small text object, ≤ 64 KiB; for anything larger use `presign_put` |
| `delete_object` | **write, gated** | `{deleted: true}` | idempotent, same semantics as the S3 DeleteObject API |

**Why `presign_put` is always registered while `put_text` is not.** `presign_put` mints a URL and returns; it changes nothing by itself, and it is the upload path that keeps bytes out of context. `put_text` accepts content *through* the model, which is exactly what a read-only posture is meant to prevent — so it is a registration-time decision, not a runtime flag. Registration is not a write permission, though: a caller whose group is `readonly` in the identity policy is refused `presign_put` at call time (§ 6), and a group-scoped caller can only presign a key inside its own grants.

---

### What a scoped `whoami` looks like

A caller whose key resolved to a policy group gets the deployment view **and** its
own scope. Observed on a live deployment (2026-11-30, member key):

```json
{"endpoint_cluster": "...", "endpoint_public": "...",
 "buckets_allowed": [], "write_enabled": false, "max_read_bytes": 65536,
 "presign_max_ttl": 3600, "presign_endpoint": "cluster",
 "group": "member", "admin": false, "readonly": false,
 "buckets": ["member-bucket"], "prefixes": []}
```

Read it as two layers, because the two bucket fields are not the same thing:

| Field | Means |
|---|---|
| `buckets_allowed` | the **deployment** allowlist (`mcp.allowedBuckets`). Empty means the operator set no global restriction — it does **not** mean "nothing is allowed" |
| `buckets`, `prefixes` | the caller's **effective** grants from the identity policy. These are what every tool enforces |
| `admin` | the group is in the policy's `admins` list: every bucket, and `buckets` becomes informational rather than restrictive |
| `readonly` | writes are refused at call time for this group even when `mcp.allowWrite` is on |
| `group` | absent for a legacy caller (the deployment key), which keeps the pre-groups payload byte for byte |

A `403`-shaped failure with `buckets: []` and `group` present means the key resolved to
a group the policy gives nothing to — the policy entry and the key-file label disagree.
## 3. The two-endpoint rule (presigned URLs are host-bound)

A presigned URL is a bearer token signed for **one host**: `X-Amz-SignedHeaders=host` is part of the signature. A URL signed for the in-cluster Service fails with `SignatureDoesNotMatch` on the public host, and the reverse ([CLIENTS.md](CLIENTS.md) §6). The server therefore signs for whichever endpoint the caller will actually use:

| `mcp.presignEndpoint` | Signs for | Use it when |
|---|---|---|
| `cluster` (default) | the in-cluster Service, `http://<fullname>-s3.<ns>.svc.cluster.local:8333` | the agent runs in this cluster (the normal case) |
| `public` | `ezua.s3VirtualService.endpoint` (`https://seaweedfs-s3.<domain>`) | the agent runs on a laptop or gateway outside the cluster |

`presign_get` / `presign_put` also take a per-call `endpoint` argument: `auto` (the tool's default), `cluster` or `public`. `auto` follows the deployment's `mcp.presignEndpoint`, which is `cluster` unless you set it to `public` — so with the chart defaults, a caller that passes nothing gets a cluster-signed URL even though `S3_PUBLIC_ENDPOINT` is configured. Set `mcp.presignEndpoint: public` **only** when the agents are outside the cluster; the render **fails** in that case if `ezua.s3VirtualService.enabled` is false, because there is no public host to sign for.

**Lifetimes.** `mcp.presignTtlSeconds` defaults to 900 and is capped by `mcp.presignMaxTtlSeconds` (default 3600). The cap exists because **a presigned URL cannot be revoked early** — the only control is how long it lives. Treat a long TTL as a decision to leave a working credential in shell history and logs.

---

## 4. Values and environment

| Values key | Env var | Default | What it does |
|---|---|---|---|
| `mcp.enabled` | — | `true` | renders the Deployment, Service and key Secret; requires `s3.enabled` (the render fails otherwise) |
| `mcp.image.registry` / `repository` / `tag` / `pullPolicy` | — | `ghcr.io/ai-solution-eng` / `seaweedfs-mcp` / `v<chart-version>` / `IfNotPresent` | the chart-side image; `registry` is the mirror prefix ([../helm/PORTING.md](../helm/PORTING.md) §7) |
| `mcp.replicas` | — | `1` | stateless (any pod can serve any request); raise freely |
| `mcp.port` | — | `8080` | Service and container port |
| `mcp.apiKey.existingSecret` | `MCP_API_KEYS` + `MCP_API_KEYS_FILE` | `""` | bearer keys. Empty = the chart generates one and mounts it as a file. Consulted **only while no group-key Secret is configured**; with one, the group-key file is authoritative and this set is ignored (the break-glass key must be listed there) |
| `mcp.apiKey.existingSecretKey` | — | `api-keys` | key name inside that Secret |
| `mcp.groupKeys.existingSecret` | `MCP_GROUP_KEYS_FILE` | `""` | Secret **you own** (the chart mounts it, never renders it) with the per-team `group: key` document at `/etc/mcp-group-keys`. Once set it is the **authoritative** credential source: a listed key authenticates by itself and is scoped by its group, an unlisted key is `401` even when `mcp.apiKey` lists it, and the **break-glass key must be listed here too** (under the policy's `admins` group). An empty file is `503` (an authoritative revocation, not "disabled"). **Required when `identityPolicy.enabled` and `mcp.enabled`**, and rejected by the render when `mcp.enabled` is false **or** the policy is off |
| `mcp.groupKeys.existingSecretKey` | — | `keys` | key name inside that Secret, and the file name under `/etc/mcp-group-keys` |
| `identityPolicy.enabled` | `MCP_IDENTITY_POLICY_FILE` | `false` | mounts the shared group → bucket/prefix document at `/etc/seaweedfs-identity/<configMapKey>`; with it on, a group key is scoped by the policy instead of the global allowlist (§ 6). The value block is in [CONFIGURATION.md](CONFIGURATION.md) § 1 and the model in [IDENTITY.md](IDENTITY.md) |
| `mcp.s3.existingSecret` | `S3_ACCESS_KEY` / `S3_SECRET_KEY` | `""` | the server's own S3 credentials, as two **discrete** keys. Empty = the chart reuses the s3-config Secret; **required** when `s3.existingConfigSecret` is set (the render enforces it) |
| `mcp.presignEndpoint` | `MCP_PRESIGN_ENDPOINT` | `cluster` | `cluster` or `public` (§3) |
| `mcp.presignTtlSeconds` | `MCP_PRESIGN_TTL` | `900` | default URL lifetime |
| `mcp.presignMaxTtlSeconds` | `MCP_PRESIGN_MAX_TTL` | `3600` | operator ceiling on any requested TTL |
| `mcp.maxReadBytes` | `MCP_MAX_READ_BYTES` | `65536` | `read_text` window ceiling (clamped to 1 MiB by the server) |
| — | `MCP_READY_TIMEOUT_SECONDS` | `2` | budget for the readiness probe's single, un-retried S3 call |
| `mcp.allowWrite` | `MCP_ALLOW_WRITE` | `false` | registers `put_text` / `delete_object` |
| `mcp.allowedBuckets` | `MCP_ALLOWED_BUCKETS` | `[]` | comma-joined bucket allowlist; empty = every bucket these credentials can see |
| `mcp.virtualService.enabled` | `MCP_HOSTNAME` (when on) | `false` | opt-in public route for MCP clients outside the cluster |
| `mcp.virtualService.endpoint` / `istioGateway` / `timeout` | — | `seaweedfs-mcp.${DOMAIN_NAME}` / `istio-system/ezaf-gateway` / `""` | host, gateway, and route timeout (empty = disabled, like the S3 route) |
| `mcp.resources` | — | `{}` | requests/limits; `{}` sets none |
| — | `MCP_REQUIRE_API_KEYS` | `on` (this server) | **mandatory-auth switch.** With no API key configured the server **refuses to start** (one ERROR line) and `/mcp` answers **503** — a Secret that is not mounted must never serve an OPEN surface. `0`/`false` restores the shared module's legacy keyless development mode (local use only). The shared `mcp_auth.py` default stays open for the rest of the fleet; this server opts in. A configured group-key document is a gate of its own (it is authoritative; empty file = 503) and is unaffected. Probes `/health*` stay up either way, so restarting the pod does not help — mount the Secret (or set `MCP_REQUIRE_API_KEYS=0` for local dev, which also keeps the startup warning). |
| — | `MCP_CALLER_TRUSTED_CIDRS` | empty = trust nobody | comma-separated CIDRs of trusted proxy peers. Gates two things together: `X-MCP-Caller` attribution **and** presentation of `X-Auth-Request-Access-Token`. Unset trusts no peer — both are ignored. |
| — | `MCP_TRUST_FORWARDED_TOKEN` | `trusted` | trust policy for `X-Auth-Request-Access-Token` (the oauth2-proxy-forwarded access token): `trusted` = honoured only from a peer in `MCP_CALLER_TRUSTED_CIDRS` (the safe default); `any` = accept it from any peer (pre-2026-12 behaviour — prints a one-time loud warning, set it only for a deployment that cannot define CIDRs yet); `none` = ignore the header entirely; an unknown value is treated as `trusted`. |

The chart also sets `S3_ENDPOINT` (in-cluster Service), `S3_REGION` (`us-east-1`), and `S3_PUBLIC_ENDPOINT` (only when the S3 VirtualService is enabled). The server's own knobs beyond these — `MCP_TLS_VERIFY`, `MCP_TLS_CA_FILE`, `MCP_EXTRA_ALLOWED_HOSTS`, the `SEAWEEDFS_API_KEYS` alias, `MCP_FILE_BYTES_MAX` — are documented in [`../mcp/README.md`](../mcp/README.md) and in its module docstring (`mcp/src/seaweedfs_mcp/server.py`).

**Why the credentials are discrete keys.** The s3-config Secret stores the identity inside the JSON document under `seaweedfs_s3_config`, which cannot be referenced by a `secretKeyRef`. `helm/templates/s3-secret.yaml` therefore publishes `accessKey` and `secretKey` **alongside** the JSON for exactly this consumer. When `s3.existingConfigSecret` is set the chart does not own that Secret and cannot publish anything, which is why `mcp.s3.existingSecret` becomes required — point it at a Secret carrying `accessKey` and `secretKey`.

---

## 5. Client configuration

| Endpoint | URL | Auth |
|---|---|---|
| in-cluster | `http://<fullname>-mcp.<ns>.svc.cluster.local:8080/mcp` | `Authorization: Bearer <key>` |
| public (opt-in) | `https://<mcp.virtualService.endpoint>/mcp` | `Authorization: Bearer <key>` |

The release `NOTES.txt` prints both the URL and the command to read the generated key. The generic client shape is:

```json
{"url": "http://seaweedfs-mcp.seaweedfs.svc.cluster.local:8080/mcp",
 "headers": {"Authorization": "Bearer <key>"}}
```

Prove the gate before wiring a client — an unauthenticated request must be refused:

```bash
# 401 without a key
curl -s -o /dev/null -w '%{http_code}\n' \
  http://seaweedfs-mcp.seaweedfs.svc.cluster.local:8080/mcp

# read the generated bearer key
kubectl get secret seaweedfs-mcp -n seaweedfs -o jsonpath='{.data.api-keys}' | base64 -d; echo
```

The public route is deliberately **not** behind oauth2-proxy: an MCP client authenticates with the bearer key and cannot complete an OIDC redirect any more than a SigV4 client can. The key is the only authentication on that host.

---

## 6. Security posture

- **Read-only by default.** `mcp.allowWrite: false` means the write tools (`put_text`, `delete_object`) do not exist in the process, not that they are refused at call time. `presign_put` is the exception — always registered, refused at call time for a `readonly` group (§ 2).
- **Bucket scoping** is the identity policy for a group key (§ below), and `mcp.allowedBuckets` as a deployment-wide ceiling that still applies to every caller, group-scoped ones included. The deployment key set (`mcp.apiKey`) is consulted only while no group-key Secret is configured.
- **Per-key scoping is the group-key model.** A key listed in the group-key Secret resolves to exactly one group, and that group's grants are enforced on every tool — `list_buckets`/`list_objects` filter their results, every bucket/key argument is checked, both presign tools are scoped, and a `readonly` group cannot write. Two keys for the same group are a rotation window, not two scopes; two groups never see each other's buckets.
- **Key rotation needs no restart.** Keys are mounted as a file (`MCP_API_KEYS_FILE`) and re-read per request; the env copy (`MCP_API_KEYS`) is the boot-time fallback. Add a key, let clients move, remove the old one — no pod restart, no outage ([OPERATIONS.md](OPERATIONS.md) §5). The group-key file works the same way, and there the file is authoritative: removing a line is a real revocation, not a fallback to the deployment set.
- **No key, no service.** This server is classified mandatory-auth: `MCP_REQUIRE_API_KEYS` defaults ON here, so an empty key Secret is a startup refusal and a `503` on `/mcp`, never an OPEN surface (the fleet-wide default in the shared `mcp_auth.py` stays "open" — this server opts in). Setting `MCP_REQUIRE_API_KEYS=0` is the explicit local-development escape. A peer in `MCP_CALLER_TRUSTED_CIDRS` may additionally relay the oauth2-proxy access token — and only such a peer, unless `MCP_TRUST_FORWARDED_TOKEN=any` says otherwise (one loud warning, then the pre-2026-12 unconditional behaviour).
- **`/health` and `/healthz` are unauthenticated** on purpose: they are the chart's liveness probes. They return a static status body, no configuration, and never touch S3 — an object-store blip must not restart the pod.
- **`/readyz` is the readiness probe, and it does touch S3.** It runs one un-retried `list_buckets` (or `head_bucket` on the first `MCP_ALLOWED_BUCKETS` entry) within `MCP_READY_TIMEOUT_SECONDS` and answers `200 {"status":"ready","s3":"ok"}` or `503` with a generic reason. Without it a pod with a wrong endpoint or stale credentials reports Ready while every tool fails; the body is deliberately vague, so it never leaks the endpoint or the key.
- **The MCP server speaks S3, not OIDC — the URL guard is the gate's, not yours.** The SSRF-hardening for every outbound OIDC fetch (JWKS, discovery, token exchange, the SSO server-side exchange) lives in the shared vendored modules the **gate** runs: `https` anywhere, `http` only to private/in-cluster targets, everything else refused, plus the optional `{PREFIX}OIDC_URL_HOST_ALLOWLIST` host-suffix allowlist (`gate/src/filer_gate/oidc_identity.py` / `oidc_sso.py` `assert_fetch_url_allowed`). The MCP server has no OIDC fetch and no such knob; it is documented there because both services ship the same fleet identity story. See [AUTH.md](AUTH.md) §3 and [CONFIGURATION.md](CONFIGURATION.md) §3.
- **A presigned URL is a credential.** Anyone holding it can fetch (or upload to) that one key until it expires. The TTL ceiling is the only revocation control.

### Group keys and the identity policy

`MCP_GROUP_KEYS_FILE` is a `group: key` file (the chart mounts it from
`mcp.groupKeys.existingSecret`); `MCP_IDENTITY_POLICY_FILE` is the same policy
document the filer gate reads (chart value `identityPolicy.*`, schema in
[IDENTITY.md](IDENTITY.md)).

- **A configured group-key file is the authoritative credential source.** A key
  in it is a **standalone credential**: it authenticates by itself and does not
  have to be in `MCP_API_KEYS`. A presented key that matches nothing in the file
  is `401` — even when `MCP_API_KEYS` would accept it. That is deliberate:
  revocation must be monotonic, so removing a line can only take access away,
  never promote the caller to the deployment-wide fallback.
- **The break-glass key must be listed in that file too**, under the policy's
  `admins` group. An unlisted deployment key stops authenticating the moment the
  file is configured; the gate's admin key is unaffected.
- A second line for the same group is the **rotation window**; a key under two
  groups is refused as a misconfiguration, and a line must carry exactly one
  `:`.
- A group the policy never mentions gets an **empty scope**, which denies every
  bucket — fail closed, never "unknown group sees all".
- A configured document that is missing, unreadable, malformed **or empty**
  answers `503` on `/mcp` (probes unaffected). An empty file is an
  **authoritative revocation** of every team key, never "group keys disabled" —
  unset the variable to go back to the deployment key set. A half-configured
  pair — policy without group keys, or group keys without a policy — enforces
  nothing, so the server prints a one-shot startup warning naming the value to
  set.
- The chart refuses the second half of that pair outright: group keys set with
  `identityPolicy.enabled: false` is a **render error**, because a standalone
  key with no scope would get the deployment-wide access instead of a team's
  grants. With the policy on and the MCP server enabled, the group-key Secret is
  mandatory.
- **A scoped caller must use canonical keys and prefixes.** The policy decides on
  the normalised form while S3 stores the literal key, so a target that
  `normalize_target` would rewrite (`/logs/x`, `./logs/x`, `//logs/x`,
  `logs//x`, `logs/./x`, `logs/../x`) is refused with a tool error instead of
  being reinterpreted — otherwise a grant on `bucket/logs` could be escaped by a
  leading slash. One consequence: a listing `prefix` must not end in `/` (pass
  `logs`, not `logs/`), while the common prefixes S3 returns keep their trailing
  slash. Callers with no group scope are unchanged.
- `whoami` reports `group`, `admin`, `readonly`, `buckets` and `prefixes` for a
  scoped caller, so a "not in scope" error is explainable without guessing.

A group key is a **team** credential, not a personal one: everyone on the team
shares it, actions are attributable to the team, and a leaked key exposes that
team's grants until its line is removed.

---

## 7. What is not yet verified

The chart is final and its wiring is covered by `tests/test_chart_render.py` (discrete S3 credentials, the API-key file mount, write tools off by default, the opt-in public route, the identity-policy ConfigMap and group-key mount, and the render failures for the misconfigurations). The server code is covered by its own local suite (`mcp/tests/`: `test_s3store.py`, `test_server.py`, and for the group model `test_groupkeys.py` and `test_scope.py`). **The MCP server is deployed on the G2 lab but has not been exercised there**, so every behavioural claim in §1–§6 — the 401, the truncation marker, the binary refusal, a presigned URL fetching bytes with `curl`, and the whole group-key/identity-policy layer — is marked *not yet run* in [VERIFICATION.md](VERIFICATION.md) §12.

---

## 8. Related documents

- [AUTH.md](AUTH.md) — the full identity model, including where the MCP's S3 credentials come from and how each credential rotates.
- [IDENTITY.md](IDENTITY.md) — the group-scoped model the group keys feed: the policy document, its grant grammar, and the failure modes.
- [CONFIGURATION.md](CONFIGURATION.md) §1 — the same values keys in the chart-wide reference.
- [CLIENTS.md](CLIENTS.md) §6 — why presigned URLs are host-bound, from the client side.
- [../mcp/README.md](../mcp/README.md) — the server's own reference: every `MCP_*` / `S3_*` variable, the full tool contract, and worked examples.
- [../helm/PORTING.md](../helm/PORTING.md) §7 — building and pushing the `seaweedfs-mcp` image.
