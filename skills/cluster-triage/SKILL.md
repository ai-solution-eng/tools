---
name: cluster-triage
description: Use when something is wrong in the cluster — an alert fired, a pod is unhealthy, a service is down, or the user asks "what's going on / is anything broken". Covers the prometheus → logsearch/k8s → applygate ops loop and the fail-closed apply contract. Do NOT use for GPU serving-config changes (that is gpu-serving-change) or for "is my fix deployed" (that is release-verify).
---

# Cluster triage

## The ops loop

**Prometheus says WHAT. logsearch + k8s say WHERE/WHY. applygate FIXES.** Never skip a stage, and never
jump from "an alert fired" straight to "I'll patch it"; the loop is also the reporting order:
symptom → evidence → cause → fix.

1. **WHAT (prometheus)** — is anything wrong, and what is the exact condition that fired?
2. **WHERE/WHY (logsearch + k8s-ops)** — which pod/node/namespace, and what do its own logs and events say?
3. **FIX (applygate)** — only after 1 and 2, and only through the plan/apply contract below.

For a sweep of many alerts use **alert-sweep**; stuck Terminating pods → **undeletable-pods**; GPU serving
config → **gpu-serving-change**.

## Tool names — relay first, local MCP fallback

Two surfaces onto the same gateway, BOTH mounted as of 2026-12-17 (AGENTS.md owns the contract):

- **Relay (preferred; direct top-level calls):** `<server>__<tool>` — `prometheus__prom_alerts`, `k8s-ops__triage`,
  `logsearch__search_logs`, `applygate__plan_apply`. Two underscores; the server keeps its hyphens. If a server is
  not in your tool list, promote it once with `pcai_tools({action:"describe", server:"<name>"})`; promotion is
  stored per API key in Postgres (`tool_promote_ttl_s=3600`, rolling on each relayed request) and survives gateway
  restarts. `pcai_tools({action:"list"})` shows the granted catalogue (2026-12-17: 13 servers / 142 tools); granted
  ≠ offered — your callable tool list is the truth. A missing relay tool means describe it again, never "wrap it in
  `run_code`": `tools.<server>__<tool>` always raises a bare TypeError.
- **Local MCP client (fallback; inside `run_code` only):** `tools["mcp__pcai-llm-gateway__mcp_call"]` with
  `{server, tool, arguments}` (two-tool mode; `mcp__pcai-llm-gateway__mcp_catalog` for discovery), same gate chain.
  Use it when a relay tool is missing or un-promoted, or a program needs gateway data. `mcp__pcai-llm-gateway__*`
  names never exist at top level. Do not call both surfaces for the same effect.

## Procedure

1. `prom_alerts` — the first call for "is anything wrong?". Read severity, labels, and how long it has been active (a
   9-day-old firing is a different animal from a 90-second one).
2. `prom_rules` (`state: "firing"`, `search: "<name>"`) — get the **exact `expr` and threshold** that fired. Never
   reason about an alert whose expression you have not read. (`prom_rules` works even where the k8s-ops SA is
   Forbidden on prometheusrules — see `reference.md`.)
3. `prom_query` / `prom_query_range` — confirm the condition with your own numbers. Use `prom_query_range` for
   anything with a shape (leaks, sawtooth, plateau, "it keeps restarting"): **a restart wants the memory CURVE, not
   one sample.** `prom_series` / `prom_label_values` discover real label sets instead of guessing selectors.
4. `k8s-ops triage` (`namespace`) — one call gives the attention list (restarts, not-Ready, OOMKilled/CrashLoopBackOff,
   failing probes), pods, workloads ready-vs-desired, recent Warning events, and PVC states. Narrow with `app=`.
5. `logsearch count_matches` — "where is this error coming from?" Ranked per-pod counts for one pattern; do this
   **before** pulling full logs. Then `logsearch search_logs` — fan-out regex across the namespace, merged
   chronologically with `podname/container:` provenance; this is the read that produces citable evidence.
6. `logsearch get_pod_logs` (or `k8s-ops get_pod_logs`) — one known pod's tail. **`previous: true` for a crashed
   container** — the first move for a CrashLoopBackOff pod whose current container has nothing to say.
7. **Only now** consider a fix. If the cause is a stale image, hand off to **release-verify**.

For node/GPU symptoms use `k8s-ops cluster_health`, `get_resource("nodes")`, and the DCGM series (`GPU_UTIL`,
`FB_USED`/`FB_FREE`, `XID_ERRORS`, `NVLINK_BANDWIDTH_TOTAL`). Workload attribution labels are
**`exported_namespace` / `exported_pod` / `exported_container`** — plain `pod`/`namespace` attributes the metric to
the exporter itself.

## The evidence rule

**Quote evidence; never recall it.** Cite the log line, event, or metric series verbatim, with its source. A model
may never override a log line, a dry-run result, or a file's contents.

- Bad: "the pod looks like it's OOMing." Good: `OOMKilled` in the pod status, plus the quoted line
  `torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 1.49 GiB` from the previous container, plus restart
  count and timestamp. If you cannot quote it, you have not established it — go read it, or say you could not.
- **A subagent's finding is a hypothesis until reproduced.** Reference incident (2026-10-02): 26/26 lead spot-checks
  held, but 2 subagent over-claims were corrected. Reproduce before reporting.

## Making a change — applygate is fail-closed

Any manifest change goes through the plan/apply contract. There is no shortcut.

1. **`plan_apply` FIRST — always a dry-run** (`dry_run=All`): nothing is created, patched, or deleted. No flag turns a
   plan into a mutation; `force` is accepted but never changes the plan.
2. **Read the per-document verdicts.** The result carries `manifest_sha256` — the sha256 of the EXACT planned bytes.
3. **`apply_manifest` with `confirm_apply: true` and the plan sha.** D11 binds the write to the planned bytes: the call
   must carry the plan sha (or reference it from session state), and it must match both this call's manifest bytes and
   the recorded plan. A missing plan or tampered bytes **refuses by default**. Then **verify** with
   `get_resource_status` — do not assume the apply took.

Refusals are **fail-closed and are not bugs to work around**: a non-allowlisted namespace is refused (default-deny),
**`Secret` and cluster-scoped kinds are refused unconditionally**, and `delete_resource` needs `confirm_delete: true`
within the same namespace/kind guardrails. A refusal is the answer — do not hunt for a bypass flag or edit around it.

## RCA is a genuine ensemble

The two ensemble cells are **peers**, not student/teacher — on the reference benchmark (kube RCA) they scored
**51% vs 47%**. Run **one** derivation first; **run both only when the first pass fails to converge** — a disagreement
you can adjudicate, or evidence that contradicts itself. Adjudicate point-by-point **against machine evidence**,
never by which output sounds more confident (see **cross-validate**). Per-namespace **read-only verification
subagents** are the established pattern for fleet sweeps (8 used 2026-09-10); say read-only in their prompt.

## Platform traps (each has burned time before)

- **A scheduler-stamping admission policy makes LABELED cron pods undeletable.** A platform policy
  (`failurePolicy=Fail`) selecting pods by label and stamping `spec.schedulerName` on every admission: a pod not
  already carrying that schedulerName fails every update, so the job-tracking finalizer is never removed and the Job
  never completes (145 cron ticks suppressed in the reference deployment). **Cron pods must stay unlabeled**; those
  labels exist for the platform console's app-discovery, which reads **Deployment/Service only**. A console
  **"Unknown" card** = that app-discovery **label match** failed — the badge is **not** computed from live probes,
  policyreports, or pod health.
- **An EzUA `Critical` tile is LABEL-DRIVEN, not a health probe.** Any workload carrying `hpe-ezua/app: <app>` +
  `hpe-ezua/type` counts toward that app's tile — including an **orphaned ad-hoc smoke Deployment**. 2026-12-14
  (`f68fe46a`): `harbor-deploy-smoke` in `applygate-mcp` (generation 1, no ownerRefs, no Helm annotations) made the
  `applygate-mcp` tile Critical; its `registry.local/library/nginx:1.25-alpine` was ImagePullBackOff because
  **`registry.local` does not exist on this cluster** (pull-through proxy 502s) — the real local registry is
  `172.28.1.64/ezmeral-common/...`, Harbor ingress `harbor.pcai-se-ai-application.hst.rdlabs.hpecorp.net`. A Critical
  tile with no obvious cause → enumerate everything matching the app labels; empty `ownerReferences` AND Helm
  annotations = nothing reconciles it back, so it is safe to delete (Deployment **before** its ConfigMap).
  Commands: `reference.md`.
- **`/metrics` is per-process.** A multi-worker server (e.g. gunicorn with N uvicorn workers) registers
  `prometheus_client` counters per-PROCESS: **one scrape shows only the counters of the worker that served it**
  (search counters can look empty right after a search). Check the deployment's worker count; scrape repeatedly or
  aggregate; the proper fix is multiproc mode (`PROMETHEUS_MULTIPROC_DIR`) or a sidecar.
- **`imagePullPolicy: IfNotPresent` + mutable tags explain most "my fix isn't there" reports** — hand off to
  **release-verify**. Reads are namespace-scoped: check the RBAC trio for the namespace before concluding "no access"
  is a bug.
- **An operator- or Helm-owned object silently reverts your patch.** `kubectl set resources` / `kubectl patch`
  reports success, the rollout completes, and minutes later the value is back. This is **not** a failed patch — the
  object is *generated* and its controller reconciles from a higher layer. Read the owner chain first:
  `ownerReferences` names a **CR** → patch the CR spec; `managed-by: Helm` → the change belongs in release values;
  both → patch the CR *and* fold it into values, or the next `helm upgrade` erases it. Every `ez-*` component
  (`ez-otel`, `ezai-*`, `ezdata-*`, `ezapp-*`, `ezlicense-*`) is operator-reconciled. If `ownerReferences` AND Helm
  annotations are **both empty**, the object is ad-hoc — nothing reconciles it back (safe to delete once you know
  what it is). G2 ownership pairs + `jsonpath` commands: `reference.md`.
- **A CR top-level `spec.resources` is NOT necessarily the container you are chasing.** Multi-container CRs commonly
  drive only the *primary* container from a top-level field and carry extras in a list (on `OpenTelemetryCollector`
  v1beta1, `spec.resources` → `otc-container`, while the `ezlogcollector` sidecar lives in
  `spec.additionalContainers[0]`). Resolve the path from the container name, never from the field name, then verify
  **both** containers by name — recipe in `reference.md`.
- **`kubectl set resources` without `--containers` applies to EVERY container in the pod.** On a two-container pod
  that silently rewrites a 4Gi sidecar to your new value. Read the container list first and always scope it with
  `--containers=<name>`. The failure is invisible in the output — the command says `updated` either way.

## Gotchas

- **The fish `k`/`kab`/`kllm`/`kapply` helpers do NOT work in an agent shell:** `$HOME` is `$DSH_HOME`
  (`/home/andrew/.dsh`), so the G2 kubeconfig is missing, no socks listener is up, and `fish -c 'k get ns'` fails with
  `no such file or directory: g2_kubeconfig.yaml`. The helpers are for commands you hand the **user**; for cluster
  work from an agent session use the relay cluster tools (`k8s-ops__*`, `prometheus__*`, `logsearch__*`,
  `applygate__*`) or the local MCP fallback. Do not hunt for another kubeconfig. (`62bb21f1`, `340a58f6`, `30638825`.)
- **`kubectl logs deploy/X` hits only ONE pod** — query each pod individually; and **`istio-proxy` is the first
  container** in many meshes, so logs read without `-c <container>` come from the sidecar, not your app. Symptom:
  "the diagnostic line is missing from the logs" when it is actually in the app container. (`774ae780`, `91a660c0`.)
- `prom_query` rate windows need **≥2× the scrape interval** — for a 30s scrape use `rate(...[2m])` or wider, or you
  will read noise as signal. `run_kubectl` is **read verbs only** (`get`, `describe`, `logs`, `top`, `explain`,
  `api-resources`, `api-versions`, `cluster-info`, `version`, `auth`, `events`); connection/impersonation flags are
  rejected.
- `exec_in_pod` is opt-in and narrow: the pod must carry `k8s-mcp.io/exec="true"`, the namespace must be on the exec
  list, and only allowlisted binaries run (`ps`, `ls`, `cat`, `tail`, `head`, `grep`, `df`, `du`, `free`, `ss`,
  `netstat`, `ip`, …) — no shells/interpreters/`curl`/`wget`. Check `check_rbac("create", "pods/exec", namespace)`.
- A "down" service is often a **wrong probe port** — the `TargetDown` pattern recurs across users' predictors. `/tmp`
  does not persist between bash calls: every verification must be one self-contained call. Never run
  `git checkout`/`restore`/`clean`/`stash` while investigating (see **guard-uncommitted-work**).
- **Verify "did my change stick?" by re-reading the object, not the command exit status.** `set resources` and `patch`
  print success for a change a controller reverts seconds later. Re-read the generated workload spec after a
  reconcile interval, not the CR you just wrote.

Supporting detail: `reference.md` beside this skill has the G2 owner-chain commands, the container-path finder,
the EzUA-label query, the agent-shell/log-read notes and the relay server map.

## Deployment values to resolve locally

Examples, not defaults: resolve your own equivalents (see PORTABILITY.md) before using any of them.

- Gateway relay: promote with `pcai_tools({action:"describe", server:"<name>"})`, then call `<server>__<tool>`
  directly; local MCP fallback only inside `run_code` (see "Tool names"). Servers granted 2026-12-17: `prometheus`,
  `logsearch`, `k8s-ops`, `applygate`, `mm-rag`, `sqlhandler`, `workbench`, `aegis`, `searxng`, `seaweedfs`,
  `skills-mcp`, `ezapp-deploy`, `seaborn`.
- Namespaces: app `mm-rag`; MLIS/KServe predictors in `project-user-<you>`.
- Platform: "G2" cluster with an EzUA console; scheduler-stamping admission policy
  `assign-custom-scheduler-for-ezua-user-vendor-pods` (`failurePolicy=Fail`) selecting on the `hpe-ezua/type` label;
  console app-discovery keys `hpe-ezua/type: vendor-service` + `hpe-ezua/app: <chart-name>`.
- Web server: gunicorn with 4 uvicorn workers (per-process `/metrics`).
- Sweep calibration: alert count 123 → 68; a TSDB compaction quarantine (28 orphan blocks); a rule-eval
  `on(namespace,pod)` join bug; a node-exporter DaemonSet roll. (Sweep procedure: **alert-sweep**.)
