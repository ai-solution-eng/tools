#!/bin/bash
# configure-oidc.sh - register this deployment SSO callback in the UA realm ua client,
# create the gate client-secret Secret, and report which claim carries the groups.
#
# Adapted from SQLhandler scripts/configure-oidc-sql.sh (the MM-RAG / Open WebUI
# configure_oidc.sh recipe, fleet D22). Run ONCE per deployment with the cluster
# KUBECONFIG. Every step is idempotent.
#
#   ./scripts/configure-oidc.sh [username]
#
# Requires: kubectl, curl, jq. SECURITY: the client secret is never printed - it
# goes from Keycloak into the Secret in one pipe. The ua secret is SHARED by every
# OIDC app on the environment; rotating it rotates every app SSO at once.
set -euo pipefail

REALM="${REALM:-UA}"
CLIENT="${CLIENT:-ua}"
NAMESPACE="${NAMESPACE:-seaweedfs}"
HOST="${VIRTUAL_SERVICE_NAME:-seaweedfs}"
SECRET_NAME="${SECRET_NAME:-seaweedfs-filer-gate-oidc}"
INSPECT_USER="${1:-}"

command -v jq >/dev/null || { echo "jq is required"; exit 1; }
command -v kubectl >/dev/null || { echo "kubectl is required"; exit 1; }
command -v curl >/dev/null || { echo "curl is required"; exit 1; }

CURL_TLS=()
if [ -n "${CA_BUNDLE:-}" ]; then
  [ -r "${CA_BUNDLE}" ] || { echo "CA_BUNDLE=${CA_BUNDLE} is not readable"; exit 1; }
  CURL_TLS=(--cacert "${CA_BUNDLE}")
fi

DOMAIN_NAME=$(kubectl get cm ezapp-manager-parameters -n ezapp-system -o jsonpath="{..DOMAIN_NAME}")
[ -n "${DOMAIN_NAME}" ] || { echo "could not read DOMAIN_NAME"; exit 1; }
KC="https://keycloak.${DOMAIN_NAME}"
CALLBACK="https://${HOST}.${DOMAIN_NAME}/oauth/oidc/callback"
echo "keycloak: ${KC}  realm: ${REALM}  client: ${CLIENT}"
echo "callback: ${CALLBACK}"

# --- admin token (master realm, admin-cli); the password rides stdin, not argv ---
PW=$(kubectl get secrets admin-pass -n keycloak -o template="{{.data.password | base64decode}}")
TOKEN=$(jq -sRr @uri <<<"${PW}" | { read -r E; printf "username=admin&password=%s&grant_type=password&client_id=admin-cli" "${E}"; } \
  | curl ${CURL_TLS[@]+"${CURL_TLS[@]}"} -s -X POST "${KC}/realms/master/protocol/openid-connect/token" \
      -H "Content-Type: application/x-www-form-urlencoded" --data-binary @- | jq -r .access_token)
[ -n "${TOKEN}" ] && [ "${TOKEN}" != "null" ] || { echo "FAILED: no admin token"; exit 1; }
AUTH=(-H "Authorization: Bearer ${TOKEN}")

UUID=$(curl ${CURL_TLS[@]+"${CURL_TLS[@]}"} -s "${AUTH[@]}" "${KC}/admin/realms/${REALM}/clients?clientId=${CLIENT}" | jq -r ".[0].id")
[ -n "${UUID}" ] && [ "${UUID}" != "null" ] || { echo "client ${CLIENT} not found"; exit 1; }
CURRENT=$(curl ${CURL_TLS[@]+"${CURL_TLS[@]}"} -s "${AUTH[@]}" "${KC}/admin/realms/${REALM}/clients/${UUID}")

# --- 1. register the callback (field-scoped PUT: only the fields below change) ---
if echo "${CURRENT}" | jq -e --arg u "${CALLBACK}" ".redirectUris | index(\$u)" >/dev/null; then
  echo "redirect URI already registered"
else
  URIS=$(echo "${CURRENT}" | jq --arg u "${CALLBACK}" ".redirectUris + [\$u]")
  curl ${CURL_TLS[@]+"${CURL_TLS[@]}"} -s -o /dev/null -w "registration HTTP %{http_code}\n" -X PUT \
    "${KC}/admin/realms/${REALM}/clients/${UUID}" "${AUTH[@]}" -H "Content-Type: application/json" \
    -d "{\"clientId\": \"${CLIENT}\", \"name\": \"${CLIENT}\", \"redirectUris\": ${URIS}}"
  curl ${CURL_TLS[@]+"${CURL_TLS[@]}"} -s "${AUTH[@]}" "${KC}/admin/realms/${REALM}/clients/${UUID}" \
    | jq -e --arg u "${CALLBACK}" ".redirectUris | index(\$u)" >/dev/null \
    || { echo "FAILED: redirect URI missing after registration"; exit 1; }
  echo "redirect URI registered + verified"
fi

# --- 2. the client secret -> the gate Secret (never printed) --------------------
SECRET=$(echo "${CURRENT}" | jq -r .secret)
[ -n "${SECRET}" ] && [ "${SECRET}" != "null" ] || { echo "client ${CLIENT} has no secret"; exit 1; }
kubectl -n "${NAMESPACE}" create secret generic "${SECRET_NAME}" --from-literal=clientSecret="${SECRET}" \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null
echo "Secret ${NAMESPACE}/${SECRET_NAME} applied (key: clientSecret)"

# --- 3. which claim carries the groups? ----------------------------------------
echo
echo "client protocol mappers:"
curl ${CURL_TLS[@]+"${CURL_TLS[@]}"} -s "${AUTH[@]}" "${KC}/admin/realms/${REALM}/clients/${UUID}/protocol-mappers/models" \
  | jq -r ".[] | \"  - \(.name): \(.protocolMapper) -> claim \(.config[\"claim.name\"] // \"?\")\""
echo "mappers inherited from assigned client scopes:"
curl ${CURL_TLS[@]+"${CURL_TLS[@]}"} -s "${AUTH[@]}" "${KC}/admin/realms/${REALM}/clients/${UUID}/protocol-mappers/protocol/openid-connect" \
  | jq -r ".[] | \"  - \(.name): \(.protocolMapper) -> claim \(.config[\"claim.name\"] // \"?\")\""

if [ -n "${INSPECT_USER}" ]; then
  USER_ID=$(curl ${CURL_TLS[@]+"${CURL_TLS[@]}"} -s "${AUTH[@]}" "${KC}/admin/realms/${REALM}/users?username=${INSPECT_USER}&exact=true" | jq -r ".[0].id")
  [ -n "${USER_ID}" ] && [ "${USER_ID}" != "null" ] || { echo "user ${INSPECT_USER} not found"; exit 1; }
  echo
  echo "example access-token claims for ${INSPECT_USER}:"
  curl ${CURL_TLS[@]+"${CURL_TLS[@]}"} -s -X POST "${AUTH[@]}" \
    "${KC}/admin/realms/${REALM}/clients/${UUID}/evaluate-scopes/generate-example-access-token?userId=${USER_ID}" \
    | jq "{groups, realm_access, preferred_username}"
  echo
  echo "  -> .groups is what groupsClaim must name."
  echo "     Empty/absent .groups but realm_access.roles has admin/member => use realm_access.roles."
else
  echo
  echo "Pass a username to inspect a real token: $0 andrew-bydlon"
fi
