# Per-project access control for PCAI imported frameworks

*HPE Private Cloud AI | AI Essentials: access gate (oauth2-proxy) and Keycloak project sync. Design, prerequisites and step-by-step guide for any Import Framework tile.*

> **Attachments:** `pcai-access-gate-kit.zip` (templates/access-gate.yaml, files/project-sync.py, values-accessGate.yaml, virtualservice-snippet.yaml) and `PCAI-Access-Gate-Runbook.docx`.

| Item | Value |
|---|---|
| Kit | pcai-access-gate (access-gate.yaml, project-sync.py, values and VirtualService snippets) |
| Applies to | Any framework imported through AIE Import Framework (Helm chart with ezua VirtualService + AuthorizationPolicy) |
| Keycloak realm | UA |


## 1. Problem and outcome

By default, every user signed in to PCAI can open any imported framework by its URL. The platform SSO policy (oauth2-proxy at the Istio ingress gateway) only checks that the user is signed in; it does not check AIE project membership.

**Goal:** only members of a chosen AIE project (and, optionally, admins or named users) can open a given app. Everyone else sees **"You're not authorized to access this system."**

### What AIE does not provide natively

| Capability | Native in AIE? | How this design covers it |
|---|---|---|
| Per-app / per-project access control for imported frameworks | No | Access gate added to the framework's own Helm chart |
| Project or group claim in the Keycloak token | No (token carries realm roles in a `groups` claim, no project data) | Sync job turns project membership into a Keycloak realm role |
| Hide the tile from non-members | No | Not covered (cosmetic only; the URL is what must be protected). Raise as RFE |

> **Scope.** Everything is inside the framework's Helm chart plus a one-time Keycloak setup. No change to the Istio gateway, mesh config, AIE components or the platform `ua` client.

## 2. Architecture

```
User browser
   │
   ▼
Istio ingress gateway ── platform SSO (oauth2-proxy, CUSTOM AuthorizationPolicy) ── unchanged
   │   VirtualService now routes to the gate instead of the app
   ▼
<release>-gate  (oauth2-proxy, OIDC client "app-gate")
   │   allowed if token "groups" contains any allowed role
   │   otherwise 403 page: "You're not authorized to access this system."
   ▼
App Service  (NetworkPolicy: only the gate may reach the app pod)

<release>-gate-sync  (CronJob, every 5 min, Keycloak client "app-gate-sync")
   reads RoleBindings in the AIE project namespace  ──►  Keycloak realm UA:
       role  sp-<project>-access   ◄── granted by ──  group  sp-<project>
                                                        (members = project users)
```

### Components added to a framework chart

| Object | Name | Purpose |
|---|---|---|
| Deployment + Service | <release>-gate | oauth2-proxy on port 4180; checks allowed roles, proxies allowed users to the app |
| ConfigMap | <release>-gate-templates | Custom error.html with the denial message |
| Secret | <release>-gate | app-gate client secret + auto-generated cookie secret |
| ConfigMap | <release>-gate-ca | PCAI root CA, copied at install (or from pasted PEM) |
| NetworkPolicy | <release>-only-from-gate | App pod accepts traffic only from the gate |
| CronJob | <release>-gate-sync | Project → Keycloak sync (optional) |
| Secret, ConfigMap, ServiceAccount | <release>-gate-sync | Sync credentials, script + config, identity |
| Role + RoleBinding (in project ns) | <release>-gate-sync-read | Read-only access to RoleBindings in the project namespace |

### Why two Keycloak clients

|  | app-gate | app-gate-sync |
|---|---|---|
| Used by | Gate pod, in every user request path | Sync CronJob, a few seconds every 5 min |
| Login type | As the user (browser, standard flow) | As itself (service account) |
| Keycloak permissions | None | realm-management roles (users, groups, roles) |
| Mappers | Yes: realm roles → `groups`, Audience | None |
| Needed | Always | Only if sync is enabled |

Keeping them separate limits blast radius: a leaked `app-gate` secret gives no admin rights, and with sync off no admin credential exists in the cluster.

## 3. Key findings from the PCAI environment

| Finding | Detail / consequence |
|---|---|
| Token issuer | `https://keycloak.<domain>/realms/UA`, client `ua` |
| `groups` claim | Contains realm roles (e.g. `admin`, `ua-enabled`, `offline_access`, `uma_authorization`, `default-roles-ua`), not Keycloak groups. `realm_access` is empty |
| Admin marker | Realm role `admin` |
| Project membership | Not in the token. Recorded as RoleBindings in the project namespace: `user-<username>` → roleRef `ezproject-*` (project admins `ezproject-admin`, editors `ezproject-editor`), subject kind User = Keycloak username |
| Other bindings in project ns | Kubeflow (`namespaceAdmin` → `kubeflow-admin`), Spark, workflow, tenantcli service accounts. Filtered out by `roleRefFilter: ^ezproject-` and by ignoring ServiceAccounts |
| Keycloak TLS | Signed by the PCAI root CA: ConfigMap `ezaf-root-ca` in `ezapp-system`, key `ezaf-root-ca.crt` |
| Shared vs private projects | Shared projects have no per-user access-token secret; private projects have `access-token` (key AUTH_TOKEN). Irrelevant to the gate: browser users always get a Keycloak token at login |
| Platform SSO policy name | `<release>-<chart>-auth-policy` in `istio-system`: two installs with the same release name collide |

## 4. Prerequisites

### 4.1 Keycloak (realm UA), once

#### A. Gate client app-gate (always)

1. Clients → Create client → OpenID Connect, Client ID `app-gate`.
2. Capability config: Client authentication **ON**, Standard flow **ON** (others OFF).
3. Settings → Valid redirect URIs: `https://<app-endpoint>/app-gate/callback`, one line per gated tile (or a wildcard `https://*.<domain>/app-gate/callback`, looser). Web origins: `+`.
4. Credentials → copy the client secret.
5. Client scopes → `app-gate-dedicated` → Add mapper → By configuration → **User Realm Role** (see table).
6. Add mapper → By configuration → **Audience** (see table).

| Mapper | Field | Value |
|---|---|---|
| User Realm Role | Name | realm-roles-as-groups |
|  | Realm Role prefix | (empty) |
|  | Multivalued | ON |
|  | Token Claim Name | groups  (exactly; the gate uses --oidc-groups-claim=groups) |
|  | Claim JSON Type | String |
|  | Add to ID token / access token / userinfo | ON / ON / ON |
| Audience | Name | app-gate-audience |
|  | Included Client Audience | app-gate |
|  | Add to ID token / access token | ON / ON |

> **Do not** add a Group Membership mapper. It writes group paths such as `/sp-x` into `groups` and overrides the roles.

#### B. Sync client app-gate-sync (only if sync is enabled)

1. Clients → Create client → Client ID `app-gate-sync`.
2. Client authentication **ON**, Service accounts roles **ON**, Standard flow **OFF**. Leave login settings empty.
3. Service accounts roles → Assign role → Filter by clients → `realm-management`: `manage-users`, `view-users`, `query-users`, `query-groups`, `manage-realm`.
4. Optional, recommended: unassign `default-roles-ua` from the service account (least privilege; the sync does not need it).
5. Credentials → copy the client secret.

#### C. Verify the token

Clients → `app-gate` → Client scopes → **Evaluate** → pick a user → **Generated ID token**. Expect `aud` containing `app-gate` and `groups` listing realm roles.

### 4.2 Kubernetes

| Prerequisite | Detail |
|---|---|
| Central credentials Secret | Keeps client secrets out of values (section 6.3) |
| Installer permissions | AIE's installer must be able to read `ezapp-system/ezaf-root-ca` (CA copyFrom), read the central credentials Secret, and create a Role/RoleBinding in the project namespace (sync) |
| Images reachable | `quay.io/oauth2-proxy/oauth2-proxy:v7.7.1`; for sync `docker.io/library/python:3.12-alpine`. Air-gapped or registry-restricted: mirror to Harbor and set the repositories |
| Kyverno labels | Gate and sync pods carry `hpe-ezua/app`, `hpe-ezua/type: vendor-service`, `hpe-ezua/component` (access-gate / access-sync). Add any extra labels your policies require |
| Network | Pods resolve and reach `keycloak.<domain>` (same URL as the issuer). Any egress proxy (e.g. Zscaler) must not intercept it |
| Unique release name and endpoint | Each tile needs its own release name (AuthorizationPolicy name in istio-system) and its own `ezua.virtualService.endpoint` |
| Project namespace known | `kubectl get ns`: use the AIE project's namespace, not the tile's |

## 5. Adding the gate to your framework's Helm chart

The gate is generic: it proxies any HTTP/WebSocket app and needs no SSO support in the app. You add it to your framework's chart with the **pcai-access-gate kit**: two files to copy, one values block to append and one change to your VirtualService. The examples use a chart named `myapp`.

### 5.1 Kit contents

| Kit file | Copy to (your chart) | Purpose |
|---|---|---|
| templates/access-gate.yaml | templates/access-gate.yaml | All gate and sync objects. Uses your chart's helpers through a configurable prefix |
| files/project-sync.py | files/project-sync.py | Sync script (Python standard library only), loaded with .Files.Get. Copy unchanged |
| values-accessGate.yaml | append to values.yaml | The complete accessGate block with defaults |
| virtualservice-snippet.yaml | merge into your VirtualService template | Routes traffic through the gate when enabled |

### 5.2 What your chart must already have

| Requirement | Typical location | If your chart differs |
|---|---|---|
| Helper defines `<prefix>.fullname`, `<prefix>.name`, `<prefix>.labels`, `<prefix>.selectorLabels` | templates/_helpers.tpl (standard `helm create` layout) | Set `accessGate.helperPrefix` if the prefix isn't the chart name; add missing defines |
| `.Values.ezua.virtualService.endpoint` | values.yaml (all AIE imported frameworks) | Required: used for the login callback URL |
| An app Service | templates/service.yaml | Set `accessGate.upstream.service` / `upstream.port` if it isn't `<prefix>.fullname` / `.Values.service.port` |
| App containerPort | Deployment | Set `accessGate.networkPolicy.appPort` if it differs from the Service port |
| App pod labels | `<prefix>.selectorLabels` | Set `accessGate.networkPolicy.appSelector` to select only the user-facing pods |
| Platform SSO policy (`ezua.authorizationPolicy`) | templates/ezua/authpolicy.yaml | Keep it as is: it still runs before the gate |

### 5.3 Step by step

1. Copy `templates/access-gate.yaml` and `files/project-sync.py` into your chart.
2. Append `values-accessGate.yaml` to your chart's `values.yaml` (top level, not under another key).
3. Set the chart wiring values if your chart differs from the standard layout (table below).
4. Change your VirtualService destination using the snippet (5.4).
5. If your Kyverno policies require extra labels, add them to the gate and sync pod templates in `access-gate.yaml`.
6. Bump the chart version, lint and package (5.6).

| Wiring value | Default | Set it when |
|---|---|---|
| helperPrefix | chart name | Your helpers are named e.g. `common.fullname` instead of `myapp.fullname` |
| upstream.service | <prefix>.fullname | The app Service has another name |
| upstream.port | .Values.service.port | Your chart has no `service.port` value, or the UI is on another port |
| networkPolicy.appPort | upstream.port | containerPort ≠ Service port |
| networkPolicy.appSelector | <prefix>.selectorLabels | Several components share labels; select only the UI pods |

Example for a chart whose UI Service is `myapp-ui` on port 80 with containerPort 8080:

```
accessGate:
  upstream:
    service: myapp-ui
    port: 80
  networkPolicy:
    appPort: 8080
    appSelector:
      app.kubernetes.io/name: myapp-ui
      app.kubernetes.io/instance: myapp
```

### 5.4 Route the VirtualService through the gate

In your VirtualService template, replace the route destination (use your own helper prefix and port expression):

```
      route:
        - destination:
            {{- if .Values.accessGate.enabled }}
            host: {{ printf "%s-gate" (include "myapp.fullname" .) | trunc 63 | trimSuffix "-" }}.{{ .Release.Namespace }}.svc.cluster.local
            port:
              number: 4180
            {{- else }}
            host: {{ include "myapp.fullname" . }}.{{ .Release.Namespace }}.svc.cluster.local
            port:
              number: {{ .Values.service.port }}
            {{- end }}
```

> **Check.** If your app Service selects pods only by `app.kubernetes.io/instance`, it would also match the gate pod. Make sure the app Service selector includes `app.kubernetes.io/name` (the gate uses `<name>-gate`).

### 5.5 Framework-specific checks

| Situation | What to do |
|---|---|
| No SSO in the app | Nothing extra: the gate is the access control (platform sign-in still applies) |
| App has its own Keycloak/OIDC login (OpenWebUI, Langflow, Argilla, Harbor…) | The gate is an extra check in front; one Keycloak login covers both |
| App has its own username/password | Works; users log in to Keycloak at the gate, then to the app |
| Several VirtualService routes or hosts (UI + API) | Point every user-facing route at the gate. Machine/API clients cannot do a browser login: keep their endpoints on a separate host or protect them separately |
| App reads identity headers | The gate forwards X-Forwarded-User / -Email / -Groups / -Preferred-Username; platform headers pass through. Verify with a header dump |
| WebSockets | Supported by default |
| Non-HTTP services (TCP, databases, gRPC) | Not supported by the gate |

### 5.6 Validate and package

```
helm lint ./myapp --set accessGate.clientSecret=x --set accessGate.ca.enabled=false
helm template t ./myapp --set accessGate.clientSecret=x --set accessGate.ca.enabled=false | less
helm package ./myapp
```

> **Note.** `ca.copyFrom` and `credentialsFrom` use Helm `lookup`, which returns nothing offline, so `helm template` fails with them set. Disable them (or use `pem` / `clientSecret`) for offline rendering only.

## 6. Configuration reference (values.yaml)

### 6.1 Minimal values per install

```
accessGate:
  enabled: true
  issuerUrl: "https://keycloak.<domain>/realms/UA"      # = token "iss"
  credentialsFrom:                                       # client secrets from central Secret
    namespace: pcai-gate-config
    name: app-gate-credentials
  allowedGroups:                                         # at least one role in total (with synced projects)
    - admin                                              # all PCAI admins; [] = admins not let in automatically
  # - sp-myproject-access                                # example: hand-made project role (sync off)
  # - my-custom-role                                     # example: any realm role assigned in Keycloak
  # ca: defaults copy ezapp-system/ezaf-root-ca (key ezaf-root-ca.crt)
  sync:
    enabled: true
    dryRun: true                                         # first run report-only, then false
    projects:
      - name: <aie-project>
        namespace: <project namespace>
        extraMembers: []                                 # usernames always allowed

ezua:
  virtualService:
    endpoint: "<app>.${DOMAIN_NAME}"                     # unique per tile
```

### 6.2 All accessGate settings

| Key | Default | Meaning |
|---|---|---|
| enabled | true | Turn the gate on/off (off = route straight to the app) |
| image.repository / tag | quay.io/oauth2-proxy/oauth2-proxy / v7.7.1 | Mirror for air-gapped clusters |
| issuerUrl | https://keycloak.${DOMAIN_NAME}/realms/UA | Must equal the token `iss` exactly |
| clientId | app-gate | Gate's Keycloak client |
| existingSecret | "" | Secret in the tile namespace with keys client-secret, cookie-secret |
| credentialsFrom.namespace / name | "" | Central Secret read at install (recommended) |
| credentialsFrom.clientSecretKey | app-gate-client-secret | Key for the app-gate secret |
| credentialsFrom.syncClientSecretKey | app-gate-sync-client-secret | Key for the app-gate-sync secret |
| clientSecret | "" | Plain value (visible in values); last resort |
| helperPrefix | chart name | Prefix of your _helpers.tpl defines |
| upstream.service / upstream.port | <prefix>.fullname / .Values.service.port | App Service the gate forwards to |
| networkPolicy.appPort / appSelector | upstream.port / <prefix>.selectorLabels | App pod port and labels for the NetworkPolicy |
| allowedGroups | [admin] | Allowed realm roles, merged with synced project roles. With the gate on, at least one role is required in total (install fails otherwise); blank entries rejected |
| deniedMessage | You're not authorized to access this system. | Shown on 403 |
| proxyPrefix / cookieName | /app-gate / _app_gate | Kept distinct from the platform oauth2-proxy |
| cookieExpire / cookieRefresh | 8h / 1h | Refresh = how often roles are re-checked (removal delay) |
| allowUnverifiedEmail | true | Keycloak users may have email_verified=false |
| ca.enabled | true | Trust a private CA for Keycloak |
| ca.pem | "" | Pasted CA (wins over copyFrom) |
| ca.copyFrom.* | ConfigMap ezapp-system/ezaf-root-ca, key ezaf-root-ca.crt | Copied into <release>-gate-ca at install |
| ca.secretName / configMapName | "" | Existing object already in the tile namespace |
| networkPolicy.enabled | true | Only the gate may reach the app pod |
| sync.enabled / dryRun | false / true | Sync on; report-only until set false |
| sync.schedule | */5 * * * * | Cron: every 5 minutes |
| sync.image | docker.io/library/python:3.12-alpine | Python 3 standard library only |
| sync.clientId / clientSecret / existingSecret | app-gate-sync / "" / "" | Or use credentialsFrom |
| sync.projects[] | [] | name, namespace, optional role, group, extraMembers |
| sync.roleRefFilter | ^ezproject- | Which RoleBindings count as membership |
| sync.userPrefixStrip / userMatch | "" / username | Match subjects to Keycloak users by username or email |
| sync.removeMissing | true | Remove members who left the project (extraMembers kept) |
| sync.adoptExisting | false | Allow managing a same-named group that already exists |
| sync.protectedNames | [] | Extra names the sync must never touch |
| sync.takeOverFrom | "" | Move group ownership from another tile (<ns>/<release>) |
| sync.ezuaAppLabel | <release>-sync | hpe-ezua/app label of sync pods; kept different from the tile's so AIE tile health ignores job pods |

### 6.3 Keeping client secrets out of values

```
kubectl create namespace pcai-gate-config
kubectl create secret generic app-gate-credentials -n pcai-gate-config \
  --from-literal=app-gate-client-secret='<app-gate secret>' \
  --from-literal=app-gate-sync-client-secret='<app-gate-sync secret>'
```

At install the chart copies each key into the tile's own Secret: `<release>-gate` (gate) and `<release>-gate-sync` (sync). `clientId` values are not secret and stay in values. Precedence: `existingSecret` → `credentialsFrom` → `clientSecret`.

> **Visibility.** Hidden from values, the AIE UI and the repo. Still readable by anyone who can read Secrets in `pcai-gate-config` or the tile namespace (including Helm's release record). Restrict Secret access in both. Longer term: External Secrets Operator + OpenBao.

### 6.4 CA handling

| Source (first set wins) | When to use |
|---|---|
| ca.pem | Always works; CA certificates are public, safe in values |
| ca.copyFrom (default ezapp-system/ezaf-root-ca) | Fresh installs; namespace need not exist beforehand. Needs installer read access to ezapp-system |
| ca.secretName / ca.configMapName | Object already in the tile namespace. The platform copies `ezaf-root-ca` into namespaces, so `configMapName: ezaf-root-ca` with `key: ezaf-root-ca.crt` (and `copyFrom.name: ""`) works without ezapp-system access; confirm it exists right after import before relying on it |

The gate uses it via `--provider-ca-file`; the sync job mounts the same CA and loads it for Keycloak calls. The Kubernetes API CA comes from the service-account mount automatically.

## 7. Install and first run

1. Complete Keycloak prerequisites (section 4.1) and create the central credentials Secret (6.3).
2. Add `https://<app-endpoint>/app-gate/callback` to app-gate's Valid redirect URIs.
3. Import or update the framework in AIE with the values from 6.1 (`sync.dryRun: true`).
4. Check pods: `kubectl get pods -n <tile-ns>` → app and `<release>-gate` Running 1/1.
5. Run a sync now and read the plan (below). Confirm the listed members are exactly the project's users.
6. Set `sync.dryRun: false` in the tile values and update. Within 5 minutes the role, group and members exist in Keycloak.
7. Test in a private window: admin (if allowed), project member, outsider.

```
kubectl create job sync-now --from=cronjob/<release>-gate-sync -n <tile-ns>
sleep 15; kubectl logs job/sync-now -n <tile-ns>
kubectl delete job sync-now -n <tile-ns>
```

Expected dry-run log:

```
== project team-a  namespace=team-a  role=sp-team-a-access  group=sp-team-a
  RoleBindings found:
    user-alice  roleRef=ezproject-admin  subjects=['User:alice']
    user-bob    roleRef=ezproject-member  subjects=['User:bob']
    default-editor  roleRef=kubeflow-edit  subjects=['ServiceAccount:default-editor']
  members to sync: ['alice', 'bob']
    [dry-run] would create group sp-team-a (owner <tile-ns>/<release>)
    [dry-run] would create realm role sp-team-a-access
    [dry-run] would assign role sp-team-a-access to the new group
    [dry-run] would add alice to sp-team-a
    [dry-run] would add bob to sp-team-a
  done: 2 member(s) in sync
```

## 8. Verification checklist

| Check | Where | Expected |
|---|---|---|
| Gate started | kubectl logs deploy/<release>-gate | OAuthProxy configured for OpenID Connect Client ID: app-gate; no x509 |
| Gate config | Deployment args | --allowed-group=<each role>, --provider-ca-file, --insecure-oidc-allow-unverified-email=true |
| Role created | Keycloak → Realm roles | sp-<project>-access, description "Managed by PCAI access-gate sync" |
| Group owned by sync | Groups → sp-<project> → Attributes | managedBy=pcai-access-gate-sync, managedByOwner=<ns>/<release> |
| Group grants role | Groups → Role mapping | sp-<project>-access |
| Members | Groups → Members | Project users + extraMembers |
| Token | app-gate → Client scopes → Evaluate → ID token | aud has app-gate; groups has sp-<project>-access |
| End to end | Private browser window | Member/admin: app. Outsider: denial page |

## 9. What the sync creates and what it can never do

### 9.1 Per project, in realm UA

| Object | Name | Detail |
|---|---|---|
| Realm role | sp-<name>-access | Created if missing; existing roles are only read |
| Group (top level) | sp-<name> | Attributes managedBy, managedByOwner |
| Role mapping | group → role | Members inherit the role |
| Memberships | project users + extraMembers | Added/removed every run |

Nothing is deleted automatically when a project is removed from values or the tile is deleted. Clean up the group and role by hand when no tile uses them.

### 9.2 Safety guarantees (enforced in code)

- **Write allowlist.** Only these writes can be sent: create realm role, create group, mark an adopted group (attributes only), give a managed group its role, add/remove a member of a managed group. Any other write is blocked before it reaches Keycloak.
- **Never:** delete or edit a role, delete a group, edit/disable/delete a user, change members or roles of a group the sync did not create.
- **Protected names:** `admin`, `ua-enabled`, `offline_access`, `uma_authorization`, `member`, `user`, `default-roles-*`, plus `sync.protectedNames`. Refused at install and at run time.
- **Ownership:** a group belongs to one tile (`<ns>/<release>`). Another tile leaves it untouched and logs why; `takeOverFrom` moves it deliberately (also needed once after reinstalling a tile in a new namespace or under a new release name, because uninstalling does not release ownership). Hand-made groups are untouched unless `adoptExisting: true`.
- **Empty-project guard:** if no members are found (wrong namespace, read glitch), nobody is removed.
- **Dry-run by default** on every new install.
> **Residual risk.** The guards protect against bugs and misconfiguration, not a stolen `app-gate-sync` secret, which Keycloak lets manage the whole realm. Restrict who can read Secrets in the tile and credentials namespaces; regenerate the secret if exposed.

### 9.3 Several tiles, same project

Recommended: one tile syncs the project; other tiles only allow the role:

```
accessGate:
  allowedGroups: ["sp-<project>-access"]
  sync:
    enabled: false
```

Alternative: give each tile its own `role` / `group` names under `sync.projects[]`.

## 10. Day-to-day operations

| Task | How | Takes effect |
|---|---|---|
| Add / remove a project member | In AIE (sync on) or the Keycloak group (sync off) | Next sync (≤5 min) + next login; removals within cookieRefresh (1h) |
| Let all admins in / out | allowedGroups: [admin] or [] | Tile update |
| Let a specific person in | sync.projects[].extraMembers | Next sync |
| Gate another project | Add an entry to sync.projects | Next sync; role auto-allowed |
| Gate another app | Add the kit to its chart (section 5); add its redirect URI to app-gate | Install |
| Rotate a client secret | Regenerate in Keycloak → update central Secret → update tile | After tile update |
| Pause syncing | sync.enabled: false (or dryRun: true) | Tile update |
| Turn the gate off | accessGate.enabled: false | Tile update; app open to all signed-in users |
| Delete a gated tile | Delete in AIE, then `kubectl delete namespace <tile-ns>` (AIE leaves the namespace). Remove the Keycloak role/group by hand if no longer needed | Immediate |
| Reinstall a tile in a new namespace or with a new release name | Set `sync.takeOverFrom: "<old-ns>/<old-release>"` (the owner named in the sync log), once; clear it afterwards. Same namespace and release name: nothing to do | Next sync |

### Emergency: restore access while debugging

Point the VirtualService at the app and remove the NetworkPolicy (switches protection off until reverted):

```
kubectl patch virtualservice <vs> -n <tile-ns> --type=json -p='[
 {"op":"replace","path":"/spec/http/0/route/0/destination/host","value":"<app-svc>.<tile-ns>.svc.cluster.local"},
 {"op":"replace","path":"/spec/http/0/route/0/destination/port/number","value":<app-port>}]'
kubectl delete networkpolicy <release>-only-from-gate -n <tile-ns>
```

> **Live patches** (kubectl patch / set env / edited ConfigMaps) are replaced the next time AIE re-renders the tile. Always copy the fix into the tile values.


## 11. Limitations and RFE

- Tile visibility is platform-wide; non-members still see the tile (they cannot open the app).
- Project membership is not in the AIE token; the sync bridges it with up to ~5 minutes delay (+ cookieRefresh for removals).
- Platform admins keep full platform access (kubectl, AIE UI, Keycloak); the gate only protects the app URL.
- Roles/groups are not cleaned up automatically.
**Request for Enhancement (RFE) to AIE:** native per-tile access control for imported frameworks (projects/groups + custom denial message), per-project tile visibility, and project membership as a token claim.

## Appendix A. Useful commands

```
# Decode a token (paste at prompt)
python3 - <<'EOF'
import base64, json
t=input("token: ").strip().removeprefix("Bearer ").strip()
p=t.split(".")[1]; p+="="*(-len(p)%4)
c=json.loads(base64.urlsafe_b64decode(p))
for k in ["iss","aud","azp","preferred_username","groups"]: print(k, json.dumps(c.get(k)))
EOF

# Keys in the PCAI root CA ConfigMap
kubectl get cm ezaf-root-ca -n ezapp-system -o json | python3 -c \
 "import sys,json;print(list(json.load(sys.stdin)['data']))"

# Project RoleBindings (what the sync reads)
kubectl get rolebindings -n <project-ns> -o wide

# Gate and sync state
kubectl get deploy,cronjob,jobs,pods -n <tile-ns>
kubectl logs deploy/<release>-gate -n <tile-ns> | tail -20
kubectl get cm <release>-gate-sync -n <tile-ns> -o jsonpath='{.data.sync\.json}'
```

## Appendix B. Cron schedule

| Schedule | Runs |
|---|---|
| */5 * * * * | Every 5 minutes (default) |
| */15 * * * * | Every 15 minutes |
| 0 * * * * | Hourly |
| 0 2 * * * | Daily at 02:00 (cluster time, usually UTC) |

## Appendix C. Applying a kit update to an installed tile

Replace `templates/access-gate.yaml` and `files/project-sync.py` in the chart, bump the chart version and update the tile in AIE. Values stay compatible; new options have safe defaults.

If a Keycloak group was created by a sync that used a different group marker, the sync now treats it as not its own and leaves it untouched; set `sync.adoptExisting: true` once to take it over.
