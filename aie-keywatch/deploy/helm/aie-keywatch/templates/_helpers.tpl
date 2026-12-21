{{- define "keywatch.name" -}}aie-keywatch{{- end -}}

{{- define "keywatch.labels" -}}
app.kubernetes.io/name: aie-keywatch
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}

{{/* AIE Import Framework labels on pods (same as every imported app). */}}
{{- define "keywatch.ezuaPodLabels" -}}
hpe-ezua/app: {{ .Release.Name }}
hpe-ezua/type: vendor-service
{{- end -}}

{{- define "keywatch.image" -}}
{{ .Values.image.repository }}:{{ default .Chart.AppVersion .Values.image.tag }}
{{- end -}}

{{/* Namespace holding the Secret with the AIE user's token: project-user-<AIE_USER>. */}}
{{- define "keywatch.tokenNamespace" -}}
{{- default (printf "project-user-%s" (required "config.AIE_USER is required (the AIE admin whose token is used)" .Values.config.AIE_USER)) .Values.config.TOKEN_SECRET_NAMESPACE -}}
{{- end -}}

{{/* Host of the status page. Fails clearly while the import placeholder is unresolved. */}}
{{- define "keywatch.endpoint" -}}
{{- $ep := .Values.ezua.virtualService.endpoint -}}
{{- if contains "${" $ep -}}
{{- fail "ezua.virtualService.endpoint still contains ${DOMAIN_NAME}. AIE fills it in on import; with helm install set ezua.virtualService.endpoint=aie-keywatch.<your domain> (or ezua.virtualService.enabled=false)" -}}
{{- end -}}
{{- $ep -}}
{{- end -}}

{{/* Any value that was left as a placeholder is a mistake: stop instead of deploying nonsense. */}}
{{- define "keywatch.checkPlaceholders" -}}
{{- range $k, $v := .Values.config }}
{{- if eq (toString $v) "CHANGE_ME" }}{{ fail (printf "config.%s still has the placeholder CHANGE_ME" $k) }}{{ end }}
{{- if contains "${" (toString $v) }}{{ fail (printf "config.%s still contains the import placeholder %s: set it explicitly (e.g. --set config.DOMAIN=aie-d1.dmo.ctc.int.hpe.com)" $k (toString $v)) }}{{ end }}
{{- end }}
{{- end -}}
