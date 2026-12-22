# H200_sglang_mtp_hicachex3

- Model: ChatModel name='Qwen/Qwen4-35B-A3B-FP8' usage=remote tasks=[coding(max_tokens=8192), creative(max_tokens=16384)] requests_per_user=5 context_lengths=[0, 32768]
- MODE: arrival=closed
- MODE: multiturn — each user runs 5 turns of one conversation (shared prefix reused across turns; server prefix/KV cache engages).
- tokens/s = completion_tokens / time-from-first-token-to-stream-end (TTFT excluded); completion_tokens from stream usage, else counted content chunks. ITL/TPOT (ms) come from per-request gap histograms; TPOT = (stream_end − first_token)/(tokens−1); burst-guarded requests (single-burst responses) are flagged, their TPOT is approximate.

Per-level latency / throughput (multiturn: shared prefix reused across each user's turns):

TTFT (ms): P50/P95/P99/P100 ascending;  tokens/s: higher is better so percentiles are inverted (P100 = slowest).

TTFT turn1 = first request (full prefill);  TTFT-post = turns 2+ (shared prefix reused — shows prefix-cache benefit).

ITL (ms) = inter-token gaps (log-spaced histogram); TPOT (ms) = per-request mean token interval = (stream_end − first_token)/(tokens−1); burst-guarded requests' TPOT is approximate and excluded from the TPOT percentiles.

Status: complete (last updated 2026-12-04 12:42:07)

| ctx | users | task | failed | TTFT turn1 P50/P95/P99/P100 (ms) | TTFT-post P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 | ITL P50/P95/P99/P100 (ms) | TPOT P50/P95/P99/P100 (ms) | prefill tok/s (agg) | cache hit % |
|:---|:---|:---|:---|---:|---:|---:|---:|---:|---:|---:|
| 0 | 1 | coding | 0 | 466.9 / 466.9 / 466.9 / 466.9 | 206.0 / 831.7 / 918.9 / 940.6 | 239.8 / 234.3 / 234.1 / 234.0 | 9.0 / 13.7 / 23.8 / 83.0 | 4.2 / 4.3 / 4.3 / 4.3 | 576 | 38.8 |
| 0 | 1 | creative | 0 | 128.8 / 128.8 / 128.8 / 128.8 | 385.2 / 951.6 / 1018.4 / 1035.0 | 201.4 / 199.9 / 199.7 / 199.7 | 9.0 / 13.7 / 23.8 / 109.5 | 5.0 / 5.0 / 5.0 / 5.0 | 1,677 | 30.9 |
| 0 | 4 | coding | 0 | 2691.0 / 2695.0 / 2695.1 / 2695.1 | 135.0 / 397.0 / 719.1 / 799.6 | 189.2 / 181.1 / 181.0 / 181.0 | 10.4 / 18.1 / 31.5 / 1751.2 | 5.3 / 5.5 / 5.5 / 5.5 | 403 | 38.7 |
| 0 | 4 | creative | 0 | 191.4 / 197.6 / 198.4 / 198.6 | 293.3 / 371.5 / 410.6 / 420.4 | 164.9 / 160.3 / 158.5 / 158.1 | 10.4 / 15.7 / 31.5 / 289.0 | 6.1 / 6.2 / 6.3 / 6.3 | 4,397 | 29.8 |
| 0 | 32 | coding | 0 | 2719.2 / 4326.6 / 4690.8 / 4729.6 | 191.4 / 393.8 / 498.5 / 7262.2 | 90.8 / 84.0 / 81.5 / 80.9 | 23.8 / 47.7 / 72.3 / 7002.0 | 11.0 / 11.9 / 12.3 / 12.4 | 1,837 | 35.9 |
| 0 | 32 | creative | 0 | 1400.7 / 4169.5 / 4403.5 / 4453.7 | 326.2 / 429.9 / 480.1 / 518.2 | 79.4 / 76.8 / 76.2 / 75.9 | 20.8 / 41.5 / 72.3 / 289.0 | 12.6 / 13.0 / 13.1 / 13.2 | ~1,568 | 30.5 |
| 0 | 64 | coding | 0 | 4841.3 / 10271.0 / 10848.8 / 10902.8 | 227.0 / 349.5 / 408.8 / 571.1 | 61.4 / 58.6 / 57.4 / 56.9 | 36.1 / 72.3 / 109.5 / 438.0 | 16.3 / 17.1 / 17.4 / 17.6 | ~1,593 | 37.3 |
| 0 | 64 | creative | 0 | 4539.3 / 10213.0 / 10709.2 / 10781.7 | 366.7 / 485.5 / 542.4 / 655.2 | 52.2 / 50.5 / 49.8 / 49.5 | 31.5 / 62.9 / 109.5 / 289.0 | 19.2 / 19.8 / 20.1 / 20.2 | ~1,296 | 30.6 |
| 32768 | 1 | coding | 0 | 752.2 / 752.2 / 752.2 / 752.2 | 171.5 / 665.9 / 734.8 / 752.0 | 240.4 / 238.7 / 238.7 / 238.7 | 9.0 / 13.7 / 27.4 / 109.5 | 4.2 / 4.2 / 4.2 / 4.2 | 32,830 | 59.2 |
| 32768 | 1 | creative | 1 | 807.2 / 807.2 / 807.2 / 807.2 | 428.6 / 808.1 / 841.8 / 850.3 | 204.0 / 200.4 / 200.3 / 200.3 | 9.0 / 13.7 / 23.8 / 125.8 | 4.9 / 5.0 / 5.0 / 5.0 | 30,584 | 47.2 |
| 32768 | 4 | coding | 0 | 9731.7 / 9981.7 / 9987.7 / 9989.2 | 225.3 / 827.7 / 926.9 / 951.8 | 187.9 / 177.6 / 177.4 / 177.3 | 11.9 / 18.1 / 31.5 / 1327.2 | 5.3 / 5.6 / 5.6 / 5.6 | 9,888 | 58.8 |
| 32768 | 4 | creative | 0 | 2355.5 / 2596.6 / 2602.6 / 2604.1 | 335.5 / 842.9 / 865.2 / 870.7 | 163.9 / 158.7 / 156.8 / 156.3 | 10.4 / 15.7 / 31.5 / 1155.5 | 6.1 / 6.3 / 6.4 / 6.4 | 37,924 | 54.7 |
| 32768 | 32 | coding | 0 | 11185.1 / 19754.1 / 20078.8 / 20127.8 | 280.5 / 1927.5 / 2418.0 / 2559.2 | 87.0 / 71.4 / 67.7 / 66.7 | 23.8 / 41.5 / 72.3 / 18473.3 | 11.5 / 14.0 / 14.8 / 15.0 | 39,257 | 59.0 |
| 32768 | 32 | creative | 0 | 10814.2 / 19350.3 / 19656.2 / 19697.7 | 402.7 / 910.8 / 1427.8 / 1582.2 | 75.4 / 65.9 / 63.7 / 63.2 | 23.8 / 41.5 / 83.0 / 18473.3 | 13.3 / 15.2 / 15.7 / 15.8 | 40,109 | 54.1 |
| 32768 | 64 | coding | 0 | 20959.0 / 38351.1 / 39815.9 / 39951.9 | 336.8 / 2226.5 / 2611.0 / 3225.7 | 57.7 / 43.7 / 41.1 / 39.1 | 36.1 / 72.3 / 109.5 / 36939.4 | 17.3 / 22.9 / 24.4 / 25.6 | 39,555 | 58.7 |
| 32768 | 64 | creative | 0 | 20695.4 / 37932.8 / 39256.2 / 39277.5 | 867.6 / 15320.8 / 22575.6 / 31194.7 | 49.5 / 41.1 / 39.7 / 37.4 | 36.1 / 72.3 / 190.7 / 36939.4 | 20.2 / 24.3 / 25.2 / 26.7 | - | 54.1 |
