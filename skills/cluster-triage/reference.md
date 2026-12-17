# cluster-triage — reference

Command cheatsheets for the traps described in `SKILL.md`. Hand these to the user (or run them in a
host shell with the `k` helpers); agent sessions have no kubeconfig/socks tunnel — use the relay
cluster tools for reads.

## G2 owner chain (who reconciles the object?)

```sh
k -n <ns> get sts <name> -o jsonpath='{.metadata.ownerReferences}'
k -n <ns> get sts <name> -o jsonpath='{.metadata.labels}'          # app.kubernetes.io/managed-by
k -n <ns> get sts <name> -o jsonpath='{.metadata.annotations}'     # meta.helm.sh/release-name
```

| Generated workload | Owner | Controller / release |
|---|---|---|
| `ez-otel-central-collector` | `OpenTelemetryCollector/ez-otel-central` | opentelemetry-operator, release `ez-otel` |
| `af-cluster-scheduler` | `AirflowCluster/af-cluster` | `airflow.hpe.com/v1alpha1`, Helm-managed |

Every `ez-*` component (`ez-otel`, `ezai-*`, `ezdata-*`, `ezapp-*`, `ezlicense-*`) is
operator-reconciled the same way. Decision: `ownerReferences` → patch the CR; `managed-by: Helm` →
release values; both → patch the CR *and* fold into values. Both empty → ad-hoc object: nothing
reconciles it back, safe to delete once identified.

## Container path inside a multi-container CR

On `OpenTelemetryCollector` v1beta1, `spec.resources` drives `otc-container`; the vendor
`ezlogcollector` sidecar lives in `spec.additionalContainers[0]` with its own resources block.
Patching `spec.resources` when the alerting container was `ezlogcollector` moved the wrong container
(cut the real collector from 4Gi to 768Mi, left the 95%-memory container untouched). Resolve the path
from the container name, never the field name:

```sh
k -n <ns> get <cr> <name> -o json \
  | jq -r 'paths(type=="object" and .name=="<container>") | join(".")'
# -> spec.additionalContainers.0
```

Then verify **both** containers afterwards, by name, not by position:

```sh
k -n <ns> get sts <generated-sts> \
  -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{" "}{.resources.limits.memory}{"\n"}{end}'
```

And remember `kubectl set resources` without `--containers` applies to EVERY container; always scope
with `--containers=<name>`.

## EzUA label-driven health (Critical tile with no obvious cause)

EzUA app health rolls up every workload carrying `hpe-ezua/app: <app>` + `hpe-ezua/type`; the
console app-discovery reads Deployments/Services only. An orphaned smoke Deployment with the same
labels therefore makes the app tile Critical.

```sh
# everything claiming to belong to the app
k -n <ns> get deploy,sts,svc,pod -l hpe-ezua/app=<app> -o wide
# is it owned by anything / part of a Helm release?
k -n <ns> get deploy <suspect> -o jsonpath='{.metadata.ownerReferences}{"\n"}{.metadata.labels}{"\n"}{.metadata.annotations}'
```

Empty `ownerReferences` + no `meta.helm.sh/release-name` + no Service/CronJob referencing it = ad-hoc
leftover; delete the Deployment **before** its ConfigMap (deleting the ConfigMap first shifts the
failure to `CreateContainerConfigError`). 2026-12-14 case (`f68fe46a`): `harbor-deploy-smoke` in
`applygate-mcp`, image `registry.local/library/nginx:1.25-alpine`. `registry.local` does not resolve on
this cluster — pulls go through `hpeproxy.its.hpecorp.net:8080` and return 502; the real local
registry is `172.28.1.64/ezmeral-common/...`, Harbor ingress
`harbor.pcai-se-ai-application.hst.rdlabs.hpecorp.net`.

## Agent-shell cluster access and log reads

- Agent shells run with `$HOME=$DSH_HOME` (`/home/andrew/.dsh`), so the fish `k`/`kab`/`kllm`/`kapply`
  helpers fail (`stat /home/andrew/.dsh/SSH/G2/g2_kubeconfig.yaml: no such file or directory`), and no
  socks listener is up on `127.0.0.1:1080`. The helpers are still the right thing to hand the user
  for their own terminal. From an agent session use the relay: `k8s-ops__*`, `prometheus__*`,
  `logsearch__*`, `applygate__*` (or the local MCP `mcp_call` fallback). (`62bb21f1`, `340a58f6`,
  `30638825`.)
- `kubectl logs deploy/X` picks only one pod; both pods must be queried individually. In pods with
  an `istio-proxy` sidecar it is the first container, so a log read without `-c <container>` reads
  the sidecar and hides the app logs — the tell is "no diagnostic in logs" when the line is present.
  (`774ae780`, `91a660c0`.)

## Relay server map (granted 2026-12-17; 13 servers / 142 tools)

`prometheus`, `logsearch`, `k8s-ops`, `applygate`, `mm-rag`, `sqlhandler`, `workbench`, `aegis`,
`searxng`, `seaweedfs`, `skills-mcp`, `ezapp-deploy`, `seaborn`. Grants are re-read per request; a
server is only top-level after `pcai_tools({action:"describe", server:"<name>"})` promotes it for the
key. `pcai_tools({action:"list"})` prints the granted catalogue, not your callable list.

## Prometheus/rules RBAC note

The k8s-ops service account is **Forbidden** on `prometheusrules` (verified 2026-12-17), so read rule
expressions with the `prometheus` relay tools (`prom_rules`), not kubectl. Cluster-wide `prometheusrules`
enumeration via the k8s-ops SA also fails; `prom_rules` returns the loaded rules by group/alert name.
