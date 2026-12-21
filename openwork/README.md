# OpenWork Web — Multi-User on HPE Private Cloud AI (P1 scaffold)

Multi-user [OpenWork](https://github.com/different-ai/openwork) deployment on **HPE Private Cloud AI**,
ported from the sibling `opencode-web-helm` chart. Each user gets their own PVC-backed workspace;
a shared workspace enables team collaboration.

> **Status: P1 + P2 + P3 template strip done.** Chart lints/renders clean; unit image bakes
> openwork-server + the pinned OpenCode engine (D1/D4/D5); router and preview supervisor
> fully stripped of OpenChamber machinery and rewired to `openwork-server web` on 127.0.0.1:8787
> (rendered router/preview JS passes `node --check`). Remaining before deploy: S1/S2 spikes
> (loopback/Origin behavior + headless UI flows) and config-surface wiring (P5).

## Credentials (pre-created Secret)

The chart does **not** store credentials in `values.yaml`. It reads them from a
Secret you create in the release namespace and name via `existingAuthSecret`
(default `openwork-web-helm-credentials`). Create it **before**
`helm install`/`helm upgrade`:

```sh
kubectl -n <namespace> create secret generic openwork-web-helm-credentials \
  --from-literal=SESSION_SECRET="$(openssl rand -hex 32)" \
  --from-literal=OPENCODE_SERVER_USERNAME='opencode' \
  --from-literal=OPENCODE_SERVER_PASSWORD='<token>' \
  --from-literal=ADMIN_USERNAME='admin-user' \
  --from-literal=ADMIN_PASSWORD='<password>'
```

All five keys are required:

| Key | Used for |
|---|---|
| `SESSION_SECRET` | Signs the `oc_sess` login cookie and the `oc_admin` console cookie |
| `OPENCODE_SERVER_USERNAME` / `OPENCODE_SERVER_PASSWORD` | OpenWork's bearer/bootstrap token — the preview proxy forwards the browser's `Authorization` header, so this is the token the UI presents, not a Basic credential |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | Admin console login |

For platform (SSO) units the router mirrors only the `OPENCODE_SERVER_*` keys
into the unit's project namespace — never `SESSION_SECRET`. The Secret is not
managed by Helm: it survives `helm upgrade` and `helm uninstall`. Leaving
`existingAuthSecret` empty falls back to a chart-managed Secret built from
`sessionSecret`/`auth`/`admin` — all five must then be non-empty or the render
fails.

**Rotating a value needs a router restart**, because the router reads these as
env at container start — a patched Secret alone changes nothing:

```sh
kubectl -n <namespace> rollout restart deploy/<release>
```

Rotating `SESSION_SECRET` additionally requires bumping `RUNTIME_REV`: each
unit's auth sidecar carries a literal `SESSION_KEY` derived from it, and only a
re-stamp refreshes that.

**Upgrading from a release that rendered its own Secret (<= 0.1.28):** Helm
deletes `<release>-auth` during the upgrade. Copy the values out first and reuse
the same `SESSION_SECRET`, or every logged-in user is signed out:

```sh
kubectl -n <namespace> get secret <release>-auth -o jsonpath='{.data}' > /tmp/auth.json
```

Note on the image: the unit init **fails fast** if the baked OpenCode engine
version differs from the pinned `opencode.version` (`FATAL: baked opencode engine
… != pinned …`). Bumping `opencode.version` therefore requires rebuilding and
pushing the user image; there is no runtime install fallback in this chart.

## Requirements / build spec

The full DS×GLM cross-validated build spec lives in [`REQUIREMENTS.md`](REQUIREMENTS.md):
- D1: `openwork-server web` single-origin runtime on 127.0.0.1:8787 behind the nginx sidecar (:8082)
- D2: loopback-only server bind; nginx is the sole non-loopback listener
- D3: router cookie gate is the auth boundary; OpenWork bearer tokens as defence-in-depth
- D4: zero `ee/` (OpenWork Den) code — apps/ + packages/ are MIT
- S1/S2 spikes are hard gates before template work continues

## Security hardening (chart 0.1.91)

**0.1.92 — self-service personal-workspace expansion (router + RBAC + Data
Manager, `RUNTIME_REV` 82 → 83).** Adds the increase-only
`POST /data-manager/api/storage/expand` endpoint (documented under *Personal
storage expansion* in the Data Manager section), grants `patch` on
`persistentvolumeclaims` to the router's release Role and platform ClusterRole
(no other verb changes; platform PVCs are never targeted), and bumps
`RUNTIME_REV` so every existing unit re-stamps onto the new Data Manager
`data_manager.html`/`data_manager.mjs` (subPath mounts) and the
`DATA_MANAGER_MAX_WORKSPACE_GI` env. The existing hardening invariants —
non-root units, no SA token in units, per-unit NetworkPolicies, fail-closed
registry/platform resolution, loopback binds and self-registration disabled —
are unchanged.

The chart follows the same security model as the sibling `opencode-2` 0.2.1
chart, adapted to OpenWork. The detailed pre-fix audit (P0–P3 findings, live
evidence and the residual risks that remain) is in
`.scratch/harden-v1/audit-openwork.md` at the repository root.

**0.1.91 — fail-closed registry + duplicate/orphan auto-heal (router-only,
`RUNTIME_REV` stays 82).** The registry read that feeds `isSsoUser` can no
longer fail open: a registry read/API error or a corrupt registry payload
surfaces as a 5xx and leaves the existing environment untouched (only a
missing secret still means `{}`). Treating that error as `isSsoUser=false`
was what let an SSO user fall back to the classic path and create a duplicate
`openwork-user-*` Deployment for a project that already had a platform unit.
The startup sweep now also cleans orphaned classic leftovers (release-namespace
Service, NetworkPolicy, Lease and anchor ConfigMap) when a slug has a platform
unit but no classic Deployment, and on-resolve for an SSO user with BOTH a
classic and a platform Deployment it retires classic compute/service/NP/lease
and routes to the platform. PVCs are never auto-deleted; leftover claims are
logged for manual purge.

- **No Docker-in-Docker.** The privileged `docker:28-dind` sidecar and the
  per-user privileged `openwork-dind-*` broker Deployments/Services/
  NetworkPolicies are removed, together with `DOCKER_HOST`, the `docker-data`
  volume, the `docker.*` values block and Docker CLI/buildx from the unit image.
  The router runs a one-shot startup sweep (`sweepLegacyDind`) that deletes
  legacy brokers in the release namespace, strips DinD fields from existing
  unit Deployments, and heals duplicate classic/platform units (platform wins):
  when a slug has a platform unit and no classic Deployment it removes the
  orphaned release-namespace Service/NetworkPolicy/Lease/anchor ConfigMap, and
  when both Deployments exist it retires the classic compute/service/NP/lease.
  It never deletes PVCs; leftover user claims are logged instead.
- **Unit pod.** `automountServiceAccountToken: false` + `serviceAccountName:
  default`; pod `seccompProfile: RuntimeDefault`; main/auth/nginx containers
  run as the non-root runtime UID (platform project identity for SSO units,
  1000:1000 for classic units) with `readOnlyRootFilesystem: true`, all
  capabilities dropped, and `allowPrivilegeEscalation: false`. No
  `SYS_PTRACE`. The root init container gets only
  `CHOWN,DAC_OVERRIDE,FOWNER,SETUID,SETGID`, a read-only rootfs and no
  privilege escalation; it does not run apt/useradd. Writable paths are
  emptyDirs under `/workspace`, `/tmp` and the nginx cache/log/tmp dirs.
  The service launcher is written as the runtime UID and fails loudly if a
  baked tool is missing.
- **Per-unit NetworkPolicy** (generated by the router, created *before* the
  Deployment and fail-closed when `networkPolicy.enabled`): ingress only from
  the release-namespace router pod on `:8082`; egress only to
  `networkPolicy.allowedCidrs` (kube-dns, model gateway, MCP backends,
  corporate proxy) plus post-DNAT `egressServices` (the same backends by
  namespace/port; Calico enforces post-DNAT). Direct public egress is blocked
  (`allowPublicEgress: false`). The model-endpoint exception
  (`project-user-andrew-bydlon:80`) is documented in `values.yaml`.
- **Router NetworkPolicy** (`templates/networkpolicy.yaml`): ingress only from
  `istio-system` + `podSelector istio=ingressgateway` on `:8080`; egress
  `10.96.0.0/12`, `10.224.0.0/16` and the kube-apiserver endpoints
  `172.28.1.61-63/32`. Controlled by `networkPolicy.router.enabled`.
- **Router pod.** Runs as UID/GID 1000 with read-only rootfs, all caps dropped,
  `seccompProfile: RuntimeDefault` and a `/tmp` emptyDir. It still carries its
  ServiceAccount token (it talks to the Kubernetes API on the units' behalf).
- **Auth / platform.** Self-registration (`POST /__oc_register`) is disabled
  (403); accounts are created only by an admin or via SSO. Platform namespace
  adoption is gated to SSO identities (`platformEnabled && isSsoUser`), and
  platform-context resolution fails closed on API/RBAC errors (only a 404 PVC
  response means "claim absent"). The registry read that determines
  `isSsoUser` fails closed too: a read/API error (any non-5xx API status is
  promoted to 503) or a corrupt/malformed registry payload throws a 5xx instead
  of degrading to an empty registry. Local non-SSO users stay classic. SSO
  users keep a sticky classic unit only while no platform unit exists; when a
  classic Deployment and a platform Deployment both exist for the same SSO
  slug, the request retires classic compute/service/NP/lease (PVCs kept) and
  routes to the platform unit. Login/admin endpoints answer 5xx instead of
  crashing when the registry is unreadable.
- **Loopback binds / Service trim.** The unit Service exposes only the in-pod
  nginx auth gate (`:8082`). `data_manager.mjs`, `terminal_manager.js`,
  `ttyd`, the OpenWork server and the auth validator bind `127.0.0.1`; nginx
  is the only non-loopback listener.
- **Secrets.** Credentials live only in the operator-managed
  `existingAuthSecret`; no credentials are committed in values/comments.
  Platform units get only the filtered `OPENCODE_SERVER_USERNAME/PASSWORD`
  mirror — never `SESSION_SECRET`. The OpenWork bearer/bootstrap token is
  defence-in-depth behind the router cookie gate; the router injects it on
  proxied hops. Rotating `OPENCODE_SERVER_PASSWORD` requires a router restart
  and unit re-stamp; rotating `SESSION_SECRET` also requires bumping
  `RUNTIME_REV`.
- **Build retired inside the pod.** The unit image contains no Docker daemon,
  CLI or buildx; rebuild with `scripts/build-user-image.sh` on a build host:

      scripts/build-user-image.sh --values values-g2.yaml --rev 4 --push

  The script reads the versions/apt list from the values file and emits
  `ghcr.io/ai-solution-eng/openwork-server:<serverVersion>-<opencodeVersion>-r<rev>`.
- **Egress proxy.** `NODE_USE_ENV_PROXY=1` makes Node fetch/webfetch honor
  `HTTP(S)_PROXY` under the proxy-only egress policy; the corporate proxy IPs
  are allowlisted and the CA bundle is built by the `certificatesPolicy` init.
- **Tests.** `scripts/test-security-hardening.sh` renders the chart and asserts
  the invariants above; `scripts/test-user-manifest.mjs` loads the rendered
  router JS and checks the generated unit Deployment/Service/NetworkPolicy,
  init/startup scripts and loopback binds; `scripts/test-fail-closed.mjs`
  mocks `k8sRequest` and exercises registry API/corrupt errors (5xx, no
  classic unit), missing-secret local users, SSO platform adoption, sticky
  classic, platform-context fail-closed, on-resolve classic+platform dedup,
  startup orphan cleanup and the no-PVC-deletion guarantee. Run all three
  before any release.

## Layout

```
templates/        17 templates (openwork-* + the router NetworkPolicy)
docker/user/      baked unit image (openwork-server + pinned OpenCode engine; no Docker tooling)
scripts/          build/test/push/cleanup scripts + security regression tests
values.yaml       reference defaults + openwork.* pins + networkPolicy block
values-g2.yaml    g2 site values (image tag, RUNTIME_REV, networkPolicy allowlist)
```

## Pushing config to user envs

`scripts/show-current-config.sh` prints the latest config as rendered from `values.yaml`
(read from the `<release>-project-config` ConfigMap, read-only, no pod needed).

`scripts/push_openwork_json_config.sh` **stages** an `opencode.json` into user envs
(`~/.config/opencode/` under the openwork home — the filename is unchanged from the
opencode chart). The push lands as `opencode-update.json` beside the live
`opencode.json`, which is never written: opencode resolves its config from a fixed
candidate list (`opencode.jsonc`/`opencode.json`/`config.json`, not a glob) and the
supervisor watches an explicit file list, so the sibling is inert — nothing reloads
until you promote it (the script prints the exact per-unit command). `--user` scopes a
push to specific users; `TARGET_NAME=opencode.json` restores the old overwrite behaviour.

## Machine gates passed (P1)

- `helm lint` — clean
- `helm template` — 25 docs render (incl. the router NetworkPolicy); zero stale `opencode-*` identifiers
- `scripts/test-security-hardening.sh` + `scripts/test-user-manifest.mjs` + `scripts/test-fail-closed.mjs` + `scripts/test-storage-expand.mjs` — security + storage-expand regression gates (0.1.92)
- VirtualService host: `openwork.${DOMAIN_NAME}`

## Data Manager

Every unit serves a web file manager at `https://openwork.{DOMAIN_NAME}/data-manager` (the legacy
`/data_manager` spelling is aliased in-app), with **Personal**, **Shared** and **Config** roots — plus
**Platform Shared** (`/mnt/shared`) and **Platform Workspace** (`/mnt/user`) on SSO units with
`platformIntegration.enabled`.

Uploads: **Upload** (files **and** compressed archives — .zip, .tar, .tar.gz, .tar.xz, .tar.zst, unpacked
server-side unless *Extract archives* is unticked), **Upload folder** (`webkitdirectory`) and drag & drop of
files *or* folders (empty folders preserved via the entries API).
Per-file streamed requests with progress, cancel and retry; the pre-flight dialog sets the conflict
policy (keep both / skip / overwrite), the permission policy (644/664/755/775) and hidden/temporary-entry
skipping (`.git`, `.venv` — on by default). Per-file ceiling `dataManager.clientMaxBodySize`
(default `2g`); `dataManager.maxUploadMb` (default `2048`) is the server-side guard.

**Personal storage expansion (0.1.92).** The **Storage** panel renders a compact expand row on the
**Personal** card only: a GiB number input (default `min(maxGi, currentGi + 5)`), an **Expand**
button and a `Current N GiB · increase only; up to X GiB; resize may take a few seconds` hint.
The Data Manager runs inside the hardened unit (no ServiceAccount token, no Kubernetes API access),
so it POSTs same-origin to the root-relative `/data-manager/api/storage/expand`; the router
intercepts that exact path before proxying and performs the resize on the signed-in user's behalf.
The router authenticates the `oc_sess` cookie, resolves the user's own environment and Deployment,
reads the claim from that Deployment's `personal-workspace` volume (fallback
`names.workspaceClaim`), and patches only that PVC's `spec.resources.requests.storage` to
`<N>Gi`. The body carries one integer (`sizeGi`); every other key (claim, namespace, user, slug)
is ignored, so a user can never target another user's claim. It is **increase-only** (a size at or
below the current request is `400 {"error":"storage can only be increased"}`) and capped at
`storage.maxWorkspaceGi` (default **50** GiB; over-cap is
`400 {"error":"sizeGi exceeds the maximum of 50 GiB"}`). Success is
`200 {"ok":true,"previousGi":5,"sizeGi":12,"maxGi":50,"claim":"…","namespace":"…"}` and logs
`[storage] <slug>: expanded <ns>/<claim> <old> -> <N>Gi`. Upstream failures are sanitized: a
`422` from the API (typically the StorageClass does not allow expansion) answers
`422 {"error":"the storage class rejected the resize (it may not support volume expansion)"}`;
anything else (403/5xx) answers `502 {"error":"storage expansion failed; try again later"}`; raw
upstream text stays in the router log. The UI disables the controls while in-flight, toasts the
result, and refreshes with `/api/storage?refresh=1` (which bypasses the 2s statfs cache) at ~4s
and again at ~10s. `storage.maxWorkspaceGi` is embedded in the router and passed to the unit as
`DATA_MANAGER_MAX_WORKSPACE_GI`; the Data Manager falls back to 50 when absent. RBAC: the router's
release-namespace Role and platform ClusterRole both gain `patch` on `persistentvolumeclaims`
(nothing else changes). Two defense-in-depth rails: the expand POST body is capped at **1 KiB**
(`413 {"error":"request body too large"}`), and the resolved claim is refused with
`403 {"error":"storage expansion is not permitted for this workspace"}` when it is one of the
shared/platform claims (`openwork-web-helm-shared-pvc`, `openwork-web-helm-shared-xns-pvc`,
`kubeflow-shared-pvc`, `user-pvc`) — a misconfigured Deployment can never make the router resize
shared or platform storage.

**StorageClass caveat.** The PVC's StorageClass must set `allowVolumeExpansion: true`. Verify the
chart's default `gl4f-filesystem` live
(`kubectl get sc gl4f-filesystem -o jsonpath='{.allowVolumeExpansion}'`); when expansion is
disabled the API rejects the PATCH with 422 and the UI shows the sanitized "storage class rejected
the resize" message. Expansion is one-way: rolling the chart back never shrinks an already-expanded
PVC.

**Previews (0.1.27).** Double-clicking a file previews it in the dialog: images, PDF (native viewer),
audio and video render inline, and **markdown and HTML now render too** — every other extension still
opens as text in Monaco. `.md` is rendered server-side by `/api/preview` inside `data_manager.mjs`:
escape-first, zero dependencies, **no raw-HTML passthrough** (a `<script>` written in a `.md` file is
displayed as text, never executed), with GFM tables, task lists, nested lists, fenced code and relative
links/images resolved against the file's own folder. As of 0.1.31 those links resolve to working
endpoints instead of staying relative to `/data-manager/api/`: a `#fragment` stays a real fragment
(it used to be folded into the path, so `ONE-PAGER.md#top` 404'd), a `.md`/`.html` target opens the
preview, any other file (PDF, zip, dataset) opens through the byte endpoint inline-or-download, and
a folder link opens the Data Manager at that folder via the new `?path=<dir>` deep link; a path the
workspace clamp refuses now answers with the reason (the resolved path, and that a symlink or bind
mount leaves the workspace) instead of a bare *Forbidden path*. `.html` is served **verbatim**, so
an exported report keeps its own markup, but under `Content-Security-Policy: sandbox` — opaque origin,
scripts cannot run, nothing remote may load — inside an iframe that also carries `sandbox=""`. Both are
read-only previews; a **Source / Rendered** toggle in the dialog switches back to Monaco so `.md` and
`.html` stay editable. Nothing on this path can execute file content in the data-manager origin:
markdown is escaped before parsing, HTML is isolated twice over. In-flight copy stages
(`.dm-stage-*`) are filtered out of the listing, so a copy in progress never appears as a file you
can rename or delete.

**Type-to-navigate (0.1.38).** A **Path** bar under the toolbar takes a path you already know
instead of six clicks down the tree: absolute (`/mnt/shared/califra-dsh`), relative to the folder
you are in (`califra-dsh`, `../personal/x`), or `~` / `~/sub` for the current root. Enter or **Go**
navigates, **Cmd/Ctrl+L** jumps into the bar from anywhere, **Esc** puts the old path back. `//`,
`./` and `../` are normalised the way a shell would, and typing a path in a different root switches
the root selector too. A refused path (outside the workspace, a file, a typo) leaves you where you
were, marks the field red and explains itself in a toast.

**Editor keyboard (0.1.37).** **Esc** closes the open file, **Cmd/Ctrl+S** saves it and
**Cmd/Ctrl+W** closes it (⌘ on macOS, Ctrl on Linux/Windows). A modified buffer is never dropped
silently: closing asks **Save / Don't Save / Cancel**, an `unsaved` pill in the dialog header marks
the buffer, and the same prompt guards the other paths that would throw it away — opening another
file, flipping a `.md`/`.html` back to *Rendered*, and *Rename*. Two browser limits are handled
rather than hidden: **Cmd/Ctrl+W** is reserved by Chrome and Firefox (they close the tab before the
page sees the key), so a `beforeunload` guard raises the browser's own "leave site?" prompt while
the buffer is modified; and **Esc** pressed inside a rendered `.md`/`.html` preview is consumed by
that sandboxed frame, so it does not close the dialog (Esc anywhere else in the dialog does). Esc
also still dismisses Monaco's completion popup first.

The server (`data_manager.mjs`, port 7682, zero dependencies) clamps every operation to the
navigable roots, writes through a temp file + `rename()`, and refuses to follow symlinks out of a
root.

**Copy / move / duplicate (0.1.31).** Tick rows to raise the selection bar (*Copy*, *Move*, *Duplicate*
beside *Download* / *Delete*); *Copy* and *Move* fill an in-page clipboard and the toolbar's
**Paste (N)** button (disabled while the clipboard is empty or the current root is read-only)
opens a confirm dialog naming the destination directory, the item count and the conflict policy
(*Overwrite* / *Keep both* / *Skip*), then POSTs `/api/copy` or `/api/move`. A paste consumes the
clipboard — for a *copy* as well as a *move* — so the toolbar's **Paste (N)** button greys out once
the items are pasted and the same selection can only be pasted again after a fresh *Copy* / *Move*
(a deliberate re-selection, so a stale clipboard can never paste something the user has forgotten
about). A paste whose request never reached the server keeps the clipboard so it can be retried.
*Duplicate* acts on the selection immediately, with no dialog. Right-clicking a row opens a context
menu (*Open/Edit*, *Download*, *Rename*, *Duplicate*, *Copy*, *Move*, *Delete*) — the old
right-click-equals-rename behaviour is gone — and **Ctrl/Cmd+C** / **X** / **V** work while the
selection is collapsed and focus is not in an input, textarea, contenteditable or Monaco.

The server side is three JSON endpoints: `POST /api/copy` and `POST /api/move`
(`{paths: [...], dest, onConflict}`) and `POST /api/duplicate` (`{paths: [...]}`). A processed
request answers `200` even when individual items fail — `{ok: true, results: [{path, target?,
renamed?, skipped?, noop?, error?}]}` — so one bad path never aborts the batch; a request that
cannot be honoured at all (empty or non-string `paths`, a `dest` that does not exist or is not a
directory, a forbidden destination) is refused up front with `4xx` and `{error}`, before anything
is written. `POST /api/delete` now refuses a navigable root outright
(`Cannot delete a workspace root`) — a pre-existing hole this release closes.

Both ends resolve through the same `resolveSafe()` clamp, so source and destination must each
land inside a navigable root — a source that *is* a root is refused per item. Refused per item:
a missing source; a destination inside the source directory or equal to it (*cannot copy a folder
into itself*); a destination on a read-only platform volume (`platformIntegration.readOnly`); a
move whose source sits on such a volume; a socket/fifo/device source. `onConflict` defaults to
**keep both** — the first free `name (N).ext` — so nothing is overwritten unless *Overwrite* was
chosen; `skip` leaves an existing target untouched (`skipped: true`). Outside an overwrite a file
is published with `link()` + `unlink()`, not `rename()`: `link()` is atomic and fails `EEXIST`,
so *keep both* can never silently replace a file that appeared while the copy was running — that
item fails with *An item with that name appeared while copying — nothing was overwritten*
instead. An overwrite moves the old entry aside and renames the staged copy into its place,
renaming the old back if that swap fails, so a failed overwrite never destroys what was there.

Symlinks are never dereferenced: a link inside a copied tree is recreated as a link, while a
link named directly as the source is resolved first (`resolveSafe()` realpaths its input), so
the copy is the target's content under the target's name — and a link that leaves the workspace
is refused outright (`Forbidden`). Copies keep file mode and mtime and work for files and whole
trees; a transfer stops at 20,000 entries (the archive extractor's ceiling) or when the browser
goes away mid-copy, both reported per item. A move is `rename()` first with a copy + delete
fallback on `EXDEV`, so cross-volume moves work; moving an item into its own parent directory is
a no-op success (`noop: true`), and an open editor follows the file. *Duplicate* creates a
sibling — `report.txt` → `report (copy).txt` → `report (copy 2).txt`, a folder `proj` →
`proj (copy)` — and never overwrites. The listing and the storage panel reload afterwards, and a
toast summarises the batch (N copied/moved/duplicated, M skipped, K renamed, plus the first
error). This release also bumps `RUNTIME_REV` to 28, so existing units re-stamp onto the new
`data_manager.mjs` / `data_manager.html` on the next reconcile — no user action needed.

## Workspaces

Every unit exposes exactly two workspaces, declared chart-wide in `openworkConfig.serverJson`
(rendered into `<release>-project-config` → `openwork-server.json`, copied onto the unit's state PVC
on first boot):

| Workspace | Path | Backing |
|---|---|---|
| **personal** | `/workspace/personal` | the user's own workspace PVC |
| **shared** | `/workspace/shared` | the release-wide shared PVC |

SSO/platform units (`platformIntegration.enabled`) additionally get **platform-shared**
(`/mnt/shared`, `kubeflow-shared-pvc`) and **platform-user** (`/mnt/user`, `user-pvc`). Those two are
not in `server.json` — that file is chart-wide and shared by classic and platform units — so
`opencode_supervisor.mjs` (`templates/configmap-preview.yaml`) merges them into the unit's own copy at
start when `OPENCODE_PLATFORM_ROOTS === 'mounted'`: chart workspaces first (so picker order follows
`values.yaml`), then the platform pair, deduplicated by path. The same idempotent merge converges a
pre-upgrade unit whose state PVC still carries an older `server.json` (init only seeds that file when
missing), so existing units pick up both chart workspaces on their next restart without losing
workspaces a user added.

Precedence inside openwork-server: `--workspace` CLI > `OPENWORK_WORKSPACES` env > `workspaces` in the
`--config` file. Its `web` command auto-pushes `process.cwd()` as the only workspace when the CLI list
is empty **and** `OPENWORK_WORKSPACES` is unset — which would expose `/workspace` (the parent of
`personal/` and `shared/`) and lose the per-workspace names. Both the supervisor (when `server.json`
declares workspaces; otherwise it falls back to `--workspace /workspace/personal`) and
`docker/user/entrypoint.sh` suppress that fallback by exporting a whitespace-only `OPENWORK_WORKSPACES`
(`parseList()` returns `[]`, but the variable is defined), keeping `server.json` authoritative.
