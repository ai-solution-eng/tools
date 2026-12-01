# Schema notes - public IAM example vs SeaweedFS 4.55 source

This is the table to code the chart against. Every row is either **read out of the SeaweedFS tree at
git tag `4.55`** (commit `a98c9e27`) or explicitly marked **UNVERIFIED**.

**Line-number caveat.** `weed/command/s3.go` line numbers are exact (read at 4.55). For a few very
large files (`weed/s3api/s3api_server.go`, `weed/iam/integration/iam_manager.go`,
`weed/iam/sts/sts_service.go`, `weed/iam/oidc/oidc_provider.go`, `weed/iam/policy/policy_engine.go`)
GitHub renders no blame at this tag, so the **quoted code is verbatim 4.55** while the line numbers
are indicative, taken from the master index of the same file. Treat them as locators, not as
citations that will survive a rebase.

## The four divergences that will bite you

1. **`policies` and `roles` are ARRAYS, not objects.** The public example shows them as maps.
2. **`rules[].role` is a bare role NAME** (`S3Admin`), not `arn:aws:iam::role/S3Admin`. It is
   appended verbatim into a `jwt:roles` list and never ARN-parsed.
3. **`attachedPolicies` holds policy NAMES.** `arn:aws:iam::policy/<name>` does not exist in 4.55.
4. **`trustPolicy` is mandatory and fail-closed**, and the public example omits it entirely.
   Without one, every assumption is denied with `role has no trust policy`.

---

## A. Document shape

| Field | Public example said | 4.55 actually requires | Verified by |
|---|---|---|---|
| `providers` | array of provider objects | array; decodes as `[]map[string]interface{}` - **no schema check at parse time**, so a typo in an optional inner key is silently dropped | `weed/s3api/s3api_server.go` `loadIAMManagerFromConfig`, configRoot struct (verbatim) |
| `policies` | object keyed by name | **ARRAY** of `{"name": string, "document": PolicyDocument}` | same configRoot struct |
| `roles` | object keyed by name | **ARRAY** of `RoleDefinition` | same configRoot struct; `weed/iam/integration/iam_manager.go:475-512` |
| `policy` (singular) | **not mentioned** | engine config `{"defaultEffect": "Allow"\|"Deny", "storeType": "memory"\|"filer", "storeConfig": {}}`. `defaultEffect` **defaults to `Deny` whenever a config file is supplied** | `weed/iam/policy/policy_engine.go:73-83`; loader sets Deny for the file path |
| `oidcProviderStore` | not mentioned | optional `{storeType, storeConfig}`; memory (default) = providers live only in this file | `iam_manager.go:455-458` |
| `roleStore` | not mentioned | optional `{storeType, storeConfig}`; memory (default) = roles live only in this file | `iam_manager.go:461-467` |
| unknown keys | - | **not rejected** (plain `json.Unmarshal`, no `DisallowUnknownFields`) - typos vanish silently | loader |

## B. `sts`

| Field | Public example said | 4.55 actually requires | Verified by |
|---|---|---|---|
| `signingKey` | base64 signing key | `[]byte` -> **inline base64 of a PEM private key**, not a path. **Required** unless `jwt.filer_signing.key` is in `security.toml` or SSE-S3 is initialised; otherwise startup aborts | `weed/iam/sts/sts_service.go:149`; loader error text names all three fallbacks |
| `signingKeyFile` | - | **does not exist** in 4.55 (a plausible-looking typo that is silently ignored) | `sts_service.go:137-157` |
| `tokenDuration` | `"1h"` | `FlexibleDuration`: accepts a Go duration string **or** an integer nanosecond count; default `1h` | `sts_service.go:140` + `ApplyDefaults` |
| `maxSessionLength` | `"12h"` | same type; default `12h` | `sts_service.go:143` + `ApplyDefaults` |
| `issuer` | present | default `seaweedfs-sts` | `sts_service.go:146` |
| `accountId` | **not mentioned** | exists, default `111122223333` | `sts_service.go:151-153` |
| `providers` (nested) | not mentioned | providers may *also* be nested under `sts.providers`; both paths decode | `sts_service.go:156` |

## C. `providers[]` and `config`

| Field | Public example said | 4.55 actually requires | Verified by |
|---|---|---|---|
| `name` | present | required in practice; identifies the provider | `sts_service.go:159-172` |
| `type` | `"oidc"` | `"oidc"` | same |
| `enabled` | boolean toggle | **ignored on this path** - the loader constructs providers with `Enabled: true`; `false` does NOT disable a provider | loader |
| `config.issuer` | present | **required**, error `issuer is required` | `weed/iam/sts/provider_factory.go:87-88`; `ErrIssuerRequired` |
| `config.clientId` | present | **required** (or `clientIds`), error otherwise. Token accepted when any `aud` **or** `azp` matches any configured id | `provider_factory.go:94-109`; `weed/iam/oidc/oidc_provider.go:58` |
| `config.clientIds` | **not mentioned** | array alternative to `clientId` | `oidc_provider.go:63` |
| `config.clientSecret` | present | optional | `provider_factory.go:111-155` |
| `config.jwksUri` | present | optional URL; discovered from issuer metadata when absent | `oidc_provider.go:69` |
| `config.tlsCaCert` | path to CA cert | **file path** to a CA PEM - the public example is right; this is *not* inline PEM | `oidc_provider.go:106`; provider reads it from disk |
| `config.tlsInsecureSkipVerify` | present | bool, default false | `oidc_provider.go:110` |
| `config.roleMapping` | `roleMapping` | **singular `roleMapping`** - confirmed; `roleMappings` does not exist and would be silently ignored | `oidc_provider.go:78`; `weed/iam/providers/provider.go:195` |
| `config.roleMapping.rules` | `rules` | confirmed | `provider.go:198` |
| `config.roleMapping.defaultRole` | `defaultRole` | confirmed; empty string = no fallback (fail closed) | `provider.go:201` |
| `rules[].claim` | `claim` | confirmed | `provider.go:207` |
| `rules[].value` | `value` | confirmed; for an array claim this is a membership test | `provider.go:210` |
| `rules[].role` | **`arn:aws:iam::role/<name>`** | **bare role NAME** matching `roles[].roleName`. Appended verbatim to the `jwt:roles` context; never ARN-parsed | `oidc_provider.go` `mapClaimsToRolesWithConfig` |
| `rules[].condition` | not mentioned | exists, optional | `provider.go:216` |
| `config.claimsMapping` / `scopes` / `userInfoUri` / `jwksCacheTTLSeconds` / `thumbprints` / `allowedPrincipalTagKeys` / `policyClaim` | not mentioned | all exist, all optional | `oidc_provider.go:51-111` |

## D. `roles[]` and `policies[]`

| Field | Public example said | 4.55 actually requires | Verified by |
|---|---|---|---|
| role `roleName` | implied by key | string; used as the lookup key | `iam_manager.go:477` |
| role `roleArn` | `arn:aws:iam::role/<name>` | same form; **account id is optional** - both `arn:aws:iam::role/X` and `arn:aws:iam::ACCOUNT:role/X` parse | `iam_manager.go:480`; `weed/iam/util*/arn_utils.go` (`iamPrefix = "arn:aws:iam::"`) |
| role `trustPolicy` | **omitted** | **REQUIRED and fail-closed.** A missing policy yields `trust policy denies access to principal: role has no trust policy`; the STS refuses when no validator is configured | `weed/iam/integration/iam_manager_trust.go` (full file); `sts_service.go` `validateRoleAssumptionForWebIdentity` |
| role `attachedPolicies` | policy ARNs | **policy NAMES** from `policies[].name` | `iam_manager.go:485-486` |
| role `maxSessionDuration` | not mentioned | optional int seconds, 3600..43200, `0` = global default | `iam_manager.go:495` |
| role `description` / `source` / `createdAt` / `roleId` | not mentioned | optional bookkeeping; omit from a static document | `iam_manager.go:489-511` |
| `arn:aws:iam::policy/<name>` | **used in the example** | **NOT FOUND in 4.55** - there is no policy-ARN form; attach by name | `iam_manager.go:485-486`; no `policy/` ARN parser found |
| policy `document` | raw policy document | `{Version, Id?, Statement[]}`; statement `{Sid?, Effect, Principal?, Action, Resource, NotAction?, NotResource?, Condition?}`. `Action` and `Resource` accept a **string or an array** | `weed/iam/policy/policy_engine.go:85-128` |
| policy `Action` values | not specified | AWS `s3:` vocabulary (`s3:GetObject`, `s3:PutObject`, `s3:ListBucket`, ...); the gateway resolves each HTTP request to one of these before evaluating | `weed/s3api/s3_action_resolver.go`; `weed/s3api/s3_constants/s3_action_strings.go:6-15` |

## E. Trust policy and policy evaluation

| Behaviour | Public example said | 4.55 actually does | Verified by |
|---|---|---|---|
| `Principal.Federated` matching | example shows a provider ARN | **exact string equality** against `RequestContext["aws:FederatedProvider"]`; only `"*"` is a wildcard. The code that *populates* that key for web identity was **not read** | `policy_engine.go` `getPrincipalContextKey` / `evaluatePrincipalValue` |
| trust `Action` | - | the AssumeRole trust eval passes `sts:AssumeRole`; the web-identity action string is **UNVERIFIED**. Listing both is safe | `iam_manager_trust.go` `ResolveRoleForPrincipal` |
| trust `Resource` | - | **ignored for any `sts:` action** | `policy_engine.go` `statementMatches` |
| Deny overrides Allow | - | yes: explicit `Deny` wins unconditionally | `policy_engine.go` `Evaluate` |
| default effect | - | `policy.defaultEffect` applies only when no statement matches; **Deny** when a config file is used | `policy_engine.go` `Evaluate` / `validateConfig` |
| action wildcards (`s3:*`) and resource wildcards (`arn:aws:s3:::*`) | - | both go through one matcher, `awsIAMMatch`; its body was **not read**, so wildcard expansion is **UNVERIFIED** | `policy_engine.go` `matchesActions` / `matchesResources` |
| `ListBucket` resource shape (`arn:aws:s3:::b` vs `.../*`) | - | no special-casing in the engine; whatever string the S3 layer passes must match. The call site was **not read** | `policy_engine.go` `Evaluate` |
| unloadable policy | - | silently skipped (`continue`) - a policy that fails to load contributes nothing | `policy_engine.go` `Evaluate` |
| invalid role | - | `LoadStaticRoles`'s error is **discarded**; a bad role is skipped with only a log line | `loadIAMManagerFromConfig` |

## F. Runtime: flags and the STS endpoint

| Item | Value | Verified by |
|---|---|---|
| `-iam.config` | `path to the advanced IAM config file`, default `""`, **separate from** `-config` | `weed/command/s3.go:127` |
| `-config` | `path to the config file` (static `s3.json` identities), default `""` | `weed/command/s3.go:126` |
| `-iam` | enable the embedded IAM API on the S3 port, default **true** | `s3.go:144` |
| `-iam.readOnly` | disable IAM write operations, default **true** | `s3.go:145` |
| `-externalUrl` | URL clients use to connect; falls back to `S3_EXTERNAL_URL` | `s3.go:149` |
| `-port.grpc` / `-metricsPort` / `-domainName` | exist at 4.55 (the chart's older comment claiming `weed s3` accepts only `-port`/`-filer`/`-config` is stale for 4.23 and wrong for 4.55) | `s3.go:118`, `:133`, `:123` |
| STS path | `POST /` on the **same S3 port**, dispatched by the `Action` query/form parameter; `Version=2011-06-15`; XML namespace `https://sts.amazonaws.com/doc/2011-06-15/` | `weed/s3api/s3api_server.go:1294-1299`; `s3api_sts_audit_routing_test.go` |
| STS actions routed | `AssumeRoleWithWebIdentity`, `AssumeRole`, `AssumeRoleWithLDAPIdentity`, `GetCallerIdentity`, `GetFederationToken` | `s3api_server.go:1294-1315` |

## G. Not verified in this pass - do not assume

| Item | Why it matters | How to close it |
|---|---|---|
| `Principal.Federated` populated value for web identity | decides whether a trust policy can name the provider instead of using `*` | read `ValidateTrustPolicyForWebIdentity` in `weed/iam/integration/iam_manager.go`, or log the value at runtime |
| `awsIAMMatch` wildcard body | `s3:*`, `arn:aws:s3:::*`, `*` as Resource all depend on it | read the matcher in `weed/iam/policy/` |
| resource string passed for `ListBucket` | decides `arn:aws:s3:::b` vs `.../*` | read the S3 authorization call site |
| `s3.json` `identities[].actions` grammar | **closed** - verified, see section I | closed at 4.55 |
| `rules[].condition` semantics | only if you plan to use it | `providers/provider.go:216` + `Matches` |
| effect of `-externalUrl` on the STS response | presigned-URL host correctness | set it to the public URL and test |

## H. What I could not check at all

- No cluster access: nothing here was exercised against a running gateway. `verify_sts.py` is the
  live check; it is skip-clean, so run it against the deployment before rollout.
- No repo-wide grep (no egress from the sandbox and the workbench clone needs approval), so
  absence claims are per-file, not global. The one absence that matters -
  `arn:aws:iam::policy/<name>` - was checked against the role struct and its consumer, not the
  whole tree.

---

## I. `identities[].actions` grammar (plain `s3.json`, `-config=`) - VERIFIED

This is the **static-identity** file, not the advanced IAM document. It has no policy engine:
action strings are stored verbatim in `Identity.Actions []Action` and compared by **literal string
equality**. There is no parser and no switch, which drives most of the answers below.

**Line-number basis.** `s3_constants/*` line numbers are exact at 4.55. `auth_credentials.go`
numbers are the Sourcegraph index at `@4.55`, with the `CanDo` body verified at 2186-2220. Two
lines inside that function (`target` and `limitedByBucket` assignment) could not be pinned and are
marked below.

| Question | Answer at 4.55 | Verified by |
|---|---|---|
| Accepted verbs | `Read`, `ReadAcp`, `Write`, `WriteAcp`, `Admin`, `Tagging`, `List`, `DeleteBucket`, plus `PutBucketPolicy`, `DeleteBucketPolicy`, `PutBucketCors`, `DeleteBucketCors`, `PutBucketVersioning`, `PutBucketQuota`, `GetBucketQuota`, `BypassGovernanceRetention`, `Get/PutObjectRetention`, `Get/PutObjectLegalHold`, `Get/PutBucketObjectLockConfiguration`, `ListBucketMultipartUploads`, `ListMultipartUploadParts` | `weed/s3api/s3_constants/s3_actions.go:4-11`, `:12-25`, `:29-30` |
| Case sensitivity | **Case-sensitive.** Plain `==` on strings, no `EqualFold` in the path - `"read" != "Read"` | `CanDo` `auth_credentials.go:2186` |
| Per-bucket suffix | **Supported: `Verb:bucket`** (and `Admin:bucket`). Grants that verb on **every object** in the bucket; the bucket segment is compared by **exact string equality** (`act == action+":"+bucket`) | `CanDo` `auth_credentials.go:2186-2220` (`limitedByBucket` line not pinned); `auth_prune_bucket_test.go:11-24` |
| Object / prefix scoping | **Requires a wildcard.** `Verb:bucket/prefix*` is matched as a **glob** against `Verb:bucket/objectKey`; a wildcard-free `Verb:bucket/key` matches **nothing**, because the exact compare is only ever against the bucket-level string | `CanDo:2213-2220` |
| Match semantics | exact when the action has no `*`/`?`; glob via `wildcard.MatchesWildcard` when it does | `CanDo:2213-2220` |
| `Write:bucketother` grants `bucket`? | **No** - exact match, `{"Write:bucketother","bucket",false}` is an asserted test case | `auth_prune_bucket_test.go:11-24` |
| Bucket segment `*` | `Write:*` matches **across buckets** (glob branch; not a literal bucket named `*`). The documented list forms are `List`, `List:*`, `List:prefix-*` | `hasListAction` `auth_credentials.go:2245-2254`; `CanDo` wildcard branch |
| Unrecognised action (e.g. `Reed`) | **Silently inert.** No load-time validation, no startup error, no grant-all: the string simply never matches, so it is a **silent deny** | `CanDo` fall-through `return false`; `s3_constants.AllowedActions` is consumed only by `weed/shell/command_s3_circuitbreaker.go:286-292`, **not** by identity loading |
| Typo containing `*` or `?` | Becomes a **glob** and can over-grant (`Rea*` matches `Read:bucket/key`) | `CanDo` wildcard branch |
| `actions: []` or missing | **Fail-closed - denied everything.** Routes to `authorizeDenied` -> `default: return s3err.ErrAccessDenied` | `authorizationRoute` + `VerifyActionPermission` (function names verified, line numbers not pinned) |
| Verb for ListBucket / HEAD | there is no `ListBucket` verb - ListBucket is gated on `List`, HEAD on `Read` | `s3_action_resolver.go:276-277` |
| Bare `Admin` | short-circuits every check: `isAdmin()` is `slices.Contains(identity.Actions, "Admin")` - an **exact** match, so `Admin:bucket` does not take this path (it is handled by the admin-bucket comparison) | `auth_credentials.go:2263-2265` |

### Verdict for the chart

The documented `Read:<bucket>` / `Write:<bucket>` / `List:<bucket>` / `Tagging:<bucket>` form is
**correct at 4.55** - no change needed to the values surface. The docs should gain three sentences:

1. **Always suffix.** An unsuffixed verb (`Read`, `Write`, `List`, `Tagging`, `Admin`) grants that
   action on **every bucket on the gateway**. A team-scoped identity must never use the bare form.
2. **No wildcards in a team identity.** A typo containing `*` or `?` silently becomes a glob and
   can over-grant; a plain typo is a silent *deny* (the identity loads, then refuses everything),
   which reads as a permissions bug rather than a config error. Neither is loud.
3. **Prefix scoping needs a wildcard.** `Read:<BUCKET>/logs` matches **nothing**; `Read:<BUCKET>/logs*`
   works. The chart docs only document bucket-level scoping - keep it that way unless you need
   prefixes, and then always with the trailing `*`.
4. **`Admin:<bucket>`** is the per-bucket admin form; bare `Admin` is cluster-wide.

Recommended read-write team identity: `["Read:<BUCKET>", "Write:<BUCKET>", "List:<BUCKET>"]`,
adding `"Tagging:<BUCKET>"` only when the client uses object tagging. Read-only:
`["Read:<BUCKET>", "List:<BUCKET>"]`.

