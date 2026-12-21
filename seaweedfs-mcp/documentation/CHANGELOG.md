# Changelog

Chart versions of the `seaweedfs` package for HPE Private Cloud AI. Versions are chart versions; the SeaweedFS image tag is recorded separately because the two have moved independently.

---

## [next] — unreleased (2026-12 security remediation)

The 2026-12 adversarial-review wave against the chart-side images and scripts, plus the G2 1Ti PVC-expansion note below. No chart default is flipped except the pre-upgrade login cookie, which by design stops verifying.

### Changed

- **The login session cookie is now a signed session token, not the admin key.** `POST /__gate/login` mints `v1.<issued_at>.<mac>` (HMAC-SHA256 keyed by the admin key, base64url MAC, `gate/src/filer_gate/auth.py` `session_token`/`verify_session_token`); the cookie never carries key material, a leaked cookie yields nothing, the token expires from `GATE_KEY_COOKIE_MAX_AGE`, rotating the admin key revokes every live session at once, and there is no server-side session store. **Cookies issued before this change simply stop verifying — one re-login after the upgrade.**
- **`?key=` is now behind `GATE_ALLOW_QUERY_KEY`** (default on, the documented automation channel, `mode: key` GET only). Set it `false` and the parameter is ignored entirely — it is **always** stripped before the filer sees it regardless. Responses authenticated via `?key=` now carry `Cache-Control: no-store` and `Referrer-Policy: no-referrer` (replacing any upstream header values rather than duplicating them).
- **Failed admin-key attempts are throttled per client host.** `GATE_LOGIN_MAX_ATTEMPTS` (default 5 inside a 60 s window) → **429 + `Retry-After`**, refusal doubling to a 5-minute cap; the login form and the Bearer/Basic/`?key=` header channels share one in-process table keyed by the ASGI peer address (never `X-Forwarded-For`), bounded at 4096 hosts, reset by a correct credential. A live signed session is honoured even while its host is throttled, so one guessing client at a shared ingress cannot lock out signed-in browsers.
- **Break-glass has a pin and an audit line.** `GATE_BREAK_GLASS_USERNAME` (default empty = any username, as before) pins the HTTP Basic username for break-glass, constant-time. Every ACCEPTED admin-key credential logs one line in `oidc` mode at INFO (method, Basic username or `-`, client host, path — never the key); in `key` mode the line is DEBUG because the same key is the primary credential.
- **`X-Auth-Request-Access-Token` (the oauth2-proxy-forwarded token) is now honoured only from a peer in `MCP_CALLER_TRUSTED_CIDRS`** (new, default empty = trust nobody). `MCP_TRUST_FORWARDED_TOKEN=any` restores the pre-2026-12 unconditional behaviour with a one-time loud warning; `none` ignores the header; an unknown value fails closed to `trusted`. `MCP_CALLER_TRUSTED_CIDRS` also gates `X-MCP-Caller` attribution.

### Security

- **An `oidc` gate with an empty audience refuses to serve.** With `GATE_AUTH_MODE=oidc` and an empty `FILERGATE_OIDC_AUDIENCE`, every request answers **503 `OIDC audience not configured`** instead of falling back to the shared platform client id `ua` — a token minted for any `ua`-fronted application no longer authenticates here. Deliberate fail-closed, and it blocks break-glass until fixed. The chart always renders `filerGate.auth.oidc.audience`, so chart deployments are unaffected.
- **The MCP server is mandatory-auth.** `MCP_REQUIRE_API_KEYS` defaults **on** in this server (a per-server opt-in; the shared `mcp_auth.py` fleet default stays open): with no API keys configured the server refuses to start and `/mcp` answers **503** — never an OPEN surface because a Secret was not mounted. `0`/`false` restores the keyless development mode for local use. A configured group-key document is a gate of its own and is unaffected.
- **Every outbound OIDC fetch passes a fail-closed URL guard** (`assert_fetch_url_allowed`, vendored `oidc_identity`/`oidc_sso`): `https` anywhere, `http` only to private/in-cluster targets, `file://`/`ftp://` refused outright; plus an optional `{PREFIX}OIDC_URL_HOST_ALLOWLIST` (full hostnames or dot-prefixed suffixes) that narrows the host rule — fail closed.
- **`starlette>=0.40.0` floor** — CVE-2024-47874 (GHSA-f96h-pmfr-66vw): multipart form data was buffered without bound in starlette < 0.40.0, a memory-exhaustion DoS on any endpoint accepting multipart bodies. Pinned in both `mcp/pyproject.toml` and `mcp/Dockerfile` (both were `>=0.37.0`).

None of the new knobs is wired by the chart yet (the helm packaging follow-up is queued): they are read from the environment at process start and ship with the documented defaults.

### Operations

- **G2 volume claims are 1Ti each; the "PVC size is immutable" advice is corrected.** On 2026-12-18 the three `data-seaweedfs-volume-*` claims on SE G2 were expanded in place from 100Gi to 1Ti (`kubectl patch pvc`): `gl4f-filesystem` has `allowVolumeExpansion: true`, and the VAST NFS4 driver (`csi.vastdata.com`, `csi-resizer`) raises the quota online — events `ExternalExpanding → Resizing → VolumeResizeSuccessful`, same PV, `df -h /data` at `1.0T` with used unchanged (~5.4G/server), no pod restarts, and the SeaweedFS master recomputed `Max 303 → 3114` / `Free 171 → 2982` on the volume servers' next heartbeats (`maxVolumes: 0` auto-sizing). The chart default `volume.persistence.size` stays `100Gi`; the G2 site file carries `1Ti`. `volumeClaimTemplates` remain immutable: a Helm upgrade that changes `*.persistence.size` is rejected unless the affected StatefulSet is first deleted with `--cascade=orphan` — or expand the claims in place and leave the values; both paths are supported in [UPGRADE.md](UPGRADE.md). The first PCAI apply (chart 0.3.1, 1Ti values) failed on the immutable template while `seaweedfs-volume` still existed, and `--atomic` rolled the release back; after `kubectl delete statefulset seaweedfs-volume --cascade=orphan`, the retry on chart 0.3.1 recreated `seaweedfs-volume` with the 1Ti template, adopted the three existing pods without a restart (same 17d age, 0 restarts), and restored the volume PDB to 3/2 healthy. The chart remains 0.3.1 — the 0.4.0 chart upgrade is a separate step and needs no orphan-delete now that the templates match. Filer (10Gi) and master (5Gi) claims were left alone. Runbook: [OPERATIONS.md § 3](OPERATIONS.md#3-capacity-and-scaling); evidence: [VERIFICATION.md § 11](VERIFICATION.md#11-verify-after-a-change).

## [0.3.0] — unreleased

Group-scoped access: the two chart-side surfaces stop being all-or-nothing.
`Chart.yaml` is untouched here; `./automation.sh 0.3.0` sets the chart version
and the two chart-side image tags at release time.

### Added

- **One identity policy, enforced by the filer gate and the MCP server.** Until now both surfaces answered only "may this identity use the store at all": `adminGroups` admitted a person to the **whole** filer, and the MCP server's bearer keys were interchangeable over one `mcp.allowedBuckets` allowlist — so a real tenancy boundary meant one deployment per team. A single document (`identityPolicy.*`, rendered by the chart into ConfigMap `<fullname>-identity-policy` — or one you bring via `identityPolicy.existingConfigMap` — mounted at `/etc/seaweedfs-identity` and passed as `GATE_IDENTITY_POLICY_FILE` / `MCP_IDENTITY_POLICY_FILE`) now maps a group to `bucket` or `bucket/prefix` grants, with `admins`, `readonly`, `deny` and a static `uiPaths` allowlist; both services re-read it on an mtime/size change, so an edit needs no restart. **Gate:** with a policy configured it *replaces* `adminGroups` as the admission list (a token gets in when one of its groups is an admin or carries a grant), `/` redirects to the caller's first granted path, `/buckets` is a gate-rendered page listing only that caller's grants, every extracted target (`/buckets/…`, `/dir/…`, `?path=`) must be granted, a `readonly` group may use only `GET`/`HEAD`/`OPTIONS` (every other method is `403`, an allowlist so unlisted verbs fail closed), the static allowlist matches canonical paths only (a `/seaweedfsstatic/../buckets/…` shape cannot smuggle a target past it) and a `uiPaths` entry overlapping `/buckets` or `/dir` is a policy error, and an unusable document answers `503` (and `/readyz` `503`) instead of falling open. The admin key stays break-glass and is checked *before* the policy loads, so a broken document cannot lock an operator out; the injected bar gains "Signed in as <identity>" for OIDC callers. **MCP:** an operator-owned Secret you point `mcp.groupKeys.existingSecret` at (`MCP_GROUP_KEYS_FILE`, one `group: key` per line, a duplicate group line being the rotation window — the chart mounts the Secret and never renders it) is the **authoritative** credential source: a listed key is a **standalone** credential that resolves to its group, a presented key that is not listed is `401` even when `MCP_API_KEYS` accepts it (revocation can only take access away, never promote the caller to the deployment-wide fallback), the break-glass key must be listed in the file under the policy's `admins` group, and an existing-but-empty file is `503` — an authoritative revocation of every team key, not "group keys disabled". `MCP_API_KEYS` is consulted only while no group-key file is configured. A per-request `CallerScope` then enforces that group's grants on every tool — listings are filtered, bucket/key arguments are checked, both presign tools are scoped, `presign_put` refuses a `readonly` group at call time, and `whoami` reports the group plus its buckets/prefixes. A scoped caller must pass canonical keys and prefixes (no leading `/`, no `.`/`..` segment, no `//`, and a requested listing prefix without a trailing `/`), because the policy decides on the normalised form while S3 stores the literal key. Scope errors name only the refused target instead of echoing the deployment allowlist. Neither document is required: with both unset the two services behave exactly as before. The chart fails the render on the combinations that cannot work — policy enabled with no service to mount it in, policy with the gate on but not in `oidc` mode, an empty policy, policy + MCP without group keys, group keys without MCP, and **group keys without the policy** (a standalone key with no scope would get the deployment-wide access instead of a team's grants); the gate warns at startup about a policy that admits nobody, and the MCP server warns about a half-configured pair (policy without group keys, or group keys without a policy) that would silently enforce nothing.
- **Realm roles as the group source — `filerGate.auth.oidc.groupsClaim` now takes a dotted path.** A platform whose IdP governs access with Keycloak realm roles carries them at `realm_access.roles`, not at a top-level `groups` claim, and the gate's flat lookup could not reach them: on such a platform every token resolved to zero groups, so `adminGroups` could never match and the policy would have admitted nobody. The knob accepts a dotted path and the resolved value is normalised exactly as before (a list, or one space/comma-separated string); one setting therefore moves admission, the policy, `adminGroups` and the injected bar onto roles. A path that does not resolve still yields no groups (fail closed), and a deployment that leaves the default `groups` is byte-identical to before. The model this enables is documented in IDENTITY.md § 3: the universal role carries the global buckets, additional roles are unioned on top, and an `admins` role sees everything — a two-tier member/admin deployment with no group taxonomy, extensible later by adding one line per team.
- **`documentation/IDENTITY.md`** — the model: the policy document and grant grammar, the Keycloak checklist, the MCP group keys and their rotation window, enforcement per surface, the failure modes, the values reference, verification steps and rollback. `documentation/AUTH.md` § 3a places it in the credential picture (the policy replaces `adminGroups` as the admission list; the admin key stays break-glass), `documentation/MCP.md` § 6 documents the group keys, and `documentation/CONFIGURATION.md` § 1/§ 3 list the values, environment variables and mount paths.
- **The sign-in page offers both ways in, and the SSO token endpoint is pinned to the discovery origin.** On 2026-12-01 the browser SSO round trip broke on the live deployment: Keycloak runs with `--hostname=<public host>`, so the `.well-known` document served over the in-cluster URL advertised the **public** origin for every endpoint, the gate POSTed the authorization-code exchange to the ingress host *from inside the pod*, and the request hung for the whole `urllib` timeout — `OIDC SSO code exchange failed (URLError: <urlopen error timed out>)` — so every sign-in landed on `/?sso=error`. Because `oidc` mode's page offered only "Sign in with SSO", the button was the only option and every visitor was locked out with no alternative. `_login_page` now renders the SSO button when the browser flow is fully usable (`authenticator.oidc_login_enabled`) **and** the admin-key form when an admin key is configured, folded inside `<details><summary>Use the admin key instead</summary>` when both are available so SSO stays primary; `key` mode is unchanged, a deployment with neither usable says `This deployment has no usable sign-in method configured.`, and a `POST /__gate/login` with no admin key configured answers `401 This deployment does not accept an admin key.` and sets no cookie. Separately, `provider_config()` rewrites the **token** endpoint onto the discovery origin whenever that origin is private/in-cluster (`.svc` / `.svc.cluster.local` / `.local` / RFC 1918 / loopback, path preserved, one INFO line the first time, `_pin_to_provider_origin`), leaving the browser-facing authorization endpoint and any public provider URL untouched — an explicit endpoint still wins. Two new values make a non-Keycloak IdP possible without discovery: `filerGate.auth.oidc.sso.authorizationEndpoint` and `…tokenEndpoint` (both `""`; setting both skips discovery entirely, the token one alone pins just the server-side exchange).

### Fixed

- **A values document that omits `mcp.extraAllowedHosts` no longer crashes the render with a Go nil pointer.** `mcp.yaml` concatenated the in-cluster Host allowlist with `$m.extraAllowedHosts` unconditionally, so a complete paste document written before that key existed — or any document that simply left it out — failed with `error calling concat: runtime error: invalid memory address or nil pointer dereference` instead of a sentence. It now defaults to an empty list. The chart's own `values.yaml` always carried the key, so no rendered release was affected; only hand-written documents were.

### Verified on a cluster (2026-11-30, chart 0.3.0, gate and MCP images v0.3.0)

**Deployed on SE G2.** All nine pods `1/1` with zero restarts; the gate ran `auth_mode=oidc` with `identity_policy=/etc/seaweedfs-identity/policy.json` and no `policy-error` — and since `/readyz` answers `503` when the document cannot load while readiness gates `1/1`, the pod being Ready is itself evidence that the policy parsed. The MCP server answered `401` to every unauthenticated `POST /mcp` and served its eight read tools to a group key; a `member` key's `list_buckets` returned **only** `member-bucket` while the `admin` key returned every bucket; the admin key still reached `/__gate/status` above the policy; and the platform gateway's deployment key stopped authenticating the moment `mcp.groupKeys.existingSecret` was configured — revocation is monotonic, observed rather than asserted.

**Still unobserved:** browser scoping for a non-admin identity (every test account on that cluster is an admin — the SSO round trip completes but the resolved claim was not captured), `whoami` and the refused out-of-scope MCP call, the broken-policy `503`, and STS. `documentation/VERIFICATION.md` § 12 carries the per-row detail and marks each of these as partial.

**The rest of this entry's evidence is the local suites.** The evidence is the local suites: `gate/tests/test_identity_policy.py` and `gate/tests/test_access.py` (parser, matcher, mtime/size cache, target extraction, the decision order, traversal smuggling shapes, the `/buckets` page, the middleware-level `403`/`503`/`302` paths, the "Signed in as" bar and the access log line), `mcp/tests/test_groupkeys.py` and `mcp/tests/test_scope.py` (the key-file parser and cache, per-group scoping on every tool, the `readonly` verdict, `whoami` payloads, standalone group credentials, the deployment-key fallback and the fail-closed `503`), `tests/test_identity_policy_parity.py` (the module is duplicated byte-for-byte into both images and must stay standard-library-only), and the new render-contract cases in `tests/test_chart_render.py`. The packaged artifact must be rebuilt by `helm-p`/`automation.sh` before it is imported again: `templates/mcp.yaml` gained the nil-safety fix above after 0.3.0 was packaged, so the tree is one release ahead of `seaweedfs-0.3.0.tar.gz`.

## [0.2.3] — unreleased

### Added

- **Auto/light/dark theming for the filer UI, injected by the gate.** The upstream assets are `go:embed`ed, so a theme cannot be shipped inside the image without forking SeaweedFS; the gate already rewrites `text/html` for the branding bar, so it now also injects one self-contained `<style>` + early `<script>` before `</head>` and Auto/Light/Dark buttons in the bar. It follows the fleet's ratified contract exactly — `data-theme` on `<html>` with `auto`/`light`/`dark`, the user's choice in `localStorage` under the key `theme`, `:root[data-theme="auto"]` under `prefers-color-scheme`, and the same `--bg`/`--panel`/`--border` variable names as MultimodalRAG, SQLhandler and the LLM gateway. New value: `filerGate.branding.theme` (`off` | `auto` | `light` | `dark`, default `auto`; `off` renders byte-identical to 0.2.2). The upstream filer CSS is a separate `text/css` response the gate does not rewrite, so the injected sheet overrides its selectors — those need re-checking on a SeaweedFS bump.

## [0.2.2] — deployed 2026-11-29 on SE G2

Found by observing the 0.2.1 rollout: the key-entry page could not appear in the real deployment even though the code was correct in isolation.

### Fixed

- **A browser now reaches the key-entry page even when a proxy injects `Authorization`.** The platform's oauth2-proxy replaces the client header with `Bearer <id_token>` and Istio forwards it upstream, so the gate received a credential on *every* request, failed to match it as an admin key, and answered `401` + Basic challenge — the "no credential → `/__gate/login`" rule could never fire, and the user looped on the native dialog that can never succeed. A browser navigation (GET/HEAD, `Accept: text/html`, non-`/__gate/`) is now redirected to the key-entry page on a *failed* credential too. Every other client keeps the exact `401` + `WWW-Authenticate: Basic` contract, and a valid session cookie still wins over the injected header.

## [0.2.1] — image-only (the chart was never deployed)

Fixes found by observing the first live 0.2.0 deployment (chart 0.2.0 + images v0.2.0 are deployed and healthy; this entry is the next image build, and needs `./automation.sh 0.2.1` to publish chart + images together).

### Added

- **A dedicated key-entry page: `GET/POST /__gate/login`.** In `key` mode a browser is no longer asked through the native basic-auth dialog (which demands a "username" that is ignored, and which fails outright if a proxy in front rewrites `Authorization`). The gate now serves a small branded page with one field for the admin key; a correct key plants an `HttpOnly`/`SameSite=Lax` session cookie (`filerGate.auth.sessionMaxAgeSeconds`, default 12 h) and sends the browser back to the path it asked for, with `next` restricted to local paths. Non-browser clients keep the old contract: `401` + `WWW-Authenticate: Basic realm="SeaweedFS"`. In `oidc` mode the same page offers a "Sign in with SSO" button.

### Fixed

- **The gate logged nothing at boot.** `_log_startup` emits the one line an operator needs (`filer-gate config: auth_mode=... admin_key=file:... oidc_admin_groups=N branding=... upstream_host=...`) at INFO, but nothing configured a handler for the `filer_gate` logger and uvicorn leaves the root logger at WARNING — so the line was silently dropped on the live deployment. The gate now attaches its own handler to the `filer_gate` namespace (independent of uvicorn's dictConfig) and honours `GATE_LOG_LEVEL` (default `INFO`). Warnings were always visible because they are logged at ERROR.
- **Kubelet probes buried the access log.** Two probes every ~10s per replica is roughly 17k lines a day. `/healthz` and `/readyz` are now filtered out of uvicorn's access log; `GATE_ACCESS_LOG_PROBES=1` restores them for debugging.

### Verified live (0.2.0)

Read-only observation of the running release, recorded because it is the first cluster evidence for the 0.2.0 features: chart `0.2.0` on every object; 8/8 pods `1/1` with zero restarts; volume StatefulSet rolled 0→1→2; the gate ran `ghcr.io/ai-solution-eng/seaweedfs-filer-gate:v0.2.0`, went `503 → 200` on `/readyz` while the filer restarted (readiness doing its job), and answers `401` on `/`; the UI VirtualService routes to `seaweedfs-filer-gate:8080`; all five PVCs are the pre-upgrade claims (age 4d20h) reattached to the same PVs — no data-bearing volume was replaced.

## [0.2.0] — 2026-11-29

Chart `0.2.0` (from `0.1.7`). It is live on the SE G2 lab; `0.2.2` is cut but not deployed. The `0.1.7` artifact predates all of it.

### Added

- **`filerGate` — an authenticated proxy in front of the filer UI.** The filer's port 8888 has no user model, so the new `filer-gate` Deployment is the only thing that decides who may browse it, and the UI `VirtualService` now routes to the gate instead of the filer. `filerGate.auth.mode: key` (default) takes the admin key from a Secret as HTTP Basic (any username), `Authorization: Bearer`, or `?key=` on `GET`; failure is `401` + `WWW-Authenticate: Basic`. `mode: oidc` runs the Keycloak authorization-code flow (PKCE, CSRF state cookie, `/oauth/oidc/callback`) and admits only tokens whose groups claim intersects `adminGroups` — authenticated-but-not-admin is `403`; the admin key remains break-glass. `filerGate.enabled=false` restores the old direct route. The admin key is mounted as a **file**, so a Secret rotation needs no pod restart. See [AUTH.md](AUTH.md).
- **`filerGate.branding`** — a slim HPE bar injected into HTML responses at the edge, no image fork: the filer UI assets are `go:embed`ed. Injection only touches `text/html` under `injectMaxBytes`, never uncompresses gzip/br bodies, and leaves the page unchanged if anything fails.
- **`mcp` — an MCP server that never puts bytes in a model context.** Streamable-http at `/mcp`, bearer keys from a file-mounted Secret (`MCP_API_KEYS` + `MCP_API_KEYS_FILE`, so rotation needs no restart), read-only by default (`mcp.allowWrite: false` gates `put_text`/`delete_object` at registration time). Tools return metadata and **presigned URLs**, never file content; `read_text` serves a capped text window (default 64 KiB) with an explicit truncation marker and `next_offset`, and refuses binary with a message pointing at `presign_get`. The public route is opt-in and deliberately not behind oauth2-proxy. See [MCP.md](MCP.md).
- **`s3.identities[]` — static identities beyond the generated admin one.** One consumer per entry, scoped per bucket with action strings such as `Read:<bucket>`, `Write:<bucket>`, `List:<bucket>`, `Tagging:<bucket>`. An entry with an empty `secretKey` is generated at render time and therefore rotates on every upgrade — pin it.
- **`s3.iam` — the STS/IAM config surface.** `s3.iam.enabled` mounts a site-supplied IAM document at `/etc/sw-iam/<key>` and starts the gateway with `-iam.config=`, enabling STS `AssumeRoleWithWebIdentity` (Keycloak token → temporary, role-scoped S3 credentials) with OIDC providers, roles and policies. The static admin identity stays valid as the break-glass path, and the render fails without `existingSecret`.
- **`s3.metricsPort`** — the S3 gateway now publishes a metrics listener. `weed s3` gained `-metricsPort` in 4.55, so the gateway is no longer the one component without metrics.
- **`ezua.virtualService.timeout`** — the UI route now has its own timeout knob, default `""` (omitted = disabled), wired in `virtualservice.yaml` exactly like the S3 route. Before this the UI route rendered no `timeout` key at all and therefore inherited **Istio's 15 s default**, which would cut a large browser upload or download mid-transfer now that the gate proxies those transfers.
- **`documentation/AUTH.md`** — the identity model end to end: the three deployment postures, admin key vs OIDC vs STS, where each credential lives, and the deliberate group-claim deviation from "a JWT is never an admin identity".
- **`documentation/MCP.md`** — the agent surface: the no-bytes contract with its arithmetic, the tool table, values/environment, and client configuration.
- **`automation.sh`** — one command per release: bump the chart version and the two chart-side image refs (pushed with `docker buildx build --push`, the fleet's command shape; a `denied` on the manifest now prints the scope probe and the classic-PAT/SSO causes instead of a one-line guess) (in `values.yaml`, both shipped profiles and any `helm/local` site file), build and push both images to **`ghcr.io/ai-solution-eng/seaweedfs-{filer-gate,mcp}:v<version>`** (the fleet's package registry, `REGISTRY` overrides it for an air-gapped mirror), package the chart, run the full suite including the tarball-matches-tree check, and **prune older chart archives** (`prune_charts.py`, keeping the highest version per chart — the same step every other `automation.sh` in the fleet runs, only after the suite passes). It deliberately does not call `bump_version.sh`, whose appVersion/tag rewriting would point this chart at a nonexistent SeaweedFS image. Flags: `--no-build`, `--no-push`, `--skip-tests`, `--no-prune`, `--dry-run`.
- **`imagePullSecrets`** — a top-level list of `{name: ...}` pull secrets applied to every pod in the release. The GHCR packages are public, so anonymous pulls need no secret; the knob exists for a mirror that authenticates. The render fails on a bare string, because Kubernetes would only reject that at apply time.
- **Both chart-side images build on the fleet's runtime**: `python:3.14.10-slim-trixie`, digest-pinned to the same `sha256` the fleet's service images use, instead of the unpinned `python:3.12-slim` the first pass used. `tests/test_image_parity.py` guards the base image, its digest, uid/gid 1000 and port 8080, so a silent runtime bump fails the suite.
- **The chart-side images now default to `ghcr.io/ai-solution-eng/seaweedfs-{filer-gate,mcp}:v<chart-version>`**, matching where the rest of the fleet publishes (`filerGate.image.registry` / `mcp.image.registry` remain the air-gap override). The upstream `chrislusf/seaweedfs:4.55` reference is untouched by that convention.
- **`documentation/UPGRADE.md`** — what an in-place upgrade does to the data on the PVCs, measured by rendering 0.1.7 and 0.2.0 and diffing them: the three data-holding StatefulSets keep identical pod specs and identical `volumeClaimTemplates`, so the claims are reused; only the `helm.sh/chart` pod label changes, which is what rolls them.
- **`tests/test_chart_render.py`** — 36 render-contract tests covering the new wiring (UI route targets the gate, the UI route timeout is off by default and configurable, the admin key is file-mounted, the OIDC env namespace and redirect URI, discrete S3 credentials for MCP, the key file mount, write tools off by default, the opt-in public route) and every new fail-closed render guard. **All passing locally; none of it is a cluster test.**
- **`tests/oidc/verify_sts.py`** — the end-to-end STS check (token → `AssumeRoleWithWebIdentity` → put/get/list/delete), exits 0 on pass or skip.

### Changed

- **The S3 config Secret now publishes discrete `accessKey` and `secretKey`** alongside the `seaweedfs_s3_config` JSON. The JSON blob cannot be referenced by `secretKeyRef`, and the MCP server needs flat keys; when `s3.existingConfigSecret` is set the chart does not own the Secret, so `mcp.s3.existingSecret` becomes required (enforced by the render).
- **The UI `VirtualService` destination moved** from `<fullname>-filer:8888` to `<fullname>-filer-gate:8080`. `filerGate.enabled: false` puts it back.
- **`networkPolicy`** allows the ingress gateway to reach the gate port instead of the filer port, and the MCP port when its public route is enabled.
- **`NOTES.txt`** prints the gate admin-key and MCP bearer-key read commands, the MCP endpoint, and the current write-tool posture.
- **Render guards in `validate.yaml`:** `mode: oidc` without `issuer`/`adminGroups` fails; `mode: oidc` with `authorizationPolicy.enabled` fails (two SSO flows would loop); `mcp.enabled` without `s3.enabled` fails; `s3.iam.enabled` without `existingSecret` fails; `mcp.s3.existingSecret` is required with `s3.existingConfigSecret`; `mcp.presignEndpoint: public` without the S3 VirtualService fails.
- **Default render is now 21 objects** (was 15): the gate and MCP Deployments, Services and Secrets. The hosted-trial profiles render 18/17 and the G2 lab file 18, because both disable `mcp` and suppress the chart Secret.
- **Documentation counts and claims updated** across `README.md`, `ARCHITECTURE.md`, `CONFIGURATION.md`, `DEPLOYMENT.md`, `OPERATIONS.md`, `VERIFICATION.md`, `ROADMAP.md`, `helm/PORTING.md` and the two values READMEs.

### Fixed during cross-model review

The first wiring pass was reviewed by a factual-integrity model and an execution-completeness model; these are the defects that review found, each now covered by a test.

- **The MCP server was unreachable in-cluster as first wired.** `mcp_auth`'s DNS-rebinding guard turns protection ON as soon as either host variable is set, and the chart wired only `MCP_HOSTNAME`, and only on the opt-in public route — so every service-DNS caller received `421` while the pod still reported Ready. The chart now always sets `MCP_EXTRA_ALLOWED_HOSTS` with the Service names, plus an `mcp.extraAllowedHosts` knob.
- **Readiness now proves S3 is reachable.** `readinessProbe` points at `/readyz` (one un-retried call, `MCP_READY_TIMEOUT_SECONDS`); `livenessProbe` stays on the static `/healthz` so an object-store blip cannot restart-loop the pod. Previously a wrong endpoint or stale key left the pod `1/1 Ready` with every tool failing.
- **`helm/values.schema.json`** enforces that the top-level blocks exist, and runs before any template — the only way to fail a stale pasted values document with a sentence instead of a nil-pointer, because Helm keeps rendering after a template-level `fail`. A test deletes a block from a chart copy and asserts the message names it.
- **Three more render guards:** `filer.enabled=false` with the gate on (a route to a Service that is not rendered), a non-8080 `filerGate.port`/`mcp.port` (a dead knob that restart-loops the pod), and `allowList.enabled` with no CIDRs (a DENY policy matching every source).
- **`s3.auth.secretKey` is stable across upgrades.** `s3-secret.yaml` now uses `lookup()` and, for a 0.1.x Secret, reuses the key already inside the JSON — previously every `helm upgrade` silently rotated the credential every client was using.
- **An OIDC knob was misnamed and silently ignored:** the chart set `FILERGATE_OIDC_SSO_COOKIE_MAX_AGE_SECONDS` while the vendored module reads `..._COOKIE_MAX_AGE`. Fixed, and a test now asks the vendored modules which environment names they resolve and asserts the chart sets exactly those.
- **`networkPolicy` gained `allowEgressNamespaces` / `allowEgressCIDRs`** — without them a default-deny namespace silently breaks OIDC and STS key fetching, so authentication fails rather than data access.
- **The harness no longer calls a skip "green":** `tests/run_all.sh` reports `SKIP` and prints `PASS, 1 SKIPPED (not green)`; `pytest.ini` pins `testpaths = tests` so a bare `pytest` at the repo root no longer imports the manual `test_s3_boto3.py` and dies during collection.
- **A packaged-artifact test** compares `seaweedfs-<version>.tar.gz` against the tree (templates, values, schema) so a stale tarball cannot ship a chart nobody tested.
- **Disabling a component now silences that component's own validations.** `mcp.enabled: false` / `filerGate.enabled: false` already removed the objects cleanly (21 → 18 → 15 objects, no dangling references), but the port and `presignEndpoint` guards still fired on the disabled component's inert values. They are now gated on `enabled`, and both switches are covered by render tests.

### Fixed — stale claims corrected

- **"`weed s3` accepts only `-port`, `-filer`, `-config`" was true of 4.23 and is stale for 4.55.** The subcommand now defines `-metricsPort`, `-iam.config`, `-iam.readOnly`, `-domainName`, `-port.grpc`, `-externalUrl` and more; what still holds is that an unknown flag aborts the process during parsing before it binds a socket.
- **"The S3 gateway has no metrics listener"** — closed by `s3.metricsPort` and the Service port; the ROADMAP § 4 entry is marked shipped.
- **"STS temporary credentials do not work; one identity for the whole deployment"** — replaced by the `s3.iam` config surface and `s3.identities[]`. STS is still **unverified on a cluster**; `tests/oidc/verify_sts.py` is the check.
- **"The metrics ports are bound but never scraped"** — they are published on the Services now; only the scraper (ServiceMonitor) remains opt-in.
- **"The filer UI is a full file browser and there is no answer for it"** — the gate is the answer; the remaining gap is that there is still no read-only browser mode.

### Decisions recorded

| Id | Decision | Reason |
|---|---|---|
| D11 | Authenticate the filer UI with a gate, not an image fork | the assets are `go:embed`ed, so branding/authorisation at the edge is the only option that does not own a fork of every SeaweedFS release |
| D12 | Admin key is the default UI credential | the fleet pattern, and SSO alone would grant object access to every PCAI user |
| D13 | MCP returns metadata + presigned URLs, never bytes | base64 inflates 4/3× (~350k tokens for 1 MB) and a blob invalidates the cached prefix after it |
| D14 | STS requires a bring-your-own IAM document | providers/roles/policies are site-specific; a chart-invented document would be a security bug |
| D15 | The two new services are chart-side images | the alternative was extending the upstream image, which is the fork D11 rejects; the cost is two images to build and mirror, tracked in PORTING § 7 |

### Not verified

**Chart 0.2.0 is live on the G2 lab; the gate is verified, MCP and STS are not.** Observed 2026-11-29 (chart 0.2.0; the gate image was bumped from v0.2.0 to v0.2.1 during the day): 8/8 pods `1/1` with zero restarts, the volume StatefulSet rolled `0 → 1 → 2`, the PVCs are the pre-upgrade claims on the same PVs, and the gate answered `401` + `WWW-Authenticate: Basic` without a valid credential, then admitted the admin key. [VERIFICATION.md § 12](VERIFICATION.md) records that evidence and keeps OIDC group denial, MCP `401`, a presigned URL fetching bytes, `read_text` refusing binary and the STS script marked *not yet run*. 0.2.2 is cut but not deployed.

---

## [0.1.7] — 2026-11-24

Packaged as `seaweedfs-0.1.7.tar.gz` from this tree. **It supersedes 0.1.6**, which pins image 4.23 and predates every entry below — including the PodDisruptionBudgets, HPA, securityContext, metrics ports, network policy and backup, none of which exist in that artifact's templates. Importing 0.1.6 with these values would silently ignore the new keys.


### Changed

- **Image tag 4.23 → 4.55** (`values.yaml`, `helm/local/values.g2.yaml`). The argv was re-verified unchanged on 4.55: the S3 gateway still accepts only `-port`, `-filer`, `-config`. *(Corrected in 0.2.0: that last clause was wrong — 4.55 also defines `-metricsPort`, `-iam.config`, `-domainName` and more; see the 0.2.0 entry.)* `Chart.yaml` `appVersion` now reads `4.55` too (chart 0.1.7): it feeds the `app.kubernetes.io/version` label and is the fallback for an empty `image.tag`, so leaving it at 4.23 was a way to get 4.23 back by accident.
- **Pod security is now the chart default.** A deployment whose storage driver ignores `fsGroup` must set `securityContext.enabled=false`; PVCs written by an earlier root-owned deployment should be regenerated rather than reused.
- **The default render is now 15 objects, not 13**: the two PodDisruptionBudgets are on by default. Every count in [VERIFICATION.md](VERIFICATION.md) § 1 is updated with the per-toggle arithmetic.
- **`helm/templates/s3.yaml`** omits `spec.replicas` when `s3.autoscaling.enabled` is true, so a `helm upgrade` cannot reset the replica count the HPA owns. The default render is unchanged.
- **Replication guidance corrected.** `001` is documented as the strongest placement a single-rack cluster can satisfy (one extra copy on a different volume server in the same rack), replacing the earlier `010` recommendation. `010` needs a second rack and `100` a second data center; neither places on a one-rack PCAI cluster, and an unplaceable placement makes writes fail. Comments in `values.yaml` and `helm/local/values.g2.yaml` updated to match.
- **G2 site values moved to the replicated topology**: `volume.replicas: 3`, `master.defaultReplication: 001`.

### Added

- `README.md` — the package front door: what it is, the problem it solves, the two endpoints and their two auth models, the verified state, and the documentation map.
- `documentation/ARCHITECTURE.md` — components, request paths, replication arithmetic, failure matrix, why each Kubernetes object looks the way it does.
- `documentation/OPERATIONS.md` — health baseline, replication repair, capacity, upgrades, key rotation, backup, node drains, uninstall.
- `documentation/CLIENTS.md` — boto3, aws-cli, rclone and Spark recipes, the CA bundle, multipart, presigned URLs, and a client error decoder.
- `documentation/VERIFICATION.md` — the ordered verification ladder with expected outputs.
- `documentation/CONFIGURATION.md` — every values key, the exact argv per component, and the keys that do not do what they look like.
- `documentation/ROADMAP.md`, `documentation/CHANGELOG.md`, `helm/local/README.md`, `.gitignore`, `helm/.helmignore`.
- **`s3.autoscaling`** — opt-in `autoscaling/v2` HorizontalPodAutoscaler for the stateless S3 gateway (`minReplicas: 2`, `maxReplicas: 8`, CPU target 70%, immediate scale-up, 300 s scale-down window). The Deployment omits `spec.replicas` while the HPA owns it, and the render **fails** if a CPU target is set without a CPU request — an HPA measuring utilisation of nothing reports `<unknown>` forever. Volume servers, filer and master stay non-autoscalable by design: PVCs and an embedded metadata store.
- **`helm/values-examples/`** — `values.hosted-trial-ingest.yaml` and `values.hosted-trial-locked.yaml` (3 × 250Gi volume servers, `001`, 1 GB volumes, gateway HPA armed, `~375Gi` usable), byte-identical except `ezua.s3VirtualService.enabled`, plus the folder README.
- **`securityContext`, ON by default** — every pod runs as uid/gid 1000 with `fsGroup`, RuntimeDefault seccomp, no privilege escalation and all capabilities dropped. Nothing in the chart needs root (all ports are unprivileged); the one dependency is the storage driver applying `fsGroup`, and the failure is visible in the first minute with a one-flag rollback. The render fails if `runAsNonRoot` is set without `runAsUser`.
- **`metrics`** — publishes the already-bound `-metricsPort` (9327) on the master, volume and filer Services, plus an opt-in ServiceMonitor for clusters with the Prometheus Operator CRDs.
- **`podDisruptionBudget`** — `maxUnavailable: 1` budgets for the volume servers and the S3 gateway, on by default. Master and filer are excluded: a PDB on a single replica blocks every drain.
- **`networkPolicy`** — opt-in default-deny plus explicit allows (intra-release, DNS, ezua gateway, configured namespaces/CIDRs, a narrower metrics-only door). Off by default; `nodeCIDRs` exists because Calico applies policy to kubelet probes.
- **`backup`** — opt-in CronJob that `rclone sync`s every bucket to a remote you own, with `_versions/<timestamp>` retention so a bad sync is recoverable. Logical backup; restore is a sync back.
- **The S3 credential moved out of the values documents.** `helm/local/values.g2.yaml` and both trial profiles now ship `s3.auth.secretKey: ""` with `s3.existingConfigSecret` naming a Secret you own (`seaweedfs-s3-identity` — deliberately not `seaweedfs-s3-config`, which is the chart's own default name for a release called `seaweedfs` and therefore an object Helm owns). A values document no longer carries a credential, and rotation is `kubectl apply` + rollout restart with no Helm run.
- **`s3_helper.py`** — a bucket/upload/download/`cat` helper with a CLI, path-style and CA handling built in, for moving data in and out without writing boto3 boilerplate.
- `documentation/OPERATIONS.md` § 11 — the ingest-window runbook: open → ingest → close out → lock → rotate, including the abandoned-multipart cleanup that a bucket listing cannot see.

### Fixed

- **Site values no longer enter a packaged chart.** `helm/.helmignore` now excludes `local/` and `PORTING.md`; before this, every tarball built from this tree contained `local/values.g2.yaml` **including the S3 secret key**. Any tarball built before this change and shared outside the machine must be treated as having disclosed that key — rotate it ([OPERATIONS.md § 5](OPERATIONS.md#5-key-rotation)).
- **`s3.existingConfigSecret` now actually names the mounted Secret.** The `seaweedfs.s3SecretName` helper read `s3.existingSecret` — a key `values.yaml` does not define — so a bring-your-own identity Secret was never mounted under the name the operator set. It now resolves from `s3.existingConfigSecret` first (the legacy `existingSecret` key is still honoured). Rendered with `--set s3.existingConfigSecret=my-s3-identity`, the Deployment mounts `my-s3-identity` and the chart renders 12 objects instead of 13.
- **Stale template comments corrected.** `s3.yaml`, `virtualservice.yaml` and `authorizationPolicy.yaml` still claimed the S3 API was "not exposed through the gateway at all" — true before `virtualservice-s3.yaml` was added, false since. Comments now describe the two-host split.
- Stale comments in `helm/local/values.g2.yaml` (a "must stay 000 while volume.replicas is 1" note that contradicted the `001` two lines below it, a "1 volume server" note on a 3-replica block, and a chart version three releases behind).

---

## [0.1.6] — 2026-11-24

### Fixed

- **The S3 gateway no longer hangs silently on startup.** `filer-client` now publishes the filer's gRPC port **18888** alongside 8888. `weed s3` runs with `-iam=true` by default and reaches the filer over gRPC at `<filer port>+10000`; with only 8888 published it dialled `:18888`, got connection refused, and blocked in IAM/bucket initialisation **before binding 8333**. The symptom was a `Running` pod that logged nothing, never listened, and exited 0 on SIGTERM — the most expensive bug in the port.

This is the only difference between the 0.1.5 and 0.1.6 artifacts.

## [0.1.5] — 2026-11-24

Packaged artifact present in this workspace; it still contained the silent-hang bug fixed in 0.1.6. The diff against 0.1.6 is the filer `grpc` Service port and the version string, so 0.1.5's own changes relative to 0.1.4 are not recoverable from this workspace.

## [0.1.0] — 2026-11-24

### Added

- Initial scaffold: `master`, `volume`, `filer` StatefulSets with `volumeClaimTemplates`, `s3` Deployment, five Services (three headless, `-filer-client`, `-s3`), an S3 identity Secret in the upstream schema, two VirtualServices (filer UI, S3 API), a `CUSTOM` AuthorizationPolicy for the UI host, an optional `DENY` source-IP allowlist for the S3 host, and `hpe-ezua` vendor labels applied natively from the label helper.
- `helm/PORTING.md` — why the chart was scaffolded rather than ported, and how each flag was verified.

### Decisions recorded

| Id | Decision | Reason |
|---|---|---|
| D1 | Scaffold the chart rather than port upstream | no egress, no vendored chart; scaffolding kept full control of labels, Services and probes |
| D2 | Two VirtualServices, two auth models | SigV4 clients cannot follow an OIDC redirect; one SSO host would be unusable by every real client |
| D3 | Source-IP allowlist as `DENY`, not `ALLOW` | a host-scoped `DENY` cannot change authorisation for other hosts on the shared gateway |
| D4 | Omit the S3 route timeout rather than set `0s` | `0s` is rejected by Istio admission and fails the whole release; an omitted timeout is already "disabled" |
| D5 | `retries.attempts: 0` on the S3 route | a retried write can duplicate an upload or corrupt a multipart completion |
| D6 | Pass only `-port`, `-filer`, `-config` to `weed s3` | that is the documented flag set; carrying over `-ip.bind`/`-metricsPort` CrashLoops on flag parsing |
| D7 | No `command:` override, no glog flags | the image ENTRYPOINT is already `weed`; `-logtostderr` does not exist in this build |
| D8 | Forgiving S3 probes (120s / 6 failures) | a probe-kill loop destroyed the evidence of the 18888 bug; a stuck gateway must stay inspectable |
| D9 | Embedded LevelDB for the filer, one replica | simplest correct store; an external backend is the HA path, tracked in the roadmap |
| D10 | `001` replication on 3 volume servers | the strongest placement a single-rack cluster can satisfy; `010`/`100` cannot place and fail writes |

---

## Version gaps

Artifacts for `0.1.1`–`0.1.4` are not present in this workspace, so their contents are not recorded here. Only `seaweedfs-0.1.5.tar.gz` and `seaweedfs-0.1.6.tar.gz` were available to diff against the working tree.
