# PCAI access gate kit

Restricts a PCAI / AI Essentials imported framework to chosen Keycloak roles (AIE project members,
admins, named users). Everyone else sees "You're not authorized to access this system."

## Contents
| File | Copy to (in your chart) |
|---|---|
| templates/access-gate.yaml | templates/access-gate.yaml |
| files/project-sync.py | files/project-sync.py |
| values-accessGate.yaml | append to values.yaml |
| virtualservice-snippet.yaml | merge into your VirtualService template |

## Your chart must have
- `_helpers.tpl` defines `<prefix>.fullname`, `<prefix>.name`, `<prefix>.labels`, `<prefix>.selectorLabels`
  (standard `helm create` layout; set `accessGate.helperPrefix` if the prefix is not the chart name)
- `.Values.ezua.virtualService.endpoint` (used for the login callback URL)
- an app Service; set `accessGate.upstream.service/port` if it isn't `<prefix>.fullname` / `.Values.service.port`
- set `accessGate.networkPolicy.appPort` if the containerPort differs from the Service port

See the runbook for Keycloak setup, values, install, verification and troubleshooting.
