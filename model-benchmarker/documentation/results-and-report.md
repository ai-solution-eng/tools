# Result artifacts and the HTML report

How `benchmark_chat.py --output` files are structured, how filenames encode
the serving setup, and how
[`src/model_benchmarker/results_to_html.py`](../src/model_benchmarker/results_to_html.py)
turns the `results/` tree into one self-contained HTML report.

## Layout

```
results/
├── <model-dir>/          # one directory per model slug (e.g. qwen_38_27b)
│   └── <SETUP>.md        # one file per model × serving setup — the --output of one run
├── RAG/                  # transcripts of a separate RAG scale-benchmark tool
├── benchmark_report.html # GENERATED snapshot — re-run results_to_html.py after adding files
└── README.md             # the exact commands the committed results were produced with
```

Files must live in a per-model subdirectory — files placed directly in
`results/` are not picked up by the report. The directory name is the model
slug; add it to `MODEL_NAMES` in `results_to_html.py` for a pretty display
name (otherwise it is title-cased).

## Profile runs (`--profile`)

A profile artifact is a normal chat artifact with these additions: the
`PROFILE:` header bullet, an `E2E P50/P95/P99/P100 (ms)` table group (server-side
request wall-clock, client tool gap excluded), a `req/s` scalar column (achieved
request rate over the level window; the probe/ingress metric), and a `QA GATE:`
summary line when `--slo-gate` is used. The table `task` column is the profile name. `results_to_html.py`
parses the E2E group and ignores the extra header bullets; `atomize.py` carries
`profile` + `metrics.e2e_ms` (only when present, so legacy atoms are unchanged).
The model/profile/shape/gap/cache/seed fingerprint guards `--resume`. Details:
[profiles.md](profiles.md).

## Anatomy of a result file

Each `<SETUP>.md` is written by `write_results_file()` in `benchmark_chat.py`:

1. `# <filename stem>` — the H1 title.
2. The **run configuration as bullets** — model class/name, tasks with their
   `max_tokens`, `requests_per_user` (or `request_rate`/`level_duration`
   for open-loop), `context_lengths`, one MODE line per active mode
   (`arrival=closed|open`, `multiturn`, `no-nonce`, `prewarm`), the
   effective `extra_body` (thinking overrides), and — when `--goodput` is
   given — the **`GOODPUT SLOs:`** stamp naming every threshold. Profile runs
   add a **`PROFILE:`** bullet (shape, turns, shared prefix/cache arm, tool-gap
   distribution, chars/token, SLO table), a `PROFILE NOTE`, and — when used —
   `BASELINE:`; every profile artifact also carries `URL:` + `Resume
   fingerprint:`. This banner is built once and embedded in every rewrite, so
   even a crashed run's file records what produced it.
3. Two fixed explanation lines (percentile semantics; turn1 vs TTFT-post).
4. A **`Status:` line** — derived from the *(ctx, users, task)* atoms the table
   actually holds, never from control flow:
   - `complete — all N requested tests completed` only when every test these
     flags asked for is in the table. `N` counts the *requested* tests, not the
     rows: a resume-union artifact also carries the source's rows, which can
     include tests outside the current roster;
   - `incomplete — k/n requested tests completed; missing: ctx=0 users=128 coding,
     creative; …` when levels errored out or the roster grew since a resume
     source was written. The missing tests are named, so the file says exactly
     what it does and does not hold and a plain `--resume` can fill them in;
   - `in progress — k/n requested tests completed` between levels, or
     `INTERRUPTED`/`CRASHED` when the run died mid-sweep.
   A level where **every** request failed appends no row, so it stays missing
   and can never be counted as completed — that is the difference between a
   level that ran and a level that only started. The file is written
   atomically (`.partial` temp + `os.replace`), so an aborted benchmark always
   leaves its completed levels on disk, and never a truncated file.
5. The results table as a **GitHub-flavored Markdown table**, one row per
   (ctx, users, task), which `results_to_html.py` parses back:

```
| ctx | users | task | failed | TTFT turn1 P50/P95/P99/P100 (ms) | TTFT-post P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 | ITL P50/P95/P99/P100 (ms) | TPOT P50/P95/P99/P100 (ms) |
```

- **`ctx`** — target input-token prefill length (0 = unpadded).
- **`users`** — concurrent simulated users for that level.
- **`failed`** — requests in that row that errored (usually the 600 s read
  timeout under saturation); excluded from the percentile stats. Non-zero
  means that (ctx, users) level pushed the server past its sustainable
  concurrency/timeout budget.
- **`TTFT turn1`** — first request of a user's conversation: full cold
  prefill. Percentiles ascending; bigger is worse.
- **`TTFT-post`** — turns 2+: the shared prefix is already cached. Shown
  only in `--multiturn` runs. At padded contexts `TTFT-post ≪ turn1` is the
  prefix/KV/HiCache cache earning its keep; at `ctx=0` the post turns can be
  *slower* than turn 1, because the replayed history (long assistant
  answers) outgrows turn 1's unpadded prompt — read the pair in context.
- **`tokens/s`** — generation throughput excluding TTFT. Percentiles are
  **inverted**: P100 is the slowest stream, so higher is better everywhere.
  A small P50→P100 spread means the setup sustains the load.
- **`ITL`** (inter-token latency, ms) — P50/P95/P99/P100 of the gaps
  between consecutive text-bearing deltas, collected into a fixed
  log-spaced histogram per request (memory O(96 buckets), never raw gap
  lists) and merged per level. P99 ITL and the run-wide **max stall**
  (printed in the run header notes, tracked exactly per request) are what
  a prefill-pause or KV-eviction stall looks like from the client.
- **`TPOT`** (time per output token, ms) — per request
  `(stream_end − first_token) / (tokens − 1)`, using the same usage-token
  precedence as tokens/s. **Burst-guarded requests** (whole response in one
  burst, `gen_time < 0.05 × total`) have *approximate* TPOT — the guard
  rewrites their generation window to the full request time — so they are
  excluded from the TPOT percentiles; the goodput table prints each row's
  burst share. ITL is always raw (never inherits the guard's fallback).

Run `benchmark_chat.py` with piped/redirected stdout **only together with
`--quiet`**: per-request `print()` runs on the event loop, and a
backpressured stdout stall distorts every inter-token gap (ITL/TPOT more
than TTFT) — that pairing is documented in the flag's own help text.

### Worked example

From `results/qwen_38_27b/H200_sglang_dflash2_hicachex3_replicasx3.md`
(Qwen3.8-27B, 1× H200, SGLang + DFlash2, HiCache ×3, 3 replicas;
`Status: complete`):

| Row | Reading |
|---|---|
| ctx=0, users=1, coding | turn1 TTFT P50 1008 ms; TTFT-post P50 2879 ms — the post turn's replayed history is bigger than the unpadded turn-1 prompt. |
| ctx=32768, users=32, coding | turn1 TTFT P50 ≈ 18.0 s (cold 32k prefill under 32-user load) vs TTFT-post P50 ≈ 4.6 s (cached prefix) — the cache cuts TTFT ~4×. tokens/s P50 85.2 → P100 49.8. |
| ctx=32768, users=64, mixed | `failed = 2` of 320 requests; TTFT-post P99 ≈ 761 s — this level is past the setup's sustainable concurrency. |

## Filename grammar — `<SETUP>`

The filename is the only place the serving setup is recorded, so it follows
a fixed grammar that the report parses:

```
<GPU>[x<count>][_nvlink<N>|_<N>waynvlink][_sglang|_vllm]
    [_dflash|_dflash2|_dspark|_dsp|_eagle|_eagle3|_mtp|_mtp2|_disabled]
    [_nvfp4|_fp8|_fp8_e4m3|_bf16|_fp16][_hicache[xN]][_replicasxN][_ol].md
```

e.g. `H200_sglang_dflash2_hicachex3_replicasx3.md`, `RTXPRO6000x2_hicachex16.md`,
`H200x4_NVLink2_hicachex6.md` (4× H200 on a G2 medium — 2-way NVLink pairs),
`H200_ol.md` (open-loop arrivals), `H200.md`, `OLD_RTXPRO6000x1.md` (the
`OLD_` prefix flags the file obsolete in the report).

What the report derives from the filename (falling back to the
Model-Downloader catalog, then to `Disabled`/inference):

| Field | Source |
|---|---|
| **Model** | results sub-directory |
| **GPU type + count** | filename (e.g. `H200Sx4` → 4× NVIDIA H200 PCIe — the trailing `S` is a legacy filename marker, not SXM) |
| **NVLink topology** | `nvlinkN` / `nvlinkxN` / `Nwaynvlink` token → N GPUs per NVLink group (e.g. `NVLink2` → 2-way; absent = unrecorded). Topology changes *performance* (all-reduce bandwidth across TP), not capacity — a 2-way 4× box and an 8-way 4× box pool the same HBM, so the label calls it out before two such runs are compared |
| **MTP / speculative decoding** | `dflash2`, `dspark`, `eagle`, `dsp`, `mtp` token or catalog; else `Disabled` |
| **Weights** | `nvfp4` / `fp8` / `bf16` / `fp16` token |
| **Engine** | `sglang` / `vllm` token, or catalog image |
| **HiCache** | `hicache` or `hicachexN` token |
| **Replicas** | `replicasxN` token (default 1) |
| **Arrival mode** | `_ol` token → open-loop; closed-loop files stay **unmarked** (files whose name predates the token fall back to the run header's `MODE: arrival=open` line) |
| **Obsolete** | files starting `OLD_` |

## HTML report — `results_to_html.py`

```bash
python3 src/model_benchmarker/results_to_html.py                    # <repo-root>/results
python3 src/model_benchmarker/results_to_html.py --results path --output out.html
python3 src/model_benchmarker/results_to_html.py --catalog path/seed_catalog.json
python3 src/model_benchmarker/results_to_html.py --title "My benchmarks" --open
python3 src/model_benchmarker/results_to_html.py \
  --results_label "tools/model-benchmarker/results/" \
  --catalog_label "tools/model-downloader-web/src/model_downloader/app/seed_catalog.json"
```

| Flag | Default | Purpose |
|---|---|---|
| `--results` | `results/` two levels above the script | Results directory to scan (globs `*.md`; also parses legacy fixed-width `.txt`). |
| `--output` | `results/benchmark_report.html` | Output HTML path. |
| `--catalog` | auto-discovered | Path to the Model-Downloader `seed_catalog.json`. Discovery walks up from the script checking `ModelDownloader/src/model_downloader/app/seed_catalog.json` and `pcai-solutions/tools/model-downloader-web/src/model_downloader/app/seed_catalog.json` at each level. The catalog is a JSON list using `name` / `catalog_id` / `image` / `arguments` / `tier` / `resource_request_*` keys. Without it, MTP shows `Disabled` and the engine is inferred from the filename only. |
| `--title` | `PCAI Model Benchmarks` | Page title. |
| `--open` | off | Open the report in the default browser. |
| `--results_label` / `--catalog_label` | pcai-solutions layout paths | Display-only path labels shown in the report header. |

The report groups everything by model, shows the full serving metadata per
setup, links each run to the matching Model-Downloader catalog entry (image,
serving arguments, resources) in a "PCAI deployment config" expander, and
lets you tick 2+ setups for a **side-by-side comparison** on shared
(ctx, users, task) workloads with best/worst highlighted and a metric
selector. The HTML is fully self-contained (no external CSS/JS) — share the
file by itself, no repo checkout needed.

## Memory estimates

Files produced by `memory-estimate` (`--output results/<model>/<name>_memory.md`)
carry a `tool: memory-estimate` config row and render in the report's
**Memory** tab: config + structure tables, the `Status:` line (fits / does
not fit / unknown weights), the deployment-scenario verdicts, and the
capacity grid (concurrent requests per context length) behind a details
expander. Like the RAG tab, they never appear in the "All models" view and
carry no compare checkbox. The wide grid rows are deliberately
unparseable as chat rows, and the `tool:` row keeps them out of
`parse_rag_table`'s path.

## RAG transcripts

The files in `results/RAG/` are Markdown transcripts of a separate RAG
scale-benchmark tool (`benchmark.py --mode mcp` from the MultimodalRAG
project: N concurrent users, fixed duration, top-k retrieval against an
MCP server). They carry their own configuration table and are parsed by a
dedicated path in the report generator — do not mix that format with
`benchmark_chat.py` output files.

## Caveats when comparing runs

- Shared premier models (e.g. DeepSeek) serve teammates' live traffic;
  measured throughput reflects that contention, not the pod's ceiling.
- Keep `MODEL_POOL_MAX_CONNECTIONS` ≥ your max `--number_users`, or
  high-percentile TTFT becomes a client-side artifact (see
  [`cli-reference.md`](cli-reference.md)).
- The default per-request nonce makes turn 1 a true cold prefill by design —
  a deliberate worst case. Only compare runs that used the same
  nonce/multiturn/prewarm regime.
- **Closed-loop and open-loop numbers are never compared** — the HTML
  report's compare view refuses mixed-mode selection outright. Open-loop
  TTFT includes server-side queueing (requests arrive on a schedule, not
  when a user slot frees); that queueing is the measurement, not noise.
- There are no saved non-HiCache runs in the committed tree: this setup was
  built for the hierarchical cache, so that is all there is data for.

## Goodput (MB-D)

`--goodput "ttft<=2000,tpot<=50"` turns each run's per-request records into
a **goodput fraction**: the share of *successful* requests meeting **every**
SLO (thresholds in ms; per-metric fractions reported alongside the joint
one). Semantics, stamped in the artifact header next to the mode:

- Failed requests are **not goodput** (vLLM convention) — they stay in the
  `failed` column, never as goodput misses.
- **Burst-guarded requests have approximate TPOT** (the guard rewrote their
  generation window), so they are excluded from `tpot` predicates — neither
  hit nor miss — while still counting for `ttft`. Each goodput row prints
  its burst-guarded share so the reader knows which policy applied.
- SLO metrics: `ttft`, `tpot`, `itl_p99` / `itl_p50` (histogram
  percentiles), `max_stall` (exact running max gap). The run summary adds a
  **max goodput-satisfying load** line: the largest level (ctx, users)
  whose goodput ≥ 90%.
- A goodput number without its thresholds is meaningless — the thresholds
  are mandatory in the artifact header (a `_gp` filename token is optional;
  the header stamp is not).
