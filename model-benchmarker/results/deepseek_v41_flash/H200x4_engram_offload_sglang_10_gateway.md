# report

- Model: ChatModel name='Deepseek-V4.1-Flash-1214' usage=remote tasks=[coding(max_tokens=8192), creative(max_tokens=16384)] requests_per_user=5 context_lengths=[0, 32768]
- MODE: arrival=closed
- MODE: multiturn — each user runs 5 turns of one conversation (shared prefix reused across turns; server prefix/KV cache engages).
- tokens/s = completion_tokens / time-from-first-token-to-stream-end (TTFT excluded); completion_tokens from stream usage, else counted content chunks. ITL/TPOT (ms) come from per-request gap histograms; TPOT = (stream_end − first_token)/(tokens−1); burst-guarded requests (single-burst responses) are flagged, their TPOT is approximate.

Per-level latency / throughput (multiturn: shared prefix reused across each user's turns):

TTFT (ms): P50/P95/P99/P100 ascending;  tokens/s: higher is better so percentiles are inverted (P100 = slowest).

TTFT turn1 = first request (full prefill);  TTFT-post = turns 2+ (shared prefix reused — shows prefix-cache benefit).

ITL (ms) = inter-token gaps (log-spaced histogram); TPOT (ms) = per-request mean token interval = (stream_end − first_token)/(tokens−1); burst-guarded requests' TPOT is approximate and excluded from the TPOT percentiles.

Status: complete — all 16 requested tests completed (last updated 2026-12-20 05:59:55)

| ctx | users | task | failed | TTFT turn1 P50/P95/P99/P100 (ms) | TTFT-post P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 | ITL P50/P95/P99/P100 (ms) | TPOT P50/P95/P99/P100 (ms) | prefill tok/s (agg) | cache hit % |
|:---|:---|:---|:---|---:|---:|---:|---:|---:|---:|---:|
| 0 | 1 | coding | 0 | 668.0 / 668.0 / 668.0 / 668.0 | 565.7 / 633.7 / 640.2 / 641.9 | 282.1 / 235.0 / 232.5 / 231.9 | 18.1 / 31.5 / 62.9 / 166.0 | 3.5 / 4.3 / 4.3 / 4.3 | 377 | 97.7 |
| 0 | 1 | creative | 0 | 317.0 / 317.0 / 317.0 / 317.0 | 510.3 / 554.3 / 558.0 / 558.9 | 115.3 / 108.2 / 108.0 / 107.9 | 18.1 / 36.1 / 62.9 / 166.0 | 8.7 / 9.2 / 9.3 / 9.3 | 571 | 94.9 |
| 0 | 4 | coding | 0 | 2822.8 / 2831.7 / 2832.2 / 2832.4 | 503.9 / 590.7 / 596.8 / 598.4 | 245.4 / 196.5 / 195.4 / 195.2 | 20.8 / 36.1 / 72.3 / 289.0 | 4.1 / 5.1 / 5.1 / 5.1 | 353 | 96.8 |
| 0 | 4 | creative | 0 | 645.5 / 652.9 / 653.5 / 653.7 | 462.1 / 499.1 / 518.6 / 523.4 | 107.3 / 95.7 / 94.5 / 94.1 | 18.1 / 36.1 / 72.3 / 331.9 | 9.3 / 10.5 / 10.6 / 10.6 | 1,120 | 94.7 |
| 0 | 32 | coding | 0 | 4560.5 / 4922.9 / 6433.0 / 7109.7 | 517.6 / 868.6 / 2437.0 / 2575.9 | 111.3 / 97.7 / 95.6 / 95.2 | 41.5 / 83.0 / 251.6 / 5306.9 | 9.0 / 10.2 / 10.5 / 10.5 | 1,122 | 96.9 |
| 0 | 32 | creative | 0 | 1876.1 / 4434.7 / 4685.3 / 4746.1 | 442.5 / 683.2 / 828.3 / 967.7 | 56.0 / 50.0 / 48.8 / 48.1 | 36.1 / 72.3 / 219.0 / 762.4 | 17.9 / 20.0 / 20.5 / 20.8 | ~1,235 | 94.5 |
| 0 | 64 | coding | 0 | 5059.3 / 10953.6 / 12486.2 / 12572.5 | 525.1 / 1838.6 / 2499.7 / 7570.4 | 76.7 / 61.8 / 59.5 / 58.2 | 54.8 / 144.5 / 289.0 / 7002.0 | 13.0 / 16.2 / 16.8 / 17.2 | ~1,272 | 96.9 |
| 0 | 64 | creative | 0 | 5375.1 / 10700.3 / 11284.8 / 11318.9 | 471.5 / 683.3 / 731.5 / 821.6 | 37.2 / 33.8 / 32.7 / 31.7 | 54.8 / 125.8 / 251.6 / 1155.5 | 26.9 / 29.6 / 30.5 / 31.6 | ~1,033 | 94.4 |
| 32768 | 1 | coding | 0 | 1225.2 / 1225.2 / 1225.2 / 1225.2 | 617.0 / 687.7 / 691.6 / 692.5 | 276.4 / 252.1 / 249.8 / 249.2 | 18.1 / 31.5 / 62.9 / 166.0 | 3.6 / 4.0 / 4.0 / 4.0 | 19,673 | 84.6 |
| 32768 | 1 | creative | 0 | 1145.5 / 1145.5 / 1145.5 / 1145.5 | 633.1 / 737.4 / 751.5 / 755.0 | 108.1 / 107.1 / 107.0 / 107.0 | 18.1 / 31.5 / 62.9 / 219.0 | 9.3 / 9.3 / 9.3 / 9.4 | 21,024 | 83.1 |
| 32768 | 4 | coding | 2 | 2495.7 / 3231.1 / 3285.7 / 3299.3 | 681.4 / 766.9 / 772.3 / 773.6 | 237.1 / 191.9 / 188.5 / 187.6 | 20.8 / 36.1 / 62.9 / 1751.2 | 4.2 / 5.2 / 5.3 / 5.3 | 29,222 | 83.8 |
| 32768 | 4 | creative | 0 | 2590.7 / 3419.0 / 3482.1 / 3497.9 | 633.6 / 728.6 / 737.7 / 739.9 | 102.6 / 92.2 / 88.1 / 87.1 | 20.8 / 36.1 / 72.3 / 2310.5 | 9.8 / 10.9 / 11.4 / 11.5 | 27,543 | 83.0 |
| 32768 | 32 | coding | 0 | 13856.8 / 25064.5 / 25668.2 / 25735.5 | 643.3 / 841.5 / 974.7 / 1147.4 | 108.2 / 74.6 / 69.6 / 69.3 | 47.7 / 83.0 / 219.0 / 24373.7 | 9.2 / 13.4 / 14.4 / 14.4 | 29,970 | 85.8 |
| 32768 | 32 | creative | 0 | 14809.5 / 25454.8 / 26078.4 / 26164.6 | 595.0 / 775.8 / 859.4 / 895.7 | 53.4 / 37.9 / 35.0 / 34.9 | 41.5 / 72.3 / 219.0 / 24373.7 | 18.7 / 26.4 / 28.6 / 28.7 | 29,456 | 82.8 |
| 32768 | 64 | coding | 0 | 27207.8 / 48967.0 / 50594.7 / 50708.0 | 664.6 / 848.2 / 937.0 / 985.3 | 72.5 / 45.6 / 40.9 / 36.1 | 62.9 / 125.8 / 251.6 / 48738.0 | 13.8 / 21.9 / 24.5 / 27.7 | 30,421 | 85.5 |
| 32768 | 64 | creative | 0 | 27370.7 / 49495.0 / 51036.2 / 51189.6 | 630.4 / 845.1 / 952.6 / 1017.7 | 33.2 / 23.4 / 21.0 / 19.0 | 62.9 / 125.8 / 251.6 / 48738.0 | 30.1 / 42.7 / 47.6 / 52.8 | 30,113 | 82.8 |