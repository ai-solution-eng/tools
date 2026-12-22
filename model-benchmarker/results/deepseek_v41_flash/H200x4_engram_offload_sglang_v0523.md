P# report

- Model: ChatModel name='deepseek-v4.1-flash-1017' usage=local tasks=[coding(max_tokens=8192), creative(max_tokens=16384)] requests_per_user=5 context_lengths=[0, 32768]
- MODE: arrival=closed
- MODE: multiturn — each user runs 5 turns of one conversation (shared prefix reused across turns; server prefix/KV cache engages).
- tokens/s = completion_tokens / time-from-first-token-to-stream-end (TTFT excluded); completion_tokens from stream usage, else counted content chunks. ITL/TPOT (ms) come from per-request gap histograms; TPOT = (stream_end − first_token)/(tokens−1); burst-guarded requests (single-burst responses) are flagged, their TPOT is approximate.

Per-level latency / throughput (multiturn: shared prefix reused across each user's turns):

TTFT (ms): P50/P95/P99/P100 ascending;  tokens/s: higher is better so percentiles are inverted (P100 = slowest).

TTFT turn1 = first request (full prefill);  TTFT-post = turns 2+ (shared prefix reused — shows prefix-cache benefit).

ITL (ms) = inter-token gaps (log-spaced histogram); TPOT (ms) = per-request mean token interval = (stream_end − first_token)/(tokens−1); burst-guarded requests' TPOT is approximate and excluded from the TPOT percentiles.

Status: complete — all 16 levels completed (last updated 2026-10-18 14:42:22)

| ctx | users | task | failed | TTFT turn1 P50/P95/P99/P100 (ms) | TTFT-post P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 | ITL P50/P95/P99/P100 (ms) | TPOT P50/P95/P99/P100 (ms) |
|:---|:---|:---|:---|---:|---:|---:|---:|---:|
| 0 | 1 | coding | 0 | 533.8 / 533.8 / 533.8 / 533.8 | 441.4 / 527.5 / 535.0 / 536.9 | 354.6 / 307.3 / 302.6 / 301.5 | 13.7 / 23.8 / 47.7 / 109.5 | 2.8 / 3.3 / 3.3 / 3.3 |
| 0 | 1 | creative | 0 | 366.5 / 366.5 / 366.5 / 366.5 | 469.5 / 505.9 / 509.1 / 509.9 | 247.1 / 146.1 / 144.7 / 144.3 | 13.7 / 23.8 / 41.5 / 144.5 | 4.0 / 6.9 / 6.9 / 6.9 |
| 0 | 4 | coding | 0 | 451.8 / 452.9 / 453.0 / 453.0 | 426.0 / 534.7 / 564.1 / 571.5 | 239.5 / 213.5 / 208.0 / 206.6 | 20.8 / 31.5 / 54.8 / 331.9 | 4.2 / 4.7 / 4.8 / 4.8 |
| 0 | 4 | creative | 0 | 514.3 / 520.2 / 520.8 / 520.9 | 336.2 / 497.4 / 502.8 / 504.1 | 141.0 / 108.6 / 108.5 / 108.5 | 18.1 / 27.4 / 54.8 / 331.9 | 7.1 / 9.2 / 9.2 / 9.2 |
| 0 | 32 | coding | 0 | 8643.8 / 10093.1 / 11828.2 / 11843.0 | 455.2 / 786.0 / 908.4 / 1466.1 | 101.4 / 91.7 / 90.4 / 89.7 | 47.7 / 83.0 / 251.6 / 8042.8 | 9.9 / 10.9 / 11.1 / 11.1 |
| 0 | 32 | creative | 0 | 1838.8 / 4342.1 / 4701.2 / 4805.8 | 428.4 / 629.1 / 685.6 / 706.2 | 60.9 / 45.3 / 44.0 / 43.8 | 41.5 / 72.3 / 251.6 / 1005.9 | 16.4 / 22.1 / 22.7 / 22.9 |
| 0 | 64 | coding | 0 | 5326.8 / 11767.7 / 11791.4 / 11821.9 | 529.7 / 804.6 / 1377.2 / 1606.0 | 68.1 / 62.8 / 61.0 / 59.8 | 62.9 / 166.0 / 331.9 / 4022.2 | 14.7 / 15.9 / 16.4 / 16.7 |
| 0 | 64 | creative | 0 | 4864.3 / 10690.6 / 11212.0 / 11235.8 | 450.8 / 681.0 / 859.9 / 953.3 | 43.0 / 29.7 / 28.4 / 27.1 | 54.8 / 190.7 / 331.9 / 2011.5 | 23.2 / 33.7 / 35.3 / 36.9 |
| 32768 | 1 | coding | 0 | 2845.5 / 2845.5 / 2845.5 / 2845.5 | 675.6 / 754.2 / 764.5 / 767.0 | 325.7 / 298.0 / 296.3 / 295.9 | 13.7 / 20.8 / 47.7 / 144.5 | 3.1 / 3.4 / 3.4 / 3.4 |
| 32768 | 1 | creative | 0 | 3097.0 / 3097.0 / 3097.0 / 3097.0 | 592.2 / 676.7 / 680.6 / 681.6 | 217.3 / 140.5 / 136.0 / 134.9 | 13.7 / 23.8 / 47.7 / 109.5 | 4.6 / 7.2 / 7.4 / 7.4 |
| 32768 | 4 | coding | 0 | 9309.4 / 11356.6 / 11377.8 / 11383.1 | 573.4 / 694.2 / 727.0 / 735.2 | 235.9 / 181.1 / 168.2 / 165.0 | 20.8 / 31.5 / 72.3 / 5306.9 | 4.2 / 5.5 / 6.0 / 6.1 |
| 32768 | 4 | creative | 0 | 9402.6 / 11395.7 / 11418.1 / 11423.6 | 512.6 / 722.2 / 724.0 / 724.5 | 129.0 / 83.6 / 82.0 / 81.6 | 20.8 / 31.5 / 62.9 / 5306.9 | 7.8 / 12.0 / 12.2 / 12.3 |
| 32768 | 32 | coding | 0 | 48693.4 / 86380.9 / 87950.4 / 87980.5 | 618.9 / 874.3 / 1008.6 / 1104.6 | 86.3 / 40.2 / 33.5 / 31.8 | 54.8 / 109.5 / 289.0 / 60000.0 | 11.6 / 24.9 / 29.9 / 31.5 |
| 32768 | 32 | creative | 0 | 48542.8 / 86529.5 / 88188.0 / 88208.7 | 576.7 / 814.5 / 1381.0 / 1449.1 | 51.9 / 20.8 / 17.9 / 16.3 | 47.7 / 95.4 / 251.6 / 60000.0 | 19.3 / 48.1 / 55.8 / 61.2 |
| 32768 | 64 | coding | 0 | 91504.8 / 169290.3 / 175162.5 / 175263.5 | 674.2 / 918.5 / 971.4 / 1035.2 | 57.1 / 23.3 / 19.4 / 17.1 | 83.0 / 190.7 / 331.9 / 60000.0 | 17.5 / 42.9 / 51.5 / 58.5 |
| 32768 | 64 | creative | 0 | 91581.4 / 169206.6 / 175178.6 / 175285.8 | 608.9 / 896.1 / 1089.6 / 1157.0 | 34.6 / 11.5 / 9.4 / 7.9 | 72.3 / 190.7 / 289.0 / 60000.0 | 28.9 / 87.0 / 106.0 / 127.3 |

## Derived: aggregate prefill throughput

Computed from the TTFT column above, not measured separately:

    aggregate prefill tok/s = users * ctx / (TTFT P100 in seconds)

All `users` requests fire at once, so the last first-token (P100) marks
when all `users * ctx` prompt tokens have been prefilled.  This is an
AGGREGATE rate: it stays flat as concurrency rises, because more users each
prefilling the same prompt is more total work in a similar window shape.
Dividing it by `users` gives the per-user rate, which falls ~1/users.

Caveats:

* `ctx` is the *nominal* padding target. The padding rule assumes 4
  chars/token while real tokenizers average ~5.3, so the true prompt is
  roughly 25% shorter and these figures are ~25% high. New runs record the
  server-reported `prompt_tokens` and use it instead.
* P100 is a single sample (the slowest request). A level whose P100/P50
  exceeds 2 is straggler-dominated and is marked with a leading
  `~` - treat it as a floor, not a measurement.

| ctx | users | task | P100 TTFT (ms) | P100/P50 | aggregate prefill tok/s |
|:---|---:|:---|---:|---:|---:|
| 32768 | 1 | coding | 2846 | 1.00 | 11,516 |
| 32768 | 1 | creative | 3097 | 1.00 | 10,581 |
| 32768 | 4 | coding | 11383 | 1.22 | 11,515 |
| 32768 | 4 | creative | 11424 | 1.21 | 11,474 |
| 32768 | 32 | coding | 87980 | 1.81 | 11,918 |
| 32768 | 32 | creative | 88209 | 1.82 | 11,887 |
| 32768 | 64 | coding | 175264 | 1.92 | 11,966 |
| 32768 | 64 | creative | 175286 | 1.91 | 11,964 |
