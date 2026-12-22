# DeepSeek-V4.1-Flash on 4× H200: seed (0521), 0.5.22 and 1.0

*Recovered comparison of the three direct in-cluster benchmark states. Generated from the files in*
*`results/deepseek_v41_flash/` by `documentation/make_v41_sglang_comparison.py` on 2026-12-22.*

**Headline:** on 32K coding at 64 concurrent users, the **seed (0521)** image served **122.6 s** turn-1 P50
at **21.2 tok/s** per user; **0.5.22** served **91.5 s** at **57.1 tok/s**; **1.0** served
**28.6 s** at **70.3 tok/s**. That is **4.3× faster first token** and **3.3× faster per-user decode** from
seed to 1.0. The middle jump is real but the two jumps are not controlled single-variable A/Bs — see
the caveats at the end.

## Files in `results/deepseek_v41_flash/`

| file | state | what it is |
|:---|---:|---:|
| `H200x4_engram_offload_seed_v0521.md` | seed (0521) | recovered seed run, 2-4 Oct; custom DeepSeek image (reported engine v0.5.21-cu130); original V4.1-Flash |
| `H200x4_engram_offload.md` | 0.5.22 | 18 Oct run, v0.5.22-cu130, V4.1-Flash-1017; the file historically called the “5.23” results |
| `H200x4_engram_offload_sglang_1_0.md` | 1.0 | 13 Dec + 15 Dec 128-user rows, v1.0.0-cu130; raw console table |
| `H200x4_engram_offload_sglang_1_0_gateway.md` | gateway / 1214 | 20 Dec remote gateway run (not one of the three direct states; excluded) |
| `IMAGE_COMPARISON.md` | all three | this report |
| `image_comparison.csv` | all three | machine-readable rows (state × ctx × users × task × metrics) |
| `image_comparison.json` | all three | states metadata + the same rows in JSON |

`image_comparison.csv` is one row per (state, ctx, users, task) with the state/run metadata plus full
P50/P95/P99/P100 vectors for `ttft_turn1_ms`, `ttft_post_ms`, `tokens_per_s`, `itl_ms` and `tpot_ms`
(`failed` is included; `ctx`/`users`/`task` are the original benchmark shape).
`image_comparison.json` carries the same rows under `rows` plus the `states` metadata list; `generated`
is the recovery date, not the run date (run windows are in the state rows).

## The three states

| state | engine / image | run window | checkpoint | benchmark run id | committed artifact |
|:---|---:|---:|---:|---:|---:|
| seed (0521) | custom DeepSeek image (reported engine v0.5.21-cu130) | 2-4 Oct 2026 | DeepSeek-V4.1-Flash (original, pre-1017) | 20261004T193334Z-ed775123 (fused from six 2-4 Oct attempts) | `H200x4_engram_offload_seed_v0521.md` |
| 0.5.22 | v0.5.22-cu130 | 18 Oct 2026 | DeepSeek-V4.1-Flash-1017 | 20261018T133227Z-5c566125 | `H200x4_engram_offload.md` |
| 1.0 | v1.0.0-cu130 | 13 + 15 Dec 2026 | DeepSeek-V4.1-Flash-1017-era | 20261213T015816Z-d2e370b4 + 20261215T050815Z-d2f75eed (128-user rows) | `H200x4_engram_offload_sglang_1_0.md` |

The 18 Oct run is **0.5.22** (v0.5.22-cu130), not 0.5.23: the pod digest is `sha256:e3a4f060…` and the live
`/get_server_info` reported version 0.5.22 on 18 Oct; v0.5.23 was not published until 2026-10-30 and has no
benchmark run. The deck/slides label this middle state “v0.5.23”; it should be corrected to 0.5.22/v0.5.22.
The **seed (0521)** run used the custom DeepSeek image at the time; its reported engine is v0.5.21-cu130
(`sha256:b1259f3ea…`), not the earlier `dev-dsv41` preview.

## 32K coding, P50 (the headline slice)

### TTFT turn-1 P50 (ms)

| users | seed (0521) | 0.5.22 | 1.0 | seed speedup vs 1.0 |
|:---|---:|---:|---:|---:|
| 1 | 4,441.5 | 2,845.5 | 1,160.5 | 3.83× |
| 4 | 10,915.3 | 9,309.4 | 2,564.2 | 4.26× |
| 32 | 64,003.4 | 48,693.4 | 14,233.7 | 4.50× |
| 64 | 122,559.3 | 91,504.8 | 28,622.5 | 4.28× |
| 128 | — | — | 53,135.8 | — |

### Decode P50 (tok/s per user)

| users | seed (0521) | 0.5.22 | 1.0 | 1.0 / earlier |
|:---|---:|---:|---:|---:|
| 1 | 190.8 | 325.7 | 236.7 | 1.24× |
| 4 | 131.6 | 235.9 | 209.9 | 1.59× |
| 32 | 37.4 | 86.3 | 105.3 | 2.82× |
| 64 | 21.2 | 57.1 | 70.3 | 3.32× |
| 128 | — | — | 45.1 | — |

### TTFT-post P50 (ms) — cached-prefix path

| users | seed (0521) | 0.5.22 | 1.0 |
|:---|---:|---:|---:|
| 1 | 704.2 | 675.6 | 572.0 |
| 4 | 551.3 | 573.4 | 493.1 |
| 32 | 708.7 | 618.9 | 506.3 |
| 64 | 909.6 | 674.2 | 554.8 |
| 128 | — | — | 1,496.5 |

The cached-prefix path stayed in the same order of magnitude throughout (0.6–0.9 s at 1–32 users); the large
seed-era damage was in **first-token / prefill** at concurrency, and the 64-user row shows the queueing
collapse that the 1.0 image removes. The 32K coding decode at 64 users is 21.2 → 57.1 → 70.3 tok/s.
Note the one regression: at a single user, v1.0 decode is **236.7 tok/s vs 325.7** for v0.5.22 (and 190.8 seed)
— the 1.0 kernel stack trades some single-request decode speed for much better concurrency; see the
doc-rev-20261213 notes.

## 0-context coding, P50

| users | seed (0521) TTFT / tok/s | 0.5.22 TTFT / tok/s | 1.0 TTFT / tok/s |
|:---|---:|---:|---:|
| 1 | 729.2 / 177.0 | 533.8 / 354.6 | 443.7 / 236.9 |
| 4 | 4,164.0 / 133.4 | 451.8 / 239.5 | 513.5 / 217.4 |
| 32 | 9,364.0 / 39.7 | 8,643.8 / 101.4 | 7,916.6 / 108.7 |
| 64 | 5,025.0 / 22.1 | 5,326.8 / 68.1 | 4,728.3 / 77.4 |
| 128 | — | — | 11,724.1 / 51.5 |

## Provenance and caveats

- **Seed (0521):** the seed table was not in `results/` (the 18 Oct run replaced `H200x4_engram_offload.md`). It was
  recovered from the benchmarker run artifacts downloaded on 20 Dec to
  `PCAI_LLM/.scratch/gateway-bench-20261220/bench-data/runs/20261004T193334Z-ed775123/report.md` (also on the
  benchmarker PVC at `/data/runs/20261004T193334Z-ed775123/`). The report is dated 2026-10-04; its 16 rows are the
  union of the 3 Oct 18:48 run (13 rows) plus three rows measured on 4 Oct (32K/32 creative, 32K/64 coding+creative);
  the failed 2 Oct attempts are not included. All 16 rows have `failed=0`. The run used a custom DeepSeek image;
  its reported engine is v0.5.21-cu130.
- **0.5.22 (18 Oct):** `H200x4_engram_offload.md` is the **v0.5.22** run, not v0.5.23. The file header had a
  stray `P# report` first line; the data rows are intact. No benchmark exists for v0.5.23 (published 2026-10-30).
- **Not a single-variable A/B across all three:** seed → 0.5.22 also changes the checkpoint (original
  DeepSeek-V4.1-Flash → 1017 refresh) and serving args (mem-fraction 0.70 → 0.80, chunked-prefill 8192 → 16384).
  0.5.22 → 1.0 keeps the 1017-era checkpoint and the old recipe but changes the image and engram placement
  (`--engram-config '{"placement":"cpu"}'` on SGLang 1.0). The 1.0 numbers therefore show the *combined* stack
  gain, not a pure engine delta.
- **128 users:** seed and 0.5.22 stop at 64; 1.0 has 128-user rows added 15 Dec. Comparisons above use the
  common 1/4/32/64 grid; the 128 rows are shown for completeness.
- **1.0 artifact:** `H200x4_engram_offload_sglang_1_0.md` is the raw console table saved from the run; the
  report-form artifact for the same rows is the 15 Dec run report (`PCAI_LLM/.scratch/gateway-bench-20261220/
  bench-data/runs/20261215T050815Z-d2f75eed/report.md`), which carries header/status/cache/prefill columns.
- **Excluded:** `H200x4_engram_offload_sglang_1_0_gateway.md` is a 20 Dec remote gateway run on the 1214
  deployment (with 2 failures at 32K/4 coding); it is not one of the three direct states.
- **Source tables:** full P50/P95/P99/P100 rows are in the three result files; the derived prefill section in
  `H200x4_engram_offload.md` belongs to the 18 Oct 0.5.22 run (not the seed).
- **Machine-readable data:** `image_comparison.csv` (flat rows) and `image_comparison.json` (states + rows) are
  generated from the same three artifacts; the Markdown doc is prose/tables only and is ignored by the results
  report/atom scanner (it is not a benchmark artifact).

## Full P50 matrix (all rows in the three artifacts)

### seed (0521) — custom DeepSeek image (reported engine v0.5.21-cu130) (2-4 Oct 2026)

| ctx | users | task | failed | TTFT1 P50 (ms) | TTFT-post P50 (ms) | tok/s P50 |
|:---|---:|---:|---:|---:|---:|---:|
| 0 | 1 | coding | 0 | 729.2 | 473.0 | 177.0 |
| 0 | 1 | creative | 0 | 376.1 | 492.5 | 82.2 |
| 0 | 4 | coding | 0 | 4,164.0 | 475.2 | 133.4 |
| 0 | 4 | creative | 0 | 565.1 | 424.7 | 68.1 |
| 0 | 32 | coding | 0 | 9,364.0 | 575.6 | 39.7 |
| 0 | 32 | creative | 0 | 1,768.2 | 506.6 | 20.1 |
| 0 | 64 | coding | 0 | 5,025.0 | 722.6 | 22.1 |
| 0 | 64 | creative | 0 | 7,002.6 | 626.7 | 11.9 |
| 32768 | 1 | coding | 0 | 4,441.5 | 704.2 | 190.8 |
| 32768 | 1 | creative | 0 | 3,955.3 | 652.5 | 86.5 |
| 32768 | 4 | coding | 0 | 10,915.3 | 551.3 | 131.6 |
| 32768 | 4 | creative | 0 | 11,043.0 | 506.8 | 58.3 |
| 32768 | 32 | coding | 0 | 64,003.4 | 708.7 | 37.4 |
| 32768 | 32 | creative | 0 | 63,855.1 | 662.5 | 20.6 |
| 32768 | 64 | coding | 0 | 122,559.3 | 909.6 | 21.2 |
| 32768 | 64 | creative | 0 | 122,434.3 | 872.9 | 10.9 |

### 0.5.22 — v0.5.22-cu130 (18 Oct 2026)

| ctx | users | task | failed | TTFT1 P50 (ms) | TTFT-post P50 (ms) | tok/s P50 |
|:---|---:|---:|---:|---:|---:|---:|
| 0 | 1 | coding | 0 | 533.8 | 441.4 | 354.6 |
| 0 | 1 | creative | 0 | 366.5 | 469.5 | 247.1 |
| 0 | 4 | coding | 0 | 451.8 | 426.0 | 239.5 |
| 0 | 4 | creative | 0 | 514.3 | 336.2 | 141.0 |
| 0 | 32 | coding | 0 | 8,643.8 | 455.2 | 101.4 |
| 0 | 32 | creative | 0 | 1,838.8 | 428.4 | 60.9 |
| 0 | 64 | coding | 0 | 5,326.8 | 529.7 | 68.1 |
| 0 | 64 | creative | 0 | 4,864.3 | 450.8 | 43.0 |
| 32768 | 1 | coding | 0 | 2,845.5 | 675.6 | 325.7 |
| 32768 | 1 | creative | 0 | 3,097.0 | 592.2 | 217.3 |
| 32768 | 4 | coding | 0 | 9,309.4 | 573.4 | 235.9 |
| 32768 | 4 | creative | 0 | 9,402.6 | 512.6 | 129.0 |
| 32768 | 32 | coding | 0 | 48,693.4 | 618.9 | 86.3 |
| 32768 | 32 | creative | 0 | 48,542.8 | 576.7 | 51.9 |
| 32768 | 64 | coding | 0 | 91,504.8 | 674.2 | 57.1 |
| 32768 | 64 | creative | 0 | 91,581.4 | 608.9 | 34.6 |

### 1.0 — v1.0.0-cu130 (13 + 15 Dec 2026)

| ctx | users | task | failed | TTFT1 P50 (ms) | TTFT-post P50 (ms) | tok/s P50 |
|:---|---:|---:|---:|---:|---:|---:|
| 0 | 1 | coding | 0 | 443.7 | 350.5 | 236.9 |
| 0 | 1 | creative | 0 | 375.7 | 389.5 | 172.2 |
| 0 | 4 | coding | 0 | 513.5 | 435.7 | 217.4 |
| 0 | 4 | creative | 0 | 620.0 | 366.1 | 110.7 |
| 0 | 32 | coding | 0 | 7,916.6 | 442.0 | 108.7 |
| 0 | 32 | creative | 0 | 1,604.2 | 394.9 | 65.4 |
| 0 | 64 | coding | 0 | 4,728.3 | 456.7 | 77.4 |
| 0 | 64 | creative | 0 | 4,770.6 | 390.5 | 50.3 |
| 0 | 128 | coding | 0 | 11,724.1 | 1,395.0 | 51.5 |
| 0 | 128 | creative | 0 | 11,123.7 | 1,028.5 | 24.0 |
| 32768 | 1 | coding | 0 | 1,160.5 | 572.0 | 236.7 |
| 32768 | 1 | creative | 0 | 955.4 | 479.1 | 234.4 |
| 32768 | 4 | coding | 0 | 2,564.2 | 493.1 | 209.9 |
| 32768 | 4 | creative | 0 | 2,456.7 | 490.2 | 158.6 |
| 32768 | 32 | coding | 0 | 14,233.7 | 506.3 | 105.3 |
| 32768 | 32 | creative | 0 | 14,196.0 | 500.4 | 63.4 |
| 32768 | 64 | coding | 0 | 28,622.5 | 554.8 | 70.3 |
| 32768 | 64 | creative | 0 | 29,012.6 | 508.5 | 49.6 |
| 32768 | 128 | coding | 0 | 53,135.8 | 1,496.5 | 45.1 |
| 32768 | 128 | creative | 0 | 53,166.6 | 970.8 | 20.8 |
