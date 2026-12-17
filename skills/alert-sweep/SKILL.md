---
name: alert-sweep
description: Use when running a periodic Prometheus alert sweep, asked to "do a sweep" or produce a prioritized remediation report, or when deciding which alerts to publish vs suppress (alert hygiene, tuning, cache-tiered inference workloads that legitimately run near their limit). Companion to cluster-triage; NOT for GPU serving-config changes (gpu-serving-change) or one broken pod (cluster-triage).
---

# Prometheus sweep

## The sweep loop

**Alerts → clusters → report.** A sweep is not forty separate incidents: most alert storms
collapse into a handful of root causes plus known noise. The job is to find the real signal,
verify each cluster with the **cluster-triage** loop, and hand back one prioritized report.
Nothing is mutated without the plan/apply contract.

1. `prom_alerts` — the first and only broad call. Capture severity, labels, and **active-since
   duration** (a 10-day-old firing is a different animal from a 90-second one — old + otherwise
   healthy usually means monitoring-config drift, not an outage).
2. **Cluster related alerts into defects.** Group before investigating: one stuck Job yields
   `KubeJobNotCompleted` + `KubeContainerWaiting` + a pod-level waiting alert — three alerts,
   one defect. One misconfigured scrape yields `TargetDown` + phantom "service down" reports.
   Target list: usually ≤10 defects behind dozens of alerts.
3. For each defect, run the cluster-triage loop (WHAT → WHERE/WHY → FIX): `prom_rules` for the
   exact `expr` that fired, `prom_query_range` for anything with a shape (leak vs plateau vs
   sawtooth — a plateau and a slow climb are opposite remediations), `k8s-ops triage`,
   `logsearch count_matches` then `search_logs`. Quote evidence; never recall it.
4. **Prioritized report** (below). Apply nothing without the plan/apply contract.
5. Re-sweep on a cadence even when nothing is on fire — calibration on the reference deployment
   went 123 → 68 alerts and surfaced a TSDB compaction quarantine and a node-exporter DaemonSet roll.

## Report format

- **P1 act now** — active damage or self-escalating (near-OOM, data dropped, jobs stuck burning
  retries). Symptom → evidence (quoted) → cause → remediation. Say what is BLOCKED and on what.
- **P2 schedule** — chronic throttling, capacity headroom, expirations with dates.
- **P3 noise/expected** — policy working as designed, info-severity. Naming these explicitly is
  what keeps the next sweep fast.
- End with the decision the human owes you (apply/delete/allowlist), never a silent mutation.

## Changing Alertmanager config (verify all three layers)

Alertmanager config lives in a **Secret**, which applygate refuses unconditionally — this class of
change always needs Helm values or an admin, never the apply path. A successful `kubectl apply`
proves none of three things: that the operator merged the config, that Alertmanager loaded it, and
that the reload succeeded. The three verification commands (including the gzipped
`<name>-generated` secret key that silently returns nothing) are in `reference.md`.

## Alert hygiene — publish growth, not steady state

Some workload classes **legitimately pin near their memory limit**. Any cache-tiered inference
server does: a host-side KV cache tier that writes through until the host tier fills (HiCache),
or an embedded KV/engram table that grows to its configured budget. For these the **plateau IS
the healthy steady state**. A generic absolute threshold (>80% of limit for 300s) fires
chronically on them — that is noise, and chronic criticals train humans to ignore alerts.

| Workload class | Generic absolute-% memory alert | Publish instead |
|---|---|---|
| HiCache predictor (write-through host KV cache tier) | suppress / inhibit | growth ladder (below) |
| Embedded KV / engram table sized to a budget | suppress / inhibit | growth ladder (below) |
| Everything else | keep as-is | — |

The replacement is an escalation **ladder** scoped to the workload class (container + namespace
selector, not pod name):

- **warning — growth detector**: usage sustained **above the known plateau** with a `for:` dwell
  (answers "is the cache growing, or is this just plateau?" — a 10m dwell absorbs long-context
  bursts).
- **critical — near-limit**: usage above ~95%. cgroup OOM happens at 100%, so this is the
  actionable one for the plateaued class.

Plus an **Alertmanager inhibit rule** (or a route to `null`, see Gotchas) so the generic
container-memory alert stops double-firing on the same pods. Deploy as a `PrometheusRule` labelled
to match the Prometheus CR's `ruleSelector` (discover the label — do not guess), then verify against
live data that the plateaued workloads produce ZERO firing at their known plateaus. **Replace,
don't delete**: the generic alert is correct for every other container in the cluster.

## Classify before you recommend — leak, plateau, or undersized

A container-memory alert tells you the ratio crossed a line. It does NOT tell you which of three
defects you have, and the remedy differs for each. **Always pull a 7-day range query before
writing a remediation.**

| Shape of the 7-day series | Diagnosis | Remedy |
|---|---|---|
| Monotonic climb, near-constant increment | **Leak** | Raise the limit AND compute the OOM ETA. State the days it buys. Report upstream; a bump alone moves the cliff. |
| Flat band, limit close to the band | **Undersized limit** | Raise it once. Nothing else is wrong. |
| Slow climb that plateaus | Growth to a budget | Usually healthy — the ladder handles it. |

2026-10-29 G2: `csi-vast-plugin` read 842→989 MiB over 7 days (+21 MiB/day) against a 1 GiB
limit — a leak with ~1.7 days to OOM, which "96.9%" alone did not convey. Same sweep,
`ezlogcollector` read a flat 489 MiB against 512 MiB — undersized, not leaking. Two
identical-looking criticals, two different answers. Range at a **6h step**: enough for a slope,
cheap to read; 15s steps bury the shape and blow the output cap.

## Ladder calibration — anchor BOTH rungs to the measured plateau

Critical must sit **above the measured plateau of the highest-sitting member — never at a round
number.** 2026-10-29: the deployed ladder fired critical at `> 90%` while glm-53-flash's measured
plateau was 90.5 → 92.3 → 92.0. It had been firing for 3 days and could never clear — exactly the
permanent-critical failure the hygiene section exists to prevent.

**Anchor the warning/growth rung the same way.** On 2026-12-17 `MlisPredictorMemoryWarning`
(`> 90%` for 600s) was firing on Qwen4-35B-A3B (`qwen4-35b-a3b-fp8-predictor-…`, ns
`project-user-andrew-bydlon`, limit 256Gi), whose 7-day series is a flat **93.6–94.4%** band
(current 94.10%) — the warning rung is BELOW the measured plateau, so its 600s dwell can never
clear and "growth past the known plateau" is false for that pod. The generic `Container has a high
memory usage` critical (`> 80%` for 300s) was firing on the same pod at the same time: a permanent
warning plus a duplicate critical. The rules have no namespace selector (they cover every
`kserve-container` pod cluster-wide; only Qwen4 was above 90% then). Measure the plateau of every
workload class, then place **both** warn and crit above it; when the plateau leaves no room between
the rungs, re-anchor both or route the generic to `null` instead of shipping a rung that never clears.

## The fail-closed apply contract (same as cluster-triage)

Plan first (`plan_apply` is always a dry-run), read the per-doc verdicts, then
`apply_manifest(confirm_apply: true, plan_sha256)`, then verify with `get_resource_status`.
Refusals are answers, not bugs: non-allowlisted namespace → default-deny; `Secret` and
cluster-scoped kinds → unconditional refusal; deletes need `confirm_delete: true`. Do not hunt
for a bypass flag; do not edit around a refusal.

**Blocked-remediation pattern** (the common sweep outcome — sweep rights exceed apply rights):
write the exact ready-to-apply manifest to the workspace with a TO APPLY header — only-change vs
live object, the allowlist extension needed, the apply sequence, and the post-apply verification
query. Re-validate it against the live object on every later sweep (generation number /
resourceVersion tells you whether it drifted) before trusting it.

## Gotchas

- **`scrape_duration_seconds` pinned at exactly the scrape timeout** (10.0016 for a 10s timeout) means
  the scrape is silently **dropped**, not refused — think NetworkPolicy first. Check where the scraper
  runs vs what the policy allowlists (a namespaceSelector naming `monitoring` does nothing for a
  Prometheus in a `prometheus` namespace). Conversely, `scrape_samples_scraped == 0` with a fast
  duration is NOT a network block: the connection completed and the endpoint returned nothing
  parseable — wrong `metricsPath` or an empty `/metrics`. The two are indistinguishable in `up==0` and
  share no remedy; check the duration first; confirm no NetworkPolicy via
  `count by (namespace) (up{job="<job>"} == 0)`.
- An `up==0` with healthy pods and clean app logs for days = scrape-config mismatch (wrong port,
  missing namespaceSelector, relabel drift). Fix the monitoring config; do not restart the app.
- `KubeCPUOvercommit` can disagree with a naive requests-vs-allocatable sum — the rule's formula may
  scope differently; read the `expr` before quoting a number.
- ImagePullBackOff with `TLS handshake timeout` to an internal registry is an environment fault
  (reachability/clock/proxy), not a bad tag — retries will not fix it; a 10-day-old Job with thousands
  of pull attempts proves it. DaemonSet log/telemetry agents restarting in pairs are a shared defect
  (OOM or rejected upstream), not two incidents.
- **A generic alert and a purpose-built ladder can both cover the same pods.** 2 of 7 generic firings in
  the 2026-10-29 sweep were exact duplicates; on 2026-12-17 the generic 80% critical and
  `MlisPredictorMemoryWarning` fired together on Qwen4-35B-A3B. That is duplication, not corroboration —
  inhibit or route the generic; do not delete it.
- **Do not patch a ClusterPolicy/alerting object you have not read.** `patched (no change)` means the
  value was already there; read the live object, then work out why it is not matching — the fix is
  usually in the object's *selectors*, not its values.
- **`PrometheusRule` duplicates are invisible from one namespace** — a second copy is a duplicate, not a replacement,
  and the old thresholds are what fires. Enumerate via `prom_rules` (the k8s-ops SA is **Forbidden** on
  `prometheusrules`, verified 2026-12-17); the jq recipe is in `reference.md`.
- **An alert expression that evaluates to `0` still fires** — Prometheus fires on any non-empty result. A join like
  `kube_pod_status_reason{...} * on(...) ... and on(...) (increase(...) > 0)` yields a 0-valued series for every pod.
  Tell: the alert fires but components queried with `== 1` return nothing. **Fix: append `> 0`** (example in `reference.md`).
- **Recalibrating a ladder upward silently disables an inhibit sourced from it** — an inhibit suppresses only while
  its source fires. For plateaued classes route the generic to a `null` receiver instead; YAML and the blast-radius
  query are in `reference.md`.

## Deployment values to resolve locally

- **Relay:** promote with `pcai_tools({action:"describe", server:"<name>"})`, then call
  `<server>__<tool>` directly. Local MCP fallback (`tools["mcp__pcai-llm-gateway__mcp_call"]`) only
  inside `run_code`. Servers granted 2026-12-17: 13 / 142 — `prometheus`, `logsearch`, `k8s-ops`,
  `applygate`, `mm-rag`, `sqlhandler`, `workbench`, `aegis`, `searxng`, `seaweedfs`, `skills-mcp`,
  `ezapp-deploy`, `seaborn`.
- **Current predictors** (live 2026-12-17 16:13Z, `kserve-container`, cluster-wide): `project-user-andrew-bydlon` →
  Qwen4-35B-A3B (`qwen4-35b-a3b-fp8-predictor-…`, 256Gi limit, `mem-fraction-static 0.85`, flat 93.6–94.4% 7d) and
  DeepSeek-V4.1-Flash-1214 (`deepseek-v41-flash-offload-predictor-…`, 950Gi limit, ~75% plateau);
  `project-user-jeff-oxenberg` → Inkling-2-Small (`inkling-2-small-predictor-…`, 835Gi limit, ~38%). `glm-53-flash`
  and `qwen-38-27b` no longer serve: GLM-5.3-Flash retired 2026-11-23 and Qwen3.8-27B was replaced 2026-12-10
  (`82438505`, `363ae6b6`); a 7d query shows qwen-38-27b only at the start of the window and no glm-53-flash at all.
- **Ladder (live):** `MlisPredictorMemoryWarning` (`> 90%`, 600s, warning) and
  `MlisPredictorMemoryCritical` (`> 95%`, 300s, critical), no namespace selector. On 2026-12-17 the
  warn fired permanently on Qwen4's ~94.1% plateau and the generic 80% critical fired alongside it —
  see "Ladder calibration".
- DeepSeek-class deployments: engram KV table — same ladder treatment.
- Historical 2026-10-09 sweep findings and the PrometheusRule/inhibit recipes: `reference.md`.
