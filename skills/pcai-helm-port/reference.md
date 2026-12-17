# pcai-helm-port — reference

Exact manifests and conventions for `SKILL.md` beside this file.

## VirtualService (`templates/virtualservice.yaml`)

Create the file; substitute the chart name into the helper references and the destination port from the app's
`service.yaml`.

```yaml
#More information https://docs.ezmeral.hpe.com/unified-analytics/15/ManageClusters/importing-applications.html?hl=import
apiVersion: networking.istio.io/v1alpha3
kind: VirtualService
metadata:
  name: {{ include "<chart>.fullname" . }}
  labels:
    {{- include "<chart>.labels" . | nindent 4 }}
spec:
  gateways:
    - {{ .Values.ezua.virtualService.istioGateway }}
  hosts:
    - {{ .Values.ezua.virtualService.endpoint | required "\nValid .Values.ezua.virtualService.endpoint is required !" }}
  http:
  - match:
    - uri:
        prefix: ""
    route:
    - destination:
        host: {{ include "<chart>.fullname" . }}.{{ .Release.Namespace }}.svc.cluster.local
        port:
          number: {{ .Values.<chart>.service.port }}
```

- `apiVersion`: the fleet's ported charts ship `networking.istio.io/v1alpha3`; PCAI_LLM's newer chart uses
  `networking.istio.io/v1` (its comment: v1alpha3 is deprecated in current Istio). Both render on G2 — keep the
  version consistent with the chart's other Istio resources.
- **Streaming / SSE routes need a long `timeout` on that route.** Istio validates the duration: `"0s"` (the old
  "disable the timeout" idiom) is rejected at admission and rolls the whole release back. Aegis gives its SSE
  route a long timeout from values (short default for the rest); MultimodalRAG uses 300s / 3600s. Add a per-route
  `timeout` for long-lived connections instead of disabling it.
- Route the destination at the port a user actually reaches — read it from the app's `service.yaml`.

## AuthorizationPolicy (`templates/authorizationPolicy.yaml`)

Only when the user opted in; wrap the manifest so it toggles on `ezua.authorizationPolicy.enabled`.

```yaml
{{- if .Values.ezua.authorizationPolicy.enabled }}
apiVersion: security.istio.io/v1beta1
kind: AuthorizationPolicy
metadata:
  name: {{ .Release.Name }}-auth-policy
  namespace: {{ .Values.ezua.authorizationPolicy.namespace }}
spec:
  action: CUSTOM
  provider:
    name: {{ .Values.ezua.authorizationPolicy.providerName }}
  rules:
    - to:
        - operation:
            hosts:
            - {{ .Values.ezua.virtualService.endpoint }}
  selector:
    matchLabels:
      istio: "ingressgateway"
{{- end }}
```

## Kyverno ClusterPolicy (`templates/kyverno.yaml` — fallback only)

Use when native `hpe-ezua` labels cannot reach pod templates (e.g. a third-party chart you must not restructure).
Hook on `pre-install,pre-upgrade` so re-installs and upgrades re-stamp the policy; the live PCAI_LLM chart gates
its copy behind a `kyverno.enabled` value (default false) so the default render stays unchanged.

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: {{ printf "add-vendor-app-labels-%s-%s" .Release.Name .Chart.Name }}
  annotations:
    "helm.sh/hook": pre-install,pre-upgrade
    "helm.sh/hook-weight": "-5"
    "helm.sh/hook-delete-policy": before-hook-creation
spec:
  background: false
  rules:
  - name: add-vendor-app-labels
    match:
      any:
      - resources:
          namespaces:
          - {{ .Release.Namespace }}
          kinds:
          - Pod
          - Deployment
          - Service
    mutate:
      patchStrategicMerge:
        metadata:
            labels:
              "hpe-ezua/type": vendor-service
              "hpe-ezua/app": {{ .Chart.Name }}
```

If the chart defines namespaces, list all of them in `namespaces`; otherwise keep only `.Release.Namespace`.
Without the labels, the EZUA console shows the app as "Unknown" instead of "Ready" (observed 2026-09 on G2).

## Scaffold conventions (step 2)

```
charts/<app-name>/
├── Chart.yaml          # apiVersion, name, version, description
├── values.yaml         # image, service, resources, replicas (then the ezua block first)
└── templates/
    ├── _helpers.tpl    # fullname, labels, selectorLabels helpers
    ├── deployment.yaml
    ├── service.yaml
    └── serviceaccount.yaml   (only if the app needs one — skip if not)
```

- `values.yaml`: sensible defaults, generous comments, `image.repository`, `image.tag`, `image.pullPolicy`,
  `replicaCount`, `service.type/port/targetPort`, `resources`, optional `autoscaling`, `nodeSelector`,
  `tolerations`, `affinity`.
- Deployment: `matchLabels` with `selectorLabels`, `image: "{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}"`,
  `pullPolicy`, `resources`, `replicas`.
- Don't add CRDs, OPA policies or HPA machinery unless the app genuinely needs it.

## Porting notes checklist (`PORTING.md`)

Copy `templates/PORTING.md` into the chart directory and fill every section. A good live example is
`Aegis/helm/PORTING.md`: Summary table (chart/app version, source, the `helm-p` archive, date), numbered
Changes with a key/value/why table, Verification (lint output + rendered resource list, including which optional
features were toggled on), Deploying on PCAI (package on the host → import via `ezapp-deploy`/Import Framework →
URL), and the decisions behind each choice.
