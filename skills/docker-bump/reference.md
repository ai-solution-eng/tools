# docker-bump — reference: PCAI placeholder substitution

## Source of truth

*HPE AI Essentials Software 1.12.x Documentation* (PCAI user guide), § "Preparing
the Framework Helm Chart" → **"Using Placeholders in `values.yaml`"** (p. 97) and
**"Importing Frameworks Using UI"** (p. 98). Retrieve it from the
`pcai-documentation` dataset in mm-rag — relay call
`mm-rag__search_dataset(dataset_name="pcai-documentation",
query="placeholder values.yaml DOMAIN_NAME AIRGAP_REGISTRY substitution")`
(direct top-level; from run_code use `mcp__pcai-llm-gateway__mcp_call`). Do not
re-derive the list from memory — re-query when it matters.

## The documented placeholder keys

| Placeholder | Meaning |
|---|---|
| `DOMAIN_NAME` | FQDN of the HPE AI Essentials cluster |
| `AIRGAP_REGISTRY` | URL of the private, air-gapped container registry |
| `OIDC_CLIENT_ID` | Client ID for embedded OIDC authentication |
| `OIDC_CLIENT_SECRET` | Secret associated with the OIDC client ID |
| `OIDC_DOMAIN` | Domain name of the OIDC provider |
| `NAMESPACE` | Kubernetes namespace where Helm deploys the release |
| `RELEASE_NAME` | Name of the current Helm release |
| `CHART_VERSION` | Version of the Helm chart used for deployment |

## Mechanics (from the docs)

- Reference them **bash-style** — `${OIDC_CLIENT_SECRET}` — anywhere within
  `EzAppConfig.Spec.Values`.
- Substitution is **dynamic and applies only to placeholders defined in
  `EzAppConfig.Spec.Values`**. A placeholder appearing in a chart's own
  `values.yaml` but **not** specified in `EzAppConfig.Spec.Values` is
  **not replaced**.
- The docs' own example uses several together:

  ```yaml
  ezua:
    oidc:
      client_id: "${OIDC_CLIENT_ID}"
      client_secret: "${OIDC_CLIENT_SECRET}"
      domain: "${OIDC_DOMAIN}"
      domainName: "${DOMAIN_NAME}"
    virtualService:
      endpoint: "${RELEASE_NAME}-${NAMESPACE}.${DOMAIN_NAME}"
      istioGateway: "istio-system/ezaf-gateway"
  ```

## Reviewing a paste

`${OIDC_CLIENT_SECRET}` and the other documented placeholders are **expected and
correct** in pasted g2 values. Do **not** flag them as "lands literally and breaks
the deployment" — that is only true for a `${…}` outside the table above (e.g. an
app-specific variable the operator invented, or one meant to be resolved by Helm
rather than PCAI).

**Residual risk worth stating, not assuming:** whether the *value* behind a
placeholder is populated depends on the cluster. If OIDC is disabled on the
deployment, `${OIDC_CLIENT_SECRET}` may still substitute to an empty or
placeholder value — a cluster-configuration question, not a paste-mechanism
failure. Say which one you mean.
