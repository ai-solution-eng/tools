# report

- Model: ChatModel name='deepseek-v4.1-flash' usage=local tasks=[coding(max_tokens=8192), creative(max_tokens=16384)] requests_per_user=5 context_lengths=[32768]
- MODE: arrival=closed
- MODE: multiturn — each user runs 5 turns of one conversation (shared prefix reused across turns; server prefix/KV cache engages).
- tokens/s = completion_tokens / time-from-first-token-to-stream-end (TTFT excluded); completion_tokens from stream usage, else counted content chunks. ITL/TPOT (ms) come from per-request gap histograms; TPOT = (stream_end − first_token)/(tokens−1); burst-guarded requests (single-burst responses) are flagged, their TPOT is approximate.
- URL: http://deepseek-v41-flash-offload.project-user-andrew-bydlon.svc.cluster.local
- Resume fingerprint: arrival=closed|rpu=5|tasks=coding,creative|multiturn=True|no_nonce=False|separate_tasks=True

Per-level latency / throughput (multiturn: shared prefix reused across each user's turns):

TTFT (ms): P50/P95/P99/P100 ascending;  tokens/s: higher is better so percentiles are inverted (P100 = slowest).

TTFT turn1 = first request (full prefill);  TTFT-post = turns 2+ (shared prefix reused — shows prefix-cache benefit).

ITL (ms) = inter-token gaps (log-spaced histogram); TPOT (ms) = per-request mean token interval = (stream_end − first_token)/(tokens−1); burst-guarded requests' TPOT is approximate and excluded from the TPOT percentiles.

Status: complete — all 4 levels completed (last updated 2026-10-04 20:44:02)

| ctx | users | task | failed | TTFT turn1 P50/P95/P99/P100 (ms) | TTFT-post P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 | ITL P50/P95/P99/P100 (ms) | TPOT P50/P95/P99/P100 (ms) |
|:---|:---|:---|:---|---:|---:|---:|---:|---:|
| 0 | 1 | coding | 0 | 729.2 / 729.2 / 729.2 / 729.2 | 473.0 / 1626.6 / 1785.9 / 1825.7 | 177.0 / 156.8 / 154.4 / 153.8 | 27.4 / 41.5 / 62.9 / 125.8 | 5.7 / 6.4 / 6.5 / 6.5 |
| 0 | 1 | creative | 0 | 376.1 / 376.1 / 376.1 / 376.1 | 492.5 / 3154.0 / 3517.3 / 3608.1 | 82.2 / 76.1 / 75.4 / 75.2 | 27.4 / 41.5 / 62.9 / 125.8 | 12.2 / 13.2 / 13.3 / 13.3 |
| 0 | 4 | coding | 0 | 4164.0 / 4169.4 / 4170.0 / 4170.2 | 475.2 / 1210.4 / 1417.1 / 1468.7 | 133.4 / 108.6 / 108.6 / 108.6 | 41.5 / 47.7 / 83.0 / 2654.0 | 7.5 / 9.2 / 9.2 / 9.2 |
| 0 | 4 | creative | 0 | 565.1 / 572.2 / 572.7 / 572.8 | 424.7 / 515.3 / 528.7 / 532.1 | 68.1 / 56.6 / 56.4 / 56.3 | 36.1 / 47.7 / 72.3 / 331.9 | 14.7 / 17.7 / 17.7 / 17.8 |
| 0 | 32 | coding | 0 | 9364.0 / 13355.8 / 13361.0 / 13361.3 | 575.6 / 973.6 / 2686.9 / 2905.4 | 39.7 / 32.8 / 32.0 / 31.4 | 125.8 / 166.0 / 289.0 / 9238.4 | 25.2 / 30.4 / 31.2 / 31.9 |
| 0 | 32 | creative | 0 | 1768.2 / 4495.4 / 4772.4 / 4775.6 | 506.6 / 668.3 / 742.8 / 749.7 | 20.1 / 16.4 / 16.1 / 15.8 | 125.8 / 166.0 / 289.0 / 1155.5 | 49.8 / 60.9 / 62.2 / 63.3 |
| 0 | 64 | coding | 0 | 5025.0 / 12861.7 / 12898.1 / 12918.5 | 722.6 / 1320.3 / 2335.9 / 2484.7 | 22.1 / 18.9 / 18.5 / 18.1 | 219.0 / 289.0 / 438.0 / 7002.0 | 45.2 / 53.0 / 54.1 / 55.2 |
| 0 | 64 | creative | 0 | 7002.6 / 10987.4 / 11179.2 / 11191.8 | 626.7 / 801.6 / 877.4 / 1523.3 | 11.9 / 9.2 / 9.1 / 8.6 | 219.0 / 331.9 / 438.0 / 6095.8 | 83.8 / 108.5 / 110.5 / 115.7 |
| 32768 | 1 | coding | 0 | 4441.5 / 4441.5 / 4441.5 / 4441.5 | 704.2 / 769.4 / 776.9 / 778.8 | 190.8 / 159.4 / 156.7 / 156.1 | 27.4 / 41.5 / 62.9 / 190.7 | 5.2 / 6.3 / 6.4 / 6.4 |
| 32768 | 1 | creative | 0 | 3955.3 / 3955.3 / 3955.3 / 3955.3 | 652.5 / 740.6 / 745.1 / 746.2 | 86.5 / 82.4 / 82.1 / 82.0 | 27.4 / 36.1 / 62.9 / 166.0 | 11.6 / 12.1 / 12.2 / 12.2 |
| 32768 | 4 | coding | 0 | 10915.3 / 15116.2 / 15441.0 / 15522.2 | 551.3 / 655.9 / 693.8 / 703.2 | 131.6 / 97.4 / 92.6 / 91.5 | 41.5 / 47.7 / 95.4 / 10611.8 | 7.6 / 10.3 / 10.8 / 10.9 |
| 32768 | 4 | creative | 0 | 11043.0 / 15158.1 / 15466.8 / 15543.9 | 506.8 / 636.9 / 650.8 / 654.3 | 58.3 / 50.3 / 49.9 / 49.8 | 36.1 / 47.7 / 83.0 / 10611.8 | 17.2 / 19.9 / 20.0 / 20.1 |
| 32768 | 32 | coding | 0 | 64003.4 / 116147.5 / 119232.3 / 119709.2 | 708.7 / 842.4 / 998.4 / 1040.6 | 37.4 / 22.5 / 20.1 / 19.4 | 125.8 / 166.0 / 331.9 / 60000.0 | 26.7 / 44.4 / 49.7 / 51.5 |
| 32768 | 32 | creative | 0 | 63855.1 / 116150.6 / 119230.3 / 119694.9 | 662.5 / 871.5 / 932.5 / 957.8 | 20.6 / 11.3 / 9.8 / 7.8 | 125.8 / 190.7 / 331.9 / 60000.0 | 48.6 / 88.9 / 102.6 / 128.1 |
| 32768 | 64 | coding | 0 | 122559.3 / 228620.0 / 237151.4 / 238096.9 | 909.6 / 1100.6 / 1279.1 / 2294.3 | 21.2 / 12.0 / 10.6 / 8.5 | 251.6 / 331.9 / 438.0 / 60000.0 | 47.3 / 83.5 / 94.0 / 117.8 |
| 32768 | 64 | creative | 0 | 122434.3 / 228973.6 / 237529.1 / 238505.5 | 872.9 / 1095.7 / 1211.1 / 1444.7 | 10.9 / 5.5 / 4.9 / 4.2 | 219.0 / 331.9 / 438.0 / 60000.0 | 91.8 / 180.8 / 203.5 / 238.3 |