# gpu-serving-change — reference

Historical evidence, runbooks and lookup detail referenced from `SKILL.md`. The GLM-5.3-Flash/DFLASH
material is **pre-Inkling, pre-1214**: keep the method, not the literals.

## Historical worked example — GLM-5.3-Flash / DFLASH (retired 2026-11-23; evidence, not a default)

- **BF16 KV is forced, not a compromise.** SGLang's `--kv-cache-dtype` is **global across the target's hybrid
  layers**, and the **11 TileLang-DSA layers** force the whole pool to bf16. Cheap anyway: 34/45 text layers are KDA
  linear-attention (no full KV), and the 11 DSA layers are MLA-compressed (`kv_lora_rank 512`) + topk-2048 sparse.
  `(tilelang-DSA, fp8-KV)` is **invalid on H200**; `(fa3, fp8-KV)` is valid, and the TRT-LLM DSA FP8-KV path (~1.8×
  KV) is Blackwell-only.
- **Draft KV fp8 is optional sugar.** The draft has no DSA layers, so `--speculative-draft-kv-cache-dtype fp8_e4m3` is
  only a ~10 KiB/token pool-halving nicety — **drop it at first friction**. Flags: `--speculative-algorithm DFLASH`,
  `--speculative-draft-model-path <repo-id>`, `--speculative-dflash-block-size 8` (alias of
  `--speculative-num-draft-tokens`).
- **The draft path must be the REPO-ID form** — with a hub cache + `HF_HUB_OFFLINE=1` the hub-cache layout resolves it
  offline; a literal path under the cache root does **not** exist in that layout.
- **mem-fraction 0.83 for the first draft boot** (draft ~2–3 GB + 8-token verify graphs); the base H200 recipe ships
  `--mem-fraction-static 0.82` — step, don't leap.
- **The draft architecture may need a CUSTOM SGLang build.** The pinned image carried model support (PR #36507) but
  **not** the hidden-state capture the draft needs (PR #36708); until you build from the support branch, use the stock
  image's built-in **EAGLE MTP 5/1/6**.
- **MoE runner must stay `triton`** on H100/H200 (keep `--speculative-moe-runner-backend triton` explicit).
  `deep_gemm` is a dead end: num_groups=289 needs ~28 GiB scratch, and the JIT activation path asserts
  `D // 8 >= num_experts` (512/8 = 64 < 289) at CUDA-graph capture. **Hard shape incompatibility — pre-compiling and
  mem-fraction tuning cannot fix it.** Do not pass `--disable-shared-experts-fusion` (breaks model loading).
- **MoE kernel config warning:** the boot log says `Using default MoE kernel config. Performance might be sub-optimal!`
  for exactly the E=288/289, N=512 H200 shapes — bake tuned Triton MoE configs (the tuned-config dir was an empty
  `.gitkeep`, i.e. not baked).
- **Never add `--speculative-adaptive` at 4×H200 / mem-fraction 0.85.** The controller re-captures per-step draft
  graphs for `candidate_steps=[1,3,5,7]` and OOMs the ~14 GB dynamic arena at boot (`build_adaptive_runtime_state` →
  `dsa_backend.py:1878` `torch.zeros()`, 1.49 GiB wanted with ~600 MiB free on every rank). Fixed graphs capture fine;
  adaptive dies at "Built adaptive runtime state steps=1". The arena is ~9.3 GB across tiers {0,1,3,7}.

## DeepSeek-V4.1-Flash-1214 — checkpoint evidence (2026-12-14; `4530360b`)

- Same architecture as 1017: 48 shards, 510,296,712,944 B vs 510,296,708,312 B (+4,632 B); `config.json`,
  `tokenizer.json`, `tokenizer_config.json` byte-identical. TP4+EP4, `--hicache-ratio 3`, `--mem-fraction-static 0.8`,
  800Gi/950Gi carry over unchanged. No engine bump (`lmsysorg/sglang:v1.0.0-cu130`, digest `sha256:02dea624…`).
- `--preferred-sampling-params` went `top_p` 0.95 → 1.0; neither 1017 nor 1214 ships `generation_config.json` (both
  404), so `--sampling-defaults model` had nothing to resolve and the flag was the only place 0.95 existed.
- The card contradicts the repo's `inference/README.md` (`--temperature 0.6`); recorded as a judgement call.
- `--served-model-name` stays `deepseek-v4.1-flash` (changing it breaks existing clients; A/B attribution comes from
  the endpoint/catalog name). The seed-catalog entries were renamed in place (MLIS versions by `name`; a new `-1214`
  name would have created v1 instead of v2). `encoding.py` grew 5,896 B (+15.5%); the card declares `encoding/`
  authoritative over the template.
- Cold caches: `SGLANG_DG_CACHE_DIR` / `TRITON_CACHE_DIR` / `PYTORCH_KERNEL_CACHE_PATH` hang off the model path, so
  the first 1214 boot pays DeepGEMM/Triton JIT warmup. If 0.8 cannot boot cold, take the 0.70 rung once.
- Open question: verify on first 1214 boot which chat template the engine resolved (`/get_server_info`), and test one
  parallel tool-call turn with two `<｜DSML｜ invoke>` blocks in one `<｜DSML｜ calls>` block — the headline 1214
  behaviour and exactly what the three template hunks touch.

## Hardware runbook

### Drain gate and the maxSurge caveat

Teardown of a large pod can take 4–14 min while KServe restarts it ~1 min after death → collision crashloops.
Deterministic path: **scale to 0, confirm drain (~500 MB/GPU), then scale up**; target only **your own** GPUs (nodes
are shared). The clean fix is a **drain-gate initContainer** looping `nvidia-smi --query-gpu=memory.used` until max <
5000 MiB (60 iterations, then exit 1 to fail loud) — no 503 window, unlike the `maxSurge: 0 / maxUnavailable: 1`
KServe annotation (structural, costs a 503 per redeploy, **unverified** whether the platform's serving path preserves
it).

### Stuck-PID escalation ladder (node, root)

1. `kubectl delete pod` (no `--force`) → wait 30 s → `nvidia-smi`, expect ~200–400 MiB baseline.
2. Stuck Terminating → `crictl ps -a | grep <pod>` → `crictl rm -f <id>`; only `--force --grace-period=0` past 2 min,
   and **always** follow with the nvidia-smi → kill → dmesg sequence.
3. Orphan PID (PPID=1 or dead containerd-shim) → `kill -9`.
4. **Used MiB with NO process listed = context stuck in the driver** → `dmesg -T | grep -iE 'nvrm|nvidia|xid'` — Xid 31
   (context leaked) / 43 (GPU stopped, needs reset) / 79 (fell off bus) / 119 (GSP RPC timeout); for 31/43
   `sudo systemctl restart containerd` then re-check.
5. Still pinned → stop kubelet+containerd → `sudo nvidia-smi -i <N> -c 3` per stuck GPU (reset needs zero processes) →
   restart both; last resort reboot. **`nvidia-smi` may not be in the k8s exec allowlist** — run it on the node or in
   a privileged debug pod.

### XID ladder

`DCGM_FI_DEV_XID_ERRORS` is a **"last error" GAUGE — a latch, not an active fault.**

1. Read the XID + `err_msg`.
2. Check node uptime — a latch with no driver reset since is stale.
3. Correlate the latch timestamp against pod-restart series to find the triggering generation.
4. **Four GPUs of a TP4 group latching together is one process's fault propagating through the collective, not four
   silicon failures** — check row-remap and ECC uncorrectables (zero = hardware healthy).
5. `dcgmi diag -r 3` to certify the node.
6. Clear the latch at a maintenance window (`nvidia-smi -r` needs those GPUs drained, or let the node reboot). **After
   the latch clears, any fresh XID is a live fault** — correlate with serving logs at once.

## K8s optimization roadmap (agreed order; GLM-era, re-derive for the current roster)

1. **Pin a clean NVLink quad** via `NVIDIA_VISIBLE_DEVICES` UUIDs + **pod anti-affinity vs other tenants** (the 3+1
   PCIe split came from co-scheduling two models on one 8-GPU node).
2. **Tuned Triton MoE configs** (kills the default-config warning; tuned-config dir was an empty `.gitkeep` — a live
   to-do, not baked).
3. **Pre-warm KDA prefill kernels before Ready** — postStart curl with a ~2–4k-token request; serving-time Triton
   compile stalls the first request ~5 s/rank.
4. **`minReplicas=1`** — the 9.5-min cold boot on scale-to-zero is a user-visible outage.
5. **Experiments** (one at a time): mem-fraction 0.87 text-only but 0.85 with video; chunked-prefill 16384;
   `--enable-mixed-chunk`; NVLS/multimem allreduce (log tell `multimem all-gather disabled`).

## Sampling, thinking modes and effort aliases

- DeepSeek publishes `temperature=1.0, top_p=0.95` as the **evaluation** setting for V4.1-Flash; the **-1017** and
  **-1214** delta cards list `top_p: 1.0` as the **serving** recommendation, and the live 1214 serve sends
  `{"temperature":1.0,"top_p":1.0}`. The 1214 card contradicts the repo's `inference/README.md` (`--temperature 0.6`).
  Reproducing scores needs 0.95; following the serving rec needs 1.0 — state which you are doing.
- **Thinking mode defaults differ by engine.** SGLang V4.1 leaves thinking OFF unless asked; vLLM V4.1 turns thinking
  ON at effort 50 when both keys are unset. A small `max_tokens` then returns empty `content` with
  `finish_reason=length` — that is the budget spent on the trace, **not** a broken model.
- **Effort alias values are engine-specific.** SGLang/DeepSeek's encoder maps `low/high/max` -> 50/75/100; vLLM maps
  `low/high/xhigh/max` -> 25/50/75/100. A request tuned at `high` on one runs at a different budget on the other —
  pass an integer when parity matters. The numeric 1-100 budget is reachable only via `chat_template_kwargs`, not the
  top-level field.

## Cross-check notes and cache evidence

- Vendor docs to diff against: SGLang cookbook (`docs/cookbook/autoregressive/DeepSeek/DeepSeek-V4_1.mdx` at the
  **matching release tag**, not `main`) and vLLM recipes (`recipes.vllm.ai/deepseek-ai/DeepSeek-V4.1-Flash`). The
  cookbook's H200 cell is 8xH200 TP8/EP8 — its `--cuda-graph-max-bs-decode 64` and TP/EP values do **not** transfer to
  a 4xH200 TP4/EP4 box. Take the *rules*, not the literals.
- **GLM-5.3-Flash TTFT degrades catastrophically on smaller-cache boxes**: 1,487 ms → 114,645 ms between 32 and 64
  users (not linear — call it out explicitly); V4.1 Flash stayed flat to 64 and queued at 128 (`f0dfcc31`, `178b6bcc`).
