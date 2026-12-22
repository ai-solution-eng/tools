# H200x4_hicache

- Model: ChatModel name='thinkingmachines/inkling-2-small' usage=local tasks=[coding(max_tokens=8192), creative(max_tokens=16384)] requests_per_user=5 context_lengths=[0, 32768]
- MODE: arrival=closed
- MODE: multiturn — each user runs 5 turns of one conversation (shared prefix reused across turns; server prefix/KV cache engages).
- tokens/s = completion_tokens / time-from-first-token-to-stream-end (TTFT excluded); completion_tokens from stream usage, else counted content chunks. ITL/TPOT (ms) come from per-request gap histograms; TPOT = (stream_end − first_token)/(tokens−1); burst-guarded requests (single-burst responses) are flagged, their TPOT is approximate.
- cache hit %: the source console reported 0.0% at every level, but this engine does not populate usage.prompt_tokens_details.cached_tokens, so the rate was never measured. Recorded as unmeasurable (-), not a miss; the server's own sglang:cached_tokens_total counter showed ~58% of prompt tokens cached over the run window.

Per-level latency / throughput (multiturn: shared prefix reused across each user's turns):

TTFT (ms): P50/P95/P99/P100 ascending;  tokens/s: higher is better so percentiles are inverted (P100 = slowest).

TTFT turn1 = first request (full prefill);  TTFT-post = turns 2+ (shared prefix reused — shows prefix-cache benefit).

ITL (ms) = inter-token gaps (log-spaced histogram); TPOT (ms) = per-request mean token interval = (stream_end − first_token)/(tokens−1); burst-guarded requests' TPOT is approximate and excluded from the TPOT percentiles.

Status: complete — all 12 levels completed (last updated 2026-11-20 17:58:28)

| ctx | users | task | failed | TTFT turn1 P50/P95/P99/P100 (ms) | TTFT-post P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 | ITL P50/P95/P99/P100 (ms) | TPOT P50/P95/P99/P100 (ms) | prefill tok/s (agg) | cache hit % |
|:---|:---|:---|:---|---:|---:|---:|---:|---:|---:|---:|
| 0 | 1 | coding | 0 | 1020.4 / 1020.4 / 1020.4 / 1020.4 | 492.0 / 604.8 / 612.5 / 614.4 | 218.7 / 189.9 / 186.7 / 185.9 | 18.1 / 36.1 / 72.3 / 166.0 | 4.6 / 5.3 / 5.4 / 5.4 | - | - |
| 0 | 1 | creative | 0 | 260.3 / 260.3 / 260.3 / 260.3 | 413.9 / 452.1 / 457.0 / 458.3 | 102.8 / 102.2 / 102.2 / 102.2 | 18.1 / 36.1 / 72.3 / 166.0 | 9.7 / 9.8 / 9.8 / 9.8 | - | - |
| 0 | 4 | coding | 0 | 885.1 / 893.2 / 893.9 / 894.0 | 417.5 / 777.4 / 831.4 / 844.8 | 202.5 / 146.9 / 145.2 / 144.8 | 20.8 / 41.5 / 83.0 / 577.9 | 4.9 / 6.8 / 6.9 / 6.9 | - | - |
| 0 | 4 | creative | 0 | 290.5 / 293.8 / 294.1 / 294.2 | 394.7 / 485.6 / 515.1 / 522.5 | 97.1 / 91.3 / 89.8 / 89.5 | 20.8 / 41.5 / 83.0 / 331.9 | 10.3 / 11.0 / 11.1 / 11.2 | - | - |
| 0 | 32 | coding | 0 | 1833.6 / 94045.5 / 94059.5 / 94064.6 | 3280.6 / 17183.4 / 31843.7 / 36373.6 | 79.2 / 50.5 / 47.9 / 45.0 | 62.9 / 95.4 / 144.5 / 2011.5 | 12.6 / 19.8 / 20.9 / 22.2 | - | - |
| 0 | 32 | creative | 0 | 1525.8 / 111811.4 / 111830.7 / 111839.2 | 8033.1 / 32174.6 / 44774.8 / 48512.5 | 33.4 / 31.5 / 31.1 / 30.9 | 62.9 / 95.4 / 125.8 / 1005.9 | 29.9 / 31.8 / 32.1 / 32.3 | - | - |
| 32768 | 1 | coding | 0 | 2112.8 / 2112.8 / 2112.8 / 2112.8 | 542.4 / 756.4 / 772.4 / 776.4 | 287.0 / 190.5 / 186.7 / 185.8 | 18.1 / 41.5 / 72.3 / 166.0 | 3.5 / 5.3 / 5.4 / 5.4 | - | - |
| 32768 | 1 | creative | 0 | 1829.8 / 1829.8 / 1829.8 / 1829.8 | 386.5 / 463.9 / 473.7 / 476.2 | 104.2 / 101.0 / 100.4 / 100.2 | 18.1 / 36.1 / 72.3 / 190.7 | 9.6 / 9.9 / 10.0 / 10.0 | - | - |
| 32768 | 4 | coding | 0 | 6610.9 / 6615.6 / 6615.9 / 6616.0 | 483.6 / 768.5 / 770.1 / 770.5 | 198.8 / 147.9 / 145.5 / 144.9 | 20.8 / 41.5 / 83.0 / 577.9 | 5.0 / 6.8 / 6.9 / 6.9 | - | - |
| 32768 | 4 | creative | 0 | 6681.9 / 6691.0 / 6692.0 / 6692.3 | 427.1 / 519.6 / 534.7 / 538.4 | 94.7 / 90.3 / 89.8 / 89.6 | 20.8 / 41.5 / 83.0 / 331.9 | 10.6 / 11.1 / 11.1 / 11.2 | - | - |
| 32768 | 32 | coding | 0 | 51436.5 / 51513.4 / 51522.0 / 51524.4 | 3487.3 / 18252.2 / 40996.0 / 80395.6 | 63.4 / 48.4 / 47.3 / 46.8 | 72.3 / 95.4 / 144.5 / 2011.5 | 15.8 / 20.6 / 21.1 / 21.3 | - | - |
| 32768 | 32 | creative | 0 | 51332.3 / 51421.3 / 51430.3 / 51432.9 | 9701.2 / 30317.8 / 32825.5 / 33576.8 | 31.9 / 29.9 / 29.0 / 28.9 | 62.9 / 95.4 / 144.5 / 875.8 | 31.3 / 33.5 / 34.5 / 34.6 | - | - |


## Derived: aggregate prefill throughput

Computed from the TTFT column above, not measured separately:

    aggregate prefill tok/s = users * ctx / (TTFT turn1 P100 in seconds)

All `users` requests fire at once, so the last first-token (P100) marks
when all `users * ctx` prompt tokens have been prefilled.  This is an
AGGREGATE rate: it is flat-to-rising with concurrency, because more users each
prefilling the same prompt is more total work in a similar window shape.
Dividing it by `users` gives the per-user rate, which falls ~1/users.

It does NOT mean the hardware is at peak: at ctx=32768 a single user already
saturates prefill, and the achieved FLOPS sit around 30% of the 4x H200 BF16
peak, limited by memory bandwidth and FP4/FP8 expert weights rather than FMA.

Caveats:

* `ctx` is the *nominal* padding target.  The padding rule assumes 4
  chars/token while real tokenizers average ~5.3, so the true prompt is
  roughly 25% shorter and these figures are ~25% high.
* P100 is a single sample (the slowest request).  A level whose P100/P50
  exceeds 2 is straggler-dominated and carries a leading `~`:
  treat it as a floor, not a measurement.

| ctx | users | task | P100 TTFT (ms) | P100/P50 | aggregate prefill tok/s |
|:---|---:|:---|---:|---:|---:|
| 32768 | 1 | coding | 2113 | 1.00 | 15,509 |
| 32768 | 1 | creative | 1830 | 1.00 | 17,908 |
| 32768 | 4 | coding | 6616 | 1.00 | 19,811 |
| 32768 | 4 | creative | 6692 | 1.00 | 19,585 |
| 32768 | 32 | coding | 51524 | 1.00 | 20,351 |
| 32768 | 32 | creative | 51433 | 1.00 | 20,387 |
