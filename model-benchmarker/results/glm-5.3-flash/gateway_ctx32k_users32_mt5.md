# gateway_ctx32k_users32_mt5

- Model: ChatModel name='glm53-flash' usage=remote tasks=[coding(max_tokens=8192), creative(max_tokens=16384)] requests_per_user=5 context_lengths=[32768]
- MODE: arrival=closed
- MODE: multiturn — each user runs 5 turns of one conversation (shared prefix reused across turns; server prefix/KV cache engages).
- tokens/s = completion_tokens / time-from-first-token-to-stream-end (TTFT excluded); completion_tokens from stream usage, else counted content chunks. ITL/TPOT (ms) come from per-request gap histograms; TPOT = (stream_end − first_token)/(tokens−1); burst-guarded requests (single-burst responses) are flagged, their TPOT is approximate.

Per-level latency / throughput (multiturn: shared prefix reused across each user's turns):

TTFT (ms): P50/P95/P99/P100 ascending;  tokens/s: higher is better so percentiles are inverted (P100 = slowest).

TTFT turn1 = first request (full prefill);  TTFT-post = turns 2+ (shared prefix reused — shows prefix-cache benefit).

ITL (ms) = inter-token gaps (log-spaced histogram); TPOT (ms) = per-request mean token interval = (stream_end − first_token)/(tokens−1); burst-guarded requests' TPOT is approximate and excluded from the TPOT percentiles.

Status: complete — all 2 levels completed (last updated 2026-12-03 09:56:31)

| ctx | users | task | failed | TTFT turn1 P50/P95/P99/P100 (ms) | TTFT-post P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 | ITL P50/P95/P99/P100 (ms) | TPOT P50/P95/P99/P100 (ms) | prefill tok/s (agg) | cache hit % |
|:---|:---|:---|:---|---:|---:|---:|---:|---:|---:|---:|
| 32768 | 32 | coding | 32 | 32871.5 / 51234.0 / 52868.3 / 53277.9 | 858.5 / 13204.2 / 21078.0 / 24970.7 | 53.5 / 39.6 / 36.4 / 35.4 | 47.7 / 54.8 / 72.3 / 60000.0 | 18.7 / 25.2 / 27.5 / 28.2 | 11,112 | 74.4 |
| 32768 | 32 | creative | 16 | 24251.3 / 42871.4 / 44519.1 / 44931.3 | 1078.3 / 25291.1 / 34204.2 / 35785.7 | 38.4 / 33.8 / 32.3 / 30.3 | 47.7 / 54.8 / 62.9 / 60000.0 | 26.1 / 29.6 / 31.0 / 33.0 | 13,175 | 75.1 |