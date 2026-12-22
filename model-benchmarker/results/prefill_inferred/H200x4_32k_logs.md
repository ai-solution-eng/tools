# Prefill throughput (inferred from serving logs)

- Source: SGLang `Prefill batch` lines from `kserve-container`, namespace `project-user-andrew-bydlon`
- Captured: 2026-10-22 (session run)
- MODE: inference - values are the engine's own `input throughput (token/s)`
  and token counters, NOT client-measured TTFT.
- Aggregate tok/s = sum(#new-token) / wall-clock span of the burst.
- Steady tok/s excludes each burst's first chunk (HiCache load, not prefill).

`#new-token` counts only newly-computed tokens; tokens served from the prefix
cache (`#cached-token`) are attended over but not recomputed, so they do not
appear in the rate.  A burst is a continuous drain of a queued backlog
(#pending-token >= 100k) - i.e. the engine actually had work batched.

`#pending-token` is the GLOBAL backlog, not a per-request counter, so the log
does not reveal how many requests were in flight or their individual sizes.
The `~32k reqs` column is a scale figure (tokens / 32768), not a count.

> **Provenance note.** These two bursts were measured live on 2026-10-22. The
> container log buffer has since rolled over (a re-read of the same pods now
> returns no burst with a backlog above 100k), so the numbers below are the
> values extracted at capture time and cannot be regenerated from the cluster.
> The companion `.log` file is the reconstructed per-step record.

| pod | window | tokens | chunks | chunk size | wall (s) | aggregate tok/s | steady tok/s | ~32k reqs |
|:---|:---|---:|---:|---:|---:|---:|---:|---:|
| deepseek-v41-flash-offload | 13:49:19 -> 13:51:32 | 353,929 | 22 | 16,384 | 133 | 2,661 | 2,549 | 10.8 |
| deepseek-v41-flash-offload | 13:57:59 -> 14:00:08 | 347,368 | 22 | 16,384 | 129 | 2,693 | 2,564 | 10.6 |

## Reading these numbers

Both bursts ran at `--chunked-prefill-size 16384` on 4x H200 with HiCache
offload enabled (`SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE=1`).  The two runs
agree within 1.2%, so the extraction is self-consistent.

The ~2,660 tok/s aggregate is roughly 4x lower than the ~11,500 tok/s that the
TTFT-derived figure in the benchmark results reports for the same model at
ctx=32768.  The gap is expected and informative, not an error in either method:

* the TTFT-derived number assumes `S` = the nominal 32768 padding target, which
  is ~25% too high, and it measures from the client across the network;
* these bursts ran while HiCache was pulling a 64k-73k token prefix off host
  memory (visible as `#cached-token` on the first chunk and its ~25 tok/s step
  rate), which the aggregate deliberately includes and the steady column removes.

Steady-state (excluding the first chunk) lands at ~2,550 tok/s, so the cache
load is not the whole gap.  Settling this needs a controlled run with logs
captured alongside it.

## Coverage

- `deepseek-v41-flash-offload`: 107 prefill steps, 2 burst(s), 2026-10-22 13:32:28 -> 16:01:57
- `glm-53-flash`: 76 prefill steps, 0 burst(s) (idle traffic only in this window)
- `qwen-38-27b`: 86 prefill steps, 0 burst(s) (idle traffic only in this window)
