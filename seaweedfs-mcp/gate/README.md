# filer-gate

An authenticated reverse proxy that sits in front of a **SeaweedFS filer web
UI**. It is the only thing between the browser and the filer's unauthenticated
HTTP port (`8888`), and it adds an HPE-branded top bar plus auto/light/dark
theming for the filer UI without forking the upstream image (the filer's assets
are `go:embed`ed, so this is the only seam that exists).

Two credential models, chosen with `GATE_AUTH_MODE`, plus an optional policy
layer on top of `oidc`:

* **`key`** (default) — the admin key from a Kubernetes Secret, entered once on
  the gate's own sign-in page (`/__gate/login`), which plants an HttpOnly
  **signed session token** cookie (never the key itself); also accepted
  directly as `Authorization: Bearer`, HTTP Basic, or `?key=` (GET only) for
  automation. This is the "admin key in a Secret" requirement: one credential,
  nothing to federate.
* **`oidc`** — browsers sign in through the platform IdP (authorization code +
  PKCE S256) and are allowed only if a group claim intersects an allowlist;
  the admin key keeps working as **break-glass** so a broken IdP cannot lock an
  operator out of their own storage.
* **group-scoped access** (`GATE_IDENTITY_POLICY_FILE`, on top of `oidc`) — the
  shared identity policy decides *both* who is admitted and which buckets or
  prefixes they may reach, so the browser is scoped by path instead of seeing
  the whole filer. `GATE_OIDC_ADMIN_GROUPS` is then not consulted; the admin
  key stays break-glass. See [Policy mode](#policy-mode-group-scoped-access).

If neither credential source is configured the gate **refuses to serve**
(`503` everywhere except `/healthz`) and screams at startup. It never fails
open.

## Why the filer itself stays unauthenticated

The SeaweedFS filer web UI has no user model on its HTTP port: every browser
request the UI makes — `/`, `/dir/...`, multipart uploads, range downloads —
must work unchanged. Bolting auth into the filer would mean patching a
third-party image on every release, and any request that bypassed the patch
would be an unauthenticated write path into object storage.

So the trust boundary is the **network**, not the filer:

* the filer's `8888` port is reachable only from the gate (cluster-internal
  Service / NetworkPolicy — never exposed through the ingress);
* the gate is the only workload with a route from the browser, and it
  authenticates every request before anything is forwarded;
* the filer never sees a credential: the gate strips `Authorization`, its own
  session/state cookies and any client-supplied identity headers on the way
  through.

```
  browser ──https──▶ ingress ──▶ filer-gate (this app, :8080) ──▶ filer:8888
                                     │
                                     ├─ key mode: admin key from a Secret file
                                     ├─ oidc mode: IdP SSO + group allowlist
                                     └─ + identity policy: group -> bucket/prefix scoping
```

## Auth modes

| | `key` (default) | `oidc` |
|---|---|---|
| Browser credential | the admin key typed once into `/__gate/login` → HttpOnly signed-session cookie (never the key) | SSO session cookie set by `/oauth/oidc/callback` (the same page shows a **Sign in with SSO** button, with the admin-key form folded under it as break-glass) |
| Automation credential | `Authorization: Bearer <key>` | `Authorization: Bearer <key>` (break-glass) **and** the session cookie |
| HTTP Basic (password = key; any username, pinnable with `GATE_BREAK_GLASS_USERNAME`) | yes | yes (break-glass) |
| `?key=<key>` | yes, `GET` only (`GATE_ALLOW_QUERY_KEY`, default on) | no |
| Key session cookie | yes (`GATE_KEY_COOKIE_NAME`, also break-glass in `oidc` mode; a signed token, not the key) | yes (break-glass) |
| No credential, **browser navigation** (GET/HEAD + `Accept: text/html`) | `302` → `/__gate/login?next=…` | `302` → `/__gate/login?next=…` (SSO button + admin-key form) |
| No credential, **anything else** (curl, probes, `fetch()`) | `401` + `WWW-Authenticate: Basic realm="SeaweedFS"` | `302` → `/oauth/login?next=…` (non-HTML GET/HEAD); `401` otherwise |
| Valid session, groups not admitted | n/a | `403` page — authenticated but not authorised (not in `adminGroups`, or no policy grant), **never** a silent downgrade |
| What must be configured | `GATE_ADMIN_KEY_FILE` (or `GATE_ADMIN_KEY`) | `{P}_OIDC_ISSUER` + `{P}_OIDC_JWKS_URL` (or Keycloak-shaped issuer) + the `{P}_OIDC_SSO_*` client + `GATE_OIDC_ADMIN_GROUPS` (or `GATE_IDENTITY_POLICY_FILE`, which admits users from the policy instead) |

`{P}` is the fleet OIDC env prefix: the chart sets
`PCAI_OIDC_ENV_PREFIX=FILERGATE`, so the vendored modules read
`FILERGATE_OIDC_*` and `FILERGATE_OIDC_SSO_*`. Without the prefix the same
knobs are plain `OIDC_*` / `OIDC_SSO_*`. The prefix is read by the vendored
modules **at import time**.

### `key` mode

* The only credential is the admin key. A human signs in once at
  `GET /__gate/login` (a self-contained page carrying the same branding bar as
  the proxied pages, one `password` field, a hidden `next`); `POST` validates
  the key with the **same constant-time comparison** as every other channel and
  plants an HttpOnly session cookie (`GATE_KEY_COOKIE_NAME`, default
  `filer-gate-key`), then `303`s to `next`. A failed attempt re-renders the page
  with an inline error, `401`, and **no** cookie; the submitted value is never
  logged.
* The cookie's value is a STATELESS SIGNED SESSION TOKEN,
  `v1.<issued_at>.<mac>` — HMAC-SHA256 over the issue time keyed by the admin
  key — never the key itself. A leaked cookie therefore cannot be replayed as
  the break-glass credential, it expires from `GATE_KEY_COOKIE_MAX_AGE`, and it
  self-revokes when the Secret rotates (the key is the MAC key). There is no
  server-side session store: any replica can verify any token. Cookies issued
  before an upgrade simply stop working (one re-login).
* Why a page instead of the browser's native Basic dialog: the dialog asks for a
  username nobody reads, and a platform oauth2-proxy in front can rewrite the
  `Authorization` header before the gate ever sees it — the form posts the key
  in the body, so it always arrives.
* The same key is still accepted directly as `Authorization: Bearer <key>`,
  HTTP Basic (password = key; any username unless `GATE_BREAK_GLASS_USERNAME`
  pins one) and `?key=<key>` for `GET` only. A URL ends up in browser history,
  referrers and access logs, so `?key=` is the weakest channel: it is limited
  to the method a plain link uses, a response it authenticated carries
  `Cache-Control: no-store` and `Referrer-Policy: no-referrer`, and
  `GATE_ALLOW_QUERY_KEY=0` disables it entirely (the parameter is then ignored,
  and still stripped before the filer sees it). Credential priority is
  Bearer → Basic → login cookie → `?key=`.
* Every channel that guesses the key shares ONE per-client-host throttle:
  `GATE_LOGIN_MAX_ATTEMPTS` (default 5) failures inside 60 s refuse that address
  with `429` + `Retry-After`, the backoff doubles up to 5 minutes, and a success
  clears it. A LIVE signed session is not a guess and is never locked out by it
  (otherwise one unauthenticated client could arm the bucket from a shared
  ingress address and take every signed-in browser down). The table is
  in-process and bounded, so it is per replica — deploy a platform ingress rate
  limit when you need cluster-wide policing; behind an ingress all users may
  share one peer address, in which case the bucket is effectively global.
* Comparison is `hmac.compare_digest` over SHA-256 digests (equal length, no
  early exit), never `==`.
* The key is read from `GATE_ADMIN_KEY_FILE` when that is configured. The file
  **wins over** `GATE_ADMIN_KEY` and is re-read when its mtime/size changes, so
  a mounted Secret rotation takes effect on the next request **with no pod
  restart** — the same `<VAR>_FILE` convention as the fleet's `mcp_auth.py`.
  The env value is a dev fallback and is never unioned with the file (env is a
  process-start snapshot, so a key removed from the Secret would otherwise keep
  authenticating).
* A missing/unreadable file falls back to the last good key (and logs once); a
  deleted file revokes it.
* A key file readable by group/other logs ONE warning (`mode & 0o077`) and is
  still used: a Kubernetes Secret mount is `0444` by default, so refusing here
  would take every normal deployment down. The warning matters for a key
  written by hand or copied into an emptyDir.

### `oidc` mode

1. `GET /oauth/login` plants a short-lived HttpOnly CSRF `state` cookie (the
   post-login target rides **inside** that cookie, percent-encoded — never in
   the callback query string, which would be an open redirect) and redirects to
   the IdP with a PKCE `code_challenge` (S256; the verifier is derived per
   attempt from the client secret + state, so it never travels in a URL).
2. `GET /oauth/oidc/callback` checks `state` in constant time, exchanges the
   code (sending the PKCE verifier), verifies the access token with the
   fleet's audited `oidc_identity.verify_and_decode` (RS256/JWKS, `iss`/`aud`/
   `exp`, RFC 9068 `typ`), and sets the HttpOnly session cookie clamped to the
   token's own `exp` (`cookie_max_age_for`).
3. Every subsequent request: the cookie's token is verified again and its
   groups claim (env `GATE_OIDC_GROUPS_CLAIM`, default `groups`; a string or a
   list) must intersect `GATE_OIDC_ADMIN_GROUPS` (csv).

**The sign-in page offers both ways in.** `oidc` mode used to render the SSO
button ALONE, so a broken IdP round trip was a locked door — 2026-12-01 every
click ended on `/?sso=error` and there was no alternative. `/__gate/login` now
renders the SSO button when the browser flow is fully configured, and the
admin-key form folded under it (`<details>`) whenever an admin key is mounted:
SSO stays the obvious path, break-glass is one click away. An inert SSO block
shows the key form alone, and if neither is usable the page says so instead of
offering a button that 404s.

**The code exchange never leaves the cluster.** The endpoints come from the
discovery document at `{P}_OIDC_SSO_PROVIDER_URL`, but a Keycloak started with
`--hostname=<public host>` advertises the PUBLIC origin even when asked over the
in-cluster Service. The gate used to dial that public origin for the token POST,
hang for the whole fetch timeout and land every sign-in on `/?sso=error`
(`OIDC SSO code exchange failed (URLError: <urlopen error timed out>)`). The
token endpoint is now pinned to the discovery origin whenever that origin is
private/in-cluster (path preserved, one INFO line the first time). The
authorization endpoint is deliberately NOT pinned: the BROWSER follows it, so it
must stay on the public origin. A public provider URL is never rewritten, and an
explicit `{P}_OIDC_SSO_TOKEN_ENDPOINT` always wins.

**Group enforcement is a new pattern in this fleet.** The only other
group-gated service (`PCAI_LLM`) trusts proxy-injected headers; filer-gate
instead verifies the token itself and then checks a claim on the claims it just
verified. A caller cannot forge the claim without the IdP's signing key, and a
client-supplied `X-Auth-Request-Groups` / `X-Forwarded-Groups` header is
stripped before forwarding and ignored for authentication.

Failure is explicit and never a downgrade:

* verified token, group not allowed → **403 page** naming the identity and the
  allowlist variable (no silent fallback to anonymous);
* no cookie / unverifiable / expired token → **302 to `/oauth/login`** for a
  browser `GET`, `401` otherwise;
* the admin key still works as break-glass via Bearer/Basic, even when the IdP
  is unreachable.

**Audience is required.** `{P}_OIDC_AUDIENCE` is the audience the verifier
expects; when it is EMPTY the vendored resolver falls back to `ua`, the SHARED
platform SSO client, and a token minted for *any* other `ua`-fronted
application would pass the audience check here. In `oidc` mode the gate
therefore **refuses to serve** (`503`, with one startup ERROR naming the fix)
while that variable is empty. The chart always renders
`filerGate.auth.oidc.audience` (default `ua`), so an explicit `ua` keeps working
unchanged; setting this deployment's own client id (recommended) is what gives
real audience isolation.

**Sessions are not sliding.** There is no refresh-token handling anywhere in
the fleet: the cookie is clamped to the access token's `exp`, so users
re-authenticate when it expires. Any replica can serve any request (the token
cookie is the whole session — no server-side store).

### Policy mode (group-scoped access)

Setting `GATE_IDENTITY_POLICY_FILE` turns the gate into a *scoped* proxy. The
file is the same JSON document the MCP server reads, rendered by the chart from
`identityPolicy.*` and mounted at `/etc/seaweedfs-identity/<configMapKey>`
(`helm/templates/identity-policy.yaml`). It is re-read on an mtime/size change,
so an edited document takes effect on the next request with no restart.

What it changes, in evaluation order:

1. **Admission comes from the policy, not from `GATE_OIDC_ADMIN_GROUPS`.** A
   verified token is admitted when one of its groups is in the policy's
   `admins` or carries at least one grant
   (`auth.py` `_policy_admission`). `GATE_OIDC_ADMIN_GROUPS` is not
   consulted and may be empty — the chart's render guard accepts
   `adminGroups` **or** `identityPolicy.enabled`. A token with no
   grant-bearing group gets `403` (authenticated, not authorised), exactly as
   a non-admin token did before.
2. **The admin key is break-glass and bypasses the policy entirely.** The check
   runs *before* the document is loaded, so a broken policy cannot lock the
   operator out (`app.py` `AccessMiddleware`; the reverse is impossible — a
   policy never grants more than the key already has).
3. **Every request is scoped by path** (`access.py` `decide`). The targets the
   filer UI addresses are extracted from three places — the URL path under
   `/buckets/…`, the URL path under `/dir/…` (the upload/mkdir surface) and
   every `path=` query parameter — normalised (repeated percent-decoding,
   backslashes folded, `..`/NUL/CR/LF refused) and **every one** of them must
   be granted. A request path that normalisation would rewrite (a `..`
   segment, a doubled slash) is refused outright (`403`, `bad-target`), because
   the upstream removes dot segments and would otherwise see a different path
   than the one decided here. `GET /` answers `302` to the caller's first browseable grant;
   `GET /buckets` is a page the gate renders itself (identity, groups, and only
   the concrete grants — a glob grant is enforced but not enumerable);
   everything else is `403` unless it is on the static allowlist
   (`/seaweedfsstatic/`, `/favicon.ico`, `/robots.txt` plus
   `identityPolicy.uiPaths`). The allowlist is checked before the target rules,
   so it matches **canonical paths only**: `/seaweedfsstatic/../buckets/x` is
   normalised first and falls through to the target check, and a `uiPaths`
   entry overlapping `/buckets` or `/dir` is a policy error rather than a way
   to widen the policy.
4. **A `readonly` group is refused every method outside `GET`/`HEAD`/`OPTIONS`**
   before the target is checked — an allowlist, so an unlisted WebDAV verb
   fails closed instead of being treated as a read. The filer UI still renders
   its upload/delete buttons — SeaweedFS has no read-only browser mode — and
   pressing one returns `403`.
5. **Fail closed.** A document that is set but unreadable or invalid answers
   `503` on every request and on `/readyz` (so a rollout of a broken policy
   stops before it takes traffic); it never falls back to "allow everything",
   and a document that was valid then becomes invalid keeps failing until the
   file changes again.

Each decision is logged once — at INFO for a deny, DEBUG for an allow — with
the identity, the groups, the extracted targets and the reason
(`app.py` `_log_access`), which is the line to grep after "I cannot see my
bucket".

Two consequences worth knowing:

* `/__gate/status` is **not** on the static allowlist, so a policy user asking
  for it gets `403` with `{"error": "no-target"}` (the JSON body still names
  the identity and groups). The public paths — `/healthz`, `/readyz`,
  `/__gate/login`, `/__gate/logout`, `/oauth/*` — are decided before this
  layer and stay public, but only for the methods their routes serve: `GET`
  and `HEAD`, plus the key-entry form's `POST`. A `POST /healthz` is
  authenticated first (`401` anonymous, `403` under a policy); only the admin
  key's break-glass bypass reaches the proxy with it.
* The injected bar gains `Signed in as <identity>` for an OIDC caller in
  policy mode (`branding.py`); a policy-off deployment's bar is unchanged, and
  an admin-key caller shows no identity.

In `key` mode the policy is **inert**: key mode carries no group claim, so only
the admin key (which bypasses the policy) ever reaches the gate. With the gate
enabled the chart refuses that combination at render time, and `config.py`
warns at startup. (The policy can also be enabled for the MCP server alone,
with `filerGate.enabled: false` — then no browser is scoped.)

## Endpoints

| Path | Auth | Behaviour |
|---|---|---|
| `/healthz` | none | `200 {"status":"ok"}` — liveness; never touches the filer |
| `/readyz` | none | probes the filer root with a short timeout: `200` ready, `503` when the filer is unreachable **or the gate is misconfigured** (so Kubernetes pulls the pod out of the Service while liveness stays green) |
| `/__gate/status` | required | JSON: auth mode, method, identity, groups, branding on/off, OIDC config summary — never a key or a token |
| `/__gate/login` | none (it *is* the way in) | `GET` renders the sign-in page — `key` mode: the key form; `oidc` mode: a **Sign in with SSO** button with the key form folded under it (each offered only when that method is actually usable). `POST` validates the key and sets the HttpOnly signed-session cookie (`303` to `next`, or `401` with the page again; `429` + `Retry-After` once the per-host throttle is armed). A failed SSO round trip lands here with `?sso=error` and the reason shown |
| `/oauth/login` | none | starts SSO (`404` when the browser flow is inert) |
| `/oauth/oidc/callback` | none | finishes SSO (fleet-wide redirect URI) |
| `/oauth/logout` | none | clears the OIDC session + state cookies **and** the key cookie, then redirects to `/` (or the IdP end-session URL, when the vendored `oidc_sso` exposes one) |
| `/__gate/logout` | none | alias of `/oauth/logout` |
| `/` (policy mode) | required | `302` to the caller's first browseable grant (`/buckets/<grant>/`). An `admins` caller is proxied to the filer root instead — it is not redirected. |
| `/buckets`, `/buckets/` (policy mode) | required | the gate renders its own page: the signed-in identity, the groups presented, and only the caller's concrete grants (each one a link) |
| everything else | required | streamed to the filer, path and query **unchanged** — except in policy mode, where every extracted target must be granted first (`/__gate/status` is refused there: it names no bucket) |

## Environment variables

### Core

| Variable | Default | Meaning |
|---|---|---|
| `UPSTREAM_URL` | **required** | filer base URL, e.g. `http://seaweedfs-filer-client:8888`. Missing/invalid is fatal at startup. |
| `GATE_AUTH_MODE` | `key` | `key` or `oidc`. An unknown value refuses to serve (`503`) rather than guessing. |
| `GATE_CONNECT_TIMEOUT_SECONDS` | `10` | upstream connect timeout. Reads/writes have **no** timeout, so multi-GB downloads and slow uploads are not cut off. |
| `GATE_READY_TIMEOUT_SECONDS` | `3` | `/readyz` probe timeout. |

### Admin key

| Variable | Default | Meaning |
|---|---|---|
| `GATE_ADMIN_KEY_FILE` | unset | file holding the admin key. **Wins over** `GATE_ADMIN_KEY`; re-read when mtime/size changes (Secret rotation, no restart). |
| `GATE_ADMIN_KEY` | unset | inline key, dev fallback only. Startup warns that a Secret rotation will not reach the pod. |
| `GATE_KEY_COOKIE_NAME` | `filer-gate-key` | session cookie planted by `/__gate/login` (validated as an RFC 6265 token; anything else falls back to the default). |
| `GATE_KEY_COOKIE_MAX_AGE` | `43200` | session-cookie lifetime in seconds (12 h). The cookie is invalidated the moment the admin key rotates, whatever this says. |
| `GATE_KEY_COOKIE_SECURE` | `1` | `Secure` attribute on the key cookie. Set `0` only for plain-HTTP local development. |
| `GATE_ALLOW_QUERY_KEY` | `1` | keep accepting the legacy `?key=` channel on `GET` (`key` mode; documented for automation in [AUTH.md](../documentation/AUTH.md)). Set `0` to ignore the parameter entirely — responses it authenticated are never cached and send no referrer either way. |
| `GATE_LOGIN_MAX_ATTEMPTS` | `5` | failed admin-key attempts from ONE client host inside 60 s before that host gets `429` + `Retry-After` (exponential backoff, capped at 5 min; reset on success). Shares one table across the login form, Basic, Bearer and `?key=`. Minimum `1`. |
| `GATE_BREAK_GLASS_USERNAME` | empty | pin the HTTP Basic username that may pair with the admin key (constant-time compare). Empty = ANY username, the documented contract; set it only when automation already uses a fixed one. Bearer/`?key=`/cookie are unaffected. |

### Group gate (gate-owned names, primary)

| Variable | Default | Meaning |
|---|---|---|
| `GATE_OIDC_ADMIN_GROUPS` | empty | csv of group names allowed through in `oidc` mode. Empty ⇒ **nobody** passes (fail closed; startup warns) — **unless** the identity policy is configured, which then admits users itself (below). |
| `GATE_OIDC_GROUPS_CLAIM` | `groups` | claim holding the caller groups; a list or a (comma/space separated) string. |

Both also accept the fleet-prefixed spelling —
`{PCAI_OIDC_ENV_PREFIX}_OIDC_ADMIN_GROUPS` / `…_OIDC_GROUPS_CLAIM`, e.g.
`FILERGATE_OIDC_ADMIN_GROUPS` — as a **fallback**: the `GATE_` name wins when
set, the prefixed name is used when it is not. The two are never unioned.

With `GATE_IDENTITY_POLICY_FILE` set this list is **not consulted for
admission**: the policy's `admins` and grants are the admission list, so the
variable may be empty (the chart's render guard requires `adminGroups` *or*
`identityPolicy.enabled`).

### Identity policy (group-scoped access)

| Variable | Default | Meaning |
|---|---|---|
| `GATE_IDENTITY_POLICY_FILE` | unset | path to the shared identity-policy JSON; the chart mounts `<fullname>-identity-policy` at `/etc/seaweedfs-identity/<identityPolicy.configMapKey>` (default `policy.json`). **Unset ⇒ the policy is disabled** and admission stays `GATE_OIDC_ADMIN_GROUPS`. Set ⇒ the policy decides admission and every target path, the admin key is break-glass, and a set-but-unreadable/invalid document answers `503` (and `/readyz` `503`) instead of falling back. Re-read per request when its mtime/size changes. |

The document itself (schema, grant grammar, `admins`/`readonly`/`deny`/
`uiPaths`) is described in [../documentation/IDENTITY.md](../documentation/IDENTITY.md);
this is the variable the gate reads.

### OIDC (owned by the vendored modules; prefix as above)

| Variable | Default | Meaning |
|---|---|---|
| `{P}_OIDC_ENABLED` | off | activates token verification. |
| `{P}_OIDC_ISSUER` | — | required; must equal the token `iss`. |
| `{P}_OIDC_AUDIENCE` | `ua` | validated against `azp`/`aud`. **Set this to the deployment's own client id** — `ua` is the shared platform client. In `oidc` mode an EMPTY value makes the gate refuse to serve (`503`): the verifier would fall back to the shared `ua` audience. |
| `{P}_OIDC_JWKS_URL` | `{issuer}/protocol/openid-connect/certs` | explicit JWKS URL; there is deliberately no discovery for JWKS (Keycloak shape is the default). |
| `{P}_OIDC_IDENTITY_CLAIM` | `preferred_username` | claim shown as the identity (falls back to `sub`). |
| `{P}_OIDC_JWKS_REFRESH_SECONDS` | `3600` | JWKS cache TTL; an unknown `kid` forces one refetch (rate-limited by `{P}JWKS_FORCE_MIN_INTERVAL`, default 60s). |
| `{P}_OIDC_FETCH_TIMEOUT_SECONDS` | `3` | JWKS fetch timeout. |
| `{P}_OIDC_CLOCK_SKEW_SECONDS` | `60` | leeway for `exp`/`nbf`. |
| `{P}_OIDC_SSO_ENABLED` | off | activates `/oauth/*`. |
| `{P}_OIDC_SSO_CLIENT_ID` | `ua` | OAuth client id. |
| `{P}_OIDC_SSO_CLIENT_SECRET` | — | required for the browser flow. |
| `{P}_OIDC_SSO_REDIRECT_URI` | — | must be `<gate external URL>/oauth/oidc/callback` (fleet-wide path). |
| `{P}_OIDC_SSO_PROVIDER_URL` | `{issuer}/.well-known/openid-configuration` | discovery document (cached; a down IdP is negative-cached). |
| `{P}_OIDC_SSO_AUTHORIZATION_ENDPOINT`, `{P}_OIDC_SSO_TOKEN_ENDPOINT` | — | explicit endpoints; when both are set, discovery is skipped entirely (non-Keycloak IdPs). |
| `{P}_OIDC_SSO_TOKEN_ENDPOINT` **alone** | discovered | pins just the server-side code exchange; the authorization endpoint still comes from discovery. Needed when the IdP advertises a public origin the pod cannot reach — an in-cluster `{P}_OIDC_SSO_PROVIDER_URL` is pinned to its own origin automatically. |
| `{P}_OIDC_SSO_SCOPES` | `openid profile email` | requested scopes. |
| `{P}_OIDC_SSO_COOKIE_NAME` | `pcai-sso` | session cookie name; set `__Host-pcai-sso` on a shared ingress host to prevent cookie tossing. |
| `{P}_OIDC_SSO_COOKIE_MAX_AGE` | `43200` | cookie ceiling; the effective Max-Age is clamped to the token `exp`. |
| `{P}_OIDC_SSO_COOKIE_SECURE` | on | `Secure` attribute (forced on for `__Host-` names). |

### Branding

| Variable | Default | Meaning |
|---|---|---|
| `GATE_BRANDING_ENABLED` | `0` | inject the bar into HTML responses. |
| `GATE_BRANDING_TITLE` | `HPE Private Cloud AI` | bar title. |
| `GATE_BRANDING_SUBTITLE` | `SeaweedFS object storage` | bar subtitle (empty hides it). |
| `GATE_BRANDING_LOGO_URL` | unset | optional `<img src>`: `http(s)://…` or a same-origin `/path`; any other scheme is dropped. |
| `GATE_BRANDING_ACCENT` | `#01A982` | accent colour, `#rgb` or `#rrggbb` only (anything else falls back to the default, so an env var can never inject CSS). |
| `GATE_BRANDING_FOOTER` | empty | right-aligned footer text (empty hides it). |
| `GATE_BRANDING_INJECT_MAX_BYTES` | `1048576` | responses at/above this size are streamed untouched (never buffered). |
| `GATE_BRANDING_THEME` | `auto` | `off` \| `auto` \| `light` \| `dark` — injects the fleet `data-theme` contract (palette + Auto/Light/Dark buttons) into the filer UI. `off` renders no `<style>`, no `<script>` and no buttons (byte-identical to a gate without the feature). Invalid values fall back to `auto` with one startup warning. |

## Branding injection

When `GATE_BRANDING_ENABLED=1` the gate injects a slim, self-contained top bar
(inline `<style>` + inline markup, **no external requests** except the optional
operator-set logo URL) into:

* `GET` responses, `2xx`, not `204`/`205`/`206`/`304`;
* `Content-Type: text/html`;
* no `Content-Encoding` (or `identity`) — a gzip/br body is passed through
  **untouched** rather than decompressed and re-compressed;
* body under `GATE_BRANDING_INJECT_MAX_BYTES`;
* inserted immediately after the first `<body…>` tag, or prepended when the
  document has none.

The bar shows the title/subtitle, the optional logo, the accent border, the
right-aligned footer, and — in `oidc` mode only — a `Logout` link to
`/oauth/logout`. If anything about the injection fails (bad encoding, a
surprise upstream), the **original body is served unchanged**: branding must
never break a page.

The proxy buffers at most `GATE_BRANDING_INJECT_MAX_BYTES` for an eligible
response; everything else streams through chunk by chunk.

## Theming (`GATE_BRANDING_THEME`)

`auto` (default) / `light` / `dark` / `off`. With theming on, the gate injects
**one inline `<style>` + `<script>` block immediately before `</head>`** (a
document without `</head>` keeps the payload by prepending it with the bar, so
nothing is ever lost) and adds an **Auto / Light / Dark** button group to the
bar, next to the sign-out link.

The contract is the fleet's, copied from MultimodalRAG's
`templates/access.html` (SQLhandler and PCAI_LLM follow the same one) — it is
deliberately not reinvented:

* `document.documentElement.setAttribute('data-theme', t)` with `t` in
  `auto` | `light` | `dark`;
* localStorage key is literally **`theme`**, matching the fleet's other UIs.
  The choice itself is per-ORIGIN: `localStorage` is keyed by scheme+host+port,
  so `seaweedfs.<domain>` and `rag.<domain>` keep separate stores — the shared
  key name is about one contract, not one shared preference;
* the resolver script runs **before first paint**, so there is no light flash
  before the stylesheet applies; `GATE_BRANDING_THEME` is the first-visit
  default when nothing is stored;
* the buttons carry `data-theme-btn="auto|light|dark"`, get an `on` class and
  `aria-pressed` for the active state, and persist the choice;
* a `prefers-color-scheme` change listener re-applies while the mode is `auto`.

CSS shape (exactly the reference's three blocks):

```css
:root, :root[data-theme="light"]      { light vars }
@media (prefers-color-scheme: dark) {
  :root[data-theme="auto"]            { dark vars }   /* auto = the OS scheme */
}
:root[data-theme="dark"]              { dark vars }
```

`auto` resolves to the OS scheme, so **no consumer may treat `data-theme` as
binary** — read `light`/`dark` explicitly and fall back to `prefers-color-scheme`.
Palette: the fleet dark set (`--bg: #0b0e14`, `--panel: #161a24`,
`--panel-2: #1e2432`, `--border: #2a3142`, `--fg: #e0e4ed`, `--muted: #8891a8`),
the light set (`--bg: #f4f6f9`, `--panel: #fff`, …) and the HPE accent
`#01a982` (`--accent`, `--accent-hover`).

**Beating the upstream stylesheet.** The filer's own CSS is a separate
`text/css` response the gate passes through untouched, so the injected sheet
wins with `!important` on Bootstrap-3-era selectors: `html`/`body`,
`.navbar`/`.navbar-default`/`.navbar-brand`/`.navbar-nav>li>a`, `table`/`.table`
/`thead`/`th`/`td`/`tr`/`.table-striped>tbody>tr:nth-of-type(odd)`,
`a`/`a:hover`, `.btn`/`.btn-default`/`.btn-primary`, `.form-control`/`input`/
`select`/`textarea`, `pre`/`code`, `.breadcrumb`, `.dropdown-menu`, `.alert`,
`.panel`/`.panel-default`/`.panel-heading`/`.panel-body`, `hr`. The payload is
~3 KB raw / ~1 KB gzipped, and the list is commented in
`branding.py` — **a SeaweedFS bump means re-checking those selectors against
`weed/server/filer_ui/filer.html`**.

## Proxy behaviour

* One catch-all route; the filer's paths and query strings are forwarded
  **unchanged** so the upstream UI's absolute URLs keep working. The
  `?key=` credential is the one exception — it is stripped before forwarding.
* Request and response bodies are streamed both ways (the request body feeds
  httpx chunk by chunk; the response is relayed chunk by chunk). Large
  multipart uploads and multi-GB downloads work.
* Status codes pass through, including `3xx` (redirects are never followed by
  the gate). `Range`, `If-Range`, `If-None-Match`, `Content-Type`,
  `Content-Length`, `ETag`, `Last-Modified`, `Accept-Ranges` are preserved.
* Hop-by-hop headers (`Connection`, `Keep-Alive`, `Transfer-Encoding`, `TE`,
  `Trailer`, `Upgrade`, `Proxy-*`) are dropped in both directions.
* Stripped before forwarding: `Authorization`, the gate's session, state and
  key cookies (other cookies are preserved), `X-Auth-Request-*`,
  `X-Forwarded-User`/`-Groups`, and any client-supplied `X-Forwarded-*`/
  `X-Real-IP`/`Host`.
* Added by the gate from the actual connection: `X-Forwarded-For`,
  `X-Forwarded-Proto`, `X-Forwarded-Host`.
* Upstream connection failure → `502 {"error":"upstream_unavailable"}`; the
  upstream URL is logged, never a credential.

## Security posture

* Fail closed: no credential source ⇒ `503` on everything except `/healthz`;
  `/readyz` reports `503` too, so Kubernetes keeps the pod out of the Service.
* Constant-time admin-key comparison; no credential or token material in logs,
  `/__gate/status`, or error pages.
* The OIDC token is verified by the fleet's audited module — RS256 only (no
  `none`/`HS*` alg confusion), `typ` must be an RFC 9068 access-token type, and
  `iss`/`aud`/`exp` are enforced. A JWT is never an admin identity (fleet
  policy D21): the cookie path can only ever grant what the group allowlist (or
  the identity policy) grants.
* The identity policy is fail-closed in both directions: an unreadable or
  invalid document answers `503` (never "allow everything"), a request that
  names no recognisable bucket target is `403`, and a verified user with no
  grant-bearing group is `403` at admission. The admin key is the only path
  above it, and it is checked before the document is loaded.
* Cookie attributes: `HttpOnly`, `SameSite=Lax`, `Path=/`, `Secure` by default
  (forced for `__Host-` names); cleared with matching attributes on logout.
* The key cookie's VALUE is a SIGNED SESSION TOKEN (`v1.<issued_at>.<mac>`,
  HMAC-SHA256 keyed by the admin key) — never the key. It is HttpOnly (page JS
  never sees it), stripped before the filer ever sees it, never logged, expires
  on its own, and is useless the moment the key rotates — a rotated Secret
  revokes every live key session on the next request. No server-side store.
* Failed admin-key attempts (form, Basic, Bearer, `?key=`) are throttled per
  client host (`GATE_LOGIN_MAX_ATTEMPTS`, `429` + `Retry-After`, exponential
  backoff capped at 5 minutes). In `oidc` mode every accepted break-glass use
  logs one INFO line (method, Basic username, client host, path — never the
  key), and `GATE_BREAK_GLASS_USERNAME` can pin the Basic username.
* An empty `{P}_OIDC_AUDIENCE` in `oidc` mode is a hard configuration error:
  the gate refuses to serve rather than accept a token minted for any other
  `ua`-fronted application.
* The filer port must stay cluster-internal: the gate is the only client.

## Local development

```bash
cd gate
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'          # needs PyPI access; the runtime deps are
                                  # starlette, uvicorn, httpx, pyjwt, cryptography

# key mode against a local filer
UPSTREAM_URL=http://127.0.0.1:8888 \
GATE_ADMIN_KEY=dev-key \
GATE_BRANDING_ENABLED=1 \
  uvicorn filer_gate.app:create_app --factory --host 127.0.0.1 --port 8080

# then:  curl -u anything:dev-key http://127.0.0.1:8080/__gate/status
```

`UPSTREAM_URL` is required; without it the process exits at startup with a
readable error instead of proxying somewhere unintended.

### Tests

```bash
cd gate
PYTHONPATH=src timeout 300 python3 -m pytest -q
ruff check . && ruff format --check .
```

The suite is hermetic — no network, no extra plugins beyond pytest +
pytest-asyncio. The upstream "filer" is a real Starlette app injected through
the app's `upstream_client_factory` seam (no monkeypatched globals), and the
OIDC tests generate a real RS256 key with `cryptography`, mint tokens with
`pyjwt`, and serve the JWKS through the vendored resolver's cache (plus one
loopback HTTP fetch to cover the real urllib path).

The identity-policy layer has its own files: `tests/test_identity_policy.py`
(the document parser, the matcher, the mtime/size cache and its fail-closed
behaviour) and `tests/test_access.py` (target extraction, the decision order,
traversal smuggling shapes, the `/buckets` page escaping, and the
middleware-level behaviour: landing redirect, `/__gate/status` refusal under a
policy, public paths, `/readyz` 503, the "Signed in as" bar, and the access log
line).

## Container image

```bash
docker build -t filer-gate:dev .
docker run --rm -p 8080:8080 \
  -e UPSTREAM_URL=http://host.docker.internal:8888 \
  -e GATE_ADMIN_KEY=dev-key \
  filer-gate:dev
```

* `python:3.14.10-slim-trixie` (digest-pinned, the fleet's base image), runs as **uid/gid 1000**, `EXPOSE 8080`,
  `uvicorn … --host 0.0.0.0 --port 8080`.
* One worker per pod on purpose: requests are long-lived streams and the SSO
  session is a stateless token cookie, so scale with replicas.
* The admin key is never baked into the image — mount it
  (`GATE_ADMIN_KEY_FILE=/etc/filer-gate/admin-key`) so rotation works.

## Vendored OIDC modules

`src/filer_gate/oidc_identity.py` and `src/filer_gate/oidc_sso.py` are
**verbatim copies** of the fleet's audited modules
(`MultimodalRAG/src/multimodal_rag/utils/oidc_*.py`, the declared source of
truth — they carry PKCE and the RFC 9068 `typ` guard). They are hardlinked
fleet-wide and must not be edited or reformatted here; `ruff.toml` excludes
them from lint/format for exactly that reason. To pick up a fleet fix, re-copy
the files (do not patch them locally).

> **Promoted upstream (2026-12-01).** The token-endpoint pin
> (`_pin_to_provider_origin()` and its `provider_config()` call, see the SSO
> section above) now lives in the fleet source `pcai_utils/oidc_sso.py`,
> hardlinked into every consumer on the mesh — `fleet_drift_check.sh` passes and
> this copy is byte-identical to it. Re-copy as usual when the fleet moves. The
> chart still exposes `filerGate.auth.oidc.sso.tokenEndpoint` as an explicit pin
> for a site that would rather not rely on discovery at all.

## Known limitations

* No refresh tokens / sliding sessions anywhere in the fleet: the cookie dies
  with the access token, then the browser re-runs the SSO flow.
* Group membership is evaluated per token; a group change takes effect on the
  next token (re-login or IdP refresh), not immediately.
* A single upstream; no health-based failover (Kubernetes handles replicas of
  the filer behind its Service).
* Branding cannot be injected into compressed responses (by design) or into
  bodies above the configured size cap.
* The failed-attempt throttle is in-process and per replica (a bounded
  per-client-host table keyed by the ASGI peer address). Behind the platform
  ingress that peer is usually the proxy, not the browser, so the bucket can be
  shared by every user: a sustained attacker can deny NEW admin-key logins on
  that replica for a few minutes at a time. Already-signed-in sessions are
  exempt, the block is capped at 5 minutes, and a correct key clears it. Wire a
  trusted client-address source or an ingress rate limit if per-user buckets
  are required.
* The branding bar's `Logout` link still appears only in `oidc` mode; in `key`
  mode a signed-in browser logs out by visiting `/__gate/logout` (or
  `/oauth/logout`) directly.
* In policy mode `/__gate/status` is refused (`403`, `{"error": "no-target"}`):
  the policy allows bucket targets and the static allowlist, and that path is
  neither. Use the per-decision log line (identity, groups, targets, reason), the
  `/buckets` page, or the admin key when debugging.
* A `readonly` group is refused at the gate, not hidden: SeaweedFS has no
  read-only browser mode, so the upload/delete buttons are still rendered and
  fail with `403`.
* Theming is only injected when `GATE_BRANDING_ENABLED=1` (the buttons live in
  the bar). It is applied to `text/html` responses the gate rewrites — the
  filer's separate `text/css`/JS assets are passed through untouched, which is
  why the palette is carried by CSS variables + `!important` overrides rather
  than by editing them.
* The upstream selector list in `branding.py` was written against the
  Bootstrap-3-era SeaweedFS filer UI markup; the SeaweedFS source was not
  available in the build environment, so it could not be diffed against
  `filer.html` directly. Verify it when bumping SeaweedFS.
