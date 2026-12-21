# OpenCode 2 Web — Multi-User version on HPE Private Cloud AI

Deploy and manage multiple isolated [OpenCode 2](https://opencode.ai) coding-agent environments on **HPE Private Cloud AI**. Each user gets their own PVC-backed workspace, and a shared workspace enables team collaboration. The chart runs OpenCode 2's **built-in web UI** (the same `opencode serve` process that serves the v2 API) per user — no OpenChamber or other frontend is installed.

---

## Access & Authentication

The app entry point is `https://opencode-2.{DOMAIN_NAME}` (protected by platform
SSO). From there you choose how to log in:

- **Continue with SSO** — uses your platform identity. Each distinct SSO
  account gets its own pod.
- **Use a local account** — log in with a username/password that an **admin
  pre-provisioned** for you. (Self-registration is disabled on the login page;
  accounts are created by an admin — see [Admin Console](#admin-console).)

After logging in you are redirected to your personal path
`https://opencode-2.{DOMAIN_NAME}/{username}`, which serves your UI, terminal,
data manager, and previews directly from your own pod. Access is gated by the
signed session cookie issued at login, so each user can only reach their own
pod.

### Credentials (pre-created Secret)

The chart does **not** store credentials in `values.yaml`. It reads them from a
Secret you create in the release namespace and names via
`existingAuthSecret` (default `opencode-2-web-helm-credentials`). Create it
**before** `helm install`/`helm upgrade`:

```sh
kubectl -n <namespace> create secret generic opencode-2-web-helm-credentials \
  --from-literal=SESSION_SECRET="$(openssl rand -hex 32)" \
  --from-literal=OPENCODE_PASSWORD='<password>' \
  --from-literal=ADMIN_USERNAME='admin-user' \
  --from-literal=ADMIN_PASSWORD='<password>'
```

All four keys are required:

| Key | Used for |
|---|---|
| `SESSION_SECRET` | Signs the `oc_sess` login cookie and the `oc_admin` console cookie |
| `OPENCODE_PASSWORD` | OpenCode 2 server password. The in-pod nginx sends HTTP Basic auth with the **fixed username `opencode`** + this password to `opencode serve` (v2 ignores `OPENCODE_SERVER_USERNAME`; `OPENCODE_PASSWORD` is the v2-native variable) |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | Admin console login |

For platform (SSO) units the router mirrors only `OPENCODE_PASSWORD` into the
unit's project namespace — never `SESSION_SECRET`, which would allow forging
any user's cookie. The router's Role grants namespace-wide `get` on Secrets, so
the Secret does not need a specific name beyond what `existingAuthSecret` says.

The Secret is **not** managed by Helm: it survives `helm upgrade` and
`helm uninstall`. **Rotating a value needs a router restart** — the router reads
these as env at container start, so a patched Secret alone changes nothing:

```sh
kubectl -n <namespace> rollout restart deploy/<release>
```

Rotating `SESSION_SECRET` additionally requires bumping `RUNTIME_REV`: each
unit's auth sidecar carries a literal `SESSION_KEY` derived from it;
rotating `OPENCODE_PASSWORD` also needs each unit pod to restart so the nginx
sidecar and the OpenCode server pick up the new secret (the router re-mirrors
it for platform units).

**Upgrading from a release that rendered its own Secret (<= 1.2.29):** Helm
deletes `<release>-auth` during the upgrade. Copy the values out first and reuse
the same `SESSION_SECRET`, or every logged-in user is signed out.
Leaving `existingAuthSecret` empty falls back to a chart-managed Secret built
from `sessionSecret`/`auth.password`/`admin` — all four must then be non-empty
or the render fails.

### URL scheme

Everything lives on the single main host; each user's environment is addressed
by its readable slug — the **sanitized username itself**:

| Purpose | URL |
|---|---|
| Login / SSO / Admin | `https://opencode-2.{DOMAIN_NAME}` |
| Admin console | `https://opencode-2.{DOMAIN_NAME}/__oc_admin` |
| Personal environment | `https://opencode-2.{DOMAIN_NAME}/{username}` |
| Terminal | `.../{username}/terminal` |
| Data Manager | `.../{username}/data-manager` |
| Preview for port `PORT` | `.../{username}/__preview/{PORT}/` |

The per-user URL prefix is the sanitized **username**
(e.g. `/francesco-caliva/`) — usernames are unique in the registry, so the name
is a safe identifier. Legacy links of the form `.../u-{12-hex-slug}/...` from
the predecessor `opencode` chart keep working (legacy bookmark route).

Previews are auth-gated (same cookie as the rest of the pod). Share them with
someone who can authenticate to that pod.

### DNS

The platform's DNS must resolve the single app host to the Istio ingress
gateway IP:

- `opencode-2.{DOMAIN_NAME}` → the gateway IP

No wildcard is needed — per-user traffic is routed to pods by path, not by
per-user subdomains.

## Admin Console

Admins manage accounts at `https://opencode-2.{DOMAIN_NAME}/__oc_admin`, reached
via the **Admin login** form on the login page (or by navigating directly).
Credentials come from your values file:

```yaml
admin:
  username: admin-user
  password: "<admin-password>"
```

From the admin console you can:

- **Create user** — add a username/password; the account is provisioned
  immediately (spinner → **ready**). This is the **only** way to create local
  accounts (self-registration is hidden on the login page), so pre-provision
  accounts for a workshop and hand out the credentials.
- **Delete user** — remove the account and all its pods/PVCs.
- **Reset password** — set a new password for a user.
- **Rename** — change a username (recreates the environment under the new name).

For bulk operations the same endpoints are available programmatically — see
`scripts/user_manager.ipynb`. The router additionally exposes
`POST /__oc_admin/api/sessions/clear` (same admin basic-auth): send `{username}`
to clear one user or `{all: true}` / an empty body to clear every user's
OpenCode chat history. Under the hood the router runs a short-lived cleanup Job
that mounts the user's state PVC and deletes the conversation database
(`opencode.db` under `/var/opencode/data/opencode`; legacy `storage/` subtrees
included), then restarts the user's pod so the running server recreates a fresh,
empty database — conversations are deleted, while workspace files,
`opencode.json`/agents/skills and `auth.json` (model API keys, which OpenCode 2
still keeps beside the DB) are preserved, and users stay logged in. Irreversible.

## Configuration

### opencode.json, Agents & Skills

All configuration lives in `values.yaml`:

| Field | What it defines |
|---|---|
| `opencodeConfig` | The `opencode.json` config (models, providers, MCP servers, permissions) |
| `opencodeSkills` | Skill markdown files seeded into `~/.config/opencode/skills/` |
| `opencodeAgents` | Agent markdown files seeded into `~/.config/opencode/agents/` |
| `opencode.version` | The OpenCode 2 version to install — the npm package `@opencode/cli` provides the `opencode` binary (e.g. `2.5.1`) |
| `ui.port` | Unit-internal port of `opencode serve` (default `4096`). The built-in web UI and the v2 API share this one listener behind the in-pod nginx |
| `sessionCookieTtlDays` | How long a login lasts, in **days** (default `180`; historically hardcoded to 7). It sets the signed `oc_sess` cookie's `Max-Age` and its `exp` claim, so it controls only **when a user must log in again** — it deletes nothing. Conversations (`opencode.db`), workspace files, `opencode.json`/agents/skills and `auth.json` all survive. Invalid values (`0`, negative, non-numeric) fall back to 7 so a typo cannot lock everyone out, and the result is clamped to [1 hour, 400 days] — 400 days is the hard cap browsers put on cookie lifetime (RFC 6265bis §5.5), so a larger number would just be truncated client-side. The expiry is baked in at issue time, so raising this does not retroactively extend cookies already in users' browsers — they pick it up at their next login. |
| `existingAuthSecret` | Name of the pre-created Secret holding the four credential keys (see [Credentials](#credentials-pre-created-secret)). Empty = chart-managed Secret from `sessionSecret`/`auth`/`admin`. |
| `RUNTIME_REV` | **Bump this to force every user unit to re-stamp** onto the current chart-rendered pod template (nginx.conf, supervisor, probes, env) on the next router reconcile — no chart or template edit needed. It is folded into the `opencode-2-web-helm/user-template-version` annotation as the `-r<value>` suffix; when the value changes the router patches each Deployment and the unit rolls. The chart ships a default (`67`), so it is always part of the marker — same contract as the dsh and openwork charts. Also settable from an EzAppConfig values blob. |
| `nginx.clientMaxBodySize` | max request body the in-pod nginx accepts (default `64m`). nginx's own default is **1 MB**, which rejects a pasted/dropped image with **HTTP 413** once the browser base64-encodes it into a prompt body — the request never reaches the app. Raise it if users paste very large images. The platform gateway in front of the pod may impose its own, separate limit. |
| `dataManager.clientMaxBodySize` | nginx body cap for the `/data-manager` locations only (default `2g`). The `http{}`-level `nginx.clientMaxBodySize` stays as the UI cap (pasted images); raise both if users need bigger single files. |
| `dataManager.maxUploadMb` | server-side per-file guard (`DATA_MANAGER_MAX_UPLOAD_MB`, default `2048`). Keep it at or above `dataManager.clientMaxBodySize` so nginx stays the binding limit and an oversized file fails before it is streamed. |
| `storage.maxWorkspaceGi` | Maximum personal-workspace size (GiB) a user may self-expand to from the Data Manager (default `50`, integer > 0; absent/invalid falls back to 50). Increase-only; requires the StorageClass to set `allowVolumeExpansion: true`. Embedded in the router and passed to the unit as `DATA_MANAGER_MAX_WORKSPACE_GI`. |

To switch the OpenCode 2 version, change `opencode.version` in `values.yaml`, rebuild/repush the baked user image, and repackage. If the image is not rebuilt, the guarded runtime install fetches the requested `@opencode/cli` into the state PVC at boot (needs registry access). The chart `version` (in `Chart.yaml`) is bumped manually per release; `appVersion` tracks the OpenCode major.minor family (`2.5`).

**Config compatibility:** OpenCode 2 reads the same `~/.config/opencode/opencode.json(c)`
locations as v1, and supported v1 fields are normalized in memory without
rewriting the file. The v1-shaped `opencodeConfig` default, agent files and skill
files therefore keep working; native v2 fields (e.g. a `permissions` array,
`providers`, `agents`) are also accepted. See the upstream
[Migrate from V1](https://opencode.ai/docs/migrate-v1/) guide. The chart sets
`OPENCODE_CONFIG` to `/var/opencode/home/.config/opencode/opencode.json` in the unit.

### Conversation retention

**Nothing ages out conversations.** Neither this chart nor OpenCode 2 deletes
sessions/messages by age — chat history in `opencode.db` on the user's state PVC
persists indefinitely and is bounded only by the PVC size
(`storage.stateSize`). Chat history is removed **only** by an explicit admin
action: `POST /__oc_admin/api/sessions/clear` (see
[Admin Console](#admin-console)).

Things commonly mistaken for a session purge — none of them deletes a conversation:

| Looks like retention | What it actually is |
|---|---|
| `sessionCookieTtlDays` | Login-cookie lifetime for the chart's `oc_sess` cookie. When it lapses you log in again; your history is still there. |
| Upstream tool-output spill pruning | OpenCode prunes its own truncated tool-output spill files, never `opencode.db`. |
| The TUI `/sessions` picker hiding older sessions | A display filter; `opencode session list` still shows the full history. |

OpenCode 2's config schema has no per-session age-retention setting. A hard
retention limit, if required, has to be implemented deliberately (e.g. a
CronJob pruning `opencode.db` or `opencode session delete` over
`session list --format json`); the SQLite schema is internal and unstable, so pin
`opencode.version` before relying on it.

#### Sessions are pod-local, not browser-local

Conversations belong to **the pod**, not to a browser or a login. Each user gets
one Deployment + state PVC (`opencode-2-v2-st-<slug>`), and the chat database
lives on that volume at `/var/opencode/data/opencode/opencode.db` (the unit
sets `XDG_DATA_HOME=/var/opencode/data`; `opencode debug paths db` prints the
exact path). OpenCode 2 groups sessions by *project directory* inside that DB,
so history is grouped by which folder you were working in — exactly like running
opencode on a laptop.

Consequently, **a different browser — including incognito — does not lose
anything.** The cookie only answers "may this browser reach this pod, and as
whom"; the moment you authenticate as the same identity, `slugForUser()` maps
you to the same slug, the same Deployment and the same PVC, and the full history
is there. Cookies expiring, cookies cleared, or a brand-new device change
nothing about stored sessions. The workspace directories (`/workspace/personal`,
`/workspace/shared/<slug>`) are likewise on PVCs and are what the sessions are
keyed against.

### Web UI (OpenCode 2 built-in)

The chart runs **OpenCode 2's own web UI** — there is no OpenChamber, no separate
Node frontend, and no `opencode web` subcommand (v2 replaced it with
`opencode serve`).

- The unit supervisor runs `opencode serve --hostname 0.0.0.0 --port <ui.port> --print-logs`
  (default port `4096`). That single foreground process serves both the v2
  API and the built-in web UI.
- The in-pod nginx on `:8082` is the auth-gated single entry point in front of
  it. It injects HTTP Basic auth as **username `opencode`** + the Secret's
  `OPENCODE_PASSWORD` on every upstream request, so the OpenCode server password
  never reaches the browser and OpenCode's own password/pairing gate is satisfied
  transparently. Users authenticate to the chart's login (SSO or local account)
  via the signed `oc_sess` cookie; that remains the user-facing boundary.
- OpenCode 2 ignores `OPENCODE_SERVER_USERNAME` (the username is fixed to
  `opencode`); the chart passes only `OPENCODE_PASSWORD` to the server. The
  supervisor passes `--print-logs` so server logs land in the pod log.
- `OPENCODE_DISABLE_MODELS_FETCH=1` and `OPENCODE_DISABLE_AUTOUPDATE=1` are
  set by `egress.offlineDefaults`. `OPENCODE_DISABLE_SHARE` is **not** set —
  v2 removed the v1 share-upload feature and that variable is no longer read.

The config files (`opencode.json`, `agents/`, `skills/`) are mounted from the
project ConfigMap and copied into `~/.config/opencode/` on first start. Users
can **edit any of these files directly** inside their environment — the
supervisor (`opencode_supervisor.mjs`) monitors `opencode.json`,
`config.json`, `opencode.jsonc` and the `skills/` / `agents/` directories for
changes and automatically restarts the OpenCode process (an invalid
`opencode.json` is skipped, not restarted). Just **refresh the browser** to see
changes take effect.

---

## Uninstall / `helm uninstall`

A `pre-delete` hook deletes the dynamically-created per-user resources
(which Helm does not own) so the namespace does not hang in `Terminating`.
The hook:

1. **Stops the router first** (deletes the router `Deployment`) so it can no
   longer recreate units while teardown is running.
2. Deletes the per-user **Deployments, Services, and Leases in parallel**.
3. Waits for their **pods to terminate** (releasing the PVC mounts).
4. **Keeps every user data PVC** (default `storage.keepPvcOnDelete: true`):
   per-user `opencode-*-ws-*/-st-*` claims and the per-namespace shared mirror are
   listed and logged, never deleted — the first re-login / re-install re-binds
   the exact same volumes and the data is still there. Set
   `storage.keepPvcOnDelete: false` to restore the legacy
   delete-PVCs-on-uninstall behavior.
5. Leaves the Helm-owned shared PVC intact (it carries
   `helm.sh/resource-policy: keep` plus only `hpe-ezua/*` labels, never
   `opencode-2-user-managed`).

**PVC-survival contract:** user data PVCs are never deleted by the app — not
via the anchor GC cascade (PVCs are no longer owner-referenced), not by the
admin user-delete flow, not by uninstall. Deliberate purge = manual
`kubectl delete pvc -n <ns> <claim>`. If you manually delete the kept release
shared PVC before reinstalling, nothing else needs to change.

### Running beside the older `opencode` chart

This chart is independent of the predecessor `opencode` (v1 + OpenChamber) chart:
it uses its own endpoint (`opencode-2.{DOMAIN_NAME}`), credential Secret
(`opencode-2-web-helm-credentials`), labels (`opencode-2-user-managed=true`),
resource names (`opencode-2-user-*`, legacy `opencode-2-dind-*` brokers removed) and PVC prefix
(`opencode-2-v2-*`), so both releases can live in one namespace without
adopting or deleting each other's objects. User data is **not** migrated
automatically; old `opencode-v2-*` volumes stay where they are. When migrating
deliberately, `scripts/strip-pvc-owner-refs.sh --label opencode-2-user-managed=true`
removes legacy anchor ownerReferences from this chart's PVCs.

---

## Provisioning Loading Screen

While a user's pod is being assigned/provisioned (a cold first launch can take
3–5 minutes for the per-user `npm install`, uv, ttyd, etc.), the router no
longer leaves the browser hanging on a blank page. It returns a **loading
screen** immediately:

- A spinner plus the text **"Setting up your account…"**.
- The page polls the router's `/__oc_setup_status` endpoint every 2 seconds.
- When the pod becomes ready, the page **auto-reloads** and redirects you to
  `/{username}` automatically.
- If provisioning fails or times out, the page swaps to an error state with a
  **Retry** button (the retry clears the failed provisioning attempt and
  starts over).

### Configuration

```yaml
provisioning:
  loadingUI:
    enabled: true                      # set false to restore the original blocking behavior
    heading: "Setting up your account…"
    subtext: "This usually takes a few minutes on first launch. Please wait."
```

- `enabled: false` reverts the router to its previous behavior (the request
  blocks until the pod is ready and no loading page is shown).
- The heading and subtext are the messages shown on the loading screen.
- The status/reset endpoint is the reserved router path `/__oc_setup_status`;
  it is handled by the router itself (never proxied to the user pod) and
  requires no ready pod.

---

## Workspaces

HPE Private Cloud AI provides PVC-backed persistent storage:

| Mount point | Type | Purpose |
|---|---|---|
| `/workspace/personal` | `ReadWriteOnce` PVC | **Personal workspace** — private to each user |
| `/workspace/shared` | `ReadWriteMany` PVC | **Team collaboration** — all users share this space |

Every user gets their own personal PVC (sized via `storage.workspaceSize`) and state PVC (`storage.stateSize`). The shared PVC (`storage.sharedSize`) is populated with initial content from the `shared/` directory at deploy time.

---

## Platform volumes for SSO users

With `platformIntegration.enabled: true` (on in `values-g2.yaml`), **SSO** users get
their unit deployed **inside their platform project namespace** (`project-user-<username>`)
— the namespace the EzProject operator created for them — with the platform volumes
mounted **read-write**:

| Mount | Platform PVC | What it is |
|---|---|---|
| `/mnt/shared` | `kubeflow-shared-pvc` | **one cluster-wide shared filesystem** (every project namespace's PVC binds to the same VAST view); per-user directories live here |
| `/mnt/user` | `user-pvc` | the user's personal project volume (chowned by the platform to `<uid>:<gid>`) |

Local (non-SSO) users keep the classic single-namespace behavior; the chart's own
`personal` / `shared` / `state` volumes and Data Manager roots are unchanged for everyone.

**Platform namespace naming:** the router derives the candidate project namespace from
the SSO username. By default it uses `platformIntegration.namespacePrefix` +
username (`project-user-<username>`). Platforms that name projects differently can set
`platformIntegration.namespacePatterns` — a comma-separated list of templates with a
`{username}` placeholder, tried in order (first candidate whose namespace exists and
whose `project-info` ConfigMap carries `uid`/`gid` wins). A trailing `*` acts as a
wildcard: any namespace whose name starts with the expanded prefix becomes a candidate
(resolved via a namespace-list scan and verified for **ownership** through the
project-info `user` field, so one user's prefix can never adopt another user's
namespace). Examples:

```yaml
platformIntegration:
  namespacePatterns: "project-user-{username}"          # default, = namespacePrefix behavior
  # namespacePatterns: "user-{username},{username}-slug" # several shapes, tried in order
  # namespacePatterns: "{username}-*"                    # username followed by anything
```

**Identity = the platform's.** The router reads the project's unix attributes from the
`project-info` ConfigMap (`USER_INFO_UID/GID/USERNAME/GROUP/HOMEDIR`), the unit init
chowns the chart-owned volumes to that identity (owner-mismatch-only, never the platform
volumes), and the service stack (opencode, data manager, ttyd terminals) execs under it
via `setpriv`. Files written from the unit on the platform volumes are therefore
**byte-identical to notebook-written files** (same uid/gid), and modification rights are
exactly "wherever the user's platform privileges allow" — enforced by the kernel,
surfaced as clean errors in the UI.

**Secrets:** the pod template references the release auth Secret
(`existingAuthSecret`) — cross-namespace secretRefs cannot resolve, so the
router mirrors a **filtered copy** (only `OPENCODE_PASSWORD`) into the project
namespace, owner-anchored and cleaned with the unit. `SESSION_SECRET` and the
admin credentials stay release-namespace-only (the project namespace is
user-readable — mirroring the session key there would allow forging any user's
session cookie). The `images.pullSecret` (private registries) is mirrored the
same way when set. The router never *reads* a mirror back (create + merge-patch
on conflict) — the platform ClusterRole grants no secret read, so platform
secrets remain untouched.

**Data Manager:** SSO users additionally see **Platform Shared (Kubeflow)** and
**Platform Workspace (Kubeflow)** roots (conditional: hidden for local users and while
the platform PVCs are not `Bound`; a unit provisioned in the pending state is re-stamped
automatically once they are). `platformIntegration.readOnly: true` mounts them but keeps
the UI read-only for the platform roots (unix permissions stay the real enforcement).

**Provisioning semantics:** the unit is *born* in the project namespace (K8s objects
cannot move between namespaces) when the user has **no existing unit** — sticky
semantics preserved, so an upgrade never silently moves or resets existing units. A
brand-new SSO user cold-starts once.

**Requirements (platform admin sign-off needed):**

1. **Cross-namespace RBAC** — enabling the flag renders a `ClusterRole` +
   `ClusterRoleBinding` for the router and cleanup service accounts (pods/PVCs/services/
   configmaps/deployments/jobs, read/manifest, plus PVC+configmap delete). Secrets,
   leases and VirtualServices stay release-namespace-only. This is a real security grant
   — have the platform admins sign off.
2. **SSO host registration** at the platform auth layer (out-of-band, as before).

**Uninstall contract (enforced):** `helm uninstall` deletes only chart-created objects
in the release namespace **and** each unit namespace from the registry — label-scoped
(`opencode-2-user-managed=true`), GC-cascaded through per-user **anchor** ConfigMaps
(`opencode-2-anchor-<slug>`) in the project namespaces, with a skip-assert that refuses any
PVC carrying an `ezprojects.hpe.com/*` label. **The platform PVCs are never deleted** —
and by default (`storage.keepPvcOnDelete: true`) **neither are the user data
PVCs** (ws/st, per-namespace shared mirror): the hook lists them, keeps
them, and the anchor cascade no longer references them. Namespaces are never deleted.
Unit ConfigMap mirrors (the pod template mounts them
cross-namespace via mirrored copies) are chart-owned and cleaned with the unit.

---

## Demo Content

Pre-seeded demos help you get started immediately.

### Personal workspace (`/workspace/personal/`)

| File | Description |
|---|---|
| `README.html` | Interactive landing page with copy-paste tutorials for three use cases: Basic Web App (confetti button), Intermediate Web App (coin flip), and Advanced Agentic Workflow (financial advisor with stock research, email draft, feedback). Also lists available MCP tools and provides quick-start instructions. |
| `README.md` | Markdown version of the same demo guide and use-case walkthroughs. Alternative to the html file.|

Each tutorial ends with a `create-server.sh` command to launch a preview server and get a shareable URL.

### Shared workspace (`/workspace/shared/`)

| Directory | Tech | Description |
|---|---|---|
| `toy-web/` | Static HTML/CSS | Simple web page — no dependencies, run with `python3 -m http.server` |
| `toy-gradio/` | Gradio | Interactive ML/demo UI — run with the shared venv |
| `toy-streamlit/` | Streamlit | Data app dashboard — run with the shared venv |
| `toy-uvicorn/` | FastAPI + Uvicorn | REST API backend — run with the shared venv |

A shared Python virtual environment (`/workspace/shared/.venv-preview/`) and `requirements.txt` are provided so you can install dependencies once and run any of the Python-based demos.

---

## Terminal

The terminal built into the OpenCode web UI can be unreliable in this environment, with text leaking across terminals. To address this, a dedicated **tabbed, multi-terminal UI** (built on ttyd + tmux) is served at:

```
https://opencode-2.{DOMAIN_NAME}/{username}/terminal
```

It is always available and gives you **multiple independent terminal tabs**, each with the same environment as the opencode agent. Run `opencode` in one tab, `python` in another, and `vim` in a third — they are fully isolated subprocesses.

### Tab model

- **`+`** opens a new terminal tab (a fresh, independent subprocess).
- **Closing the browser tab / reloading the page** only *detaches* — each terminal keeps running in an independent tmux session.
- Reopening `/terminal` lists your still-running terminals and re-attaches them, so you pick up where you left off from your last session.
- **`✕`** on a tab *destroys* it: the subprocess is terminated and the terminal is freed (it will not reappear on reload).
- Terminals persist for the lifetime of your running pod (they are not restored across a pod restart).

### Scrollback

Each pane keeps its own scrollback (tmux `history-limit`, 5000 lines) and every way of reaching it is one gesture:

- **Scrollbar** on the right edge of the pane — drag the thumb, or click anywhere on the track to jump there.
- **Mouse wheel** over the terminal — scrolls the history instead of doing nothing.
- **`Shift+PageUp` / `Shift+PageDown`** page through it; **`Shift+Home` / `Shift+End`** jump to the oldest line / back to live; **`Esc`** returns to live.
- **Typing** anything while scrolled back drops you to the live output first, so the next keystroke goes to the shell instead of being eaten by scroll mode.
- The tab bar shows the position (`1234 / 5000`) with **`⤒` `⌃` `⌄` `⤓`** buttons for the same moves without a keyboard; `⤓` (live) is disabled while you are already at the bottom.

Scrolling is driven by tmux copy mode through the terminal manager's `/terminal/api/sessions/<name>/scroll` endpoint, but **tmux's own mouse mode stays off**: it never steals a drag, so selecting text with the mouse still copies it to the clipboard (ttyd copies on selection), and the scrollbar is a separate element over the pane rather than part of the terminal. A full-screen application (vim, less, the opencode TUI) owns the wheel while it runs — those panes are left alone and the position label reads `app screen`.

---

## Data Manager

A web-based file manager is served at:

```
https://opencode-2.{DOMAIN_NAME}/{username}/data-manager
```

It provides a full UI for navigating, uploading, downloading, copying, moving, and editing files across the **Personal**, **Shared**, and **Config** (`~/.config`) roots:

- **Browse** — Folder tree with breadcrumb navigation across **Personal**, **Shared**, and **Config** (`~/.config`) roots. Hidden dotfiles (`.config`, `.git`, `.bashrc`, …) are shown in all roots.
- **Type-to-navigate** (1.2.39) — the **Path** bar under the toolbar takes a path you already know instead of six clicks down the tree: absolute (`/mnt/shared/califra-dsh`), relative to the folder you are in (`califra-dsh`, `../personal/x`), or `~` / `~/sub` for the current root. Enter or **Go** navigates, **Cmd/Ctrl+L** jumps into the bar from anywhere (the shortcut every other file manager uses), **Esc** puts the old path back. `//`, `./` and `../` are normalised the way a shell would, and typing a path in a different root switches the root selector too. A path the server refuses (outside the workspace, a file, a typo) leaves you where you were, marks the field red and says why in a toast — it never leaves an empty table.
- **Upload** — Drag-and-drop (files **and** folders) or click-to-select. *Upload* also accepts compressed archives (.zip, .tar, .tar.gz, .tar.xz, .tar.zst) and unpacks them server-side in one request unless *Extract archives* is unticked; *Upload folder* keeps the tree (`webkitdirectory`). Per-file streamed uploads with progress, cancel and retry; the dialog sets the conflict policy (keep both / skip / overwrite), the permission policy (644/664/755/775) and hidden/temporary-entry skipping (`.git`, `.venv`, `~$…` Office lock files, `Thumbs.db` — on by default). Per-file ceiling `dataManager.clientMaxBodySize` (default `2g`).
- **Download** — Single files download directly (with optional rename); multiple files or folders are archived as ZIP or TAR.GZ with a custom filename.
- **Copy / Move / Duplicate** (1.2.32) — Tick rows to raise the selection bar (*Copy*, *Move*, *Duplicate*, beside *Download* and *Delete*). *Copy* and *Move* fill an in-page clipboard and the toolbar's **Paste (N)** button (disabled while the clipboard is empty or the current root is read-only) opens a confirm dialog naming the destination directory, the item count and the conflict policy (*Overwrite* / *Keep both* / *Skip*) before it POSTs; a paste consumes the clipboard — for a *copy* as well as a *move* — so the toolbar's **Paste (N)** button greys out once the items are pasted and the same selection can only be pasted again after a fresh *Copy* / *Move* (a deliberate re-selection, so a stale clipboard can never paste something the user has forgotten about). A paste whose request never reached the server keeps the clipboard so it can be retried. *Duplicate* acts on the selection immediately — no dialog. Right-clicking a row opens a context menu (*Open/Edit*, *Download*, *Rename*, *Duplicate*, *Copy*, *Move*, *Delete*), and **Ctrl/Cmd+C** / **X** / **V** work whenever the selection is collapsed and focus is not in an input, textarea, contenteditable or Monaco.
- **Edit** — Double-click any text file to open it in the Monaco editor (VS Code's editor engine) with syntax highlighting and save support. Binary or large files show metadata with a download option.
- **Keyboard** (1.2.38) — **Esc** closes the open file, **Cmd/Ctrl+S** saves it and **Cmd/Ctrl+W** closes it (⌘ on macOS, Ctrl on Linux/Windows). A modified buffer is never dropped silently: closing asks **Save / Don't Save / Cancel**, an `unsaved` pill in the dialog header marks the buffer, and the same prompt guards the other paths that would throw the buffer away — opening another file, flipping a `.md`/`.html` back to *Rendered*, and *Rename*. Two browser limits are handled rather than hidden: **Cmd/Ctrl+W** is reserved by Chrome and Firefox (they close the tab before the page sees the key), so a `beforeunload` guard raises the browser's own "leave site?" prompt while the buffer is modified; and **Esc** pressed inside a rendered `.md`/`.html` preview is consumed by that sandboxed frame, so it does not close the dialog (Esc anywhere else in the dialog does). Esc also still dismisses Monaco's completion popup first.
- **Preview** — Double-clicking a previewable file renders it inline instead of opening the editor: images, PDF (native viewer with Range seeks), audio and video, and as of 1.2.29 **markdown and HTML** too. `.md` is rendered server-side by `/api/preview` — escape-first, zero dependencies, **no raw-HTML passthrough** (a `<script>` written in a `.md` file is displayed as text and never executed) — with GFM tables, task lists, nested lists, fenced code and relative links/images resolved against the file's own folder. Since 1.2.32 those relative links resolve to working endpoints instead of staying relative to `/data-manager/api/`: a `#fragment` stays a real fragment (it used to be folded into the path, so `ONE-PAGER.md#top` 404'd), a `.md`/`.html` target opens the preview, any other file (PDF, zip, dataset) opens through the byte endpoint inline-or-download, and a folder link opens the Data Manager at that folder via the new `?path=<dir>` deep link; a path the workspace clamp refuses now answers with the reason — the resolved path, and that a symlink or bind mount leaves the workspace — instead of a bare *Forbidden path*. `.html` is served **verbatim**, so an exported report keeps its own markup, but under `Content-Security-Policy: sandbox` — opaque origin, scripts cannot run, nothing remote may load — inside an iframe that also carries `sandbox=""`. Both are read-only; a **Source / Rendered** toggle in the dialog footer returns to Monaco, so `.md` and `.html` stay editable. In-flight copy stages (`.dm-stage-*`) are filtered out of the listing, so a copy in progress never appears as a file you can rename or delete.
- **CRUD** — Create folders, create files, rename/move, and delete (recursive for directories).
- **Storage Status** — A collapsible panel shows real-time PVC usage (bytes + inodes) for Personal, Shared, and State volumes, with color-coded usage bars.

The data manager runs as a zero-dependency Node.js process (`data_manager.mjs`) inside the user pod on port 7682, alongside ttyd and the opencode supervisor. All file operations are path-traversal-protected (clamped to `/workspace/personal`, `/workspace/shared`, and `/var/opencode/home/.config`). Uploads stream to a temp file beside the destination and `rename()` into place, so a partial transfer never appears as a file; `.zip` extraction validates every entry before writing anything and never installs symlinks.

**Copy, move and duplicate** are three JSON endpoints next to the rest of the API — `POST /api/copy` and `POST /api/move` take `{paths: [...], dest, onConflict}` (`onConflict` is `rename` | `overwrite` | `skip`), `POST /api/duplicate` takes `{paths: [...]}`. A request that is processed answers `200` even when some items fail — `{ok: true, results: [{path, target?, renamed?, skipped?, noop?, error?}]}` — so one bad path never aborts the batch; a request that cannot be honoured at all (empty or non-string `paths`, a `dest` that does not exist or is not a directory, a forbidden destination) is rejected up front with a `4xx` and `{error}`, before anything is written. `POST /api/delete` now refuses a navigable root outright (`Cannot delete a workspace root`) — a pre-existing hole this release closes.

Both ends of every operation go through the same `resolveSafe()` clamp as the rest of the UI, so a source and its destination must each land inside a navigable root (Personal, Shared, Config, plus the platform roots when mounted) — a source that *is* a navigable root is refused per item. Refused per item, not per request: a missing source; a destination inside the source directory (or equal to it — *cannot copy a folder into itself*); a destination on a read-only platform volume (`platformIntegration.readOnly`); a move whose source sits on such a volume; a socket/fifo/device source. The conflict policy defaults to **keep both** (`rename`), which picks the first free `name (N).ext`; `skip` leaves an existing target untouched and reports `skipped: true`; only an explicit `overwrite` replaces a target, and even then the old entry is moved aside and the staged copy renamed into its place — the old is renamed back if that swap fails — so a failed overwrite never destroys what was there. Outside an overwrite a file is published with `link()` + `unlink()`, not `rename()`: `link()` is atomic and fails `EEXIST`, so **keep both** can never silently replace a file that appeared while the copy was running — that item fails with *An item with that name appeared while copying — nothing was overwritten* instead. Symlinks are never dereferenced: a link inside a copied tree is recreated as a link, while a link named directly as the source is resolved first (`resolveSafe()` realpaths its input), so the copy is the target's content under the target's name — and a link that leaves the workspace is refused outright (`Forbidden`). Copies preserve file mode and mtime and work for a single file or a whole tree; a transfer stops at 20,000 entries (the archive extractor's ceiling) or when the browser goes away mid-copy, both reported per item.

A move is `rename()` first and falls back to copy + delete on `EXDEV`, so cross-volume moves (Personal ↔ Shared, or onto a platform root) work; moving an item into its own parent directory is a no-op success (`noop: true`) rather than an error, and an open editor follows the file — the client rewrites its current path after the move. *Duplicate* never asks: it creates a sibling — `report.txt` → `report (copy).txt` → `report (copy 2).txt`, a folder `proj` → `proj (copy)` — and never overwrites. After any of the three the listing and the storage panel reload, and a toast summarises the batch (N copied/moved/duplicated, M skipped, K renamed, plus the first error). This release also bumps `RUNTIME_REV` to 27, so existing units re-stamp onto the new `data_manager.mjs` / `data_manager.html` on the next reconcile — no user action needed.

Previewed documents never execute in the data-manager origin. Markdown is HTML-escaped **before** any parsing — there is no sanitizer to keep in sync and no raw-HTML branch, and every tag in the rendered page is written by `data_manager.mjs` itself — while link and image targets are limited to http(s), mailto and relative paths, so a `javascript:` URL is dropped and shown as plain text. HTML files are isolated twice over: the CSP `sandbox` directive makes the document an opaque origin that cannot run script or reach the parent frame, and the iframe carries `sandbox=""` as well. Blockquote/list nesting is capped at `MD_MAX_DEPTH` (12) levels and deeper structures are flattened, so a pathological file cannot stall the single-threaded server; a `.md` above the 5 MiB text cap renders a "too large to render — use Download" notice instead of the document.

---

## Preview URLs & Port Watcher

A background watcher (`port_watcher.mjs`) polls `/proc/net/tcp` every 3 seconds. When any process listens on a port in the 3000–9999 range (excluding reserved ports), the watcher:

1. Generates a public preview URL: `https://<endpoint>/{username}/__preview/{port}/` — the host is the chart's `ezua.virtualService.endpoint` value, forwarded to the pod as `PREVIEW_UI_HOST` (falls back to `opencode-2.{DOMAIN_NAME}` when unset), so the printed URL always matches the deployed host
2. Prints the URL directly to the terminal (and all PTY sessions)
3. Writes it to a state file for querying via the `preview-url` helper

The platform's routing layer — the router proxy (`/{username}` + the in-pod
nginx) — forwards traffic to the correct local port.

### Quick start a preview server

```bash
/workspace/create-server.sh /workspace/personal/my-file.html 8000
# → [preview] Preview available for port 8000: https://opencode-2.{DOMAIN_NAME}/francesco-caliva/__preview/8000/
```

---

## Baked user image

User pods run a **baked image** (`ghcr.io/ai-solution-eng/opencode-2:<opencode-version>-r<rev>`) that carries the whole toolchain under `/opt/opencode` — fresh pods reach Ready in seconds. The old `-dind` image flavour is gone.

Design contract (see `docker/user/Dockerfile`):

- Baked artifacts live under **`/opt/opencode`** (`/opt/opencode/npm`,
  `/opt/opencode/bin`) — never under `/var/opencode`, which the state PVC
  mounts and would shadow. The init container aliases the PVC paths
  (`/var/opencode/data/npm`, `/var/opencode/bin/{uv,uvx,ttyd}`) to the baked
  copies with guarded symlinks.
- The baked CLI is **OpenCode 2** (`@opencode/cli@<opencode.version>`, installed
  globally into `/opt/opencode/npm`; the v2 package postinstall places the
  native `opencode` binary there). The marker file is
  `/opt/opencode/npm/.opencode-version`; there is no OpenChamber marker or binary.
- The image contains **no Docker client, no daemon, no buildx and no
  `dockerbuild` wrapper**. Image builds from inside the agent pod are retired
  (see below). Build the image itself with normal CI/operator tooling.
- The **Helm CLI** is baked under `/opt/opencode/bin/helm` so `helm package` /
  `helm lint` / `helm template` work from a pod terminal.
- The image tag is folded into `user-template-version`, so a `helm upgrade`
  with a new tag re-stamps all existing units onto the new image.
- User pods pull with `IfNotPresent` — use immutable tags (no `latest`).
  If the registry package is private, set `images.pullSecret` to an
  imagePullSecret in the release namespace.

Build & push (single source of truth: the script reads `opencode.version`,
`provisioning.aptPackages` and `provisioning.helmVersion` from the values file;
the repo name is fixed and the tag is `<opencode.version>-r<rev>` — use
`--rev N` when the Dockerfile changes without an app version bump):

```sh
scripts/build-user-image.sh --values values-g2.yaml --push
# raw equivalent on a host with Docker + buildx:
#   docker buildx build --platform linux/amd64 \
#     -t ghcr.io/ai-solution-eng/opencode-2:2.5.1-r2 --push docker/user
```

**Behind a corporate proxy:** the script reads `HTTP_PROXY` / `HTTPS_PROXY` /
`NO_PROXY` (or lowercase) from the environment at run time and forwards them as
`--build-arg`s (never echoed). Pass `--no-network-host` on Docker Desktop/macOS.
The image build runs on the operator/CI host, NOT inside the chart's agent pods.

Then `helm upgrade` (the values files already point at the matching image).

Sanity-test the image without a cluster (this uses an operator Docker host):

```sh
scripts/test-user-image.sh   # verifies baked artifacts, the absence of Docker, and replays the real init guards
```

---

## Security hardening (0.2.1 → 0.2.4)

### 0.2.4 — self-service personal workspace expansion (Data Manager)

Chart 0.2.4 lets a signed-in user **increase** their own `personal-workspace` PVC from the Data Manager storage panel (increase-only, capped by `storage.maxWorkspaceGi`, default `50` GiB). `RUNTIME_REV` is bumped **66 → 67**; `data_manager.mjs` / `data_manager.html` are ConfigMap subPath mounts, so existing units pick the new UI up only after they re-stamp (the next router reconcile: a login/`/__oc_start` or any request that resolves the user's environment). This chart has no startup re-stamp sweep, so a unit that sees no traffic keeps the old page until the next resolve; the router-only endpoint is live as soon as the router rolls.

- **Router endpoint (the only PVC writer).** `POST /data-manager/api/storage/expand` is intercepted before the session passthrough. Authentication is the signed `oc_sess` cookie (`readSessionIdentity`); no session → `401`. The body accepts only an integer `sizeGi`; the claim and namespace are never taken from the request — the router resolves the caller's own environment (`resolveUserEnvironment`), reads the `personal-workspace` volume from the caller's own Deployment (fallback `names.workspaceClaim`), GETs the PVC, compares bytes (`Gi/Mi/G/M/plain`, plus Ki/Ti/decimal), and PATCHes `spec.resources.requests.storage: "<N>Gi"`. A request that would not increase the claim returns `400 {"error":"storage can only be increased"}`; `sizeGi` above the cap returns `400`; invalid input returns `400`. Upstream failures are sanitized: `404` missing claim, `422` — and a `403` from the PVC-resize admission when `allowVolumeExpansion=false` — "the storage class rejected the resize (it may not support volume expansion)", everything else `502`; raw Kubernetes errors stay in router logs. Success returns `{ok, previousGi, sizeGi, maxGi, claim, namespace}` and logs `[storage] <slug>: expanded <ns>/<claim> <old> -> <new>Gi`. The request body is capped at 1 KiB (`413` beyond that), and the endpoint refuses (`403`) if the resolved claim is a platform or shared claim (`kubeflow-shared-pvc`, `user-pvc`, the shared workspace claim), so it can only ever resize the caller's own personal claim.
- **RBAC.** `patch` is added to `persistentvolumeclaims` in the release-namespace router `Role` and the platform `ClusterRole` (existing verbs kept). The unit still has no ServiceAccount token and no Kubernetes API access; the Data Manager only posts to the router.
- **UI.** The personal row in the storage panel gets a compact number input (default `min(maxGi, currentGi + 5)`, whole GiB only, `> current` and `<= maxGi`), an **Expand** button, and the hint `Current N GiB; increase only; up to X GiB; resize may take a few seconds`. The input/button disable in flight; success/error toast; on success the panel reloads with `GET /data-manager/api/storage?refresh=1` after ~4 s and again after ~10 s (`refresh=1` bypasses the 2 s storage cache). Shared/platform/info-only rows are unchanged.
- **Values/env.** `storage.maxWorkspaceGi: 50` is added to the values files; it is embedded in the router and passed to the unit as `DATA_MANAGER_MAX_WORKSPACE_GI` on the container that runs `/opt/preview/data_manager.mjs`; the Data Manager defaults to 50 when the env is absent/invalid. The personal row is marked `expandable: true` with `maxGi`. Changing `storage.maxWorkspaceGi` alone rolls the router (the new cap is enforced immediately); existing units pick up the new `maxGi` hint / `DATA_MANAGER_MAX_WORKSPACE_GI` env on their next re-stamp, so bump `RUNTIME_REV` when you need every unit updated at once.
- **StorageClass caveat.** PATCH succeeds only if the `StorageClass` (values default `gl4f-filesystem`) has `allowVolumeExpansion: true` and the CSI driver supports online expansion; otherwise Kubernetes returns `422` and the UI shows the sanitized "storage class rejected the resize" error. Verify the live StorageClass before relying on the feature; the PVC stays at its old size on rejection.
- **Rollout / rollback.** On upgrade 0.2.3 → 0.2.4 the router rolls (ConfigMap checksum) and the endpoint is live immediately; each unit's Data Manager page/UI updates when it re-stamps (`RUNTIME_REV 67` and the new `DATA_MANAGER_MAX_WORKSPACE_GI` env are part of the pod template). Existing PVCs are not touched until a user expands one; expansion is one-way (a later chart downgrade keeps the larger claim — `ensurePersistentVolumeClaim` never shrinks an existing claim). Rollback to 0.2.3 is chartVersion-only from a hardening standpoint, but `RUNTIME_REV` reverts to 66 and units re-stamp to the old (non-expandable) UI on their next resolve; the old router no longer accepts the expand path and the old UI has no Expand control. No PVC is deleted by rollback.

### 0.2.3 — fail-closed registry + duplicate/orphan auto-heal

Chart 0.2.3 is a router-only follow-up to 0.2.1 (**no image change, no `RUNTIME_REV` bump — units do not restart**):

- **Fail closed on the user registry.** `resolveUserEnvironment()` no longer treats a registry read/API error as `isSsoUser = false` (which skipped platform adoption and let the classic path create a release-namespace duplicate for an SSO user). Registry errors are logged and rethrown, so the request fails 5xx and no classic unit is created or served. `loadUserRegistry()` now throws 503 on corrupt JSON / non-object content instead of silently returning `{}`; a missing Secret (404/null) is still an empty registry. Uncaught async request errors are returned as 5xx JSON rather than crashing the router.
- **Auto-heal duplicates and orphans.** On resolve for an SSO user with BOTH a classic release-namespace Deployment and a platform unit, the router prefers the platform unit, retires the classic Deployment/Service/NetworkPolicy/Lease (and an owned release-ns anchor), and routes to the platform namespace without waiting for a router restart. A platform-context lookup error during that decision fails closed (5xx) — never classic. Local non-SSO users stay classic; SSO users with no platform context stay classic; a classic unit with no platform unit keeps sticky semantics.
- **Startup orphan sweep.** `sweepLegacyDind()` now also cleans a slug with a platform unit (non-release namespace) and NO classic Deployment: orphaned release-ns Service, NetworkPolicy, Lease (`opencode-2-user-<slug>`), and an owned anchor ConfigMap are deleted. PVCs are never auto-deleted; leftover release-ns user PVCs are logged under `[unit-heal]` for manual cleanup.

### Docker-in-Docker is removed

**No Docker daemon, no DinD sidecar, no per-user broker, no `DOCKER_HOST`, no
privileged container, and no Docker client in the user image.** The previous
architecture was a privileged, unauthenticated `dockerd` on `:2375` sharing a
pod network with an agent that executes untrusted commands; a compromise of the
agent (or any pod that could reach the daemon) was node-root-equivalent. That
feature is retired.

The router performs a startup migration (`sweepLegacyDind`) that, on upgrade
from a `-dind` release:

- deletes every legacy `opencode-2-dind-*` Deployment, Service and NetworkPolicy
  in the release namespace;
- strips any `docker-dind` sidecar, `DOCKER_HOST` env, `docker-data` volume and
  `opencode-2-web-helm/docker` annotation from existing unit Deployments;
- ensures each existing unit has the new NetworkPolicy.

`RUNTIME_REV=67` (66 for the 0.2.1 hardening; bumped again in 0.2.4 for the
Data Manager expand UI) and the user-template version are bumped so the next
request re-stamps the full hardened pod template. The startup sweep also **deduplicates
units**: if a slug has both a platform-project Deployment and a release-namespace
Deployment (possible if a transient API failure previously fell through to the
classic path), the platform unit is canonical and the release-namespace
duplicate is retired (its PVCs are kept for manual recovery). From 0.2.3 the
sweep additionally removes orphaned release-ns Service/NP/Lease/anchor when the
platform unit exists and no classic Deployment remains (PVCs are only logged),
and an SSO resolve auto-heals the both-exist case on the request path. The
registry read now fails closed as 5xx (and corrupt registry JSON throws), so a
transient registry/API error can no longer flip an SSO user onto the classic
path. Platform-context lookups remain fail-closed on API/RBAC errors. The `docker:` values block and all
`onPlatformUnits` / `brokerForPlatformUnits` switches are gone; old values files
that still set them are ignored (the chart no longer renders a daemon).

**Build/run from inside the agent pod is retired.** There is no `docker` and no
`dockerbuild` command. Use CI or an external builder for images; `docker run`
should be replaced by deploying the built image through the platform. A safe
daemonless build service (rootless BuildKit/Buildah or an isolated Kaniko job in
a separate build namespace) can be added later as a separate, reviewed
component; it must not run in the agent pod and must not be a privileged daemon.

### Unit pod hardening

- The pod does **not** get a Kubernetes ServiceAccount token
  (`automountServiceAccountToken: false`). Agents do not have a K8s API identity;
  the router performs all K8s operations on the unit's behalf.
- `opencode-web` (the agent/terminal), `opencode-auth` and
  `opencode-preview-proxy` run as **non-root** (the project unix identity for
  platform units, fixed `1000:1000` for classic units), with all capabilities
  dropped, `allowPrivilegeEscalation: false`, `seccompProfile: RuntimeDefault`,
  and a read-only root filesystem. Writable state is limited to the PVCs,
  `/workspace` and `/tmp` emptyDirs.
- The legacy `SYS_PTRACE` capability was removed; arbitrary in-container
  debugging is no longer available from the agent process.
- The only root container is the short-lived trusted `init-opencode-storage`.
  It runs with `drop: ALL` plus only `CHOWN`, `DAC_OVERRIDE`, `FOWNER`,
  `SETUID`, `SETGID`; no `SYS_ADMIN`, no `MKNOD`, no host namespaces, no
  writable root filesystem. It chowns the chart-owned volumes to the runtime
  UID (including `/var/opencode/bin`, so the runtime user can write its
  launcher), then performs all user-owned file setup via `setpriv`. The
  `build-ca-bundle` init runs non-root.
- Nginx runs non-root with writable cache/log/tmp emptyDirs; PID file is
  `/tmp/nginx.pid`. The main service launcher runs entirely as the non-root
  runtime UID (no apt/npm/setpriv at boot).
- The user Service exposes **only** the in-pod nginx auth gate (`:8082`). The
  internal services are loopback-only: ttyd binds `127.0.0.1:7681`, the Data
  Manager `127.0.0.1:7682`, the terminal manager `127.0.0.1:7683`, and the auth
  validator `127.0.0.1:7684`. The OpenCode web process remains on `:4096` for
  the in-pod probes and is reachable only via nginx in the NetworkPolicy.
- Platform-project namespace adoption is gated to **SSO identities** only
  (`platformEnabled && isSsoUser`). A local admin-created account whose name
  collides with an SSO user can no longer adopt that user's project namespace or
  platform volumes.

### Network isolation

Per-unit NetworkPolicies are created in the release and platform namespaces:

- **Ingress:** only the release-namespace router pod (`opencode-2-role: router`)
  may reach the unit's nginx entrypoint on TCP `8082`. Direct pod-to-pod access
  to the unit, and direct access to its internal ports, is blocked. Calico
  allows kubelet probes from the node independently; verified live — the unit
  readiness probe on `:4096` succeeds without opening node CIDRs.
- **Egress:** an explicit `/32` allowlist (`networkPolicy.allowedCidrs`) is the
  only direct egress; everything else is blocked. The shipped `values-g2.yaml`
  allowlist is:

  | CIDR | Purpose |
  |---|---|
  | `10.96.0.10/32` | kube-dns ClusterIP (DNS) |
  | `10.96.1.29/32` | `pcai-llm-gateway-service.pcai-llm:9200` |
  | `10.96.3.231/32` | `searxng-mcp-service.searxng-mcp:9090` |
  | `10.96.0.145/32` | `yahoo-finance-mcp.finance-mcp:8000` |
  | `10.96.3.219/32` | `alpaca-mcp.finance-mcp:8000` |
  | `10.79.90.173/32` | corporate egress proxy `hpeproxy.its.hpecorp.net:8080` |
  | `10.78.90.46/32` | alternate proxy A record (verify for your site) |

  This blocks the Kubernetes API (`10.96.0.1`), all other cluster services, all
  other pods (`10.224.0.0/16`), all node IPs (`172.28.1.x`), link-local metadata
  and direct public internet (mining pools, exfiltration). HTTP(S) through the
  configured proxy still works because the proxy IP is allowlisted. Update the
  list if a dependency's Service is recreated with a new ClusterIP; set
  `networkPolicy.allowPublicEgress: true` only if direct public egress is truly
  required. `NODE_USE_ENV_PROXY=1` is set in the unit so OpenCode's Node
  `fetch`/webfetch also uses the proxy (validated in-cluster: `fetch()` to an
  external URL returns 200 via `hpeproxy` with `NODE_EXTRA_CA_CERTS`).
- **Router isolation:** the router NetworkPolicy allows ingress on `:8080` only
  from the Istio ingress-gateway pod (`istio=ingressgateway` in `istio-system`).
  No node CIDRs are opened (Calico permits kubelet probes independently; add
  them only if your CNI does not). This closes an SSO-header spoofing path: the
  router trusts `x-auth-request-*` headers from oauth2-proxy, and before this
  policy any in-cluster pod could call the router Service directly with a forged
  header to mint a session for any user. Router egress is limited to
  `10.96.0.0/12` (API + unit Services) and `10.224.0.0/16` (unit pods).
- Self-registration (`POST /__oc_register`) is disabled (403); local accounts are
  created only through the admin console, matching the documented auth model.

NetworkPolicy enforcement requires a CNI that enforces policies. Verify with
the cluster's CNI; if policies are ignored, the isolation claims do not hold.
The uninstall hook (`pre-delete-cleanup.yaml`) now discovers and deletes per-unit
NetworkPolicies in `project-user-*` namespaces as well.

### Credentials and tokens

- The old values files embedded a live `k8s-ops-mcp` **Bearer token** and sample
  login credentials. Both are removed from every `values*.yaml` and the
  EzAppConfig. The `k8s-ops-mcp` server entry is removed from `opencodeConfig`
  for now: a shared cluster-wide API key must not be shipped inside every user
  ConfigMap. **Rotate/revoke the old k8s-ops token** (the value previously at
  `d9e657d4…` / `6c8a1c5a…`); removing it from the chart does not invalidate it.
  Re-introduce cluster tools later with per-user, short-lived authorization and
  the token delivered from a Secret, never from `values.yaml`.
- `values*.yaml` and the README no longer contain the sample
  `SESSION_SECRET` / `OPENCODE_PASSWORD` / admin password values. Rotate any
  credential that was ever real and shared from those files (the admin sample
  password was already not the live one on g2).
- The live Secret still holds `SESSION_SECRET`, `OPENCODE_PASSWORD`,
  `ADMIN_USERNAME`, `ADMIN_PASSWORD` and is the single source of truth; see
  [Credentials](#credentials-pre-created-secret).

### Upgrade and rollback

- Do **not** roll back to a `-dind` chart version. If the image build feature or
  an image version needs rollback, disable/change only the feature; never
  reintroduce the privileged daemon. Legacy chart archives were removed from the
  chart directory so a stale `helm install` cannot pick one by accident.
- On upgrade 0.2.1 → 0.2.3: only the router rolls (ConfigMap checksum);
  `RUNTIME_REV` stays 66 and unit pods do not restart. The startup orphan
  sweep runs ~1.5 s after boot and logs `[unit-heal]` cleanup/PVC lines; an SSO
  resolve self-heals a classic+platform duplicate. Rollback to 0.2.1 is
  chartVersion-only (no unit restart) but loses the fail-closed registry catch
  and orphan cleanup; prefer forward-fix.
- If the startup migration cannot delete a broker (RBAC gap), fix the router
  Role and restart the router; the migration is idempotent and runs on every
  router start.
- Old user pods are re-stamped on the next request after the router starts with
  the new template version; the startup sweep already removes the daemon and
  strips `DOCKER_HOST` so there is no window in which a legacy daemon remains
  reachable.

### Known residual risks / follow-ups

- The root init container is trusted chart code, not user code; it still runs
  before the non-root main container. A future revision can move the remaining
  root writes (`.bashrc` generation) into the user-owned setup path.
- The router still needs a broad ServiceAccount (creates workloads in tenant
  namespaces, reads its own Secret, creates per-unit NetworkPolicies). It is
  network-isolated and runs non-root/read-only, but its RBAC should be split
  further as the platform matures.
- The router trusts the unsigned `x-auth-request-*` headers from oauth2-proxy.
  NetworkPolicy restricts the source to the `istio=ingressgateway` pods, but any
  workload able to run in `istio-system` (or a hostNetwork pod on the node) can
  still forge them. A signed header / mTLS from the gateway is the durable fix;
  verify the gateway strips client-supplied `x-auth-request-*` headers.
- Slug collision is not fully eliminated: two SSO identities that sanitize to
  the same slug (e.g. `a.b` and `a-b`) still share a slug-derived signing key and
  unit name. Audit the registry for such collisions; a future release should
  make slugs collision-resistant and key the session on the identity.
- `opencode`, `openwork` and `deepseek-harness` charts still carry the old DinD
  implementation until the same changes are ported; `opencode-2` is the
  reference implementation.
- Unit egress is an IP allowlist. If a dependency Service is recreated with a
  new ClusterIP, update `networkPolicy.allowedCidrs`; consider a namespace/
  service-mesh-aware egress policy once the platform supports it.
- The 180-day session cookie is not server-side revocable; rotate
  `SESSION_SECRET` (+ `RUNTIME_REV`) to revoke all sessions.

---

## Quick Reference

```bash
# List active preview ports
preview-url

# Get URL for a specific port
preview-url 8000

# Launch a static file server
/workspace/create-server.sh <file-or-dir> <port>
```

### Key files inside the user environment

| Path | Purpose |
|---|---|
| `~/.config/opencode/opencode.json` | Agent config (editable, hot-reloaded) |
| `~/.config/opencode/agents/` | Custom agent definitions |
| `~/.config/opencode/skills/` | Custom skill definitions |
| `/workspace/personal/` | Your private workspace |
| `/workspace/shared/` | Team shared workspace |
| `/mnt/shared/`, `/mnt/user/` | Platform volumes (SSO users with `platformIntegration.enabled` only) |
| `/workspace/create-server.sh` | Preview server launcher |

## Scripts

- `scripts/build-user-image.sh` — build/push the baked user image (reads `opencode.version` + `provisioning.aptPackages` + `provisioning.helmVersion` from the values file; tag `<version>-r<rev>`, bump `--rev` on Dockerfile changes)
- `scripts/test-user-image.sh` — sanity-test the baked image locally (no cluster needed)
- `scripts/test-npm-guard.sh` — regression test for the unit-init npm guard (extracts and runs the real guard; no cluster/docker needed)
- `scripts/test-supervisor-version.sh` — regression test for the supervisor version logging (`@opencode/cli`)
- `scripts/show-current-config.sh` — print the **latest** config as rendered from `values.yaml` (read from the `<release>-project-config` ConfigMap; read-only, no pod needed). Use it to hand the current config to the team, or to diff against what a user actually has: `scripts/show-current-config.sh [--out FILE] [--namespace NS]`
- `scripts/push_opencode_json_config.sh` — **stage** an opencode.json into user envs. Its source is `--from-configmap` by default (the same ConfigMap the script above reads), so `helm upgrade` → `push` needs no pod and no local file. The push lands as `~/.config/opencode/opencode-update.json` beside the live `opencode.json`, which is never written: opencode resolves its config from a fixed candidate list (`opencode.jsonc`/`opencode.json`/`config.json`, not a glob) and the supervisor watches an explicit file list, so a sibling is inert — nothing reloads until you promote it (the script prints the exact per-unit command). `--user` scopes a push; `TARGET_NAME=opencode.json` restores the old overwrite behaviour.
- `scripts/user_manager.ipynb` — bulk user admin against the router API
- `scripts/cleanup-opencode-2-web-helm-stale-quotas.sh` — VAST quota cleanup (dry-run default)
