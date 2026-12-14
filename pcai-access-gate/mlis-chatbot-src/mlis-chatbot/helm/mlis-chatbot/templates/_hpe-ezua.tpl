{{/*
HPE EZUA labels — required for tile health (hpe-ezua/app + hpe-ezua/type) and resource metering.
*/}}
{{- define "hpe-ezua.labels" -}}
hpe-ezua/app: {{ .Release.Name }}
hpe-ezua/type: vendor-service
hpe-ezua/component: {{ .Values.ezua.component | default "chat-ui" }}
{{- end }}
