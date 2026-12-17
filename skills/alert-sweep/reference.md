# alert-sweep — reference

Recipes moved out of `SKILL.md` so the sweep procedure stays scannable.

## Changing Alertmanager config — verify all three layers

On PCAI, port-forward is often unavailable, so verify in this order:

1. **Did the operator merge it?** The mounted artifact is the *generated* secret, and its key is
   **gzipped** — the single most common reason a verification command returns nothing:

   ```sh
   k -n prometheus get secret <name>-generated \
     -o jsonpath='{.data.alertmanager\.yaml\.gz}' | base64 -d | gunzip | grep -A4 <marker>
   ```

   Requesting `.data.alertmanager\.yaml` (no `.gz`) returns an empty string, `base64 -d` yields
   nothing, and `yaml.safe_load` returns `None` — surfacing as a confusing
   `TypeError: NoneType object is not subscriptable` rather than "key not found".

2. **Did Alertmanager load it?** Definitive, and needs no port-forward because `amtool` runs inside
   the pod and queries the live API:

   ```sh
   k -n prometheus exec <alertmanager-pod> -c alertmanager -- \
     amtool --alertmanager.url=http://localhost:9093 config show | grep -A6 <marker>
   ```

   This returns what the process is actually running. If the new config was rejected it returns the
   **previous** config — which looks like success unless you grep for a marker unique to your change.

3. **Did it reload, and did it succeed?** `k -n prometheus logs <pod> -c config-reloader --tail=20`
   shows `Reload triggered` with a timestamp; `alertmanager_config_last_reload_successful` and
   `time() - alertmanager_config_last_reload_success_timestamp_seconds` confirm the outcome. A stale
   timestamp (days, not minutes) means no reload happened at all.

Alertmanager config lives in a **Secret**, which applygate refuses unconditionally — so this class of
change always needs Helm values or an admin, never the apply path.

## Enumerate PrometheusRule copies before claiming a fix

A `PrometheusRule`'s namespace is irrelevant to whether it fires: `ruleNamespaceSelector: {}` loads
rules from every namespace whose object carries the `ruleSelector` label. Consequences: (a) a rule
deployed into a tenant namespace because that namespace happened to be the only applygate-allowlisted
one fires cluster-wide; (b) later deploying the "real" copy into `prometheus` creates a **duplicate,
not a replacement** — Prometheus evaluates both and the *old* thresholds are what you see firing.

```sh
k get prometheusrules -A -o json | jq -r '.items[]
  | select(.spec.groups[].rules[]?.alert == "<AlertName>")
  | "\(.metadata.namespace)/\(.metadata.name)"'
```

Two rows means delete one. The 2026-11-16 sweep found the predictor ladder duplicated across
`project-user-<user>` and `prometheus` exactly this way. If kubectl is unavailable (agent shell, or the
k8s-ops SA is Forbidden on prometheusrules), use `prom_rules` from the `prometheus` relay.

## Recalibrating a ladder vs an inhibit rule

An inhibit only suppresses while the *source* alert is firing. Move the warning from `> 80` to `> 90`
and a workload sitting at its 81% plateau stops tripping the source — so the inhibit never engages and
the generic alert it was supposed to suppress keeps notifying. The two changes are not independent.
For plateaued classes use a **route to a `null` receiver** instead, which does not depend on ladder
state:

```yaml
routes:
- matchers:
  - alertname = "Container has a high memory usage"
  - container = "kserve-container"
  receiver: "null"
```

Keep the generic rule evaluating (still visible in the UI); only notification is suppressed. Check the
blast radius before shipping — `count(ALERTS{alertname="...",container="kserve-container"})` should
return exactly the plateaued pods and nothing else.

## The 0-valued expression trap

An alert expression that evaluates to `0` still fires: Prometheus fires on any **non-empty** result, and
the value is irrelevant. Example (fires permanently on any pod that recently started):

```promql
kube_pod_status_reason{reason="Evicted"} * on(namespace,pod) kube_pod_labels
  and on(namespace,pod) (increase(kube_pod_status_phase{phase="Running"}[10m]) > 0)
```

kube-state-metrics emits `0` for all reason values, so the series exists for every pod. The tell: the
alert fires, but querying its components with `== 1` returns nothing. Fix: append `> 0` to the final
expression.

## Historical 2026-10-09 sweep findings (pattern reference; blocked on allowlists)

- `TargetDown` `logbook/logbook` — NetworkPolicy `logbook-loki-ingress` allowlists only
  grafana/monitoring namespaces; Prometheus runs in ns `prometheus` → scrapes dropped at exactly the
  10s timeout, Loki pods healthy. Ready patch `scratch_workspace/logbook-loki-ingress-prometheus-allow.yaml`
  (adds the prometheus namespaceSelector) — blocked on `APPLYGATE_ALLOWED_NAMESPACES += logbook`.
- Job `word-count-spark-submit` (ns `project-user-ashish-kumarj`) ImagePullBackOff — TLS handshake
  timeout to the internal harbor registry; delete blocked on allowlist += that ns.

## Relay server map (granted 2026-12-17)

`prometheus`, `logsearch`, `k8s-ops`, `applygate`, `mm-rag`, `sqlhandler`, `workbench`, `aegis`,
`searxng`, `seaweedfs`, `skills-mcp`, `ezapp-deploy`, `seaborn`. `pcai_tools({action:"describe",
server:"<name>"})` promotes a server for the key; direct `<server>__<tool>` calls are top-level only.
Local MCP fallback (`tools["mcp__pcai-llm-gateway__mcp_call"]`) is callable only inside `run_code`.
