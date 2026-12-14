# Framework Upgrader

A tile that upgrades **any framework imported into AI Essentials in one step**, tells you **before**
you click what will really change and what could break, shows the upgrade **live**, **verifies** the
result and **rolls back** in one click.

## The problem it solves

The platform's **Upgrade** button only changes `EzAppConfig.spec.chartVersion`. The values an app runs with come from `spec.values`, usually a full copy of the first `values.yaml`, so every stored key overrides the new chart (old image tags, old defaults). Fixing that takes two Helm runs. When an upgrade goes wrong, the UI offers no log, no cancel and no rollback.<br>
A chart can also change the image of a bundled database: if the new image is a different major version from the one that created the data (for example PostgreSQL 16 against data written by PostgreSQL 18), the database will not start. Framework Upgrader shows this before you apply, pins the running database image by digest in one click, and can dump the database first.

## How it makes upgrades safe

| Area | What you get |
|---|---|
| **One-step upgrade** | New `spec.values` = target chart defaults + your site changes (values that differ from the *running* chart's defaults). Version + values in **one** patch → **one** helm run. Full or Minimal storage. |
| **Pre-flight** | Operator idle, no helm Job running, no other app in the same namespace, both charts in ChartMuseum, app pods healthy, cluster capacity, dependencies ready. |
| **Risks & changes** | Both chart versions rendered with `helm template` (never installed with helm) and compared: image downgrades, **running version newer than planned**, database image changes, `latest` tags, repository and major-version changes, **PVCs that would be deleted**, immutable StatefulSet / selector / PVC fields, CRDs, request delta. |
| **Pin what's running** | Pins value blocks to the exact running image (registry, repository, tag, digest); database images pre-selected. |
| **Drift** | Live images that differ from what the chart renders (manual `kubectl set image` fixes the next upgrade would undo). |
| **Playbooks** | Per-framework rules (YAML): values that must never change (blocks Apply), images that must be pinned, backup required, CRDs first, health URL, dependencies, suggested timeout/attempts. Built-ins for LiteLLM, Langfuse, Dify, Open WebUI, operators and databases. |
| **Secrets hygiene** | Lists passwords/keys stored in clear text in the values. |
| **Pre-pull** | Pulls the new images on the app's nodes before applying, so a slow pull does not eat the helm timeout. *(feature flag)* |
| **Database dump** | Optional `pg_dumpall` / `mysqldump` / `mongodump` of the app's database pods before applying, downloadable from History. *(feature flag)* |
| **Live namespace** | Pods, restarts, current/previous container logs, warning events and PVCs of the app – while helm is still silent. |
| **Stop** | Sets wanted back to the running version, then ends the running helm Job – the real cancel. |
| **Verification** | After every run (and on demand): operator state, wanted = running, pods ready, no restarts, planned images running, playbook health URL, dependent apps healthy. |
| **History** | Backup before every change, one-click restore, runs with their verification, dumps, audit trail. |
| **Approvals & schedule** | Require a second person for risky or all changes; schedule a change for a maintenance window. |
| **Notifications** | Start / success / failure / stop to a webhook (Teams, Slack, generic JSON). |
| **Fleet** | All frameworks: updates available, risks, pinned copies of defaults, last change. |
| **Promote** | Export a tested plan (decisions + expected images) and import it on another cluster; the rendered images are compared with the exported ones. |
| **AI explanations** | Plain-language explanation of risks and failures through an OpenAI-compatible endpoint (e.g. your LLM gateway). *(configure `ai.*`)* |
| **Upgrade guide** | A Guide view (before / during / after, common gotchas, what to do when an upgrade fails, what is safe to touch, rules for chart authors) and a "Before you upgrade" checklist in the Upgrade tab, each item pointing to the part of the tool that helps. |
| **Guided tour** | 24 steps through every part of the screen; starts on first visit. |

## Install

1. Build and push the image (Node builds the UI, Python serves it, helm is included for templating):
   ```bash
   cd source
   docker build --platform linux/amd64 -t axc11/framework-upgrader:0.4.0 .
   docker push axc11/framework-upgrader:0.4.0
   ```
2. **Import Framework** with `framework-upgrader-0.4.0.tgz` and `logo.png`, or upgrade an existing
   Framework Upgrader tile to 0.4.0 with itself.
3. Set at least:
   ```yaml
   access:
     allowedUsers: ["admin@example.com"]
   ```

## Configuration

| Value | Default | |
|---|---|---|
| `access.allowedUsers` | `[]` | who may apply / restore / stop (empty = every signed-in user) |
| `features.appInsight` | `true` | read-only view of app namespaces and node capacity |
| `features.stop` | `true` | Stop may delete the running helm Job in the operator namespace |
| `features.prePull` | `false` | create short-lived image-pull pods in app namespaces |
| `features.dbBackup` | `false` | exec into database pods to dump them; creates a PVC (`persistence.*`, kept on uninstall) |
| `approvals.requiredFor` | `none` | `none`, `risky` (critical risks, downgrades, major changes) or `all` |
| `approvals.approvers` | `[]` | allowed approvers (never the requester) |
| `notifications.webhookUrl` / `webhookSecret` | – | webhook for start / success / failure |
| `ai.baseUrl`, `ai.model`, `ai.apiKeySecret` | – | OpenAI-compatible endpoint for explanations |
| `verification.stableSeconds` | `120` | how long pods must be ready before a run is verified |
| `playbooks` | `[]` | extra playbooks, merged before the built-in ones |
| `chartmuseum.url` | `http://chartmuseum.ez-chartmuseum-ns:8080` | chart repository |
| `operator.namespace` | `ezapp-system` | where the helm Jobs run |

## Permissions (granted only for enabled features)

| Feature | Scope | Resources | Verbs |
|---|---|---|---|
| core | cluster | `ezappconfigs` | get, list, watch, patch |
| core | operator namespace | pods, pods/log, jobs | get, list |
| core | own namespace | configmaps (backups, audit, runs, requests) | get, list, create, update, delete |
| `stop` | operator namespace | jobs | delete |
| `appInsight` | cluster | pods, pods/log, events, PVCs, services, nodes, deployments, statefulsets, daemonsets, replicasets | get, list |
| `prePull` | cluster | pods | create, delete, deletecollection |
| `dbBackup` | cluster | pods/exec | create, get |

Never: Secrets, helm installs, or deleting anything in app namespaces.

## Playbooks

```yaml
playbooks:
  - name: My app
    match: "^my-app"                       # regex on the chart name
    notes: ["Run the migration job after upgrading"]
    immutableValues: ["auth.secretKey"]    # Apply is blocked if these change
    pinImages: ["postgres"]                # database images that must be pinned by digest
    backupRequired: true                   # pre-ticks the database dump
    applyCrdsFirst: false
    health: {service: "{release}", port: 8080, path: "/healthz"}
    dependsOn: ["litellm"]
    timeout: "15m"
    attempts: 1
```

## How the new values are built

```
site changes    = current spec.values − running chart's values.yaml     (keys whose value differs)
new spec.values = target chart's values.yaml + site changes you keep (+ pins)   (Full)
                = site changes you keep + ${PLACEHOLDER} keys (+ pins)          (Minimal)
```

## Good to know

- Database migrations are never rolled back by helm `--atomic` or by a restore – back up the data.
- Backups, runs and the audit trail are ConfigMaps in the tile's namespace and can contain values
  with passwords: keep that namespace admin-only.
- If the installed chart version is no longer in ChartMuseum, site changes cannot be separated from
  old defaults; every stored value is kept and a warning is shown.

## Development

```bash
cd source
pip install -r requirements.txt pytest
python -m pytest -q tests                                       # values merge
(cd frontend && npm ci && npm run build)
FAKE_BACKEND=/path/to/fixtures STATIC_DIR=frontend/dist DISABLE_WORKER=true \
  uvicorn server:app --port 8501                                # UI + API without a cluster
```