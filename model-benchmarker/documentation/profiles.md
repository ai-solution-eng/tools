# Workload profiles — use-case shapes, tool gaps and the QA gate

`benchmark_chat.py --profile NAME` runs a **named workload shape** instead of the
natural-prompt `--tasks` / `--context_length` machinery. The built-in shapes
follow the team's tokenomics measurement note (Table 1 of *Tokenomics as a
Measured Quantity*) and add a synthetic **client-side tool gap** for the
agentic and RAG profiles, plus a QA SLO/regression gate.

The profile is the run's *task* in the artifact: the table `task` column is the
profile name (`agentic`, `rag`, ...), one profile per run. Natural-prompt runs
without `--profile` are unchanged.

## Built-in profiles

| profile | ISL | OSL | turns | shared prefix | cache | tool gap | QA SLOs |
|---|---:|---:|---:|---:|---|---|---|
| `chat` | 1024 | 256 | 1 | 0 | off | none | TTFT p95 ≤ 1000 ms; TPOT p99 ≤ 60 ms |
| `rag` | 8192 | 256 | 1 | 0 | off | before request: lognormal median 300 ms, σ 0.7, clamp [50, 5000] ms | TTFT p95 ≤ 1000 ms, p99 ≤ 2000 ms; TPOT p99 ≤ 60 ms |
| `coding` | 512 | 2048 | 1 | 0 | off | none | E2E p95 ≤ 60 s; TTFT p95 ≤ 2000 ms |
| `agentic` | 32768 | 512 | 10 | 30720 | on | after response: lognormal median 1500 ms, σ 0.9, clamp [200, 30000] ms | E2E p95 ≤ 5000 ms (per turn) |
| `batch` | 2048 | 512 | 1 | 0 | off | none | none (throughput only) |
| `probe` | 10 | 1 | 1 | 0 | off | none | none (1-token ingress probe) |

Aliases: `reasoning`, `code`, `codegen` → `coding`; `coding-agent`, `tool-loop` →
`agentic`; `ingress-probe` → `probe`. `--list-profiles` prints the table with
the full SLOs and descriptions.

### How the shape is built

- **ISL (input length)** is a *nominal* target. This package ships no model
  tokenizer (the deployed image has no `tokenizers`/`transformers`), so the
  prompt builder sizes the shared/fresh filler at `chars_per_token` (default
  **5.4**, calibrated from the existing filler against the served DeepSeek/Qwen
  tokenizers). Override with `--chars_per_token` if your tokenizer differs.
  The server-reported `prompt_tokens` is still captured per request and drives
  `prefill tok/s (agg)` exactly as in natural-prompt runs; the artifact stamps
  the nominal ISL and the chars/token factor.
- **OSL (output length)** is enforced in the request: `max_tokens = OSL` plus
  `ignore_eos: true` and `min_tokens: OSL` (or `min_new_tokens` with
  `--min_tokens_field`) in `extra_body`. Some endpoints reject those fields;
  `--no-force-output` drops them and OSL becomes only a `max_tokens` cap.
  vLLM accepts `min_tokens`/`ignore_eos`; current SGLang accepts `min_tokens`
  (older SGLang builds used `min_new_tokens`).
- **Shared prefix + cache arm.** With `--cache on` (the `agentic` default) the
  leading `shared_prefix_tokens` are byte-identical across every user and turn
  (`[shared-prefix]` + filler); the per-request nonce and task/tool text sit in
  the fresh suffix. With `--cache off` (the other profiles' default) the whole
  ISL is fresh and the per-request nonce is the first text, so no usable prefix
  is shared. The paper's Agentic-on arm is 32,768 ISL / 30,720 shared / 2,048
  fresh; `--cache off` is the cold arm.
- **Turns are stateless requests**, not a growing chat history: each turn is one
  request with the same shared prefix (or cold shape) and a fresh
  task/tool-result suffix. A failed turn does not poison later turns. This is
  what keeps every turn at the same ISL; natural-prompt `--multiturn` remains
  the growing-conversation mode.
- **Synthetic tool results.** The fresh suffix on later agentic turns says
  `Tool result (turn N): ...` and is filled with the same benchmark filler
  sized to the fresh-token budget. No tool, MCP server, or RAG retriever is
  actually called; the model does not have to emit a tool call; this is a load
  shape, not an agent harness. True tool-call semantics / task scoring is a
  separate agent-evaluation problem.

## The tool gap

The gap is a per-user, per-call `asyncio.sleep` in the closed-loop user
coroutine, **outside the request clocks and outside the concurrency semaphore**.
It is client think/tool time, not server latency:

- `--tool_gap_where after_response` (agentic/coding tool use): after a response,
  before the next turn. The gap after the final turn is not taken (there is no
  next request).
- `--tool_gap_where before_request` (RAG retrieval): before each request,
  including the first, so users also stagger their start.
- Delays are drawn **per call** from a lognormal distribution with the given
  median and sigma, clamped to `[min, max]`. Sigma 0 makes the gap a fixed wait
  (useful for deterministic smoke runs). `--tool_gap_median_ms 0` disables it.
- `--start_jitter_ms N` adds a uniform 0..N ms wait before each user's first
  request (default 0; the paper's closed-loop arms start together — set this for
  a more realistic staggered agent session).
- RNG stream is per user: `random.Random(uid)` when `--seed` is absent,
  `seed * 1_000_003 + uid` with `--seed`. The gap uses a separate stream from
  prompt/task selection, so changing the gap cannot change prompt content.
- The gap is **excluded from TTFT, ITL, TPOT and E2E**; those stay server-side
  request measurements. If you need user-visible task latency, compute
  `sum(per-turn E2E) + gaps`; the artifact does not fold them together. The
  agentic SLO is the paper's per-turn E2E, not the gap-inclusive task time.
- Profiles are **closed-loop only**. `--arrival_mode open` is refused with
  `--profile`; open-loop has independent one-shot arrivals and no user turn
  loop. (Natural-prompt open-loop is unchanged.)

## CLI

```bash
# discover the table
PYTHONPATH=src python3 -m model_benchmarker.benchmark_chat --list-profiles

# agentic tool loop (full paper shape): 32k/512, 10 turns, shared prefix on,
# per-call tool gap, E2E gate; write a baseline artifact
PYTHONPATH=src python3 -m model_benchmarker.benchmark_chat \
  --url https://<endpoint> --model <served-id> \
  --profile agentic --number_users 8,16,32 --seed 42 \
  --slo-gate --output results/<model>/H200x4_agentic_on.md

# cold-agentic arm and gap-free paper baseline
... --profile agentic --cache off --output ..._agentic_off.md
... --profile agentic --tool_gap_median_ms 0 --output ..._agentic_nogap.md

# RAG: retrieval gap before each request; the gap is outside the TTFT SLO
... --profile rag --number_users 8,16,32 --seed 42 --tool_gap_median_ms 300 \
  --slo-gate --output ..._rag.md

# code generation (single request 512/2048); coding agents use --profile agentic
... --profile coding --number_users 1,4 --seed 42 --slo-gate

# chat / batch
... --profile chat --number_users 4,8 --seed 42 --slo-gate
... --profile batch --number_users 4,8
```

Profile overrides (all optional):

| flag | effect |
|---|---|
| `--isl N`, `--osl N` | override target ISL / OSL |
| `--requests_per_user N` | override turns (profile default; `agentic` 10) |
| `--shared_prefix_tokens N` | override shared prefix; implies `--cache on` when `--cache` is omitted |
| `--cache on\|off` | override the prefix-cache arm (`off` forces shared prefix 0) |
| `--tool_gap_median_ms`, `--tool_gap_sigma`, `--tool_gap_min_ms`, `--tool_gap_max_ms`, `--tool_gap_where` | override the profile gap |
| `--start_jitter_ms` | per-user uniform start jitter |
| `--chars_per_token` | ISL sizing factor (default 5.4) |
| `--no-force-output`, `--min_tokens_field min_tokens\|min_new_tokens` | OSL enforcement control |
| `--slo-gate` / `--qa-gate` | evaluate the profile SLOs and exit non-zero on failure |
| `--baseline FILE`, `--regression-pct N` | compare to a previous profile artifact and fail on regression |

When `--isl` is overridden on a profile with a shared prefix (e.g. a smoke run
at 8192 instead of 32768), the shared/fresh ratio is preserved unless
`--shared_prefix_tokens` is given explicitly: agentic at `--isl 8192` becomes
7,680 shared + 512 fresh.

`--tasks`, `--context_length`, `--prompt`, `--multiturn`, `--no-nonce` and
`--max_tokens` are ignored with `--profile` (the profile owns the shape;
`--max_tokens` is rejected with a message). `--number_users`, `--output`,
`--resume*`, `--goodput`, `--temperature`, `--top_p`, `--api_key*`, `--remote`,
`--quiet` and `--seed` keep their meaning. `--goodput` remains the per-request
goodput fraction; the profile SLO gate is a separate p95/p99 aggregate check.

## QA smoke tests and regression gating

`--slo-gate` evaluates the profile's SLO table after the run and exits non-zero
if **any** expected test is missing, **any** request failed, or **any** SLO
percentile is violated (or unmeasurable, e.g. a burst-guarded TPOT). It prints
`QA GATE: PASS` / `QA GATE: FAIL — <reasons>` and stamps the same line into the
artifact summary. The atom-derived `Status:` line still reports completeness
only; the gate is a separate verdict.

`--baseline FILE` (requires `--slo-gate`) adds a relative regression check
against an earlier artifact for the **same profile**. For each matched
`(ctx, users, task)` row:

- every profile SLO metric (`TTFT`/`TPOT`/`E2E` p95/p99) may not be worse than
  baseline by more than `--regression-pct` (default 10%);
- `tokens/s` P50 may not be lower than baseline by more than the tolerance;
- for `probe`, achieved `req/s` may not be lower than baseline by more than the
  tolerance (so a direct baseline + `--regression-pct 10` is the ≥90% ingress gate);
- failed-request count may not increase;
- a current row with no baseline row fails (record the baseline for the roster);
- unmeasurable current/baseline values fail (a comparison that cannot be made is
  not a pass).

This is the multi-prompt pattern: **SLO gate = absolute floor; baseline gate =
no regression vs the previous release.** The baseline is a normal `--output`
artifact from an earlier release; record it in the results tree and pass its
path.

### Release smoke matrix (suggested)

Run these against the deployed endpoint (or the ingress path, per the release
being gated) and keep the artifacts as the release baselines:

| profile | smoke roster | expected wall time | checks |
|---|---|---|---|
| `probe` | `--number_users 1,4,16,64`, direct then public URL | short | record the direct run as `--baseline`; run the public URL with `--slo-gate --baseline direct.md` (default 10% tolerance = ≥90% of direct req/s) |
| `chat` | `--number_users 4,8`, 1 turn | seconds | TTFT p95 ≤ 1 s, TPOT p99 ≤ 60 ms |
| `rag` | `--number_users 4,8`, 1 turn, 8192/256 | seconds | TTFT p95 ≤ 1 s / p99 ≤ 2 s, TPOT p99 ≤ 60 ms; retrieval gap outside SLO |
| `coding` | `--number_users 1,4`, 512/2048 | seconds | E2E p95 ≤ 60 s, TTFT p95 ≤ 2 s |
| `agentic` | `--number_users 2,4`, 10 turns, 32768/512, cache on | ~1–2 min | per-turn E2E p95 ≤ 5 s; cache hit reported when the engine reports cached tokens |

Example release invocation (all profiles, sequential):

```bash
for prof in chat rag coding agentic; do
  PYTHONPATH=src python3 -m model_benchmarker.benchmark_chat \
    --url "$TARGET" --model "$MODEL" --profile "$prof" \
    --number_users 2,4 --seed 42 --quiet \
    --slo-gate --baseline "results/$MODEL/last_release_${prof}.md" \
    --output "results/$MODEL/release_${prof}.md" || exit 1
  echo "$prof PASS"
done
```

(`--number_users 2,4` is a smoke roster; the paper's Pareto sweeps use wider
concurrency levels. The `probe` profile is a 1-token request-rate probe, not a
chat SLO run: run it direct and through the public URL and compare achieved
req/s in the artifacts.)

### What the gate does **not** do

- For `probe`, the gate compares **achieved req/s**, not tokens/s: record the direct arm as the baseline, then run the public arm with `--slo-gate --baseline <direct.md> --regression-pct 10` (public ≥ 90% of direct req/s). The gate does not know which artifact is “direct” — that is the operator's choice.
- It does not enforce observed ISL/OSL against the profile target. ISL is
  nominal (no tokenizer in the image); OSL is enforced by the engine request
  when `force_output` is on. Check the server `prompt_tokens`/usage when shape
  fidelity matters.
- It does not run a real agent/RAG/MCP tool; the tool gap is synthetic.
- It does not replace the report/compare view for exploratory analysis or
  NDA sanitisation (see `results-and-report.md`).

## Artifacts, atoms and resume

Profile runs add:

- header bullets `- PROFILE: profile=... isl=... osl=... turns=... shared_prefix=... cache=... gap=... start_jitter=... chars_per_token=... slo=...` and a `PROFILE NOTE`;
- an `E2E (ms)` percentile group in the table (server-side request wall-clock, gap excluded), and a `req/s` scalar column (achieved request rate over the level window; for `probe` this is the ingress-gate metric);
- a `QA GATE:` summary line when `--slo-gate` is used, and `- BASELINE:` when given;
- `URL:` + `Resume fingerprint:` on **every** profile artifact (fresh runs included), with the profile/shape/gap/cache/seed in the fingerprint so a resume cannot silently mix arms;
- atoms: `profile`, `load.profile`, and `metrics.e2e_ms` (added only when present, so legacy atoms of natural-prompt runs are unchanged); the atom `test`/`test_id` task is the profile name.

`--resume` / `--resume-from` work for profile runs like any other chat artifact:
the fingerprint gate refuses a changed shape/gap/cache/seed unless
`--resume-force` is passed.

## Limits and design notes

- **Not AIPerf and not a replacement for it.** This is a ModelBenchmarker-native
  profile layer: the shapes are defined here so QA and exploratory runs can be
  driven from the app/CLI without a second harness; it is not a trace replay
  engine and does not claim AIPerf/AgentX comparability.
- **Not AgentX.** AgentX is a trace-replay workload with growing prompts,
  subagent graphs and recorded tool pauses; these profiles are fixed-shape
  synthetic sessions. Use AgentX/AIPerf for a neocloud head-to-head; do not
  publish a synthetic-gap profile as an AgentX result.
- **Serving window:** the request needs at least `ISL + OSL` tokens of model context. The paper's agentic shape is 32,768 + 512 = 33,280 tokens, so a deployment capped at 32,768 will reject it; raise the served max context or scale the profile down with `--isl`/`--osl` (and `--shared_prefix_tokens` if needed).
- **Closed-loop only.** A tool-gap profile at N users is N session slots with a
  lower offered load; N is not equal to in-flight requests. The profile table
  reports users as configured slots. (The paper's open-loop goodput successor
  remains future work for natural-prompt single-turn chat.)
- **SLO scope.** Per-turn E2E is the paper's server-side definition; the tool gap
  is client-side and excluded. A gap-inclusive “task latency” is a different
  metric (sum of per-turn E2E plus gaps); report it separately if needed.
