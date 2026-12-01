# OIDC-federated S3 access on SeaweedFS 4.55 (STS + Keycloak)

Reference material for giving a Keycloak-authenticated user or service a **temporary,
policy-scoped S3 credential** on the SeaweedFS gateway, without distributing static keys.

| Artifact | What it is |
|---|---|
| this file | the operator recipe: schema, Keycloak checklist, client flow, fallback |
| [iam-keycloak.example.json](iam-keycloak.example.json) | a complete, valid IAM document for one Keycloak realm with three roles |
| [verify_sts.py](verify_sts.py) | runnable end-to-end check: token -> STS -> put/get/list/delete |
| [schema-notes.md](schema-notes.md) | field-by-field: what the public docs claim vs what 4.55 actually decodes |

**Verification basis.** Every schema claim below was read out of the SeaweedFS source at git tag
`4.55` (commit `a98c9e27`) - see [schema-notes.md](schema-notes.md) for the file:line for each one.
Two items could not be read and are marked `UNVERIFIED` inline; everything else was confirmed.

---

## 0. Mental model, and one warning

SeaweedFS is **not** an OAuth client. It never redirects a browser, never runs an
authorization-code flow, and needs **no redirect URI** in Keycloak. It is a *token verifier*:

1. Keycloak mints a JWT (ID token or access token) for a user or service account.
2. The client presents that JWT to the S3 gateway's STS endpoint
   (`AssumeRoleWithWebIdentity`, on the **same port as S3**).
3. The gateway verifies the signature against the realm's JWKS, checks `aud`/`azp`, maps the
   token's `groups` claim to a role name, and validates the role's **trust policy**.
4. It returns ordinary AWS temporary credentials (`AccessKeyId`, `SecretAccessKey`,
   `SessionToken`, `Expiration`), signed with `sts.signingKey`.
5. The client uses those credentials with SigV4 exactly like static keys.

> **The public `IAM_SUPPORT.md` example is wrong in ways that matter.** It shows `policies`
> and `roles` as JSON objects; 4.55 decodes them as **arrays**. It shows role-mapping targets
> as `arn:aws:iam::role/<name>`; 4.55 stores that string verbatim as a **bare role name**.
> It references `arn:aws:iam::policy/<name>`, which does not exist in 4.55 - roles attach
> policies by **plain name**. It omits the `policy` block entirely. Do not copy it.
> Details in [schema-notes.md](schema-notes.md).

---

## 1. (a) The verified IAM document schema

### 1.1 Wiring: the `-iam.config` flag and the mount path

`weed s3` takes the advanced IAM document on its own flag, **separate from** the static-identity
`s3.json` (`-config`). Both can be set at once, and that is the recommended deployment.

```
weed s3 \
  -port=8333 \
  -filer=<release>-filer-client:8888 \
  -config=/etc/sw/seaweedfs_s3_config \
  -iam.config=/etc/seaweedfs/iam/iam.json \
  -iam.readOnly=true
```

| Flag | Default | Meaning |
|---|---|---|
| `-iam.config` | `""` | path to the advanced IAM config file (this document) |
| `-config` | `""` | path to the static `s3.json` identities file (different file) |
| `-iam` | `true` | enable the embedded IAM API on the S3 port |
| `-iam.readOnly` | **`true`** | disable IAM *write* operations on this server |
| `-externalUrl` | `""` | the URL clients actually use; also read from `S3_EXTERNAL_URL` |

**Recommended mount.** Put the document in a Secret and mount the single key as a file:

```
volumeMounts:
  - name: iam-config
    mountPath: /etc/seaweedfs/iam
    readOnly: true
volumes:
  - name: iam-config
    secret:
      secretName: <release>-s3-iam
      # key: iam.json
```

Use the existing `-config` mount (`/etc/sw`) untouched. `-iam.readOnly=true` is already the
default; set it explicitly because a chart-mounted Secret is read-only anyway and an operator
who tries `CreateRole` against the API should get a clear refusal rather than a confusing write.

Set `-externalUrl` to the public S3 URL (`https://seaweedfs-s3.<domain>`) when the gateway sits
behind the VirtualService. `UNVERIFIED`: whether `externalUrl` is reflected in the STS response;
it is the documented way to make presigned URLs point at the right host.

**The gateway will not start** if the file is missing, is not valid JSON, or has no usable
`sts.signingKey` (the loader's error names all three fallbacks). That is a loud failure - check
`kubectl logs` before the liveness probe kills the pod.

### 1.2 Top-level keys

| Key | Type | Required | Notes |
|---|---|---|---|
| `sts` | object | yes, for federation | session-signing settings, see 1.3 |
| `policy` | object | no | policy-engine settings, see 1.5. **Defaults to deny** once this file exists |
| `providers` | **array** | yes, for federation | OIDC providers, see 1.4 |
| `policies` | **array** | yes, if roles attach any | `{name, document}`, see 1.5 |
| `roles` | **array** | yes, for federation | `{roleName, roleArn, trustPolicy, attachedPolicies}`, see 1.6 |
| `oidcProviderStore` | object | no | `{storeType: memory|filer}`; memory (default) means providers live only in this file |
| `roleStore` | object | no | same shape; memory (default) means roles live only in this file |

Memory stores are correct for a chart-managed document: the file *is* the source of truth, and
nothing an operator creates through the API survives a pod restart. Keep them explicit.

### 1.3 `sts` - the session signer

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `signingKey` | base64 string | **yes** (see fallbacks) | - | base64 of a PEM private key. Go decodes it into `[]byte`, so it is **inline base64, not a path** |
| `issuer` | string | no | `seaweedfs-sts` | value recorded as the session issuer |
| `tokenDuration` | string or int | no | `1h` | lifetime of each issued credential |
| `maxSessionLength` | string or int | no | `12h` | hard ceiling a role cannot exceed |
| `accountId` | string | no | `111122223333` | account id used when ARNs are rendered |

`tokenDuration` / `maxSessionLength` accept a Go duration string (`"1h"`, `"90m"`) **or** an
integer number of nanoseconds. Use the string form.

`signingKey` fallbacks, in the loader's own words: provide `signingKey` here, **or** set
`jwt.filer_signing.key` in `security.toml`, **or** ensure SSE-S3 is initialised. On a chart
deployment none of the fallbacks is reliably present - **generate the key explicitly**:

```bash
openssl genrsa 2048 2>/dev/null | openssl pkcs8 -topk8 -nocrypt -out sts-signing-key.pem
base64 -w0 sts-signing-key.pem   # paste the result as the value of "signingKey"
```

Keep this key **stable across upgrades**: it signs issued sessions, so rotating it invalidates
every credential currently held by a client. Generate once, store in the Secret, never regenerate
on `helm upgrade` (the same trap as the chart's `s3.auth.secretKey`).

### 1.4 `providers[]` - the OIDC connection

Each entry is `{name, type, enabled, config}`. **`providers` decodes as `[]map[string]interface{}`**, so
there is no schema check at parse time: a misspelled optional key inside `config` is silently
dropped, and only a missing `issuer` or `clientId` fails loudly.

| Field | Type | Required | Notes |
|---|---|---|---|
| `name` | string | yes | provider identity, e.g. `keycloak-ua`. Referenced by the role trust policy |
| `type` | string | yes | `oidc` |
| `enabled` | bool | **ignored** | the `-iam.config` loader sets `Enabled: true` regardless - `false` does **not** disable a provider |
| `config` | object | yes | below |

`config` for `type: oidc`:

| Field | Type | Required | Notes |
|---|---|---|---|
| `issuer` | string | **yes** | exact `iss` claim, e.g. `https://<keycloak>/realms/UA`. Trailing slash mismatch is the classic `InvalidIdentityToken` |
| `clientId` | string | **yes** (or `clientIds`) | token accepted when **any** of `aud` or `azp` matches any configured client id |
| `clientIds` | array | alt to `clientId` | several accepted audiences |
| `clientSecret` | string | no | only needed for providers that call the IdP back; STS web-identity does not |
| `jwksUri` | string | strongly recommended | URL of the realm certs endpoint. Omit and it is discovered from the issuer's OIDC metadata |
| `tlsCaCert` | string | no | **filesystem path** to a CA PEM, not inline PEM. Required when Keycloak serves a private CA |
| `tlsInsecureSkipVerify` | bool | no | `true` skips TLS verification of the IdP - lab only |
| `roleMapping` | object | yes, in practice | `{rules[], defaultRole}`, see below |
| `claimsMapping` | object | no | rename claims before use |
| `scopes` | array | no | scopes to request when calling `userInfoUri` |
| `userInfoUri` | string | no | only used for the userinfo path |
| `jwksCacheTTLSeconds` | int | no | JWKS cache lifetime |
| `thumbprints` | array | no | certificate thumbprints |
| `allowedPrincipalTagKeys` | array | no | principal-tag passthrough |
| `policyClaim` | string | no | selects claim-based policy mode (see 3.4) |

`roleMapping` (key is **singular** `roleMapping`, not `roleMappings`):

| Field | Type | Required | Notes |
|---|---|---|---|
| `rules` | array | yes | each rule is `{claim, value, role, condition?}` |
| `rules[].claim` | string | yes | claim to inspect, e.g. `groups` |
| `rules[].value` | string | yes | value the claim must contain. For an array claim, membership |
| `rules[].role` | string | yes | **bare role name** matching `roles[].roleName` - `S3Admin`, **not** an ARN |
| `rules[].condition` | string | no | extra matcher, semantics `UNVERIFIED` |
| `defaultRole` | string | no | bare role name used when no rule matches. Leave empty to fail closed |

### 1.5 `policies[]` and the `policy` block

Two different keys, easily confused:

- **`policies`** (plural) is the **array of policy documents**. Each entry is
  `{"name": "<name>", "document": { ...PolicyDocument... }}`. The `name` is what a role's
  `attachedPolicies` refers to.
- **`policy`** (singular) is the **policy engine config**:
  `{"defaultEffect": "Allow"|"Deny", "storeType": "memory"|"filer"}`.
  **`defaultEffect` defaults to `Deny` as soon as a config file is supplied** - the permissive
  `Allow` default only applies to a zero-config gateway. Be explicit.

A policy document is AWS-shaped: `{Version, Id?, Statement[]}` where each statement is
`{Sid?, Effect, Principal?, Action, Resource, NotAction?, NotResource?, Condition?}`.
`Action` and `Resource` accept **either a string or an array of strings**.

Actions are the **AWS `s3:` vocabulary** - `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`,
`s3:ListBucket`, `s3:GetBucketLocation`, ... The gateway resolves each HTTP request to one of
these strings before evaluating policy. The old coarse verbs (`Read`, `Write`) are *inputs* to
that resolver for static credentials; they are not policy actions.

### 1.6 `roles[]`

| Field | Type | Required | Notes |
|---|---|---|---|
| `roleName` | string | yes | bare name, e.g. `S3ReadWrite` |
| `roleArn` | string | yes | `arn:aws:iam::role/S3ReadWrite`. Account id is **optional**; both `arn:aws:iam::role/X` and `arn:aws:iam::ACCOUNT:role/X` parse |
| `trustPolicy` | object | **yes, fail-closed** | a PolicyDocument. Without a trust-policy validator the STS **denies** every assumption - there is no fail-open path |
| `attachedPolicies` | array of strings | yes | **policy names** from `policies[].name`. `arn:aws:iam::policy/<name>` does not exist in 4.55 |
| `description` | string | no | free text |
| `maxSessionDuration` | int (seconds) | no | 3600..43200; `0` means use the global `maxSessionLength` |
| `source`, `createdAt`, `roleId` | - | no | persistence bookkeeping; leave out of a static document |

Trust-policy shape as used in the example:

```json
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow",
  "Principal": {"Federated": "*"},
  "Action": ["sts:AssumeRole", "sts:AssumeRoleWithWebIdentity"]}]}
```

Three hard rules, all read from the engine:

1. **`Principal.Federated` is compared by exact string equality** against the request context key
   `aws:FederatedProvider`; the only wildcard is `"*"`. The code that *populates* that key for a
   web-identity assume is `UNVERIFIED`, so **the only form that can be certified from source is
   `{"Federated": "*"}`** - which is what [iam-keycloak.example.json](iam-keycloak.example.json)
   uses. With a single configured provider this is not a widening: only that realm can mint a
   token the gateway will accept. Once you confirm the populated value (log it, or read
   `ValidateTrustPolicyForWebIdentity`), replace `*` with that exact string.
2. **List both actions.** The AssumeRole trust evaluation passes `sts:AssumeRole`; the action
   string used on the web-identity path is `UNVERIFIED`. Listing `sts:AssumeRole` *and*
   `sts:AssumeRoleWithWebIdentity` covers both.
3. **`Resource` is ignored for any `sts:` action** - do not add one.

A trust policy is **deny-by-default regardless of `policy.defaultEffect`**: a role is assumable
only if a statement explicitly allows it. A missing `trustPolicy` yields
`trust policy denies access to principal: role has no trust policy`.

### 1.7 The ways this fails *silently*

1. `policies` / `roles` written as **objects** instead of arrays - this one is loud: the whole
   load fails with a parse error.
2. **Unknown keys are not rejected** (no `DisallowUnknownFields`). `roleMappings`, `signingKeyFile`,
   `defaultEffect` misspelled - all silently ignored, then defaults apply.
3. `providers` has no decode-time schema, so a typo in an *optional* inner key is invisible.
4. `enabled: false` does not disable a provider on this path.
5. `LoadStaticRoles`'s error is discarded: a role with a bad ARN or bad trust policy is skipped
   with **only a log line**, and the failure appears later as `AccessDenied`.
6. `defaultEffect` flips to `Deny` the moment a config file is used - a document that omits it
   denies everything it does not explicitly allow.
7. A missing `signingKey` aborts startup (loud, but the pod may be probe-killed first).
8. `policy` vs `policies` confusion: engine config under `policies` fails to decode; policy
   documents under `policy` are silently ignored.
9. `rules[].role` as an ARN - silently produces a `jwt:roles` value that matches no role name.

---

## 2. (b) Keycloak checklist - PCAI `UA` realm

### 2.1 Client

Create (or reuse) one client on the realm the gateway is configured against:

| Setting | Value | Why |
|---|---|---|
| Client type | **OpenID Connect** | - |
| Client ID | `seaweedfs-s3` (must equal `providers[].config.clientId`) | audience check |
| Client authentication | **ON** (confidential) | needed for the password-grant test token; harmless for STS |
| Standard flow | OFF (unused) | STS never redirects a browser |
| **Valid redirect URIs** | **none required** | there is no authorization-code exchange in this flow |
| Web origins | none | no browser call |
| Direct access grants | ON **only for testing** | lets you mint a token with `curl` (2.4) |
| Service accounts | ON **only if** a workload uses `client_credentials` | no human in the loop |

### 2.2 The group claim mapper - the part that actually matters

Keycloak does **not** put group membership in a token by default. Without this mapper the gateway
sees no `groups` claim, every rule misses, and you get `AccessDenied` with a perfectly valid token.

Create a **client scope** (recommended, so it can be reused) and add one mapper:

| Mapper field | Value |
|---|---|
| Name | `groups` |
| Mapper type | **Group Membership** |
| Token Claim Name | `groups` |
| Add to ID token | **ON** |
| Add to access token | **ON** |
| Add to userinfo | ON (optional) |
| **Full group path** | **OFF** |

Then assign that client scope to the `seaweedfs-s3` client as a **Default** scope, so it is always
emitted and clients do not have to request it.

Two details that break silently:

- **Full group path OFF.** With it ON the claim value is `/s3-readwrite` (leading slash) and no
  `roleMapping` rule written as `s3-readwrite` will ever match.
- **Add to ID token ON.** `verify_sts.py` prefers the ID token, and the ID token is the natural
  artefact for a human login. Turning on *both* means the same mapping works whether the caller
  presents an ID token or an access token (a `client_credentials` response has only an access token).

### 2.3 Audience and `azp`

The gateway accepts a token when **any** `aud` entry **or** the `azp` claim matches **any**
configured `clientId`/`clientIds` entry. Keycloak's defaults already satisfy this: an ID token
carries `aud: seaweedfs-s3` and `azp: seaweedfs-s3`. So:

- do **not** replace the client-id audience with an Audience mapper - *add* to it if you must;
- keep `providers[].config.clientId` exactly equal to the Keycloak client ID;
- if you rotate the client, update both sides.

### 2.4 Mint a test token with `curl`

```bash
KEYCLOAK_TOKEN_URL=https://<keycloak>/realms/UA/protocol/openid-connect/token

curl -sS -X POST "$KEYCLOAK_TOKEN_URL" \
  -d grant_type=password \
  -d client_id=<KEYCLOAK_CLIENT_ID> \
  -d client_secret=<KEYCLOAK_CLIENT_SECRET> \
  -d username=<user> -d password=<password> \
  -d 'scope=openid groups' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id_token"])' > /tmp/id_token
```

Inspect the claims before blaming the gateway:

```bash
cut -d. -f2 /tmp/id_token | tr '_-' '/+' | base64 -d 2>/dev/null | python3 -m json.tool
```

Check `iss` (must equal `providers[].config.issuer` character for character, no trailing slash),
`aud`/`azp` (must contain the client id), `groups` (must contain the bare group name your rule
matches), and `exp`.

For a workload token instead of a user:

```bash
curl -sS -X POST "$KEYCLOAK_TOKEN_URL" \
  -d grant_type=client_credentials \
  -d client_id=<KEYCLOAK_CLIENT_ID> -d client_secret=<KEYCLOAK_CLIENT_SECRET> \
  -d 'scope=openid groups' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])'
```

A `client_credentials` token only carries `groups` if the service account itself is a group member
- assign the group to the service-account user, not to the client.

---

### 2.5 The browser and agent path: register the callback, and know which claim

The STS flow above is about **S3 credentials**. The filer gate and the MCP server use
the same realm for a different purpose — deciding *which buckets a person or agent may
see* — and that needs two things this recipe did not previously cover.

**Register the callback.** The gate is an OIDC client itself, so the client named by
`filerGate.auth.oidc.sso.clientId` must list its callback in *Valid redirect URIs*:
`https://<ui-host>/oauth/oidc/callback`. Keycloak answers `Invalid parameter:
redirect_uri` before the user ever reaches the gate otherwise. `scripts/configure-oidc.sh`
registers it idempotently through the admin API — a field-scoped `PUT` carrying only
`clientId`/`name`/`redirectUris`, so a concurrent edit elsewhere on the client is not
clobbered — verifies it landed, and creates the gate client-secret Secret from the
client's own secret (never printed).

**Know which claim carries the names.** Two shapes are common, and the gate accepts
either because `filerGate.auth.oidc.groupsClaim` takes a **dotted path**:

| Claim | Where it comes from | When it works |
|---|---|---|
| `groups` | the `groups` client scope (Group Membership mapper) | only if the scope is assigned to the client **and** the client requests it — Keycloak ships the scope but does **not** assign it, so an app that does not ask gets no claim at all |
| `realm_access.roles` | realm roles, which Keycloak puts in the access token by default | when the platform governs access with roles (`admin`, `member`, …) and the realm still has the `roles` client scope |

Verify rather than guess — the admin API answers the same question as the console's
*Evaluate* tab:

```bash
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$KEYCLOAK/admin/realms/UA/clients/$CLIENT_UUID/evaluate-scopes/generate-example-access-token?userId=$USER_ID" \
  | jq '{groups, realm_access, preferred_username}'
```

`scripts/configure-oidc.sh <username>` runs exactly that and prints the result.

**Observed on the SE G2 platform (2026-11-30).** The `UA` realm had **zero Keycloak
groups**, the `groups` client scope was present but assigned to no client, and the realm
roles shown by the platform IAM page are `admin` and `member`. The platform's own
oauth2-proxy is configured with `groupsClaim: groups` and injects
`X-Auth-Request-Groups`, so whichever claim a deployment reads, it must be the one that
carries those role names — do not assume the realm is stock Keycloak.

## 3. (c) End-to-end client flow

### 3.1 The five steps

1. **Get a JWT** from Keycloak (2.4, or your normal OIDC login for a human).
2. **Assume a role** - POST `Action=AssumeRoleWithWebIdentity` to the **S3 endpoint at path `/`**
   with `Version=2011-06-15`; the STS API shares the S3 port. Send `RoleArn`, `WebIdentityToken`,
   `RoleSessionName`. This call is **unsigned** - no AWS credentials are needed or accepted.
3. **Receive temporary credentials**: `AccessKeyId`, `SecretAccessKey`, `SessionToken`, `Expiration`.
4. **Call S3** with SigV4, `X-Amz-Security-Token` set from `SessionToken`, path-style addressing.
5. **Refresh** before `Expiration` by repeating 2-4; never cache past expiry.

### 3.2 Minimal boto3

```python
import boto3
from botocore import UNSIGNED
from botocore.config import Config

endpoint = "https://seaweedfs-s3.<domain>"

sts = boto3.client("sts", endpoint_url=endpoint, region_name="us-east-1",
                    config=Config(signature_version=UNSIGNED))
creds = sts.assume_role_with_web_identity(
    RoleArn="arn:aws:iam::role/S3ReadWrite",
    RoleSessionName="alice-session",
    WebIdentityToken=id_token,
)["Credentials"]

s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                  aws_access_key_id=creds["AccessKeyId"],
                  aws_secret_access_key=creds["SecretAccessKey"],
                  aws_session_token=creds["SessionToken"],
                  config=Config(signature_version="s3v4",
                                s3={"addressing_style": "path"}))
```

`signature_version=UNSIGNED` on the STS client is deliberate: `AssumeRoleWithWebIdentity` is an
unauthenticated API, and signing it with no credentials makes botocore raise instead of calling.

### 3.3 Failure decoding - read the error code, not the message

| Error code | Where | What it means | Check, in order |
|---|---|---|---|
| `InvalidIdentityToken` | STS | the JWT was rejected before any role was considered | (1) `issuer` exact match incl. trailing slash; (2) can the **gateway pod** reach `jwksUri`? (3) `clientId` vs `aud`/`azp`; (4) token expired / clock skew; (5) `tlsCaCert` path readable |
| `AccessDenied` | STS or S3 | token accepted, but a role, trust policy, or policy statement refused | (1) rule `claim`/`value` vs the actual token claim; (2) `rules[].role` is a **bare name**; (3) role's `trustPolicy` admits the principal; (4) policy `Action`/`Resource` cover this bucket |
| `SignatureDoesNotMatch` | S3 | temp credentials reached S3 but signing failed | (1) `SessionToken` actually passed; (2) proxy/VirtualService not rewriting `Host`; (3) path-style addressing on; (4) correct `region` |
| `ExpiredToken` | S3 | session past `Expiration` | shorten the test; raise `sts.tokenDuration` / role `maxSessionDuration` |
| `NoSuchBucket` | S3 | bucket missing or invisible | create it with the static admin identity (4) before testing |
| `InvalidAccessKeyId` | S3 | S3 does not know the key | the STS reply did not come from this gateway (wrong `STS_ENDPOINT`) |

`verify_sts.py` prints these hints inline next to each failure.

### 3.4 What `roleMapping` does, and does not do

This is the most misread part of the design, and it is a security matter.

- The **role that gets assumed is the `RoleArn` the client sends.** On the web-identity path the
  mapped role names are not resolved to a role definition - the mapping's output (`jwt:roles`) is
  surfaced as request context for ABAC / trust-policy conditions.
- Therefore **`roleMapping` by itself does not stop a `S3ReadOnly` user from asking for
  `arn:aws:iam::role/S3Admin`.** The boundary has to be the role's **trust policy**.
- And with the only certifiable `Principal` form being `{"Federated": "*"}` (1.6), the trust
  policies in the example are **not yet group-isolating**. Until you confirm the populated
  `aws:FederatedProvider` value and add a group condition, treat all three roles as reachable by
  any valid token from the realm.

**Test the negative case explicitly.** With a read-only user's token, request
`arn:aws:iam::role/S3Admin` and confirm you get `AccessDenied`. If you do not, the roles are not
isolated - restrict who can reach the STS endpoint before shipping.

---

## 4. (d) The static-identity fallback (admin key)

### 4.1 When to use it

The static `s3.json` identity is the chart's existing mechanism and it does not go away. Use it for:

| Situation | Why the static identity is the right tool |
|---|---|
| **Bootstrap** | the first bucket must exist before a role policy can grant anything, and no IdP is wired yet |
| **Break-glass** | Keycloak is down, the IAM document failed to load, or the trust policy denies everything - you still need a way in |
| **IdP-less machine consumers** | in-cluster jobs, the backup CronJob, the MCP server, `rclone` - anything that cannot do OIDC |
| **Store smoke test** | proving the gateway and filer work, independent of the identity path |

Do **not** use it for per-person access: one shared key, no expiry, no attribution in the access log,
and rotating it breaks every consumer at once. That is exactly what the STS path replaces.

### 4.2 The `s3.json` document (already rendered by the chart)

`-config=/etc/sw/seaweedfs_s3_config`, mounted from the `s3-config` Secret:

```json
{"identities": [{"name": "admin",
  "credentials": [{"accessKey": "<ACCESS_KEY>", "secretKey": "<SECRET_KEY>"}],
  "actions": ["Admin", "Read", "Write"]}]}
```

This is a **different file** from the IAM document, on a **different flag**. Set both:
`-config` keeps the admin fallback, `-iam.config` adds federation. They do not conflict.

### 4.3 Per-bucket scoping for a team key

The chart's `s3.identities[]` surface documents a bucket-scoped form of the action verb:

```json
{"name": "team-a", "credentials": [{"accessKey": "team-a", "secretKey": "..."}],
 "actions": ["Read:team-a", "Write:team-a", "List:team-a"]}
```

**Verification status: VERIFIED against 4.55 source** - see [schema-notes.md](schema-notes.md) section I.
The suffix is real, and the verbs are **case-sensitive**. Three rules the chart docs should state:

- **Always suffix.** An unsuffixed verb (`Read`, `Write`, `List`, `Tagging`, `Admin`) grants that
  action on **every bucket** on the gateway. A team identity must never use the bare form.
- **No wildcards in a team identity.** A typo containing `*` or `?` silently becomes a glob and can
  over-grant; a plain typo is a silent *deny* (the identity loads, then refuses everything), which
  reads as a permissions bug rather than a config error. Neither failure is loud. Prefix scoping is
  only possible *with* a wildcard - `Read:<BUCKET>/logs` matches nothing, `Read:<BUCKET>/logs*` works.
- **`Admin:<bucket>`** is the per-bucket admin form; bare `Admin` is cluster-wide.

Confirm with this two-command test before handing a team a scoped static key:

```bash
# 1. the scoped key works on its own bucket
aws --endpoint-url $S3_ENDPOINT s3 ls s3://team-a/
# 2. and is refused on a neighbour (expect AccessDenied, NOT a successful empty listing)
aws --endpoint-url $S3_ENDPOINT s3 ls s3://team-b/
```

If step 2 succeeds, the suffix is not being honoured and the key is wider than it looks - stop and
check the deployed version before issuing any team-scoped static key.

---

## 5. Files here, and how to run the verifier

| File | Purpose |
|---|---|
| [README.md](README.md) | this recipe |
| [iam-keycloak.example.json](iam-keycloak.example.json) | the reference IAM document; every placeholder is `<ANGLE_BRACKETED>` |
| [verify_sts.py](verify_sts.py) | end-to-end check, env-driven, skip-clean for CI |
| [schema-notes.md](schema-notes.md) | field-by-field verification table with file:line evidence |

### 5.1 Run the verifier

```bash
export KEYCLOAK_TOKEN_URL=https://<keycloak>/realms/UA/protocol/openid-connect/token
export KEYCLOAK_CLIENT_ID=seaweedfs-s3
export KEYCLOAK_CLIENT_SECRET=<secret>      # or KEYCLOAK_USERNAME / KEYCLOAK_PASSWORD
export STS_ROLE_ARN=arn:aws:iam::role/S3ReadWrite
export S3_ENDPOINT=https://seaweedfs-s3.<domain>
export S3_BUCKET=<BUCKET>
export S3_FORBIDDEN_BUCKET=<other-bucket>    # optional: asserts the role is NOT wider than intended

python3 tests/oidc/verify_sts.py
```

It prints a PASS/FAIL matrix: `token`, `sts`, `put`, `get`, `list`, `delete`, `gone`, `deny`.

- **exit 0** - everything passed, **or** the run was skipped because the env was not set
  (prints `SKIP: env not set`). Safe to run unconditionally in CI.
- **exit 1** - a check failed. Each failure carries the hint from 3.3.

No secret is printed: tokens are shown as a sha256 fingerprint, access keys masked.

`STS_ENDPOINT` defaults to `S3_ENDPOINT` because STS is served on the S3 port - override it only
if you front STS with a separate host.
