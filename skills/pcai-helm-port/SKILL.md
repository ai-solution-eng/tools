---
name: pcai-helm-port
description: 'Use when the ask targets HPE Private Cloud AI (PCAI)/Ezmeral/ezaf — porting or scaffolding a Helm chart for PCAI: ezua block, VirtualService, optional AuthorizationPolicy, hpe-ezua labels, helm lint/template, PORTING.md. Triggers: "port this chart to PCAI", "make this run on HPE PCAI", "add the ezua virtual service". NOT for generic Kubernetes/Helm/Istio work without a PCAI target.'
---

# Port Helm Charts to HPE Private Cloud AI (PCAI)

## Goal

Produce a Helm chart for an application that works on HPE Private Cloud AI (PCAI): it exposes the app through the
platform's ezua gateway so PCAI can route traffic after substituting `${DOMAIN_NAME}`, and it carries the
`hpe-ezua` labels the platform tracks it by. Then hand it to `pcai-app-import` to package into an EzAppConfig.

## Decision first: existing chart or scaffold?

- User gives a path/repo containing a `Chart.yaml` → port it **in place** (edit that chart directory).
- Otherwise search the workspace for a chart directory or a `.tgz` (unpack a `.tgz` first).
- App name only / source repo without a chart / nothing at all → **scaffold** at `charts/<app-name>/` (create
  `charts/` if absent). If `charts/<app-name>/` already has a `Chart.yaml`, port that one instead.

State at the start which branch you took and where the chart lives.

## Workflow

### 1. Resolve the app name and chart name

`Chart.Name` (and the `fullname` helper) is the anchor for every template. Use the app name the user gave,
kebab-cased. Where a "kuard-helm"-style suffix appears in examples, that is the chart name — substitute the real
app name.

### 2. Scaffold a chart if none exists

Keep it **simple**: `Chart.yaml`, `values.yaml`, and `templates/` with `_helpers.tpl`, `deployment.yaml`,
`service.yaml` (+ `serviceaccount.yaml` only if the app needs one). Standard `fullname`/`labels`/`selectorLabels`
helpers; Deployment `matchLabels` with `selectorLabels`, image from `.Values.image.repository` +
`tag | default .Chart.AppVersion`, `pullPolicy`, `resources`, `replicas`; Service templating `port`/`targetPort`
(overridable, default 80 or the app's real port). Use `{{ .Chart.Name }}`/`{{ .Release.Name }}`, add no
CRDs/HPA/OPA unless the app needs them, and don't duplicate an existing upstream chart — port the official one
instead. Scaffold conventions: `reference.md`.

### 3. Add the `ezua` block to values.yaml

Append at the beginning of `values.yaml`. Keep `${DOMAIN_NAME}` verbatim — PCAI substitutes it after packaging.
Replace `app-name` in the endpoint with the application name.

```yaml
ezua:
  domainName: "${DOMAIN_NAME}"
  virtualService:
    endpoint: "app-name.${DOMAIN_NAME}"
    istioGateway: "istio-system/ezaf-gateway"
  authorizationPolicy:
    namespace: "istio-system"
    providerName: "oauth2-proxy"
```

`istioGateway` and `authorizationPolicy` are always exactly as shown — do not invent different values.

### 4. Add `templates/virtualservice.yaml`

Copy the manifest from `reference.md`; substitute the chart name into the helper references and template the
destination `host` and `port.number` to the **actual Service and port a user would access** (web UI, API).
Read the app's `service.yaml` for the port — don't guess.

### 5. AuthorizationPolicy — ask the user

**Prompt with the question tool** (`ask_user_question` in DSH): "Yes, add it" / "No, skip it". If yes, set
`ezua.authorizationPolicy.enabled: true` in values and create `templates/authorizationPolicy.yaml` from
`reference.md`, wrapped in `{{- if .Values.ezua.authorizationPolicy.enabled }}` … `{{- end }}`. If no, still create
the template but leave it disabled (`enabled: false`).

### 6. Ensure the required labels

Every Pod, Deployment and Service must carry:

```yaml
"hpe-ezua/type": vendor-service
"hpe-ezua/app": {{ .Chart.Name }}
```

Prefer the chart's native `labels` helper (and pod-template metadata labels via `selectorLabels`) over editing
every template. **If native labels cannot reach pod templates** (third-party chart you must not restructure), ship
the Kyverno `ClusterPolicy` from `reference.md` instead; list every namespace the chart defines, else only
`.Release.Namespace`. Prefer native labels and explain which route you took and why.

### 7. Verify

1. `helm lint charts/<app-name>/` — must pass cleanly.
2. `helm template <app-name> charts/<app-name>/` with the PCAI-substituted values set, e.g.
   `--set ezua.virtualService.endpoint=app-name.example.com` (or `--set-string ezua.domainName=example.com`).
   Confirm the VirtualService, `hpe-ezua` labels, and (if enabled) the AuthorizationPolicy render.

### 8. Package — hand off to the host

Packaging is **not** an agent step. `helm-p` is the fleet wrapper at `~/.local/bin/helm-p` (host-only, not in the
agent sandbox): have the user run `helm-p <chart-dir>` on the host. It writes `<chart>-<version>.tar.gz`, mode 775,
and purges the archive it replaces — PCAI's Linux import path wants `.tar.gz`; plain `helm package` writes `.tgz`,
which that path does not expect. Never hand-build, rename, chmod or delete a chart archive, and never edit the
`Chart.yaml` version/appVersion fields that `bump_version.sh` sets. Report the archive path the user got back;
the next step is `pcai-app-import` (upload to ChartMuseum + apply the EzAppConfig CR).

### 9. Write PORTING.md

Copy `templates/PORTING.md` (in this skill's directory) into the chart directory as `PORTING.md` and fill **every**
section with the actual values used — no placeholders left behind: Summary (chart name/version, ported vs
scaffolded, the archive `helm-p` wrote, date); Changes made (ezua key/value/why table; VirtualService
gateway/host/destination host:port and where the port came from; AuthorizationPolicy decision + why; hpe-ezua
labels route + reason; other changes); Verification (`helm lint` result, `helm template` resource list);
Deploying on PCAI (AI Essentials → Tools & Frameworks → Import Framework, or the `pcai-app-import` flow, plus the
resulting URL). Record decisions, not just edits — the "why" is the most valuable part for future maintainers.

## Order of operations & what to confirm

1. Existing-vs-scaffold branch, stated. 2. Scaffold if needed. 3. `ezua` block. 4. `virtualservice.yaml`.
5. **Ask** about AuthorizationPolicy. 6. Labels (native or Kyverno). 7. `helm lint` + `helm template`.
8. User runs `helm-p` on the host; report the archive. 9. Fill in `PORTING.md`. 10. Tell the user how to deploy
(Import Framework, or hand off to `pcai-app-import`) and the resulting URL.

If the app needs choices the user did not specify (port, service name), ask with the question tool after
verifying the choice cannot be made on the user's behalf; make reasonable best-practice defaults for low-stakes
choices, never for a decision that could break the app's deployment.

Supporting detail: `reference.md` beside this skill has the exact VirtualService, AuthorizationPolicy and Kyverno
manifests, the scaffold conventions and the porting notes checklist.
