#!/usr/bin/env python3
"""Generate the DeepSeek-V4.1-Flash image comparison from results/.

Inputs (committed in results/deepseek_v41_flash/):
  H200x4_engram_offload_seed_v0521.md   seed (0521 custom DeepSeek image; reported v0.5.21, 2-4 Oct)
  H200x4_engram_offload.md              0.5.22 (18 Oct; the file historically called "5.23")
  H200x4_engram_offload_sglang_1_0.md   1.0 (v1.0.0, 13 Dec + 15 Dec 128 rows)

Outputs:
  results/deepseek_v41_flash/IMAGE_COMPARISON.md   (canonical)
  results/deepseek_v41_flash/image_comparison.csv  (all rows, machine-readable)
  results/deepseek_v41_flash/image_comparison.json (states metadata + rows)
  documentation/deepseek-v41-sglang-image-comparison.md (same doc, docs tree copy)

Run: python3 documentation/make_v41_sglang_comparison.py
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from model_benchmarker import results_to_html as rh  # noqa: E402

RESULTS_DIR = ROOT / "results" / "deepseek_v41_flash"
OUT_RESULTS = RESULTS_DIR / "IMAGE_COMPARISON.md"
OUT_DOCS = ROOT / "documentation" / "deepseek-v41-sglang-image-comparison.md"
CSV_OUT = RESULTS_DIR / "image_comparison.csv"
JSON_OUT = RESULTS_DIR / "image_comparison.json"

# (internal key, display label, engine/image, run window, checkpoint, run id, artifact)
STATES = [
    (
        "seed",
        "seed (0521)",
        "custom DeepSeek image (reported engine v0.5.21-cu130)",
        "2-4 Oct 2026",
        "DeepSeek-V4.1-Flash (original, pre-1017)",
        "20261004T193334Z-ed775123 (fused from six 2-4 Oct attempts)",
        "H200x4_engram_offload_seed_v0521.md",
    ),
    (
        "v0.5.22",
        "0.5.22",
        "v0.5.22-cu130",
        "18 Oct 2026",
        "DeepSeek-V4.1-Flash-1017",
        "20261018T133227Z-5c566125",
        "H200x4_engram_offload.md",
    ),
    (
        "v1.0",
        "1.0",
        "v1.0.0-cu130",
        "13 + 15 Dec 2026",
        "DeepSeek-V4.1-Flash-1017-era",
        "20261213T015816Z-d2e370b4 + 20261215T050815Z-d2f75eed (128-user rows)",
        "H200x4_engram_offload_sglang_1_0.md",
    ),
]

FILES = {
    "seed": "H200x4_engram_offload_seed_v0521.md",
    "v0.5.22": "H200x4_engram_offload.md",
    "v1.0": "H200x4_engram_offload_sglang_1_0.md",
}


def _parse_console(text: str) -> list[dict]:
    """Parse the raw fixed-width console table (the 1.0 file has no Markdown header)."""
    rows: list[dict] = []
    for line in text.splitlines():
        if "|" not in line:
            continue
        parts = [p.strip() for p in line.split("|")]
        head = parts[0].split()
        if len(head) != 4 or not all(h.lstrip("~").isdigit() for h in (head[0], head[1], head[3])):
            continue
        groups: list[list[float]] = []
        for seg in parts[1:]:
            vals = seg.split()
            if len(vals) == 4:
                try:
                    groups.append([float(v) for v in vals])
                except ValueError:
                    pass
        if len(groups) < 5:
            continue
        rows.append(
            {
                "ctx": int(head[0]),
                "users": int(head[1]),
                "task": head[2],
                "failed": int(head[3]),
                "ttft": groups[0],
                "ttft_post": groups[1],
                "tokens": groups[2],
                "itl": groups[3],
                "tpot": groups[4],
            }
        )
    return rows


def _load(name: str) -> list[dict]:
    path = ROOT / "results" / "deepseek_v41_flash" / FILES[name]
    text = path.read_text(encoding="utf-8")
    if name == "v1.0":
        return _parse_console(text)
    _mode, rows, _arrival = rh.parse_chat_table_full(text)
    return rows


DATA = {name: _load(name) for name in FILES}


def get(state: str, ctx: int, users: int, task: str) -> dict:
    for r in DATA[state]:
        if (r["ctx"], r["users"], r["task"]) == (ctx, users, task):
            return r
    raise KeyError((state, ctx, users, task))


def fmt_user(users: int, state: str) -> str:
    try:
        return f"{get(state, 32768, users, 'coding')['ttft'][0]:,.1f}"
    except KeyError:
        return "—"


def table(headers: list[str], rows: list[list[str]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join([":---"] + ["---:"] * (len(headers) - 1)) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out


lines: list[str] = []
lines += [
    "# DeepSeek-V4.1-Flash on 4× H200: seed (0521), 0.5.22 and 1.0",
    "",
    "*Recovered comparison of the three direct in-cluster benchmark states. Generated from the files in*",
    "*`results/deepseek_v41_flash/` by `documentation/make_v41_sglang_comparison.py` on 2026-12-22.*",
    "",
    "**Headline:** on 32K coding at 64 concurrent users, the **seed (0521)** image served **122.6 s** turn-1 P50",
    "at **21.2 tok/s** per user; **0.5.22** served **91.5 s** at **57.1 tok/s**; **1.0** served",
    "**28.6 s** at **70.3 tok/s**. That is **4.3× faster first token** and **3.3× faster per-user decode** from",
    "seed to 1.0. The middle jump is real but the two jumps are not controlled single-variable A/Bs — see",
    "the caveats at the end.",
    "",
    "## Files in `results/deepseek_v41_flash/`",
    "",
]
lines += table(
    ["file", "state", "what it is"],
    [
        [
            "`H200x4_engram_offload_seed_v0521.md`",
            "seed (0521)",
            "recovered seed run, 2-4 Oct; custom DeepSeek image (reported engine v0.5.21-cu130); original V4.1-Flash",
        ],
        [
            "`H200x4_engram_offload.md`",
            "0.5.22",
            "18 Oct run, v0.5.22-cu130, V4.1-Flash-1017; the file historically called the “5.23” results",
        ],
        [
            "`H200x4_engram_offload_sglang_1_0.md`",
            "1.0",
            "13 Dec + 15 Dec 128-user rows, v1.0.0-cu130; raw console table",
        ],
        [
            "`H200x4_engram_offload_sglang_1_0_gateway.md`",
            "gateway / 1214",
            "20 Dec remote gateway run (not one of the three direct states; excluded)",
        ],
        ["`IMAGE_COMPARISON.md`", "all three", "this report"],
        ["`image_comparison.csv`", "all three", "machine-readable rows (state × ctx × users × task × metrics)"],
        ["`image_comparison.json`", "all three", "states metadata + the same rows in JSON"],
    ],
)
lines += [
    "",
    "`image_comparison.csv` is one row per (state, ctx, users, task) with the state/run metadata plus full",
    "P50/P95/P99/P100 vectors for `ttft_turn1_ms`, `ttft_post_ms`, `tokens_per_s`, `itl_ms` and `tpot_ms`",
    "(`failed` is included; `ctx`/`users`/`task` are the original benchmark shape).",
    "`image_comparison.json` carries the same rows under `rows` plus the `states` metadata list; `generated`",
    "is the recovery date, not the run date (run windows are in the state rows).",
    "",
    "## The three states",
    "",
]
lines += table(
    ["state", "engine / image", "run window", "checkpoint", "benchmark run id", "committed artifact"],
    [
        [label, engine, dates, ckpt, run_id, f"`{artifact}`"]
        for _key, label, engine, dates, ckpt, run_id, artifact in STATES
    ],
)
lines += [
    "",
    "The 18 Oct run is **0.5.22** (v0.5.22-cu130), not 0.5.23: the pod digest is `sha256:e3a4f060…` and the live",
    "`/get_server_info` reported version 0.5.22 on 18 Oct; v0.5.23 was not published until 2026-10-30 and has no",
    "benchmark run. The deck/slides label this middle state “v0.5.23”; it should be corrected to 0.5.22/v0.5.22.",
    "The **seed (0521)** run used the custom DeepSeek image at the time; its reported engine is v0.5.21-cu130",
    "(`sha256:b1259f3ea…`), not the earlier `dev-dsv41` preview.",
    "",
    "## 32K coding, P50 (the headline slice)",
    "",
    "### TTFT turn-1 P50 (ms)",
    "",
]
rows = []
for u in (1, 4, 32, 64, 128):
    row = [str(u)]
    vals = {}
    for s in ("seed", "v0.5.22", "v1.0"):
        try:
            vals[s] = get(s, 32768, u, "coding")["ttft"][0]
            row.append(f"{vals[s]:,.1f}")
        except KeyError:
            row.append("—")
    if "seed" in vals and "v1.0" in vals:
        row.append(f"{vals['seed'] / vals['v1.0']:.2f}×")
    elif "v0.5.22" in vals and "v1.0" in vals:
        row.append(f"{vals['v0.5.22'] / vals['v1.0']:.2f}×")
    else:
        row.append("—")
    rows.append(row)
lines += table(["users", "seed (0521)", "0.5.22", "1.0", "seed speedup vs 1.0"], rows)
lines += [
    "",
    "### Decode P50 (tok/s per user)",
    "",
]
rows = []
for u in (1, 4, 32, 64, 128):
    row = [str(u)]
    vals = {}
    for s in ("seed", "v0.5.22", "v1.0"):
        try:
            vals[s] = get(s, 32768, u, "coding")["tokens"][0]
            row.append(f"{vals[s]:.1f}")
        except KeyError:
            row.append("—")
    if "seed" in vals and "v1.0" in vals:
        row.append(f"{vals['v1.0'] / vals['seed']:.2f}×")
    elif "v0.5.22" in vals and "v1.0" in vals:
        row.append(f"{vals['v1.0'] / vals['v0.5.22']:.2f}×")
    else:
        row.append("—")
    rows.append(row)
lines += table(["users", "seed (0521)", "0.5.22", "1.0", "1.0 / earlier"], rows)
lines += [
    "",
    "### TTFT-post P50 (ms) — cached-prefix path",
    "",
]
rows = []
for u in (1, 4, 32, 64, 128):
    row = [str(u)]
    for s in ("seed", "v0.5.22", "v1.0"):
        try:
            row.append(f"{get(s, 32768, u, 'coding')['ttft_post'][0]:,.1f}")
        except KeyError:
            row.append("—")
    rows.append(row)
lines += table(["users", "seed (0521)", "0.5.22", "1.0"], rows)
lines += [
    "",
    "The cached-prefix path stayed in the same order of magnitude throughout (0.6–0.9 s at 1–32 users); the large",
    "seed-era damage was in **first-token / prefill** at concurrency, and the 64-user row shows the queueing",
    "collapse that the 1.0 image removes. The 32K coding decode at 64 users is 21.2 → 57.1 → 70.3 tok/s.",
    "Note the one regression: at a single user, v1.0 decode is **236.7 tok/s vs 325.7** for v0.5.22 (and 190.8 seed)",
    "— the 1.0 kernel stack trades some single-request decode speed for much better concurrency; see the",
    "doc-rev-20261213 notes.",
    "",
    "## 0-context coding, P50",
    "",
]
rows = []
for u in (1, 4, 32, 64, 128):
    row = [str(u)]
    for s in ("seed", "v0.5.22", "v1.0"):
        try:
            r = get(s, 0, u, "coding")
            row.append(f"{r['ttft'][0]:,.1f} / {r['tokens'][0]:.1f}")
        except KeyError:
            row.append("—")
    rows.append(row)
lines += table(["users", "seed (0521) TTFT / tok/s", "0.5.22 TTFT / tok/s", "1.0 TTFT / tok/s"], rows)
lines += [
    "",
    "## Provenance and caveats",
    "",
    "- **Seed (0521):** the seed table was not in `results/` (the 18 Oct run replaced `H200x4_engram_offload.md`). It was",
    "  recovered from the benchmarker run artifacts downloaded on 20 Dec to",
    "  `PCAI_LLM/.scratch/gateway-bench-20261220/bench-data/runs/20261004T193334Z-ed775123/report.md` (also on the",
    "  benchmarker PVC at `/data/runs/20261004T193334Z-ed775123/`). The report is dated 2026-10-04; its 16 rows are the",
    "  union of the 3 Oct 18:48 run (13 rows) plus three rows measured on 4 Oct (32K/32 creative, 32K/64 coding+creative);",
    "  the failed 2 Oct attempts are not included. All 16 rows have `failed=0`. The run used a custom DeepSeek image;",
    "  its reported engine is v0.5.21-cu130.",
    "- **0.5.22 (18 Oct):** `H200x4_engram_offload.md` is the **v0.5.22** run, not v0.5.23. The file header had a",
    "  stray `P# report` first line; the data rows are intact. No benchmark exists for v0.5.23 (published 2026-10-30).",
    "- **Not a single-variable A/B across all three:** seed → 0.5.22 also changes the checkpoint (original",
    "  DeepSeek-V4.1-Flash → 1017 refresh) and serving args (mem-fraction 0.70 → 0.80, chunked-prefill 8192 → 16384).",
    "  0.5.22 → 1.0 keeps the 1017-era checkpoint and the old recipe but changes the image and engram placement",
    '  (`--engram-config \'{"placement":"cpu"}\'` on SGLang 1.0). The 1.0 numbers therefore show the *combined* stack',
    "  gain, not a pure engine delta.",
    "- **128 users:** seed and 0.5.22 stop at 64; 1.0 has 128-user rows added 15 Dec. Comparisons above use the",
    "  common 1/4/32/64 grid; the 128 rows are shown for completeness.",
    "- **1.0 artifact:** `H200x4_engram_offload_sglang_1_0.md` is the raw console table saved from the run; the",
    "  report-form artifact for the same rows is the 15 Dec run report (`PCAI_LLM/.scratch/gateway-bench-20261220/",
    "  bench-data/runs/20261215T050815Z-d2f75eed/report.md`), which carries header/status/cache/prefill columns.",
    "- **Excluded:** `H200x4_engram_offload_sglang_1_0_gateway.md` is a 20 Dec remote gateway run on the 1214",
    "  deployment (with 2 failures at 32K/4 coding); it is not one of the three direct states.",
    "- **Source tables:** full P50/P95/P99/P100 rows are in the three result files; the derived prefill section in",
    "  `H200x4_engram_offload.md` belongs to the 18 Oct 0.5.22 run (not the seed).",
    "- **Machine-readable data:** `image_comparison.csv` (flat rows) and `image_comparison.json` (states + rows) are",
    "  generated from the same three artifacts; the Markdown doc is prose/tables only and is ignored by the results",
    "  report/atom scanner (it is not a benchmark artifact).",
    "",
    "## Full P50 matrix (all rows in the three artifacts)",
    "",
]
for state, label, engine, dates, ckpt, run_id, artifact in STATES:
    lines += [f"### {label} — {engine} ({dates})", ""]
    rows = []
    for r in sorted(DATA[state], key=lambda r: (r["ctx"], r["users"], r["task"])):
        rows.append(
            [
                str(r["ctx"]),
                str(r["users"]),
                r["task"],
                str(r["failed"]),
                f"{r['ttft'][0]:,.1f}",
                f"{r['ttft_post'][0]:,.1f}",
                f"{r['tokens'][0]:.1f}",
            ]
        )
    lines += table(["ctx", "users", "task", "failed", "TTFT1 P50 (ms)", "TTFT-post P50 (ms)", "tok/s P50"], rows)
    lines.append("")

markdown = "\n".join(lines).rstrip() + "\n"
for out in (OUT_RESULTS, OUT_DOCS):
    out.write_text(markdown, encoding="utf-8")

# Machine-readable companions in the results directory. One flat CSV with all
# rows (state + shape + full percentile vectors) and one JSON with the state
# metadata + rows, so downstream analysis/plotting never has to parse Markdown.
CSV_COLS = [
    "state",
    "engine",
    "run_window",
    "checkpoint",
    "run_id",
    "artifact",
    "ctx",
    "users",
    "task",
    "failed",
    "ttft_turn1_p50_ms",
    "ttft_turn1_p95_ms",
    "ttft_turn1_p99_ms",
    "ttft_turn1_p100_ms",
    "ttft_post_p50_ms",
    "ttft_post_p95_ms",
    "ttft_post_p99_ms",
    "ttft_post_p100_ms",
    "tokens_per_s_p50",
    "tokens_per_s_p95",
    "tokens_per_s_p99",
    "tokens_per_s_p100",
    "itl_p50_ms",
    "itl_p95_ms",
    "itl_p99_ms",
    "itl_p100_ms",
    "tpot_p50_ms",
    "tpot_p95_ms",
    "tpot_p99_ms",
    "tpot_p100_ms",
]
flat_rows: list[dict] = []
for key, label, engine, dates, ckpt, run_id, artifact in STATES:
    for row in sorted(DATA[key], key=lambda r: (r["ctx"], r["users"], r["task"])):
        ttft = row.get("ttft") or [None] * 4
        post = row.get("ttft_post") or [None] * 4
        toks = row.get("tokens") or [None] * 4
        itl = row.get("itl") or [None] * 4
        tpot = row.get("tpot") or [None] * 4
        rec = {
            "state": label,
            "engine": engine,
            "run_window": dates,
            "checkpoint": ckpt,
            "run_id": run_id,
            "artifact": artifact,
            "ctx": row["ctx"],
            "users": row["users"],
            "task": row["task"],
            "failed": row["failed"],
            "ttft_turn1_p50_ms": ttft[0],
            "ttft_turn1_p95_ms": ttft[1],
            "ttft_turn1_p99_ms": ttft[2],
            "ttft_turn1_p100_ms": ttft[3],
            "ttft_post_p50_ms": post[0],
            "ttft_post_p95_ms": post[1],
            "ttft_post_p99_ms": post[2],
            "ttft_post_p100_ms": post[3],
            "tokens_per_s_p50": toks[0],
            "tokens_per_s_p95": toks[1],
            "tokens_per_s_p99": toks[2],
            "tokens_per_s_p100": toks[3],
            "itl_p50_ms": itl[0],
            "itl_p95_ms": itl[1],
            "itl_p99_ms": itl[2],
            "itl_p100_ms": itl[3],
            "tpot_p50_ms": tpot[0],
            "tpot_p95_ms": tpot[1],
            "tpot_p99_ms": tpot[2],
            "tpot_p100_ms": tpot[3],
        }
        flat_rows.append(rec)
with CSV_OUT.open("w", encoding="utf-8", newline="") as fh:
    writer = csv.DictWriter(fh, fieldnames=CSV_COLS)
    writer.writeheader()
    writer.writerows(flat_rows)
payload = {
    "title": "DeepSeek-V4.1-Flash on 4x H200: seed (0521), 0.5.22 and 1.0",
    "generated": "2026-12-22",
    "source_dir": "results/deepseek_v41_flash/",
    "comparison_md": "results/deepseek_v41_flash/IMAGE_COMPARISON.md",
    "states": [
        {
            "state": label,
            "engine": engine,
            "run_window": dates,
            "checkpoint": ckpt,
            "run_id": run_id,
            "artifact": artifact,
        }
        for _key, label, engine, dates, ckpt, run_id, artifact in STATES
    ],
    "rows": flat_rows,
}
JSON_OUT.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
print(
    f"wrote {OUT_RESULTS}, {OUT_DOCS}, {CSV_OUT}, {JSON_OUT} "
    f"({len(DATA['seed'])}/{len(DATA['v0.5.22'])}/{len(DATA['v1.0'])} rows)"
)
