# MLIS deployment control — design note

**Status:** implemented in this release (app + chart), not yet verified against a live MLIS deployment; **read-only by default** — create, update and delete are gated behind `mlis.writes.enabled` (default `false`). The same note covers the packaged-model tab (§10), which shares this feature's values and token model, though its write guard is deliberately stricter (§10.5). See [§7](#7-the-writes-gate) and [§11](#11-phases-and-what-is-not-here).
**Audience:** Andrew, and the MLIS team who own the deployments API.
**Goal:** record why Model Manager is a *client* of MLIS's deployment API — not a writer of its database, and not a creator of KServe objects — and what that decision constrains; and why the packaged models beside it take the registry's input path for reads and edits but MLIS's API for delete.

> **Naming:** **MLIS** (HPE Machine Learning Inference Software) is the serving stack and **AIOLI** its model-registry database service. A **PackagedModel** is a registry row — the serving *recipe*; a **Deployment** is the running service the MLIS controller builds from it. The catalog's *Push to MLIS* writes PackagedModels, the `/packaged-models` tab (§10) edits and deletes them, and the `/deployments` tab controls Deployments.

---

## 1. What this is

A header tab (`/deployments`) that lists the deployments MLIS knows about,
creates one from a catalog entry, and then operates it: edit, pause, resume,
scale, canary, set a priority class, delete. It talks to MLIS's own REST API
(`/api/v1/deployments`, `/api/v1/models`) over HTTP from the app pod. Its
sibling (`/packaged-models`, §10) manages the packaged models those deployments
are built from.

It is deliberately a thin client: no local deployment state, no Kubernetes
objects of its own (the chart owns the optional PriorityClasses), no background
reconciler. Everything the page shows is read from MLIS
on request and written back through MLIS, which is the only writer of the
objects it owns.

Two switches bound the blast radius:

| Switch | Default | Effect |
|---|---|---|
| `mlis.enabled` | `true` | Renders the Packaged Models and Deployments tabs and mounts `/api/mlis/*`. `false` hides both tabs and makes every route that needs MLIS answer 503; the packaged-model list still answers from the AIOLI table, with every deployment association unknown. |
| `mlis.writes.enabled` | `false` | Reads work; deployment create/update/delete and packaged-model edit/delete return 403 naming the value (§7). |

### 1.1 What this is not

- **Not a second deployment state store.** Nothing is cached, queued or reconciled locally; the page reads MLIS on demand. A local copy would go stale the moment MLIS or its controller changed anything.
- **Not a GPU preflight or capacity manager.** A create is accepted whether or not the cluster has a GPU free; the deployment then waits (`Pending`, §8). Scheduling is MLIS's job.
- **Not a GC or drift integration.** A deployment adds no new protection signal to the storage GC — that stays the `packaged_models` row — and drift detection between the catalog and MLIS is roadmap (§11).
- **Not an MLIS admin console.** It exposes deployments and packaged models, not projects, registries, users or settings.

## 2. The object model

Two objects, one owner.

| | PackagedModel | Deployment |
|---|---|---|
| What it is | the recipe: image, arguments, environment, resource shape, project | the running service: a packaged model + a target namespace + replicas + traffic (+ optional per-deployment argument/env *additions*) |
| Created by | the catalog's **Push to MLIS**, and as a new version by the `/packaged-models` tab — both a direct `packaged_models` insert | this page, via `POST /api/v1/deployments` |
| Stored in | `packaged_models` (AIOLI) | `deployments` (MLIS) |
| Kubernetes face | none | a KServe `InferenceService` in the target project namespace, created by the aioli-master controller |

The controller is the point. A `deployments` row is an *intent*; aioli-master
reconciles it into an `InferenceService` in `namespace` (`project-user-<name>`),
then writes the result back onto the row: `status`, `state.endpoint`,
`trafficPercentage`, `failureInfo`. The read model exposes the predictor name
(`native_app_name`, e.g. `qwen3-8-27b-predictor-00001`) — the Kubernetes object
the controller made, and the reason a second writer to the same row is a race
rather than a shortcut.

`project` is the MLIS project name; `namespace` is the PCAI namespace that hosts
the InferenceService. They are not interchangeable: a PCAI namespace is
`project-user-<name>` and the project is `<name>`, the same prefix-stripping
rule the catalog push already applies (`versioning.resolve_project`).

A deployment also carries the endpoint's authentication switch
(`authentication_required`) and its autoscaling window (`min_replicas` /
`max_replicas`). Both are inputs we set, but their effective values are read
back from MLIS, not tracked here.

## 3. The API contract we use

MLIS exposes deployment control under `/api/v1`. We use five endpoints and add
no state of our own.

| MLIS endpoint | Purpose | Our route |
|---|---|---|
| `GET /api/v1/deployments` | list the deployments the token may see | `GET /api/mlis/deployments` |
| `GET /api/v1/models` | list packaged models (the deploy picker) | `GET /api/mlis/models` |
| `POST /api/v1/deployments` | create a deployment from a packaged model | `POST /api/mlis/deployments` |
| `PUT /api/v1/deployments/{id}` | update it: pause/resume, scale, canary, priority, model switch | `PUT /api/mlis/deployments/{id}` |
| `DELETE /api/v1/deployments/{id}` | delete it and the InferenceService it owns | `DELETE /api/mlis/deployments/{id}` |
| — (not MLIS) | probe an endpoint with the caller token and report the status | `POST /api/mlis/deployments/{id}/probe` |

**The probe is the one route that talks to the model server instead of MLIS.**
It answers "will my credential get through?" without minting one: it sends the
caller token at `/v1/models` and then `/health` and reports the status code.
The verdicts are deliberately distinct — `authenticated` (the request cleared
Istio `RequestAuthentication` and the `ezai-authz` ext_authz provider),
`rejected` (401/403: the token was refused) and `unreachable` (no answer at all,
which says nothing about the token) — and 404 counts as authenticated, because
the request got past auth and only the path is missing. It tries the in-cluster
KServe service first (`<isvc>-predictor.<ns>.svc.cluster.local`, same authz
chain through the predictor sidecar) and falls back to the MLIS-reported URL:
the app pod egresses through the corporate proxy and the serving hostname is
not in `noProxy`, so that URL can fail for reasons unrelated to the credential.
Our bodies are snake_case; MLIS's are camelCase. `mlis_api.build_create_payload`
and `build_update_payload` are the only translation point — routes never
hand-build an MLIS body, so the field mapping exists in one place and the tests
can pin it.

### 3.1 Input fields

| Our field | MLIS field | Meaning |
|---|---|---|
| `name` | `name` | Deployment name. Required, and a **DNS-1123 label**: lowercase letters, digits and dashes, starting and ending with a letter or digit, 63 characters at most — MLIS names the InferenceService after it and it becomes the endpoint's first label. Enforced in the dialog as it is typed and again in `build_create_payload`, because a name outside that alphabet is accepted by MLIS and then fails in the controller with nothing in the UI to explain it. |
| `namespace` | `namespace` | Target PCAI namespace, `project-user-<name>` — where the InferenceService runs. Required. |
| `model_id` / `model` | `model` | The packaged model to serve. `model_id` (a UUID from `GET /api/v1/models`) wins over `model` (the `name.v<N>` form); one of them is required, else 400. |
| `project` | `project` | MLIS project name. **Normally omit it:** MLIS derives the project from `namespace`, and PCAI 1.10's MLIS rejects an explicit project on create — `assigning a resource to project '<name>' is not supported. Omit the project specification`. `build_create_payload` therefore drops a project that merely restates the namespace (the value the dialog used to derive from it) and sends only one that differs. |
| `authentication_required` | `security.authenticationRequired` | Whether the serving endpoint requires a token. Create default `true`. |
| `auto_scaling` | `autoScaling` | Replica window and metric: `{min_replicas, max_replicas, metric, target}`, defaulting to MLIS's fixed-1 window (`min = max = 1`, metric `rps`, target 0). |
| `canary_traffic_percent` | `canaryTrafficPercent` | 0–100 (§4). Create default 100. |
| `goal_status` | `goalStatus` | `Ready` or `Paused`. Create default `Ready`; this is pause/resume. |
| `environment` | `environment` | Environment variables **added** for this deployment, on top of the packaged model's own. |
| `arguments` | `arguments` | Arguments **added** to the serving command line, on top of the packaged model's own. |
| `pipeline_parallel_size` | `pipelineParallelSize` | Model-parallel width; only sent when `> 1` (a value of 1 would select the multi-node path), and `> 1` spans nodes (§8). |
| `priority_class_name` | `priorityClassName` | Scheduling PriorityClass for the deployment's pods; `""` clears the override back to MLIS's default. The dialogs offer **Default** plus the chart's `model-manager-gpu-*` classes with their numeric values; MLIS stores the name on the row and its controller sets it on the InferenceService, so a pod-template change rolls the pod. The app never creates a PriorityClass: the chart owns its prefixed pair (see §9), and an admin owns every other tier. |

**Arguments and environment have two homes, and they are not the same thing.**
The packaged model carries the recipe — argv and env, written by the catalog push
and versioned by the Packaged Models tab. The deployment carries *additions*: MLIS
appends `arguments` to the service command line and merges `environment` into the
container's env, which is what its own Advanced tab says ("Arguments to be added to
the service command line", e.g. `["--debug"]`). Both are normally empty — this
fleet configures the recipe on the model and adds nothing per deployment — so the
deploy dialog does **not** prefill them from the catalog entry: the entry's recipe
already travelled into the packaged model at push time, and copying it here would
send every flag twice.

Two fields are **integer literals in the body, not floats**: `autoScaling.target`
and `canaryTrafficPercent`. MLIS's request reader takes integers for them, and a
float literal is a JSON *parse* failure there: `0.0` yields "Invalid JSON input
after '"target":' and at '0.0},...': expected comma after object element", which
reads like a malformed request rather than a bad value, and the whole body is
rejected before any field check runs. `mlis_api._as_whole_number` emits the int
and answers a fractional target with a 400 that names the field, rather than
rounding a policy the operator did not ask for.

The read model also echoes the requested `goal_status` back, so the page can
show the intent (Paused) before the rollout has caught up.

`PUT` is a **full-document update**, not a patch. The app asks for the fields
the operator changed, then reads the current deployment and sends it back whole
with those fields replaced: a body that omits the namespace is rejected with
`Changing the deployment namespace is not supported` (the server compares every
field it receives against the stored object, so an absent key reads as a change
to empty), and anything else omitted would be reset. `priorityClassName` and
`nodeSelectors` are echoed too: the lab cluster showed that leaving
`priorityClassName` out of a PUT cleared it, so a pause, scale or edit would
otherwise drop a class another writer had set. The update surface is
therefore still one endpoint — pause is `goal_status: Paused`, resume is
`Ready`, scale is `auto_scaling`, canary is `canary_traffic_percent`, priority
is `priority_class_name`, a model switch is `model_id` — with no per-operation
endpoints to keep in sync.

### 3.2 Managed fields

These are written by MLIS and the controller. We read and normalize them; the
only way to change one is through an input in §3.1 (scale, canary, pause), never
by echoing the field back.

| Our field | MLIS field | Meaning |
|---|---|---|
| `id` | `id` | Deployment UUID; the key for every update and delete. |
| `status` | `status` | MLIS's lifecycle string. `Ready`, `Pending` and `Failed` are the ones that change what the page does. |
| `endpoint` | `state.endpoint` | Serving URL once the deployment is Ready; empty before. |
| `traffic_percentage` | `state.trafficPercentage` | Effective traffic share after a canary; falls back to the requested `canaryTrafficPercent` until the object has reconciled. |
| `failure_info` | `state.failureInfo` | MLIS's failure reasons, as a list. |
| `native_app_name` | `state.nativeAppName` | The KServe predictor name the controller created, e.g. `qwen3-8-27b-predictor-00001`. |
| `min_replicas` / `max_replicas` | read back from `autoScaling` | The effective replica window. |

Normalization tolerates both casings, a nested or absent `state`, and missing
fields: an absent upstream field becomes `null`, `[]` or `""`, never a 500. The
list route joins each deployment back to the local catalog on `model_name`
(the `model` with any `.v<N>` suffix stripped) and returns `catalog_id` /
`catalog_name`, or `""` when nothing matches — that join is what lets the table
show a catalog entry rather than an opaque version string.

### 3.3 The app's HTTP surface

| Route | Gate | Returns |
|---|---|---|
| `GET /api/mlis/status` | none — always 200 | `enabled`, `configured`, `api_url`, `writes_enabled`, `token_source`, `token_present`, `reachable`, `deployment_count`, `error`, `hint`. Never the token. |
| `GET /api/mlis/deployments` | none | `{api_url, deployments: [...]}`; 503 when disabled/unconfigured, otherwise MLIS's own error (401 for a rejected token, 502 for a 5xx or a connection failure). |
| `GET /api/mlis/models` | none | `{models: [{id, name, version, image, project}]}`. |
| `GET /api/mlis/priority-classes` | none — cluster list, admin-owned | `{classes: [{name, value, description}]}` sorted by value (the K8s client sorts); a Kubernetes API denial (403 — e.g. the read-only rule is missing because `mlis.enabled` was false when RBAC was applied, or was trimmed) is passed through with its detail, and the dialogs degrade to **Default**. |
| `POST /api/mlis/deployments` | writes | 201 `{deployment}`; 400 when `name`, `namespace` or the model is missing. |
| `PUT /api/mlis/deployments/{id}` | writes | 200 `{deployment}`; only the provided fields are sent. |
| `DELETE /api/mlis/deployments/{id}` | writes | 200 `{ok: true, id}`. |
| `GET /deployments` | none — the page always renders (an unreachable MLIS is a banner, not a 404); the tab is hidden when `mlis.enabled` is off or unconfigured | The HTML page (the Deployments tab). |

Errors are `{"detail": ...}`. The gates are 403 (writes disabled), 401 (no
token, or one MLIS refuses) and 503 (disabled or not configured); a 4xx from
MLIS keeps its own status and a 5xx becomes 502, with MLIS's body text passed
through and truncated to 400 characters.

`GET /api/mlis/status` is the observability surface, and it answers 200 even
when MLIS is down: `reachable` and `deployment_count` come from an actual list
call, so a green banner means the URL, the TLS trust and the token all worked.
`error` says what failed, `hint` says which value to change.

## 4. Canary semantics

Canary is one integer on an update — there is no canary object and no second
endpoint.

| `canaryTrafficPercent` | Meaning |
|---|---|
| `100` | Full cutover: all traffic on the new model. The create default. |
| `1`–`99` | Split: that share goes to the new model, the remainder stays on the old. |
| `0` | Cancel: revert to the previous model. |

A canary is a **model switch** on an existing deployment: PUT the new
`model_id` together with `canaryTrafficPercent`. At 100 the switch completes; at
0 nothing moves. The page sets the percentage and reads `trafficPercentage` back
from MLIS, so what it displays is MLIS's effective split, not a local guess.

Why not two fields (target model plus weight) or separate promote/cancel verbs:
MLIS already owns the split, and 0 is the cancel. Every extra local
representation of traffic would be a second source of truth for a live number.

## 5. Why the REST API, not the database or KServe

There are three ways to make a deployment exist. Only one is a client
relationship.

| Option | What it would look like | Why not |
|---|---|---|
| **REST API** (chosen) | `POST`/`PUT`/`DELETE` on `/api/v1/deployments` with the caller's token | MLIS validates the request, writes its own row, and the aioli-master controller builds the InferenceService and writes status back. One writer, MLIS's RBAC, MLIS's error messages. |
| Direct database write | `INSERT`/`UPDATE` on `deployments` with `psycopg2` and `aioli-db-password` — the pattern *Push to MLIS* already uses ([db.py](../src/model_manager/app/db.py)) | The controller reconciles from the row and writes back into it, so we would be a second writer to state it owns: our write can be clobbered by the next reconcile, and a row the controller does not expect is either ignored or never reconciled. It also bypasses MLIS's validation and RBAC (the connection is the AIOLI database superuser), and the table schema is an implementation detail, not a contract. |
| Direct KServe | Create an `InferenceService` with the Kubernetes API | Bypasses MLIS entirely: no `deployments` row, so MLIS's UI, its RBAC and knowledge-base attachments cannot see the deployment, and its lifecycle (status, traffic, deletion) does not apply. It would also need cluster RBAC this chart deliberately does not have. |

The asymmetry with *Push to MLIS* is deliberate: a packaged model is a registry
row that nothing reconciles, so writing it is the registry's own input path; a
deployment is reconciled state, so the API is the only safe writer. Push to
MLIS is unchanged by this feature.

The HTTP-only choice also keeps deployment writes off the Kubernetes API: the
app talks to MLIS, not to KServe. The Kubernetes-API reads the feature needs
are both read-only and rendered under `mlis.enabled` — the deploy preflight's
`resourcequotas get/list` and the priority picker's
`scheduling.k8s.io/priorityclasses get/list`; the chart, not the app, creates
the PriorityClasses (§9).

## 6. The token story

Every MLIS call carries `Authorization: Bearer <token>`; the design question is
whose.

**Default — forward the caller's token.** This app has no identity model of its
own: it sits behind oauth2-proxy, which injects the user's OIDC id_token as
`Authorization: Bearer ...`, and the MLIS client forwards that header. MLIS
validates the token against the same identity provider and applies its own RBAC,
so "who may deploy into `project-user-x`" is MLIS's answer, not ours. Three
consequences:

- Every deployment action is attributable to a person in MLIS's own audit; the
  app stores no credential and the status endpoint reports only
  `token_present: true/false`.
- A user MLIS does not allow to deploy cannot deploy through this page either —
  the request fails with a 401 naming the fix, rather than succeeding because
  the app held a service credential.
- Reads use the same token, so the deployment list is exactly what that user may
  see in MLIS.

**Reads only — `mlis.readTokenSecret`.** That last property cuts both ways: on
a unit whose MLIS scopes `GET /deployments` to the caller's project
membership, an operator sees nothing outside their own projects — a deployment
they just created can be missing from the very table meant to show it, and from
MLIS's own UI. Pointing `mlis.readTokenSecret.name/namespace/key` at a token
that can see the whole unit makes GETs run as that identity while every
POST/PUT/DELETE keeps the caller's token, so the list is complete and MLIS's
audit trail still names the person who asked. Empty name (the default) means
reads use the same token as writes. A Secret that cannot be read logs a warning
and falls back to the caller token rather than failing the page.

**Fallback — `mlis.tokenSource: secret`.** The client reads the token from an
existing Kubernetes Secret (`mlis.tokenSecret.name/namespace/key`) through the
Kubernetes API, like `aioli-db-password`; the chart names the Secret and never
creates it, and the namespace defaults to the release namespace. This is the
escape hatch for an install with no SSO gate (the Service reached directly, or
scripts), or where MLIS expects a service token. The cost is attribution: one
identity for every action, so MLIS cannot tell people apart. Use it when the
alternative is no deployment control at all, not because it is simpler. Writes
in `secret` mode still require a verified caller token whenever `oidc.enabled`
is on — the Secret supplies the MLIS credential, not the identity of the person
asking — so a site with no SSO gate at all can read with the Secret but must
turn `oidc` off to write.

**Rejected:** reuse the AIOLI database password (a superuser database
credential, not a bearer token, and it bypasses MLIS's RBAC); mint our own
tokens (a second identity authority in the app); anonymous calls (MLIS requires
a token — the app returns 401 with "sign in through the PCAI gateway, or
configure `mlis.tokenSecret`" instead of attempting one).

### 6.1 What the token spike settled

- The caller's token is the right credential for a write: MLIS already
  authorizes it, and forwarding it keeps this app free of an identity model.
- A Secret-sourced token is the only viable fallback; anything else either
  bypasses MLIS's RBAC (the DB password) or invents a second identity authority
  (our own tokens).
- With no token at all, failing with a hint is the correct behaviour — an
  anonymous or shared fallback would hide an authorization failure.

## 7. The writes gate

`mlis.writes.enabled` defaults to `false`. Reads (status, the deployment list,
the packaged-model list) always work; deployment `POST`/`PUT`/`DELETE`, the
packaged-model `PUT`/`DELETE` and the packaged-model bulk delete return 403 with
a detail naming the value. The check runs in the route before any MLIS call or
database write, so it is a server-side gate, not a hidden button — the
packaged-model edit never calls MLIS at all, and still cannot run with writes
off. The packaged-model writes add two gates of their own on top of this one
(a token, and a verified subject when an IdP is configured), because an edit
writes the AIOLI row directly: §10.5.

Why off by default:

- **The first job is to see, not to act.** Enabling the feature should prove the
  URL, the TLS trust, the token and MLIS's RBAC against the real deployment
  list. That is a read, and it should not require granting a web page the
  ability to delete a serving endpoint.
- **A deployment delete is a different class of action from a download Job.** It
  removes an endpoint other applications call; a canary moves live traffic.
  Those deserve an explicit per-site decision, not a default.
- **Values are pasted wholesale.** A site upgrades by pasting its values
  document into the new chart version; a new write capability must not arrive
  enabled because of a paste.

For a deployment write the gate is not an authorization check. With writes on,
MLIS's RBAC still decides whether the forwarded token may create, update or
delete — writes-on plus a token MLIS refuses is still a 401/403. The two gates
are independent, the same shape as manual deletion's auth and verdict gates
([manual-delete-design.md §4](manual-delete-design.md#4-two-gates-not-one)).
For a packaged-model write there is no MLIS call to authorize it, so the
verified-subject requirement in §10.5 is the authorization instead.

## 8. Failure modes

| Condition | What the page shows | Why, and what to do |
|---|---|---|
| Deployment `Pending` for hours | status `Pending`, no endpoint | MLIS is waiting for GPU capacity. It can stay Pending for up to **72 hours** and then move to `Failed`. This is not a timeout of ours: `mlis.timeoutSeconds` (15 s) bounds one HTTP call, and the page reads MLIS's status on demand. Wait, or raise capacity with the platform team; re-creating does not create GPUs. |
| Delete refused | MLIS's detail text, passed through | A **knowledge base** uses the deployment. Detach it in MLIS first. The page does not force-delete and there is no override. |
| Multi-node deployment | — | `pipelineParallelSize > 1` spans nodes, so the deployment must be pinned (autoscaling `min = max = 1`) and a canary split is not supported: the model is one unit, there is nothing to split traffic across. |
| `reachable: false` in `/api/mlis/status` | red banner with `error` + `hint` | `mlis.apiUrl` does not resolve from the pod, TLS fails, or the token is refused. The `hint` names the value to change: `mlis.apiUrl` / `mlis.verifyTls` for a connection problem, the token fix for a 401. |
| 401 with the hint "sign in through the PCAI gateway, or configure mlis.tokenSecret" | error on the call | No token to forward (reached outside oauth2-proxy, or a direct call) and `tokenSource: caller`; or MLIS refused the token it was given. Reach the UI through the ingress, or configure `mlis.tokenSource: secret` (§6). |
| 403 naming `mlis.writes.enabled` | error on the action | Intended: writes are off (§7). |
| Priority picker shows only **Default** | note in the dialog quoting the Kubernetes 403 | The app's ServiceAccount cannot list PriorityClasses: the chart's read-only `scheduling.k8s.io/priorityclasses` rule is missing (`mlis.enabled` was false when RBAC was applied, or the rule was trimmed). Restore the ClusterRole rule or re-import the chart; a deploy still works with MLIS's default class. |
| MLIS's own 4xx, or a 502 | error with MLIS's status, or 502 for a 5xx/connection failure | MLIS refused the request (validation, delete-while-in-use, ...) or could not be reached. The body text is MLIS's own reason, truncated to 400 characters. |
| Packaged Models: delete refused with 409 `v16 is used by deployment '...'` | the delete dialog stays open with the server's detail | A deployment still references that version, and the guard runs before the MLIS call because MLIS's delete would revoke access for the service rather than refuse. Delete the deployment or repoint it to another version in the Deployments tab, then delete the version (§10.4). |
| Packaged Models: delete refused with 409 `cannot verify whether v16 is in use` | the delete dialog stays open with the server's detail | MLIS is unreachable, so the deployment association cannot be read and the guard fails closed rather than treating unknown as undeployed. This is the designed outcome, not a transient error to retry blindly: fix MLIS reachability (the banner names the value), refresh, and retry (§10.4). |
| Packaged Models: write returns 503 | error on the action | MLIS control is unconfigured (`mlis.enabled` / `mlis.apiUrl`), so the write guard refuses before touching the table. Fix the values; the read-only list still answers without MLIS. |
| Packaged Models: 403 `packaged-model edits require a verified SSO token` | error on the action | An IdP is configured and the caller's token could not be verified. An edit writes the AIOLI row directly, so this app — not MLIS — authorizes it (§10.5). Reach the UI through oauth2-proxy and sign in again. |
| Deployment created, then no pod and no GPUs used | nothing on this page (the row is not in MLIS's list), or a row whose failure text names the quota | The namespace's `project-quotas` ResourceQuota refused the predictor's pod (`exceeded quota: project-quotas, requested: requests.nvidia.com/gpu=4 … limited: 0`). The deployment row and its InferenceService exist; the pod does not, so nothing consumes GPUs. Raise the project's GPU quota. |
| Deploy refused with `the <namespace> project has 0 GPU(s) free …` | the dialog's error, before MLIS is called | The deploy preflight read the namespace ResourceQuota and compared it with the GPU count on the packaged model's catalog entry — the failure above, caught before the round trip. Raise the quota, or deploy into a project that has the GPUs. |
| Deploy refused with `assigning a resource to project '<name>' is not supported. Omit the project specification` | the dialog's error, after MLIS is called | The create body carried a `project`. PCAI 1.10's MLIS does not accept one — it files the deployment under the project of the `namespace` — so `build_create_payload` now drops a project that only restates the namespace and the dialog no longer derives it from the namespace. Clear the **Project** field (it is optional) and retry. |
| Created, but the table stays empty | status line: `MLIS created <name> but does not list it for this token` | MLIS answered 201, so the row exists, but `GET /deployments` for this token does not contain it: the token cannot see that project. Add the caller to the project, or configure `mlis.readTokenSecret` (§6). |
| Packaged Models: saving an edit reports no changes | status line says `skipped` | The merged configuration is identical to an existing version and the description did not change. Change a deployment-defining field (image, uri, arguments, environment, resources, project) to mint a version; a description-only edit is saved in place as `updated` (§10.2). |

A deployment's status is MLIS's string, not ours: the page renders what it is
given and keeps no local state machine, so a status this app has never seen
still displays instead of crashing.

## 9. Values

| Value | Env | Default | Why |
|---|---|---|---|
| `mlis.enabled` | `MLIS_ENABLED` | `true` | Master switch: renders both tabs and mounts `/api/mlis/*`. `false` leaves the app with no MLIS calls; the packaged-model list still reads the AIOLI table. |
| `mlis.apiUrl` | `MLIS_API_URL` | `http://aioli-master-service-hpe-mlis.mlis.svc.cluster.local:8080` | API base URL. The in-cluster plain-HTTP default follows the `oidc.jwksUrl` precedent: no corporate proxy, no platform-CA TLS gap. |
| `mlis.verifyTls` | `MLIS_VERIFY_TLS` | `true` | TLS verification; `false` only for an external endpoint behind a MITM proxy (same per-knob exception as `catalog.githubVerifyTls`). |
| `mlis.timeoutSeconds` | `MLIS_TIMEOUT_SECONDS` | `15` | One HTTP call, not a deployment (§8). |
| `mlis.writes.enabled` | `MLIS_WRITES_ENABLED` | `false` | The writes gate (§7). |
| `mlis.tokenSource` | `MLIS_TOKEN_SOURCE` | `caller` | `caller` or `secret` (§6). |
| `mlis.tokenSecret.name` | `MLIS_TOKEN_SECRET_NAME` | `""` | `secret` only; the chart never creates it. |
| `mlis.tokenSecret.namespace` | `MLIS_TOKEN_SECRET_NAMESPACE` | release namespace | Rendered by the template, like `manualDelete.auth.secret.namespace`. |
| `mlis.tokenSecret.key` | `MLIS_TOKEN_SECRET_KEY` | `AUTH_TOKEN` | The key inside that Secret. |
| `mlis.readTokenSecret.name` | `MLIS_READ_TOKEN_SECRET_NAME` | `""` | Optional read-only service identity (§6): GETs use it when set, writes never do. Empty = reads use the caller token. |
| `mlis.readTokenSecret.namespace` | `MLIS_READ_TOKEN_SECRET_NAMESPACE` | release namespace | Where that Secret lives. |
| `mlis.readTokenSecret.key` | `MLIS_READ_TOKEN_SECRET_KEY` | `AUTH_TOKEN` | The key inside it. |
| `endpointTokens.enabled` | `ENDPOINT_TOKENS_ENABLED` | `false` | Per-endpoint API tokens (§13). Off by default: it grants cluster-scoped authority to mint credentials and write authorization policy. |
| `endpointTokens.serviceAccountNamespace` | `ENDPOINT_TOKENS_SA_NAMESPACE` | `ui` | Where the per-token ServiceAccounts live. |
| `endpointTokens.policyNamespace` | `ENDPOINT_TOKENS_POLICY_NAMESPACE` | `ezuser-system` | Where the EzPolicy/EzPolicyBinding pair lives. |
| `endpointTokens.defaultDays` / `maxDays` | `ENDPOINT_TOKENS_DEFAULT_DAYS` / `_MAX_DAYS` | `30` / `365` | The lifetime the dialog offers and the ceiling it enforces. |
| `endpointTokens.admins` / `adminGroups` | `ENDPOINT_TOKENS_ADMINS` / `_ADMIN_GROUPS` | `[]` | Who may mint. Empty means nobody — the action is admin-only, like PCAI's own page. |
| `mlis.priorityClasses.create` | — | `true` | Render the chart's Model Manager-owned PriorityClasses. Helm cannot adopt an object it does not own, so a site that pre-created these names sets it false. |
| `mlis.priorityClasses.classes` | — | low 7000, high 10000 | `{name, value, description}` entries for the `model-manager-gpu-*` ladder. Names carry the app prefix so they never collide with MLIS's `mlis-gpu*` classes; each object is annotated `helm.sh/resource-policy: keep` so uninstall cannot delete a class a running deployment still references. |

The ClusterRole gains a read-only `scheduling.k8s.io/priorityclasses` rule when
`mlis.enabled` is true so the picker can show each class's value. A denial
degrades the picker to **Default** and says so in the dialog.

The classes are cluster-scoped and fixed: a class's `.value` is immutable once
created, the names are not release-scoped (a second Model Manager release on
the same cluster collides), and `helm.sh/resource-policy: keep` keeps them
after uninstall — delete them manually once no deployment references them.
Change a tier by deleting and recreating the class, or set `create: false` and
own the classes as an admin.

`catalog.mlisUrl` is unchanged and unrelated: it is the human-facing link to
the MLIS UI on the catalog page. `mlis.apiUrl` is the API.

The packaged-model tab adds no values of its own: it rides `mlis.enabled` and
`mlis.writes.enabled`, and reads and writes the AIOLI table with the existing
`aioli.*` connection. There is deliberately no per-model or per-project switch —
the two gates already decide whether this site may change anything in MLIS.

The canonical commented default is [helm/values.yaml](../helm/values.yaml); the
deployment-side contract (in-cluster vs external, TLS, token modes) is in
[DEPLOYMENT.md §2.1](DEPLOYMENT.md#21-the-mlis-block).

## 10. Packaged-model version management

The same feature family has a second tab: `/packaged-models` lists the
packaged models the deployments are built from, authors a new one, and edits or
deletes them. It is the fifth header tab, rendered under the same gate as
`/deployments` (`mlis.enabled` plus a configured API URL) and placed beside
it, before Manual Deletion. It is the only place this app changes a packaged
model after the catalog push, and it deliberately takes a different path per
operation.

### 10.1 The object model: a name is a version line

A packaged model is a row in AIOLI `packaged_models`: the serving recipe —
image, uri, registry, model format, arguments, environment, the six resource
columns, project. `name` alone is not unique; `(name, version)` is the
identity. One name is a version line (`qwen3.8-27b` v1 … v16), a deployment
pins exactly one of those versions, and the controller labels the
InferenceService it builds with the `<name>.v<version>` form
(`inference/packaged-model: qwen3.8-27b.v16`).

The version number is assigned, never authored: the catalog always stores
`version` 1 and `versioning.plan_push` decides the real one at write time — v1
for a name MLIS has never seen, `max(version)+1` when the name exists with a
different configuration, and a reported skip when the configuration is
identical. The tab reuses that function instead of defining a second rule, so
the catalog push and an edit here cannot disagree about what a version means.

### 10.2 Why an edit lands as version + 1 — and the one exception

An edit that changes the recipe is a new row, never an `UPDATE` of the one
being edited:

- **A deployment pins the version it was created from.** Mutating that row
  changes what the pin resolves to: the recipe under a running service would
  change without a rollout. A new version leaves v16 exactly as it was; moving
  a deployment to v17 is an explicit model change on the Deployments tab
  (canary or full cutover, §4).
- **MLIS's own UI tells the same story.** Its documentation describes editing a
  packaged model's URL as creating a new version, which then becomes selectable
  on the deployment page. The version line is MLIS's model for "the recipe
  changed", not an invention of this app.
- **The REST API cannot express it reliably.** `PUT /api/v1/models/{id}` only
  bumps the version when the URL changes, and `POST /api/v1/models` with an
  existing name is undocumented. The insert path the catalog push already uses
  (`db.AioliDB.push_batch` + `versioning.plan_push`) implements exactly
  "identical → skip, different → max+1", and
  [tests/test_push_versioning.py](../tests/test_push_versioning.py) already
  pins that rule.

The save is partial and merges before it compares: the server loads the row,
applies only the keys the dialog sent, and runs `plan_push` against every row
of that name. There are three outcomes:

| `status` | HTTP | Version | When |
|---|---|---|---|
| `pushed` | 201 | `max(version)+1` | a deployment-defining field changed |
| `updated` | 200 | unchanged | only the description changed — written **in place** on the same row |
| `skipped` | 200 | unchanged | genuinely nothing changed; no write |

The `updated` case exists because description is cosmetic and deliberately
outside the fingerprint: a typo fix must not mint a version, but it also must
not be silently dropped, so it is the one field written in place. Description
rides along in the new row when another change mints the version. The edit
also does **not** re-apply `catalog.defaultProject` to a row that already
carries a project: rewriting that column would change the fingerprint and
version an edit nobody made.

### 10.3 Which path serves which operation

| Operation | Path | Why |
|---|---|---|
| read | `SELECT * FROM packaged_models` on a read-only connection | The row is the object and carries every column the edit form needs. `GET /api/v1/models` returns only the UI's subset (id, name, version, image, project, description), so a form prefilled from it would drop resources, environment and arguments on save — a data-loss edit that would still land as a new version. |
| create (a new recipe) | the catalog push insert (`db.AioliDB.push_batch` + `versioning.plan_push`) | The same rule and the same path as the catalog push: a new name is v1, an existing name with a different recipe is `max(version)+1`, and an identical one is a reported skip. A create is the one packaged-model write that applies `catalog.defaultProject`, because the row names no project of its own. |
| edit (a new version) | the same insert (`db.AioliDB.push_batch` + `versioning.plan_push`), with the row carried forward | One versioning rule for both entry points, already implemented and tested; §10.2 is why a new version is the right shape at all. |
| update (cosmetic only) | `UPDATE packaged_models SET description = ...` on the same row | Description is not part of what gets deployed, so it is outside the fingerprint; writing it in place keeps a typo fix from either minting a version or being silently dropped (§10.2). |
| delete | `DELETE /api/v1/models/{id}` | MLIS performs its own cleanup/cascade for a packaged model, and it is the only party that knows what else points at the row. A direct `DELETE` on the table would leave that bookkeeping inconsistent. |

This is §5's asymmetry one level down. A packaged model is an input row that
nothing reconciles, so writing it is the registry's own input path; deleting
it is MLIS's object lifecycle, so it goes through MLIS's API. A deployment is
reconciled state and stays API-only in both directions.

### 10.4 The no-deployment delete guard

A version that a deployment references cannot be deleted. The route answers
409 with a detail naming the deployment:

```
v16 is used by deployment 'qwen3.8-27b' -- delete or repoint it first
```

The association is computed from MLIS's deployment list, joined on the
packaged-model **id** (the live API sends the id in the deployment's `model`
field) and falling back to the `<name>.v<version>` string the object model
also allows. Deleting the deployment, or repointing it to another version in
the Deployments tab's edit dialog, releases the version.

**Unknown is unsafe, never "undeployed".** When the deployment list cannot be
fetched because MLIS is unreachable or unconfigured, the association is `null`
(`association_known: false` on the list route), the row is not offered for
selection, and a delete is refused with 409
`cannot verify whether v16 is in use: the MLIS deployment list is unavailable`.
"We could not check" and "nothing uses it" are different answers, and only the
second one may authorize a delete — the same fail-closed rule as the
manual-deletion AIOLI cross-check
([manual-delete-design.md §12](manual-delete-design.md#12-fail-closed-matrix)).

The guard is ours because MLIS's delete is not a safety check: its
documentation describes deleting a packaged model as revoking access for the
services that use it. A delete that silently breaks a serving endpoint is the
failure this check exists to prevent, so the guard runs before the call and
names the deployment to repoint.

Bulk delete re-evaluates the guard per id at delete time, against a snapshot of
the table and the deployment list taken for that request — never from the
client's selection, which was made against a list that may already be stale and
authorizes something that cannot be undone. At most 100 ids per call; the
response carries per-id outcomes plus `deleted` / `blocked` / `errors` counts.

### 10.5 The tab and its HTTP surface

`GET /packaged-models` renders the page. It groups by model name: one row per
name, every version in a `<select>` (newest first, each marked when a
deployment uses it), a deployed badge, and the selected version's image and
resource summary; a search box filters on name, image and description. The edit
dialog covers description, image, uri, registry, model format, project,
arguments (one per line), environment (`KEY=VALUE` per line), request/limit
cpu, memory and gpu, gpu type and caching. Name and version are read-only: the
name is the identity and the version is what the save assigns. Delete is a
typed confirm; bulk delete offers a checkbox per version and "select all
undeployed", and versions whose association is unknown are not selectable.

**New packaged model** is the recipe dialog in reverse. It is a blank form — name,
image, uri, registry, project, model format, the six resource fields, GPU type,
arguments, environment, caching — which can be prefilled from a Model Catalog
entry, because the catalog is what authors the recipes in the first place. The
version is never typed: a live hint under the name states the rule before the
save ("already exists (v16) — a different recipe lands as v17, an identical one
is skipped"), and the response names the version the row actually landed on. The
name is validated as a Kubernetes label value and a `.v<N>` suffix is refused,
because MLIS builds `<name>.v<version>` from it and that suffix belongs to the
version. An empty project field is filled from `catalog.defaultProject` exactly
as the catalog push does — the one deliberate difference from an edit, which must
not re-apply it (§10.2).

| Route | Gate | Returns |
|---|---|---|
| `GET /packaged-models` | none — the page always renders (an unreachable MLIS is a banner, not a 404); the tab is hidden when `mlis.enabled` is off or unconfigured | The HTML page (the fifth header tab). |
| `GET /api/mlis/packaged-models` | none — DB-backed, so it answers even when MLIS is unreachable or unconfigured | `{api_url, association_known, models: [<item>]}`. Unreachable or unconfigured MLIS gives `association_known: false` and `deployed: null` on every item: the recipe list stays useful, and the UI never reads `null` as safe to delete. 401 when there is no token to forward or MLIS rejects it, 502 when the database read fails. |
| `POST /api/mlis/packaged-models` | writes (stricter guard) | 201 `{status: "pushed", name, version, detail}` when the recipe landed as a new row (v1 for a new name, `max(version)+1` when the name exists with a different recipe), 200 `{status: "skipped", name, version, detail}` when an identical recipe is already there and nothing was written; 400 for a body that is not a valid recipe (missing name or image, a name MLIS cannot label, an invalid project, a non-object body); 502 when the database write fails. |
| `PUT /api/mlis/packaged-models/{id}` | writes (stricter guard) | 201 `{status: "pushed", version, detail}`, 200 `{status: "updated", version, detail}` for a description-only save, 200 `{status: "skipped", ...}` when nothing changed; 404 for an unknown id, 400 when the merged row is not a valid config, 502 when the database write fails. |
| `DELETE /api/mlis/packaged-models/{id}` | writes (stricter guard) | 200 `{ok, id, version}`; 409 while a deployment references the version, or while the association cannot be verified because MLIS is unreachable — fail closed, not a retryable error; 502 when the database read fails. |
| `POST /api/mlis/packaged-models/bulk-delete` | writes (stricter guard) | `{results: [{id, ok, detail}], deleted, blocked, errors}`; body `{"ids": [...]}`, max 100 per call; 400 on an empty or oversized selection. Each id is re-checked; a per-id 409 counts as `blocked`, anything else as `errors`. |

`<item>` is the list row: `{id, name, version, description, image, uri,
registry, model_format, project, caching_enabled, arguments, environment,
resources: {request_cpu, request_memory, request_gpu, limit_cpu,
limit_memory, limit_gpu, gpu_type}, deployed, deployments, created_at,
updated_at}`. `deployed` is `true` / `false` / `null`, and `deployments`
names the deployments using that version.

The two timestamps are best-effort and both may be `null`. The AIOLI row is
written by the push path and MLIS never stamps it, so on a live deployment both
columns are usually absent — which is why the tab's **Last edited** value is
inherited from `GET /api/v1/models`: the models payload carries the same
"last modified" field the MLIS UI renders its own column from, and the list route
overlays it onto `updated_at` (matched by packaged-model id). The field name is
not in the documented object model, so the lookup accepts the plausible spellings
(`updatedAt`, `lastModified`, `createdAt`, `timestamp`, …) and an RFC3339 string
or an epoch number; a models-list failure degrades to the DB value, and the page
renders an em dash rather than inventing a date. The browser treats a
zone-less timestamp as UTC — Postgres writes UTC — so the relative label cannot
drift by the client offset.

**The write guard is deliberately stricter than the Deployments tab's.** A
deployment write is authorized by MLIS itself: the caller's token is forwarded
and MLIS decides. An edit here writes the AIOLI row directly, and MLIS never
sees that call, so this app is the only thing between a caller and the table —
which is why the guard, in order, is 503 unconfigured, 403 writes disabled,
401 when there is no token to forward, and 403 when an IdP is configured and
the caller's token does not verify (the same posture as the admin-deletion
gate, §6). A token MLIS itself rejects on a delete comes back as its own 401,
passed through. No new values: the tab rides `mlis.enabled` and
`mlis.writes.enabled` (§9).

## 11. Phases and what is not here

- **Phase 1 — read-only (this release).** `mlis.enabled` on, writes off. The
  page shows the status banner and the deployment list; it proves URL, TLS,
  token and RBAC visibility without a write path.
- **Phase 2 — writes, per site.** Flip `mlis.writes.enabled` once the read-only
  list matches MLIS's own UI. Operationally, pause/resume and scale are the
  safe first writes; a priority change rolls the pod and may preempt lower-priority
  workloads, so try it on a scratch deployment; canary next; delete last, because
  it is the only irreversible action and the one other people notice.
- **The packaged-model tab (this release, same switch).** With writes off it
  lists every version and its deployment association; with
  `mlis.writes.enabled` on, create, edit and delete join the same per-site
  decision. Its safe order is the reverse of the deployment tab's: a create
  adds a recipe nothing serves and an edit only appends a version, so those
  can go first; a delete removes a recipe that cannot be recovered, so it goes
  last and only after the version list has been compared with MLIS's own
  Packaged Models page.
- **Roadmap, explicitly not in this release:** GPU preflight before create,
  drift detection between the catalog and MLIS, and drift/GC integration. GC's
  protection signal remains the `packaged_models` row, exactly as today;
  nothing in this feature changes GC or manual deletion.

## 12. Tests and verification

- [tests/test_helm_render.py](../tests/test_helm_render.py) pins the chart
  render, including the `model-manager-gpu-*` PriorityClasses (names, 7000 /
  10000, preemption policy, `helm.sh/resource-policy: keep`), their `create`
  and `mlis.enabled` gates, `--set-json` class overrides, and the read-only
  `scheduling.k8s.io/priorityclasses` RBAC rule.
- [tests/test_mlis_api.py](../tests/test_mlis_api.py) pins the pure layer: URL
  resolution (including an unsubstituted `${...}` placeholder), payload
  building for create and update, normalization tolerance, the error mapping
  (401/403 to unauthorized, 5xx to a typed error carrying MLIS's text, connect
  errors to a hint naming the values), the writes gate, and the bearer header.
  Priority class coverage: create omits a blank `priority_class_name`, update
  sends `""` to clear it and echoes `priorityClassName`/`nodeSelectors`, and
  normalization exposes `priority_class_name`.
  It runs the client against `httpx.MockTransport`; no cluster.
- [tests/test_mlis_deploy_wiring.py](../tests/test_mlis_deploy_wiring.py) pins
  the routes: `/api/mlis/status` in the ok/unreachable/disabled shapes, the list
  plus the catalog join, POST/PUT/DELETE happy paths, 403 with writes off, 401
  with no token, 503 when unconfigured, and the `/deployments` page rendering
  its tab and banner; priority adds `/api/mlis/priority-classes` (sorted list,
  Kubernetes 403 detail passed through), `priorityClassName` captured on
  create/update, and the deploy + row Priority dialog hooks.
- [tests/test_packaged_models.py](../tests/test_packaged_models.py) pins the
  packaged-model routes: the list shape, the deployment association (id match,
  the `name.vN` fallback, unknown when the deployment list fails), the create
  path (v1 for a new name, `max(version)+1` for an existing one, a reported
  skip for an identical recipe, the name/image/project validation before any
  database call, `catalog.defaultProject` left applied), the edit outcomes (a
  pushed `latest+1` with the merged config, a skipped no-change save, 404/400),
  the delete guard (409 with no MLIS call, 409 when the association is unknown,
  the happy-path `DELETE /api/v1/models/{id}`), the bulk per-id results and
  counts, the gates on the write routes, and the page's nav tab and script
  hooks.
- On the cluster, with writes off: open `/deployments` and confirm the list
  matches MLIS's own UI, then `GET /api/mlis/status` must report
  `reachable: true` and a `deployment_count` equal to MLIS's. Then open
  `/packaged-models` and compare the version list and its deployed badges with
  MLIS's own Packaged Models page and deployment list. Only then enable writes
  on that site: try pause/resume on a scratch deployment before a canary or a
  delete, and an edit of a scratch model name before deleting a version
  nothing uses.

## 13. Per-endpoint API tokens

**Off by default** (`endpointTokens.enabled`), admin-only, and a bigger privilege
step than anything else here: it mints credentials and writes authorization
policy. The ClusterRole gains exactly four rules for it and nothing more.

PCAI's Model Endpoints page offers *Generate API Token* per model. The value it
hands out is not an opaque key — it is a **Kubernetes ServiceAccount token** for
a dedicated ServiceAccount, authorized against exactly one predictor Service.
Four objects, in this order:

| Object | Where | Shape |
|---|---|---|
| ServiceAccount | `endpointTokens.serviceAccountNamespace` (default `ui`) | `isvc-ep-<epoch-ms>`; labels `api.token/resourceName=<deployment>-predictor-<namespace>`, `endpoint.token.expirytimestamp=<epoch ms>`, `ezpolicy.ezconfig.hpe.ezaf.com/<policy>: ""`, `hpe-ezua/workload-authz: "true"` |
| token | — | `POST .../serviceaccounts/<sa>/token` with `expirationSeconds`; a JWT with `iss=https://kubernetes.default.svc.cluster.local` and the SA as `sub` |
| EzPolicy | `endpointTokens.policyNamespace` (default `ezuser-system`) | `sa-<sa>`; allow `READ`,`WRITE` on `ezrn::solution-accelerator:<deployment>-predictor-<namespace>:/` |
| EzPolicyBinding | same | `<policy>-sa-<sa-ns>-<sa>`; `policyRef` → the policy, subject → the SA |

`ezai-authz` validates the token (it receives `Authorization` plus `x-sa-name` /
`x-sa-ezrn`) and asks OPA, which is fed by `ez-policy-server` from those two
objects. Revocation is the mirror image and **must** delete all three: binding →
policy → ServiceAccount. Deleting only the ServiceAccount leaves an authorization
object in force; deleting only the policy leaves a dangling binding. A failed
mint rolls back, so a half-made token never survives.

Two operational facts this encodes:

- **The platform leaks one ServiceAccount per token it ever issued** — hundreds
  on a long-lived unit, nothing prunes them — so the feature ships a prune.
  Expired tokens are listed by default and deleted only when asked.
- **The token cannot be read back.** The ServiceAccount is the record; the token
  is minted once, returned once, never logged and never stored. Losing it means
  minting another and revoking the old one.

Surface: `GET /api/endpoint-tokens/config` (gate and bounds; no auth, no
secrets), `GET /api/endpoint-tokens?deployment_id=…`, `POST
/api/endpoint-tokens` (`{deployment_id, days}`), `DELETE
/api/endpoint-tokens/{service_account}`, `POST /api/endpoint-tokens/prune`
(`{dry_run}`, dry by default). The target is resolved from MLIS by deployment
id, so a caller cannot name an arbitrary predictor Service, and the admin check
runs before any Kubernetes call — a non-admin never causes a ServiceAccount to
exist.

**Tests:** `tests/test_endpoint_tokens.py` pins the object shapes, the mint
order, the rollback, the three-delete revoke order and the prune selection;
`tests/test_mlis_deploy_wiring.py` pins the HTTP contract, including that the
minted token never appears in a log line.
