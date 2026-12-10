# Identity and access — groups, buckets, and the two surfaces

SeaweedFS has no user database. The filer's port is unauthenticated by design and
the S3 gateway's only notion of identity is a document of access keys, so every
"who may see what" decision has to live in the two chart-side services: the
**filer gate** in front of the browser UI and the **MCP server** in front of an
agent. This document describes the model that does it, the one file that
configures it, and what it deliberately does not do.

The short version: **Keycloak is the user table, one policy file says what each
group may reach, and one Secret says which key belongs to each group.** There is
no database, no per-user record, and no provisioning step.

---

## 1. The model

```
Keycloak realm group  ──►  JWT "groups" claim  ──►  identity policy (group → buckets)
                                                            ▲
                 MCP group-key Secret (key → group) ─────────┘
```

| Object | Owned by | Contains | Changes take effect |
|---|---|---|---|
| Keycloak group membership | the platform admin | which people are in which group | at the next token issuance |
| `identityPolicy` ConfigMap | this chart (values) or an operator ConfigMap | group → bucket/prefix grants, admins, readonly, deny | on the next request (file re-read) |
| MCP group-key Secret | the operator | one `group: key` line per team | on the next request (file re-read) |

A **group** is the unit of policy. There is no per-user entry anywhere: a user's
reach is the union of the grants of the groups their token carries. Two groups
that share a bucket are how collaboration happens; a prefix grant inside a
shared bucket is how it stays scoped.

## 2. What a user sees

In `filerGate.auth.mode: oidc` with `identityPolicy.enabled: true`:

| Request | Result |
|---|---|
| `GET /` | `302` to `/buckets/<first granted path>/`; a caller whose only grants are globs goes to the glob's concrete prefix when it names one (`shared/team-a*` → `/buckets/shared/team-a/`), and to `/buckets/` when it does not (`data-*`). **Except** a caller in an `admins` group, which is proxied to the filer root with no redirect |
| `GET /buckets` | a gate-rendered page listing **only** the caller's grants |
| `GET /buckets/<granted>/...` | proxied to the filer |
| `GET /buckets/<not-granted>/...` | `403`, reason logged with the identity and groups |
| a method outside `GET`/`HEAD`/`OPTIONS` from a `readonly` group | `403` (the filer UI still shows the buttons) |
| any other path | `403` unless it is on the static allowlist |

The admin key is unchanged and remains break-glass: it is never subject to the
policy, and it is checked before the policy is loaded. A token whose groups
include a group in `admins` also sees everything.

Two things the table hides. **Public paths are decided before this layer**, so
`/healthz`, `/readyz`, `/__gate/login`, `/__gate/logout` and `/oauth/*`
stay public even under a policy — for `GET`/`HEAD` only, plus the login form's
`POST`. Any other method on those paths is authenticated first (a
`POST /healthz` is `401` anonymous and `403` under a policy; only the admin
key's break-glass bypass reaches the proxy with it). And **`/__gate/status` is not a bucket target**, so a policy user
asking for it gets `403` with `{"error": "no-target"}` — the JSON body still
names the identity and groups, which is what an operator debugging a policy
needs (the decision is also logged, § 7).

## 3. The policy document

Rendered by the chart from values into one ConfigMap key (`policy.json`):

```json
{
  "version": 1,
  "admins":   ["swfs-admins"],
  "readonly": ["swfs-readers"],
  "deny":     ["*-secrets"],
  "groups": {
    "swfs-team-a": ["team-a", "shared/team-a*"],
    "swfs-team-b": ["team-b", "shared/team-b*"],
    "swfs-data":   ["data-*"]
  },
  "uiPaths": ["/seaweedfsstatic/", "/favicon.ico"]
}
```

| Field | Meaning |
|---|---|
| `groups` | group name → list of grants. A caller's grants are the union over every group its token carries. |
| `admins` | groups with unrestricted access (all buckets, all methods, not subject to `deny`). |
| `readonly` | groups that may use `GET`/`HEAD`/`OPTIONS`. It is an **allowlist**: every other method is refused (`POST`/`PUT`/`PATCH`/`DELETE` and also `MKCOL`, `MOVE`, `COPY`, `PROPPATCH`, `LOCK`, `TRACE` — the proxy forwards any verb, so an unlisted one must fail closed rather than be treated as a read). Being an admin wins over being readonly. |
| `deny` | patterns that **win over every grant**, matched against the bucket name and the full path. |
| `uiPaths` | extra static paths every admitted user may fetch (the gate also allows `/seaweedfsstatic/`, `/favicon.ico`, `/robots.txt`). A trailing `/` makes an entry a prefix. `"/"` is ignored; an entry that equals, sits under, **or is a prefix of** `/buckets` or `/dir` is a **policy error** — the static allowlist is decided before the bucket check, so it would disable the policy. |

### Grant grammar

A grant is `bucket` or `bucket/prefix`. `*`, `?` and `[]` glob both parts.

| Grant | Covers | Does not cover |
|---|---|---|
| `team-a` | everything in bucket `team-a` | `team-ab`, bucket `team-b` |
| `team-a/analytics` | `analytics` and everything under it | `analyticsX`, the bucket root, sibling prefixes |
| `shared/team-a*` | `shared/team-a`, `shared/team-a/report.pdf` | `shared/team-b/...` |
| `data-*` | every bucket starting with `data-` | other buckets |

A prefix grant does **not** imply its bucket root: a caller granted
`shared/team-a*` lands on `/buckets/shared/team-a/` and the "up" link to
`/buckets/shared/` is a 403. That is deliberate — you can only touch what you
are granted. Whole-bucket grants are the common case and behave intuitively.

Glob grants are enforced but not enumerable: the `/buckets` page lists concrete
grants only, because listing glob matches would need a filer call per page view.
A globbed grant is still reachable by URL.

### The member / admin model (roles as the unit)

A platform whose IdP carries realm roles rather than groups needs no new
concept here: point `filerGate.auth.oidc.groupsClaim` at the roles and let the
union do the work. Every caller's reach is the union of the grants of every
value in that claim, and an `admins` value sees everything.

```yaml
filerGate:
  auth:
    oidc:
      groupsClaim: "realm_access.roles"   # Keycloak realm roles, nested one level down

identityPolicy:
  enabled: true
  admins: [admin]                 # full access, exempt from deny
  groups:
    member: [shared, docs]        # every user has `member`: this is the GLOBAL set
    swfs-team-a: [team-a]         # optional: the union adds this on top
    swfs-team-b: [team-b]
```

| Caller | Effective reach |
|---|---|
| `member` only | `shared`, `docs` — the global set |
| `member` + `swfs-team-a` | `shared`, `docs`, `team-a` — union, not replacement |
| `admin` | everything, including buckets no group names |

This is the same shape as a "global dataset plus per-group grants" model: the
universal role carries the global set, and additional roles are additive. Two
tiers (member/admin) is a complete deployment on its own; adding a team later is
one line in the policy file and needs no release, because the document is
re-read per request.

Admission follows the same table: a verified caller is admitted when it is an
admin or when ANY of its values has a grant, so a policy that lists `member`
admits every user the IdP gives that role to.



## 4. Keycloak setup checklist

The gate verifies the token itself (RS256 against JWKS, `iss`/`aud`/`exp`/`nbf`/RFC
9068 `typ`) and then reads the `groups` claim. Six things must be right:

1. **Groups exist and users are members.** Realm → Groups.
2. **The `groups` claim is in the access token.** Keycloak ships a `groups`
   client scope (Client scopes → `groups` → Mappers → Group Membership → claim
   `groups`), but it is **not assigned by default**, and a platform whose SSO
   client does not request it emits no claim at all. Two clicks and one value
   make it work:

   * Clients → the deployment's client → Client scopes → Add client scope →
     `groups` → **Optional**. Choose Optional, not Default: Default adds the
     claim to every application's token on the platform, Optional applies it
     only to the clients that ask for it.
   * `filerGate.auth.oidc.sso.scopes: "openid profile email groups"` — the gate
     is then the only client that asks, and the only one whose tokens carry the
     claim.

   A token with no `groups` claim is refused in policy mode (no groups ⇒ no
   grant) and cannot match `adminGroups` either, so this step is a prerequisite
   for both. While you are in the mapper, check **Full group path**: it decides
   whether the claim says `team-a` or `/team-a`, and the policy matches the
   string exactly.
3. **"Full group path" is off, or the policy uses the full path.** Keycloak ships
   the mapper with full paths ON, so values arrive as `/swfs/team-a`. The matcher
   is exact-string, so `/swfs/team-a` and `swfs/team-a` are different groups.
   Pick one spelling and use it in the policy file.
4. **`filerGate.auth.oidc.audience` is this deployment's own client id**, not the
   shared `ua` client. A token minted for any other `ua`-fronted application
   authenticates here otherwise — and now it would also carry foreign groups.
5. **The access-token lifespan is the session length (oidc mode).** In `oidc` mode
   the browser holds an SSO cookie whose value is the raw access token, and there
   is no refresh flow, so the browser is sent through SSO again when the token
   expires. A 5-minute realm token means a redirect every
   5 minutes; set the realm lifespan to what `filerGate.auth.oidc.sso.cookieMaxAgeSeconds`
   (default 12h — the SSO cookie's lifetime) is meant to express. Revocation
   latency is the same number.
   **This is a different cookie from the key-login cookie.** The key-login cookie
   (set by `POST /__gate/login`, § AUTH.md §2) holds a signed session token
   (`v1.<issued_at>.<mac>`, HMAC-SHA256 keyed by the admin key) — not the admin
   key, and not the access token. The SSO cookie expires from
   `filerGate.auth.oidc.sso.cookieMaxAgeSeconds` (default 12h); the key-login
   cookie from `filerGate.auth.sessionMaxAgeSeconds` (default 12h). Only the SSO
   cookie holds token material.

6. **The callback URL is registered on the client.** Keycloak refuses an
   unregistered `redirect_uri` with `Invalid parameter: redirect_uri` before the
   user ever reaches the gate. `scripts/configure-oidc.sh` does this (and the rest
   below) against the realm's admin API, idempotently: it adds
   `https://<endpoint>/oauth/oidc/callback` to the client's valid redirect URIs
   with a field-scoped `PUT` (so a concurrent edit elsewhere on the client is not
   clobbered) and verifies it landed. The same script creates the gate's
   client-secret Secret from the client's own secret — never printed — and
   generates an example access token for a username so you can see which claim
   actually carries the group names (`groups` vs `realm_access.roles`) instead of
   guessing:

   ```bash
   ./scripts/configure-oidc.sh <username>
   ```

Group changes are not instant: a user keeps their old groups until the token they
hold expires. That is the price of a stateless gate.

## 5. MCP group keys

The MCP server resolves a presented bearer key to a group and then applies that
group's grants to every tool call. When the group-key file is configured it is
the **authoritative** credential source: a key listed there authenticates by
itself and resolves to its group, and any other presented key is refused. The
keys live in a Secret the operator owns:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: seaweedfs-mcp-group-keys
stringData:
  keys: |
    # group: key      (duplicate a group line during a rotation window)
    swfs-team-a: 9f2c8e...
    swfs-team-b: 41ab07...
```

**What you do.** Create that Secret yourself — the chart never renders it and
never invents a key — with one `group: key` line per team under the key
`mcp.groupKeys.existingSecretKey` (default `keys`), then set
`mcp.groupKeys.existingSecret` to its name. The chart mounts the named key at
`/etc/mcp-group-keys/<existingSecretKey>` and passes it as
`MCP_GROUP_KEYS_FILE`; the server re-reads the file per request on an
mtime/size change, so adding or removing a line needs no restart and no Helm
run. Creating or rotating the Secret is a `kubectl apply` — see
[OPERATIONS.md](OPERATIONS.md) § 5 for the rotation shape. List the
**break-glass key** in this file too, under the policy's `admins` group: once
the file is configured, `MCP_API_KEYS` is no longer consulted, so an unlisted
deployment key stops authenticating.

**It requires the policy.** `mcp.groupKeys.existingSecret` set with
`identityPolicy.enabled: false` is a **render error**
(`helm/templates/validate.yaml`): a group key is a standalone credential, so
without a policy it would authenticate *unscoped* and every team key would get
the deployment-wide access (`mcp.allowedBuckets`, and writes when
`mcp.allowWrite` is on) instead of its team's grants. Failing the render is
what keeps that from being a silent privilege expansion.

The rules, as the parser enforces them:

* **A configured group-key file is the authoritative credential source.** A key
  listed there is a **standalone credential**: it authenticates by itself and
  does **not** have to appear in `MCP_API_KEYS`. A presented key that matches
  nothing in the file is refused with `401` — even when `MCP_API_KEYS` /
  `MCP_API_KEYS_FILE` would accept it. Those are consulted **only** when no
  group-key file is configured (the single-team deployment), which is what makes
  revocation monotonic: removing a line can only take access away, never promote
  the caller to the deployment-wide fallback.
* **The break-glass key must be listed in the file too**, under the policy's
  `admins` group. That keeps its use auditable and revocable like any other key;
  an unlisted deployment key stops authenticating the moment the file is
  configured (`401`).
* A second line for the same group is the **rotation window**: every listed key
  resolves to that group, so add the new key, move the clients, remove the old
  line.
* A key may belong to exactly **one** group; listing it under two is refused
  (`GroupKeysError`) rather than resolved arbitrarily. A line carries exactly one
  `:`, so a group name with a colon cannot be silently shortened into a
  different group. Keys are never logged or echoed in an error message — errors
  carry the file path, the line number and the group name only.
* A configured file that is missing, unreadable, malformed **or empty** fails
  closed: every `/mcp` request answers `503` (probes unaffected) until it parses
  again. An existing-but-empty file is an **authoritative revocation** of every
  team key — emptying it must revoke access, never re-enable the deployment
  fallback. To disable group keys, unset `MCP_GROUP_KEYS_FILE` (or
  `mcp.groupKeys.existingSecret` in the chart).
* A group-key file **without** an identity policy cannot be scoped. The chart
  refuses that combination at render time; because the image can also be run
  without the chart (env only), the server prints a one-shot startup warning for
  it as well — otherwise the keys would silently keep full access.

**What a team key is.** It is a *team* credential, not a personal one: everyone
on `swfs-team-a` shares it, so actions are attributable to the team and not to a
person, and a leaked key exposes that team's grants until the line is removed.
Per-person attribution would need a key registry — deliberately out of scope.

`whoami` returns the caller's `group`, `admin`, `readonly`, `buckets` and
`prefixes` so a team can verify what its key actually got.

## 6. Enforcement

| Surface | Identity from | Checked per request | On failure |
|---|---|---|---|
| Filer gate | verified JWT `groups` claim, admitted by the policy | every extracted target path, the method, the static allowlist | `403` (or `302` for `/`); `503` when the document is unusable |
| MCP server | presented key → group (group-key file) | bucket and key prefix on every tool, including both presign tools; the `readonly` verdict on writes | tool error naming only the refused target; `503` when a document is unusable |

The gate's two layers are separate on purpose: **admission** (`auth.py`
`_policy_admission`) answers "may this identity use the store at all" — a group
in `admins` or any grant-bearing group — and **access** (`access.py` `decide`)
answers "may it touch this one target". A policy that admits a user with no
grants would still refuse every path, which is why a document with no `groups`
and no `admins` is a render error, and why the gate warns at startup when
`groups` is empty — an admin-only policy admits the operators and refuses
everyone else, so it is legal but almost never what you meant.

**Which paths the gate treats as targets.** The filer UI addresses data three
ways, and the gate extracts all of them: the URL path under `/buckets/...`, the
URL path under `/dir/<target>` (the upload/mkdir surface), and the `path=`
query parameter used by the listing endpoint. Every extracted candidate must be
allowed; a request that carries no recognisable target is refused.

Paths are normalised before matching: percent-decoding is repeated (so
`%252e%252e` cannot smuggle a `..`), backslashes are folded, empty and `.`
segments are dropped, and any `..` segment, NUL, CR or LF refuses the request.
One poisoned candidate refuses the whole request — a path the upstream might
parse differently than the gate did must never slip through by being dropped.

**The static allowlist only ever matches a canonical path.** It is checked before
the target rules, so it has to be: `/seaweedfsstatic/../buckets/team-b/x` would
otherwise be "allowed" as a static asset and then reach the filer as
`/buckets/team-b/x` (the upstream HTTP client removes RFC 3986 dot segments).
The gate therefore normalises the request path first and **refuses the request
outright** (`403`, `bad-target`) when the path is not already canonical — a
`..` segment, a doubled slash, a trailing dot-segment, anything normalisation
would rewrite. Only a canonical path can reach the static branch, and an entry
there can never cover `/buckets` or `/dir`.

**Where the MCP server applies it.** `s3store.CallerScope` is the per-request
view of one group's grants: `list_buckets`/`list_objects` filter their results,
every bucket/key argument is checked (`_bucket`, `_deny_target`), both presign
tools are scoped, and a `readonly` group is refused before the write switch is
consulted. Errors name only the requested target — never the caller's allowlist
or another team's bucket.

**A scoped caller must use canonical keys and prefixes.** The policy decides on
the *normalised* form while S3 operates on the *literal* key, so a target that
`identity_policy.normalize_target` would rewrite is a scope escape: for a
caller granted `shared-bucket/logs`, the keys `/logs/x`, `./logs/x`,
`//logs/x`, `logs//x`, `logs/./x` and `logs/../x` all normalise to
`shared-bucket/logs/x` (allowed) while S3 stores or reads a different key. A
scope-active caller is therefore **refused** (`ScopeNotAllowedError`, naming the
target) for any non-canonical key or prefix. One deliberate consequence: a
listing prefix must not end in `/` — pass `logs`, not `logs/` — while the
common prefixes S3 **returns** keep their trailing slash (they are only checked
for visibility, never re-interpreted). A caller with no group scope (no
group-key file configured) is unchanged.

## 7. Failure modes — all fail closed

| Situation | Behaviour |
|---|---|
| `identityPolicy.enabled: false` | today's behaviour, byte-identical: `adminGroups` admits, the whole filer is visible |
| the policy file is missing, unreadable or invalid | the gate answers `503` with a short reason and `/readyz` reports `503` (so a rollout of a broken document stops); the admin key still works; the MCP server answers `503` on `/mcp` |
| `identityPolicy.enabled` with the gate on and `auth.mode: key` | the policy is **inert** (key mode carries no group claim, and only the admin key — which bypasses the policy — gets in); the chart refuses the combination at render time and the gate warns at startup |
| a verified user has no grant-bearing group | `403` naming the groups presented (admission), and a policy with an empty `groups` is a render error |
| a request has no recognisable target path | `403` (`no-target`), logged — this includes `/__gate/status` |
| a `readonly` group sends any method outside `GET`/`HEAD`/`OPTIONS` | `403` (`read-only`), logged; the MCP server refuses the equivalent tool call |
| a `deny` pattern covers the target | `403` (`denied`) even when a grant also matches; admins are exempt |
| a group key is removed from the Secret | the next request with it is `401` — **always**, even if `MCP_API_KEYS` still lists the same string: a configured group-key file is authoritative, so revocation can only take access away |
| the group-key Secret is emptied (or made unreadable/invalid) | every `/mcp` request is `503` until a key is restored: an existing-but-empty file is an authoritative revocation, not "group keys disabled". Unset `mcp.groupKeys.existingSecret` to go back to the deployment key set |
| the deployment/break-glass key is not listed in the group-key Secret | `401` on the MCP server once the file is configured — list it under the policy's `admins` group to keep it working (the gate's admin key is unaffected) |
| a group key is rotated | add the new line for the same group, move clients, remove the old line — every listed key resolves to the group, no restart |
| a scoped caller sends a non-canonical key or prefix (`/logs/x`, `logs/`, `logs/../x`) | a tool error naming the target, never a normalised reinterpretation; the deployment/legacy caller is unchanged |
| a half-configured pair (image run without the chart) | a policy with no group-key file leaves the deployment keys with the full/legacy access; group keys with no policy authenticate but cannot be scoped, so they too keep the full/legacy access. The chart refuses both combinations at render time; the server prints a one-shot startup warning naming the value to set |

A policy that was valid and then becomes invalid keeps failing until the file
changes again: silently enforcing a stale ACL is worse than a loud 503. The
mtime/size cache is why the recovery needs no restart — edit the file, and the
next request re-reads it.

Every decision is logged once: identity, groups, extracted targets and the
reason (`gate/src/filer_gate/app.py` `_log_access`, INFO for a deny, DEBUG for an
allow). That line is what to grep after "I cannot see my bucket".

## 8. What this is not

- **Not a data boundary.** `filer-client:8888` is unauthenticated inside the
  cluster by design, the S3 admin key is shared, and anyone who can reach the
  filer directly is outside this model. It is a tenancy and UX boundary for the
  browser and agent surfaces; network policy is what keeps 8888 private.
- **Not per-user.** Two people in the same group are indistinguishable to both
  surfaces. That is the design, not an omission.
- **Not a read-only UI.** A `readonly` group's upload and delete buttons are still
  rendered by the filer; pressing them returns `403`. SeaweedFS has no read-only
  browser mode to switch on.
- **Not a replacement for S3 credentials.** The S3 host keeps its own identity
  document; `s3.identities[]` and STS are unaffected by this document.

## 9. Values reference

| Value | Default | Meaning |
|---|---|---|
| `identityPolicy.enabled` | `false` | turn the model on; requires `filerGate.auth.mode: oidc` **when the gate is on** (an MCP-only release needs no gate) |
| `identityPolicy.existingConfigMap` | `""` | use an operator-owned ConfigMap instead of rendering one |
| `identityPolicy.configMapKey` | `policy.json` | key inside that ConfigMap |
| `identityPolicy.groups` | `{}` | group → grants |
| `identityPolicy.admins` / `.readonly` / `.deny` / `.uiPaths` | `[]` | see § 3 |
| `mcp.groupKeys.existingSecret` | `""` | Secret with the `group: key` document. **Authoritative when set**: an unlisted key is `401` (list the break-glass key under `admins`), and an emptied file is `503` |
| `mcp.groupKeys.existingSecretKey` | `keys` | key inside that Secret |

The chart renders the policy only when `enabled` is true and no
`existingConfigMap` is set (`helm/templates/identity-policy.yaml`), and fails the
render — `helm/templates/validate.yaml` — when the combination cannot work:

1. policy enabled with **neither** `filerGate.enabled` nor `mcp.enabled` (the
   document would be mounted nowhere);
2. policy enabled with the gate on but `filerGate.auth.mode` not `oidc` (key
   mode carries no group claim);
3. policy enabled with no `groups`, no `admins` and no `existingConfigMap` (an
   empty policy denies every caller);
4. policy enabled with `mcp.enabled` but no `mcp.groupKeys.existingSecret`
   (agents would silently keep the global allowlist);
5. `mcp.groupKeys.existingSecret` with `mcp.enabled: false` (mounted nowhere);
6. `mcp.groupKeys.existingSecret` with `identityPolicy.enabled: false` (a
   standalone key with no scope would get the deployment-wide access).

Those six are the states that would otherwise deploy silently enforcing nothing
(or enforcing a lockout). The policy can be enabled for the **MCP server alone**
(`filerGate.enabled: false` + `mcp.enabled: true`): then no browser is scoped,
and rule 2 does not apply because there is no gate to configure.

## 10. Verification

Local, no cluster:

```bash
python3 -m pytest tests/test_identity_policy_parity.py tests/test_chart_render.py -q
(cd gate && PYTHONPATH=src python3 -m pytest -q)
(cd mcp  && PYTHONPATH=src python3 -m pytest -q)

# The chart refuses a policy without oidc mode, so a valid render sets both —
# and, while the MCP server is enabled, points mcp.groupKeys at a Secret.
helm template seaweedfs helm \
  --set filerGate.auth.mode=oidc \
  --set filerGate.auth.oidc.issuer=https://keycloak.example/realms/UA \
  --set ezua.authorizationPolicy.enabled=false \
  --set identityPolicy.enabled=true \
  --set 'identityPolicy.groups.swfs-team-a[0]=team-a' \
  --set mcp.groupKeys.existingSecret=mcp-team-keys \
  | grep -A20 identity-policy

# Gate only (no MCP server, so no group-key Secret is needed):
helm template seaweedfs helm \
  --set filerGate.auth.mode=oidc \
  --set filerGate.auth.oidc.issuer=https://keycloak.example/realms/UA \
  --set ezua.authorizationPolicy.enabled=false \
  --set identityPolicy.enabled=true \
  --set 'identityPolicy.groups.swfs-team-a[0]=team-a' \
  --set mcp.enabled=false
```

The parity test is the one that matters after any edit to the policy module: the
gate and the MCP server ship **separate** copies of `identity_policy.py`, and
`tests/test_identity_policy_parity.py` asserts they are byte-identical and
standard-library-only.

**On a deployment — not yet run.** Nothing here has been exercised on a cluster:
the evidence is the local suites and the render tests above. The expected
behaviour, to check on the first policy deployment, as a user in `swfs-team-a`:
`/` lands on `/buckets/team-a/`; `/buckets/team-b/` is `403`; the `/buckets` page
lists `team-a` only; the bar shows "Signed in as <identity>"; an MCP call with
that group's key sees `team-a` in `whoami` and refuses `team-b` in the error text
without naming the other buckets. [VERIFICATION.md](VERIFICATION.md) § 12 keeps
the rows to tick off.

## 11. Rollback

Set `identityPolicy.enabled: false` **and** clear
`mcp.groupKeys.existingSecret` (or set `mcp.enabled: false`), then
`helm upgrade`. Both are required: a group-key Secret with the policy off fails
the render (§ 9, rule 6), because the standalone keys would otherwise get the
deployment-wide access. The ConfigMap and both mounts disappear, the gate
returns to `adminGroups` admission with the whole filer visible, and the MCP
server returns to the global allowlist and to the deployment key set
(`MCP_API_KEYS`) as its credential source — note that a client which was using a
**team** key then needs a key from that set, because the group file is gone. The
Secret object itself can stay in the namespace — it is simply no longer mounted —
so roll forward again by re-enabling the policy and naming it. Nothing is
persisted, so there is nothing to migrate back.

Rotating the policy without a rollback is an edit, not an upgrade: change the
values and `helm upgrade`, or patch the ConfigMap/Secret in place — both services
re-read the file on its next request.

## 12. Related

- [AUTH.md](AUTH.md) — the credential spaces this model sits on top of.
- [MCP.md](MCP.md) — the agent surface and its tool contract.
- [CONFIGURATION.md](CONFIGURATION.md) — every values key.
- [ROADMAP.md](ROADMAP.md) § 5 — the per-bucket policy UX and folder ACL this closes, and the cluster verification it still needs.
