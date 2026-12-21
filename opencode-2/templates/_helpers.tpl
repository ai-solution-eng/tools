{{- define "opencode-2.escapeDomain" -}}
{{- . | replace "." "\\." -}}
{{- end -}}

{{- /* Name of the Secret holding the four credential keys (SESSION_SECRET,
       OPENCODE_PASSWORD, ADMIN_USERNAME, ADMIN_PASSWORD). Set
       existingAuthSecret to a Secret you manage; otherwise the chart renders
       its own from the values. OPENCODE_PASSWORD is OpenCode 2's server
       password; the Basic-auth username is fixed to `opencode`. */ -}}
{{- define "opencode-2.authSecretName" -}}
{{- .Values.existingAuthSecret | default (printf "%s-auth" .Release.Name) -}}
{{- end -}}
