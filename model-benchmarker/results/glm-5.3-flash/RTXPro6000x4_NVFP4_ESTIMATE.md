# RTXPro6000x4_NVFP4 — web-sourced performance estimate (HelixML-only basis)

Status: ESTIMATE compiled from public measurements of GLM-5.3-Flash NVFP4 on RTX PRO 6000 hardware. NOT a local bench run. No proxy models — every RTX number below is GLM-5.3-Flash itself.
Basis: **rtx6kpro/"Karmic Kraken" excluded** (see Rejected sources). H200 baseline = `H200x4_hicachex4.md` — the **4-way NVLink** box (filename doesn't encode topology; confirmed by Andrew). **Both sides run speculative decoding** — H200 per Andrew + `seed_catalog.json` (EAGLE 5/1/6, mirrors live deployment `glm-53-flash` on scs04); RTX per Helix (adaptive EAGLE 5/1/6). The comparison is spec-fair.

## Primary sources (all verified live)

1. **HelixML production TP2 post (Sep 14, 2026)** — https://helix.ml/blog/glm53-flash-tp2-rtx-pro-6000 — the qualified recipe: concurrency table, prefill table, per-GPU-count capacity, settings.
2. **HelixML day-zero post (Aug 27, updated Sep 24, 2026)** — https://helix.ml/blog/glm53-flash-on-rtx-pro-6000-part-1 — TP4 memory breakdown, EAGLE on/off at c1/c8/c16/c24, failure log.
3. **HelixML deployment contract** — https://github.com/helixml/ramjet/tree/main/deploy/glm53_flash_sm120 — pinned image digests, checkpoint revision, every engine flag, KDA-slot ceiling, parser/kernel fixes, GSM8K check.
4. **HelixML raw experiment journal** — https://github.com/helixml/ramjet/blob/main/EXPERIMENTS.md (658 KB, 11k lines).
5. **Checkpoint** — https://huggingface.co/ormandj/GLM-5.3-Flash-W4A16-NVFP4-K32-Experts-FP8-WO @ `ee0989a944b0e213589191d7fca63af825a0741e` — 90 safetensors shards ≈ 180 GB (verified via HF API).
6. **Baseline (ours)** — `H200x4_hicachex4.md`, coding rows. Spec config is not recorded in the file's header; EAGLE 5/1/6 confirmed via `seed_catalog.json` + Andrew. If that run was actually spec-off, the true spec-on H200 numbers would be *higher* — every verdict below is conservative for the H200. (`H200x4_NVLink2_hicachex6.md` is a different box — dual NVLink pairs — and was not used.)

## HelixML measurements (GLM-5.3-Flash NVFP4, RTX PRO 6000 Blackwell Server Edition)

### Production recipe — TP2 replicas (Sep 14)
Checkpoint `ormandj/GLM-5.3-Flash-W4A16-NVFP4-K32-Experts-FP8-WO`; SGLang v0.4.3 SM120 pinned build; FP8 E4M3 KV; adaptive EAGLE 5/1/6; 524,288 ctx; 500K-token pool; **max 4 running requests/replica**; 28 KDA state slots; chunked prefill 6,144. Per rank: 81.44 GB target + 3.20 GB NextN weights (of 96 GB).

| concurrent | aggregate output | median per-stream decode | median TTFT |
|---|---|---|---|
| 1 | 153.5 tok/s | 164.8 tok/s | 106 ms |
| 2 | 246.3 tok/s | 137.1 tok/s | 178 ms |
| 4 | **388.2 tok/s** (peak) | 109.4 tok/s | 264 ms |
| 8 | 358.3 tok/s — **4-cap binds; 2 requests queue** | 97.2 tok/s | 1,428 ms |

Cold prefill (per TP2 replica): 2K → 5,174 · 8K → 5,817 · 32K → 5,961 · 64K → 5,951 tok/s.
Capacity table: 4 GPUs = 2 replicas = **776.4 tok/s arithmetic projection** (both replicas live; saturated 2-replica benchmark never run — machine was in production).

### Day-zero TP4 (Aug 27) — superseded, kept as the no-spec anchor
`LibertAIDAI/GLM-5.3-Flash-NVFP4` (181.3 GiB), TP4/EP4, 4-running cap: c1 63.7 no-spec / 82.8 with EAGLE (uplift **1.30×**); c8 183.8 (EAGLE 182.1 — neutral at concurrency); c16 229.3; c24 239.2. Per rank: 44.97 GiB weights + 20.8 GiB FP8 KV + ~18.7 GiB KDA state. Useful for one thing: it shows speculation buys ~1.3× single-stream but nothing at c8 — so spec differences cannot explain cross-box gaps at load.

## H200×4 baseline — coding task only (4-way NVLink box, spec-on)

From `H200x4_hicachex4.md`, `coding` rows (multiturn, prefix-reuse; per-stream decode tok/s P50). Aggregate = per-stream × users.

| ctx | users | per-stream tok/s | aggregate tok/s | TTFT turn1 P50 | TTFT-post P50 |
|---|---|---|---|---|---|
| 0 | 1 | 159.1 | 159.1 | 826 ms | 1,241 ms |
| 0 | 4 | 123.2 | 493 | 17,130 ms (cold outlier) | 1,080 ms |
| 0 | 32 | 63.7 | **2,038** | 3,673 ms | 1,160 ms |
| 0 | 64 | 45.1 | 2,886 | 5,600 ms | 1,651 ms |
| 32768 | 1 | 133.2 | 133.2 | 2,125 ms | 1,295 ms |
| 32768 | 4 | 132.9 | 532 | 4,276 ms | 1,319 ms |
| 32768 | 32 | 61.1 | **1,955** | 20,886 ms | 1,487 ms |
| 32768 | 64 | 49.1 | 3,142 | 39,671 ms | 114,645 ms (queueing collapse) |
| 512000 | 1 | 112.6 | 112.6 | 23,897 ms | 2,750 ms |

Note: this box also serves 512K context single-stream — a regime the RTX recipe has no datapoint for (524K ctx claimed, prefill measured only to 64K).

## Comparison — spec-fair (EAGLE 5/1/6 both sides), coding basis

| metric | H200×4 NVL4 (measured) | RTX Pro 6000 ×4 (Helix-only) | verdict |
|---|---|---|---|
| c1 decode | 159.1 (ctx 0) · 133.2 (32K) | 153.5 (TP2, EAGLE, short-ctx) | **≈ parity** — H200 nose ahead, more at 32K |
| c4 aggregate | 493–532 measured | 776 = 2 × 388.2 measured-per-replica (**projection, never saturated**) | **RTX ~1.5× ahead on paper** — the one cell RTX wins; per-GPU 194 vs 123–133 tok/s |
| c8 | ≈735–820 (interpolated c4→c32) | ≤776 absolute ceiling — the 8-running cap binds here | **≈ parity at RTX's best; RTX flat above it** |
| c32 aggregate | **1,955–2,038 measured** | **impossible — recipe caps at 8 running** (2×TP2×4) | **H200 ~2.6× vs RTX's theoretical best; unlimited vs realistic** |
| c64 | 2,886–3,142 measured | impossible | H200 |
| prefill 32K cold | 15.4K tok/s (32,768 ÷ 2.125 s) | 5,961/replica ⇒ ≈11.9K on 4 GPUs | **H200 ~1.3×** |
| 512K ctx | works (112.6 tok/s c1) | unmeasured | H200 |
| VRAM | 564 GB HBM3e | 384 GB GDDR7 (−180 GB) | H200 |
| interconnect | NVLink 4-way | PCIe (recipe routes around it via TP2 replicas) | H200 |
| cost / power | ~$120–160K, ~2.8 kW | ~$34–38K, ~2.4 kW | RTX ~3–4× cheaper |

## Roofline sanity check (why c4 favors RTX and c32 cannot)

GLM-5.3-Flash is MoE — only ~18B of 321B params are active per token, so per-token weight reads are ~12 GB model-wide (FP4 experts ≈ 8–9 GB + BF16 attention/KDA/embeddings), ≈ 6 GB/GPU at TP2 vs ≈ 5 GB/GPU at H200 TP4 (FP8 weights). Rough, ±30%: neither box is weight-bandwidth-bound until high concurrency — both run well under their read ceilings at c1–c4, which is why c1 lands on parity despite H200's 2.7× bandwidth. The RTX c4 edge comes from FP4 halving *expert* bytes, TP2 halving allreduce scope, and Helix's short-output harness (256-token completions amortize KV traffic less). At c32 the picture inverts: KV/KDA reads and allreduces scale with batch — H200's 4.8 TB/s and NVLink take over, and the RTX recipe's KDA-slot ceiling (28 slots, 84.6/96 GB consumed per rank) ends the experiment before concurrency does.

Withdrawn: an earlier version derived "EAGLE acceptance ≈ 2.4 tok/step" for Helix by dividing measured tok/s by a weights-only roofline — that roofline ignored MoE sparsity and the derivation is retracted. No steps/s counter is published for the Helix builds. (The only counter-derived acceptance, 2.51 tok/step at c1, belongs to the excluded KK source.)

## Why the RTX recipe cannot scale to 32 users

- The 4-running cap is a **memory contract**: 84.6 of 96 GB/rank at TP2; KDA pool capped at 28 slots (~38 MB/slot/GPU); an 8,192-token prefill chunk fails warmup with 125 MiB free.
- 4 GPUs = 2 replicas = **8 running requests max**; the c8 cell (358.3 < c4 388.2) shows the cap binding.
- Beyond that: 2.7× bandwidth, NVLink, and 180 GB extra VRAM all favor H200; day-zero TP4 flattened 183.8 → 239.2 from c8 → c24 even before the cap.

## Caveats

1. **Spec parity assumed, not proven for the hicachex4 file**: the H200 file's header omits the spec config; EAGLE 5/1/6 comes from the seed catalog + Andrew. If that run was spec-off, H200 numbers *understate* — verdicts are conservative for H200.
2. **Harness mismatch**: Helix cells are 4-concurrent forced 256-token code responses, engine-counter-reconciled; ours is multiturn 5-turn conversations with prefix reuse. Their short outputs flatter RTX's c4 aggregate; our prefix-reuse flatters H200's TTFT-post.
3. **NVFP4 quality unqualified vs FP8** officially — but not obviously broken: GSM8K 96.44% (t=0, effort=low, post swiglu-clamp fix), 5/5 agent protocol after the nullable-parser fix. FP8 KV scales default 1.0 → long-context recall unverified.
4. Day-zero ≠ production build (63.7 TP4 vs 153.5 TP2 is software maturity + TP shape, not silicon).
5. Helix never saturated the 2-replica layout (production traffic); the 776.4 c4 figure — RTX's one winning cell — is arithmetic, not measurement.
6. True apples-to-apples = our harness against an RTX node.

## Rejected sources

- **rtx6kpro "Karmic Kraken"** (C1 281.3 / C8 897.6 tok/s): excluded at Andrew's call. Disclosed issues: Max-Q 325 W workstation power state; unexplained C1 startup variance (265.7 → 281.3 across identical-image restarts); headline table measured on a source-composition image rather than the published registry digest. Not used anywhere above.

## Bottom line

Spec-fair, coding basis, H200×4 NVLink4: **c1 parity** (159.1 vs 153.5), **c4 RTX ahead ~1.5× on paper** (776 projection vs 493–532 measured — the projection was never run saturated, and per-GPU RTX is genuinely efficient there thanks to FP4 expert reads + TP2), **c8 parity at RTX's hard ceiling**, and from c32 the H200 wins outright — **1,955–2,038 tok/s measured vs a recipe that cannot run more than 8 requests** (~2.6× vs RTX's theoretical best, worse in practice). H200 also leads prefill (1.3×), serves 512K context, and holds 180 GB more VRAM. RTX keeps ~⅓ the cost, lower power, and replica isolation: a second box for ≤8-user agent pools, not a replacement for the NVLink box under load.
