---
name: gpu-serving-change
description: Use when changing GPU serving config (mem-fraction, KV cache dtype, speculative decoding, attention/MoE backend) or diagnosing an OOM, failed boot, or serving regression on a self-hosted GPU inference deployment. Do NOT use for generic pod/alert triage — that is the cluster-triage skill.
---

# GPU serving change

Applies to **any** model on any GPU fleet. Current-fleet values (live 2026-12-17) are under "Current fleet";
the GLM-5.3-Flash/DFLASH worked example, boot ledger, node runbooks and GLM-era roadmap are in `reference.md`
— **historical** (pre-Inkling, pre-1214): policy and arithmetic carry, literals do not.

## THE KERNEL RULE — read before touching any backend/dtype flag

**dtype/backend constraints follow the KERNEL, not the GPU.** A recipe validated on one accelerator family is not
evidence for another.

| Backend | Kernel family / silicon | On Hopper (SM90, e.g. H200) |
|---|---|---|
| `fa4` | **Blackwell SM100/SM12x** | **WRONG — do not use** |
| `fa3` | Hopper | **use this** (SGLang does end-to-end FP8 attention on SM90 with fa3) |
| `triton` | fallback | if `fa3` rejects the draft pattern; `flashinfer` after that |

A model card that said **`fa4`** was a Blackwell recipe (same trap as the GB300-only `deep_gemm` recipe); on Hopper
the value is `--speculative-draft-attention-backend fa3`. Before pasting any backend/dtype value from a card, ask
which kernel family validated it.

## Serving is arithmetic, not vibes

- Every image is **digest-pinned**; every boot has a recorded **memory ledger**; **every OOM is root-caused** — "it
  OOM'd" is not a finding; a retry without a cause is a coin flip.
- **A negative mem-usage line VOIDS the datapoint.** `Load weight end. mem usage=-8.91` means the planner sized pools
  against a transient drain window from a dying predecessor — the boot is poisoned; never cite its KV-pool numbers.
  Clean-boot tells (historical reference model, GLM-5.3-Flash/DFLASH, 4×H200): `Load weight begin. avail mem=137.96`
  **and** `Load weight end. mem usage=+72.61`.
- **"Ready-state free is a snapshot, not a floor — keep ≥5 GB."** The allocator reserves for every new shape
  production throws; DeepGEMM workspaces are per-shape and fragmentation accumulates. "13.51 GB available at ready"
  can sit at ~2 GiB/rank under load.
- **Graph memory scales super-linearly.** Treat growth as ~linear in the **SUM of captured batch sizes**, not the
  count of sizes. **Measure before deciding** — a measurement tool was wrong once: its KV model was corrected only
  after the operator challenged it. If a measurement contradicts your model, suspect the model.

## mem-fraction is a RESERVE, not a usage target

On a hybrid-pool planner: `leftover_after_pools ≈ (1 − mem_fraction) × 139.81 GB`
(`available_bytes = fraction×TOTAL − static_usage`). The intuition is inverted — **lowering** mem-fraction *frees*
boot headroom for graphs and autotune transients. Historical reference ladder (GLM-5.3-Flash/DFLASH, 4×H200):
`0.85 / 256` died in warmup autotune; `0.80` and `0.75` died in decode capture (18.34 GiB in graph pools); `0.70` was
**Ready**, 17.5 GB/GPU headroom, KV full pool 8.74M tokens. Boot ledger to budget against: weights+engram+draft
74.7 GB/rank; eager warmup+tuners ≈11.2; verify graph pools 18.34 GiB (deterministic); decode graph pools ≈6–12;
boot runtime ≈36–42 GB.

## Current fleet — what the live serves actually run (verified 2026-12-17)

- **DeepSeek-V4.1-Flash-1214** — `deepseek-v41-flash-offload-predictor-…`, `project-user-andrew-bydlon`, 4×H200,
  request 800Gi / limit 950Gi, `lmsysorg/sglang@sha256:02dea624…`: `--model-path deepseek-ai/DeepSeek-V4.1-Flash-1214`,
  `--served-model-name deepseek-v4.1-flash`, `--tp-size 4 --ep-size 4`, `--mem-fraction-static 0.8`, `--hicache-ratio 3`
  (mooncake), **DSPARK** spec decode, `--engram-config {"placement":"cpu"}`,
  `--preferred-sampling-params {"temperature":1.0,"top_p":1.0}`; ~75% memory plateau. Swapped in place 2026-12-14
  (same architecture; `4530360b`).
- **Qwen4-35B-A3B** — `qwen4-35b-a3b-fp8-predictor-…`, `project-user-andrew-bydlon`, 1 GPU, request 192Gi / limit
  256Gi, `lmsysorg/sglang@sha256:a574b8c4…`: `Qwen/Qwen4-35B-A3B-FP8`, `--tp 1`, `--mem-fraction-static 0.85`,
  `--hicache-ratio 3`, NEXTN spec (3 steps / 4 draft tokens). **Near its memory limit: flat 93.6–94.4% over 7 days
  (94.10% at 2026-12-17 16:13Z)** — a legitimate plateau that permanently trips the 90% warning rung; see
  **alert-sweep**.
- **Inkling-2-Small** — `inkling-2-small-predictor-…`, `project-user-jeff-oxenberg`, 4 GPU, limit 835Gi,
  `jeffoxenberg/sglang@sha256:18b17e6a…` (personal dev image): `thinkingmachines/inkling-2-small`, `--tp 4 --ep 4`,
  DSPARK, `--hicache-ratio 4`, `--max-running-requests 32`, `--grammar-backend xgrammar`, `--tool-call-parser inkling2`
  — **no `--enable-auto-tool-choice`** (`30638825`). ~38% memory.
- **No longer served:** `GLM-5.3-Flash` (retired 2026-11-23, replaced by Inkling-2-Small), `DeepSeek-V4.1-Flash-1017`
  (→ `-1214`, `4530360b`), `Qwen3.8-27B` (→ `Qwen4-35B-A3B` 2026-12-10, `82438505`, `363ae6b6`). Do not copy retired
  literals to the new models.

## Change procedure

1. **State the ledger first** — expected weights / pools / graphs / runtime, and the boot lines that confirm each. If
   you cannot, you are guessing.
2. **One variable per boot.** Pin the image digest; change mem-fraction OR a kernel flag OR a pool ratio — not several.
   **Drain-check before the new boot** (below).
3. **Read the boot ledger, not the "Ready"** — a negative mem-usage line voids the run; drain, re-boot. **Load-test the
   edge** at target concurrency, watch for `CUDACachingAllocator` warnings, record it.

## Hardware ops — drain-check mandate

**After ANY pod OOM/crash on shared GPUs, do a DCGM/`nvidia-smi` drain check before the replacement boots** —
residue corrupts **both** scheduling and pool accounting. Teardown can take 4–14 min while KServe restarts the pod
~1 min after death → collision crashloops. Deterministic path: **scale to 0, confirm drain (~500 MB/GPU), then scale
up**; target only **your own** GPUs (nodes are shared). A boot whose "avail mem" is far below clean (74 GB vs 138 GB)
is the teardown race: void the run, it is not a verdict on the config. Drain-gate initContainer, stuck-PID and XID
escalation ladders, and the `maxSurge: 0 / maxUnavailable: 1` caveat: `reference.md`.

## Gotchas

- HiCache ratio scales **every** host pool (main KV + mamba + draft) — three pools on one ratio is what OOM-killed a
  pod at ratio 4. Read `Allocating hierarchical KV cache host pool: <n> tokens, <G> GB` and tune from that line. A
  pool running 99.97% full with only 2/450 requests restoring from host means the ratio buys insurance you are not yet
  collecting — check before paying.
- **SGLang 1.0 replaced the engram env var with an argv flag.** `SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE` is deprecated;
  the live 1214 serve passes `--engram-config {"placement":"cpu"}`. Still referenced in 20+ files (estimator, seed
  catalogs, tests, `ModelDeploymentApproaches/sproket/`, `mooncake-g2/README.md`) — sweep it (`0ecd8874`). In a hand-run
  shell single-quote the JSON (`--engram-config '{"placement":"cpu"}'`) or the shell strips the quotes into
  `{placement:cpu}`; the seed-catalog argv list is already correct (`4530360b`).
- **Inkling emits tool calls as plain text.** With no `--enable-auto-tool-choice` on its serve, Inkling-2-Small produces
  tool-call-as-text in **0.29%** of messages (~50× fleet baseline; 17% of its answer-turns are silently dropped calls,
  22% of sessions lose ≥1 turn; `30638825`, `2bb8af13`). For exec-heavy structured loops pin DeepSeek, not Inkling.
- **V4.1-Flash-1214 ships no `generation_config.json`** (404 for both 1017 and 1214) **and `tokenizer_config.json` has
  no `chat_template`** — point the engine at `chat_template.jinja` explicitly and verify on first boot what
  `/get_server_info` resolved. There is no checkpoint sampling default; `--preferred-sampling-params` is the only place
  temperature/top_p live (`4530360b`).
- **Cold caches under a new model root.** `SGLANG_DG_CACHE_DIR` / `TRITON_CACHE_DIR` / `PYTORCH_KERNEL_CACHE_PATH` hang
  off the model path, so a new checkpoint's first boot pays DeepGEMM/Triton JIT warmup. If 0.8 cannot boot cold, take
  the 0.70 rung once (`4530360b`).
- Deploying a serving change is a manifest change → `plan_apply` dry-run first, then apply bound to the plan sha (see
  **cluster-triage**); a stale image means **release-verify**.

## Launch-argument hygiene (PCAI / KServe)

**Never quote JSON-valued args in the PCAI values editor.** PCAI passes `--preferred-sampling-params` (and other
JSON-valued flags) through **unquoted** and errors out if shell quotes are added — `--preferred-sampling-params
{"temperature":1.0,"top_p":0.95}` is CORRECT; `'{"temperature":1.0,"top_p":0.95}'` is rejected. Opposite of a bare
shell invocation: quote in a shell script, leave bare in the **command pasted into the PCAI values editor**; do not
"fix" an unquoted JSON arg there (recurring operator correction). Same split for `--engram-config {"placement":"cpu"}`:
bare in catalog/values argv, single-quoted when hand-run in a shell (`4530360b`).

## Verify the resolved config, never the intended one

`/get_server_info` is the authority for what the engine actually runs. **Backends auto-resolve; do not pass them** —
`attention_backend` / `moe_runner_backend` are selected from model + hardware + shape; SGLang and vLLM docs warn
overriding them is the most common cause of a disappointing measurement. **`preferred_sampling_params` is only a
DEFAULT**: any request that sends `top_p`/`temperature` wins; verify with the pod's `request.received` log line, which
records the sampling params actually applied.

## Sampling, effort and vendor docs

DeepSeek publishes `temperature=1.0, top_p=0.95` as the **evaluation** setting for V4.1-Flash; the **-1017** and
**-1214** cards list `top_p: 1.0` as the **serving** recommendation, and the live 1214 serve sends
`{"temperature":1.0,"top_p":1.0}` (the 1214 card also contradicts the repo's `inference/README.md` `--temperature 0.6`;
`4530360b`). Reproducing scores needs 0.95; serving rec needs 1.0 — state which you are doing. Thinking-mode defaults
and effort aliases differ by engine (SGLang vs vLLM; `low/high/max` -> 50/75/100 vs `low/high/xhigh/max` ->
25/50/75/100; numeric 1-100 only via `chat_template_kwargs`), and vendor recipes are hardware-specific (the SGLang
cookbook's H200 cell is 8xH200 TP8/EP8, not 4xH200 TP4/EP4 — take the *rules*, not the literals): `reference.md`.

## Deployment values to resolve locally

- Fleet: 4×H200 nodes `scs04` / `scs05`; two models co-scheduled on an 8-GPU node.
- **Roster (live 2026-12-17):** DeepSeek-V4.1-Flash-1214 + Qwen4-35B-A3B in `project-user-andrew-bydlon`;
  Inkling-2-Small in `project-user-jeff-oxenberg`. Re-derive each serve script/image/draft/cache from its live
  Deployment — do not copy literals across models.
- **Historical (GLM-5.3-Flash/DFLASH, pre-Inkling/pre-1214):** worked example, boot ledger, DSA/MoE/DFLASH details,
  node runbooks and GLM-era roadmap are in `reference.md`. Serve script of record:
  `ModelDeploymentApproaches/glm-5.3-flash/glm53-flash-serve.sh`; pinned image `lmsysorg/sglang:glm-5.3-flash`; draft
  repo-id `incoai/GLM-5.3-Flash-DFlash2`; hub cache `HUGGINGFACE_HUB_CACHE=/mnt/models` + `HF_HUB_OFFLINE=1`; support
  branch `xinyuan/glm-5.3-flash-support`; tuned-MoE-config dir `dflash-video/moe_configs/`; node ops runbook
  `glm-sglang-serving/gpu-operations.md`.
