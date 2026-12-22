#!/usr/bin/env python3
"""Convert the Markdown benchmark results in results/ into a single,
self-contained HTML report.

Each .md under results/<model>/ is the --output of benchmark_chat.py (or a
RAG scale-run transcript).  The filename encodes the serving setup (GPU,
engine, MTP / speculative-decoding config, HiCache ratio, replicas, ...).
Legacy fixed-width .txt results are still parsed too.  The report:

  - groups everything by model and lets you filter by model / setup
  - shows, per setup, the full serving metadata (model, GPU, # GPUs, MTP
    config, engine, HiCache, replicas, obsolete marker, source file)
  - has a clickable "PCAI deployment config" expander linking the run to the
    matching Model-Downloader catalog entry (image, serving args, resources)
  - renders every benchmark table as HTML
  - lets you pick 2+ setups and compare them side-by-side on the same
    (ctx, users, task) workload

The output HTML is fully self-contained (no external CSS/JS), so you can
share the file by itself - no one needs the repo or the .md files.

Usage:
  python3 results_to_html.py                 # <repo-root>/results (two levels above this script)
  python3 results_to_html.py --results path  # explicit results dir
  python3 results_to_html.py --catalog path/seed_catalog.json
  python3 results_to_html.py --output out.html
  python3 results_to_html.py --title "Chat benchmarks"
  python3 results_to_html.py --results_label "tools/model-benchmarker/results/" \
      --catalog_label "tools/model-downloader/.../seed_catalog.json"  # display-only path labels
  python3 results_to_html.py --open          # open in browser
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------
# Display names / model slug -> readable name
# --------------------------------------------------------------------------
MODEL_NAMES = {
    "deepseek_v4_flash_0731": "DeepSeek-V4-Flash-0731",
    "qwen_38_27b": "Qwen3.8-27B",
    "qwen_4_35b_a3b": "Qwen4-35B-A3B",
    "gemma_4_31b": "Gemma-4-31B",
    "glm_52_753b": "GLM-5.2-753B",
    "glm-5.2": "GLM-5.2-753B",
    "glm-5.3-flash": "GLM-5.3-Flash",
    "RAG": "RAG (Multimodal Retrieval)",
}

# GPU token (as it appears in the filename) -> (display name, hw tier)
# NOTE: all existing benchmarked H200s are PCIe-based, so "H200S" is shown
# as PCIe too (the "S" is just part of the old filename convention).  An
# SXM part is not used anywhere yet.
GPU_TOKENS = [
    ("H200S", "NVIDIA H200 (PCIe)", "h200"),
    ("H200", "NVIDIA H200 (PCIe)", "h200"),
    ("H100S", "NVIDIA H100 (SXM)", "h100"),
    ("H100", "NVIDIA H100", "h100"),
    ("H800", "NVIDIA H800", "h800"),
    ("A100S", "NVIDIA A100 (SXM)", "a100"),
    ("A100", "NVIDIA A100", "a100"),
    ("L40S", "NVIDIA L40S", "l40s"),
    ("RTX_PRO_6000", "NVIDIA RTX PRO 6000", "rtx-pro-6000"),
    ("RTXPRO6000", "NVIDIA RTX PRO 6000", "rtx-pro-6000"),
    ("RTX_PRO_4000", "NVIDIA RTX PRO 4000", "rtx-pro-4000"),
    ("RTXPRO4000", "NVIDIA RTX PRO 4000", "rtx-pro-4000"),
    ("RTX6000", "NVIDIA RTX 6000 Ada", "rtx-pro-6000"),
    ("T4", "NVIDIA T4", "t4"),
]

# MTP / speculative-decoding config tokens -> readable label
MTP_LABELS = {
    "dflash2": "DFlash2",
    "dflash": "DFlash",
    "dspark": "DSPark",
    "dsp": "DSPark",
    "eagle": "EAGLE",
    "eagle3": "EAGLE-3",
    "mtp": "MTP",
    "mtp2": "MTP-2",
    "disabled": "Disabled",
}

# Engine tokens
ENGINE_TOKENS = {"sglang": "SGLang", "vllm": "vLLM"}

# Weight-precision tokens -> readable label (nvfp4 = Blackwell FP4 quant)
WEIGHT_LABELS = {
    "nvfp4": "NVFP4",
    "fp8": "FP8",
    "fp8_e4m3": "FP8",
    "bf16": "BF16",
    "fp16": "FP16",
}

# NVLink topology tokens: nvlink2 / nvlinkx2 / 2waynvlink -> GPUs per NVLink
# group.  Topology moves PERFORMANCE (all-reduce bandwidth across TP), never
# capacity -- an 8-way and a 2-way 4-GPU box pool the same HBM (see
# memory_model/gpus.py).  The token is how a run records which box it ran on.
_NVLINK_RE = (re.compile(r"nvlinkx?(\d+)"), re.compile(r"(\d+)waynvlink"))


def nvlink_ways(tok: str) -> int | None:
    """GPUs per NVLink group from a filename token ('nvlink2', 'nvlinkx2',
    '2waynvlink' -> 2), or None when the token is not a topology token."""
    for rx in _NVLINK_RE:
        m = rx.fullmatch(tok)
        if m:
            return int(m.group(1))
    return None


# Tokens to ignore when building the "extra info" notes
_IGNORED_TOKENS = {"old", "hicache", "fp8", "fp8_e4m3", "bf16", "fp16"}

# --------------------------------------------------------------------------
# Results parsing (Markdown tables, plus the legacy fixed-width .txt layout)
# --------------------------------------------------------------------------


def _parse_md_chat_row(stripped: str, header: list[str] | None = None) -> dict | None:
    """One ``| ctx | users | task | failed | ... |`` Markdown table row.

    Returns the chat-row dict, or None for header / separator / junk rows.

    Column groups are identified by the HEADER NAMES (``TTFT turn1`` /
    ``TTFT`` / ``TTFT-post`` / ``tokens/s`` / ``ITL`` / ``TPOT`` groups, each
    four percentile columns wide), not by a fixed column count — so legacy
    12/16-column files and newer files with ITL/TPOT groups all parse, and a
    missing group reads back as None. Without a header (headerless row), a
    dash group is allowed only where the legacy layout put TTFT-post
    (columns 8–11 of a 16-column row).
    """
    cells = [c.strip() for c in stripped.strip("|").split("|")]
    try:
        ctx, users, failed = int(cells[0]), int(cells[1]), int(cells[3])
    except (ValueError, IndexError):
        return None

    def is_dash_group(group: list[str]) -> bool:
        return bool(group) and all(t in ("-", "—") for t in group)

    segs: dict[str, list[float] | None] = {}
    cache_hit_pct: float | None = None
    achieved_rate: float | None = None
    if header:
        # Header-driven: locate each known metric group by its header names.
        # TWO layouts parse here: the legacy WIDE files (one column per
        # percentile: "TTFT turn1 P50 (ms)" ... "TTFT turn1 P100 (ms)") and
        # the COMPACT format the writer now emits (one column per metric
        # holding all four percentiles slash-joined:
        # "TTFT turn1 P50/P95/P99/P100 (ms)" -> "706.8 / 706.8 / 706.8 /
        # 706.8"; compact fits GitHub's fixed-width table renderer without
        # clipping the row header). Both produce identical row dicts.
        groups: dict[str, list[int]] = {}
        compact: dict[str, int] = {}
        cache_idx: int | None = None
        rate_idx: int | None = None
        for i, h in enumerate(header):
            hl = h.strip().lower()
            if hl == "cache hit %":
                # MB-CACHE: single number (cached prompt tokens / prompt
                # tokens, as a percent; "-" cell = unmeasurable).  A scalar,
                # not a percentile block, so it gets its own index.
                cache_idx = i
                continue
            if hl == "req/s":
                # Profile runs: achieved request rate over the level window
                # (requests/s, measured wall clock; scalar like cache%).
                rate_idx = i
                continue
            # COMPACT headers FIRST: "TTFT turn1 P50/P95/P99/P100 (ms)" also
            # matches the wide "P<digit>" prefix, so the compact test has to
            # win the elif chain.
            if re.match(r"^ttft( turn1)? p50/p95/p99/p100", hl):
                compact.setdefault("ttft", i)
            elif re.match(r"^ttft( turn1)? p\d", hl):
                groups.setdefault("ttft", []).append(i)
            elif re.match(r"^ttft-post p50/p95/p99/p100", hl):
                compact.setdefault("ttft_post", i)
            elif re.match(r"^ttft-post p\d", hl):
                groups.setdefault("ttft_post", []).append(i)
            elif re.match(r"^tokens/s p50/p95/p99/p100", hl):
                compact.setdefault("tokens", i)
            elif re.match(r"^tokens/s p\d", hl):
                groups.setdefault("tokens", []).append(i)
            elif re.match(r"^itl p50/p95/p99/p100", hl):
                compact.setdefault("itl", i)
            elif re.match(r"^itl p\d", hl):
                groups.setdefault("itl", []).append(i)
            elif re.match(r"^tpot p50/p95/p99/p100", hl):
                compact.setdefault("tpot", i)
            elif re.match(r"^tpot p\d", hl):
                groups.setdefault("tpot", []).append(i)
            elif re.match(r"^e2e p50/p95/p99/p100", hl):
                compact.setdefault("e2e", i)
            elif re.match(r"^e2e p\d", hl):
                groups.setdefault("e2e", []).append(i)
        if not groups and not compact:
            return None
        if "ttft" not in groups and "ttft" not in compact:
            return None
        if "tokens" not in groups and "tokens" not in compact:
            return None
        for name, idxs in groups.items():
            group = [cells[i] if i < len(cells) else "-" for i in idxs]
            if is_dash_group(group):
                segs[name] = None
                continue
            try:
                segs[name] = [float(t) for t in group]
            except ValueError:
                return None
        # compact groups: one cell, four slash-joined percentiles ("-" cell =
        # group absent). A file is either layout; compact wins when present.
        for name, i in compact.items():
            if name in segs:
                continue  # mixed header: the wide group already parsed
            raw = cells[i].strip() if i < len(cells) else "-"
            if raw in ("-", "—", ""):
                segs[name] = None
                continue
            try:
                segs[name] = [float(t) for t in raw.split("/")]
            except ValueError:
                return None
        # MB-CACHE's scalar column: one number, "-" cell = None.
        if cache_idx is not None:
            raw = cells[cache_idx].strip() if cache_idx < len(cells) else ""
            if raw not in ("-", "\u2014", ""):
                try:
                    cache_hit_pct = float(raw)
                except ValueError:
                    return None  # header promised a number the cell lacks
            else:
                cache_hit_pct = None
        if rate_idx is not None:
            raw = cells[rate_idx].strip() if rate_idx < len(cells) else ""
            if raw not in ("-", "\u2014", ""):
                try:
                    achieved_rate = float(raw)
                except ValueError:
                    return None
            # "-" => unmeasured (legacy/partial); leave None
    else:
        # No header context (fixed-width legacy rows feed this too): keep the
        # historical reading — every 4-column block after the leading keys is
        # a percentile group; a dash block is allowed only in the TTFT-post
        # position of a 16-column (multiturn) row.
        if len(cells) not in (12, 16, 20, 24):
            return None
        offs = list(range(4, len(cells), 4))
        parsed: list[list[float] | None] = []
        for off in offs:
            group = cells[off : off + 4]
            if is_dash_group(group):
                if off == 8 and len(cells) == 16:
                    parsed.append(None)  # multiturn, no turns 2+ measured
                    continue
                return None
            try:
                parsed.append([float(t) for t in group])
            except ValueError:
                return None
        # Headerless layout order is the emission order: TTFT, [TTFT-post],
        # tokens/s, [ITL], [TPOT]. 2 groups = legacy single-turn (ttft,
        # tokens); 3 = legacy multiturn (ttft, ttft_post, tokens); 4/5 =
        # extended (ttft, [ttft_post], tokens, itl[/tpot]).
        if len(parsed) == 2:
            segs = {"ttft": parsed[0], "tokens": parsed[1]}
        elif len(parsed) == 3:
            segs = {"ttft": parsed[0], "ttft_post": parsed[1], "tokens": parsed[2]}
        elif len(parsed) == 4:
            segs = {"ttft": parsed[0], "tokens": parsed[1], "itl": parsed[2], "tpot": parsed[3]}
        else:
            segs = {
                "ttft": parsed[0],
                "ttft_post": parsed[1],
                "tokens": parsed[2],
                "itl": parsed[3],
                "tpot": parsed[4],
            }
    ttft = segs.get("ttft")
    tokens = segs.get("tokens")
    if ttft is None or tokens is None:
        return None
    return {
        "ctx": ctx,
        "users": users,
        "task": cells[2],
        "failed": failed,
        "ttft": ttft,
        "ttft_post": segs.get("ttft_post"),
        "tokens": tokens,
        "itl": segs.get("itl"),
        "tpot": segs.get("tpot"),
        # Profile runs emit an E2E group (TTFT + generation, server-side only)
        # and a req/s scalar; legacy files read both back as None.
        "e2e": segs.get("e2e"),
        "achieved_rate": achieved_rate,
        # MB-CACHE: percent of prompt tokens served from the server cache
        # (None for legacy files without the column, or "-" cells).
        "cache_hit_pct": cache_hit_pct if header is not None else None,
    }


def _parse_fixed_chat_row(ln: str) -> dict | None:
    """One legacy fixed-width ``ctx users task failed | ... | ...`` row."""
    parts = [p.strip() for p in ln.split("|")]
    if len(parts) < 2:
        return None
    head = parts[0].split()
    if len(head) < 4 or not head[0].isdigit() or not head[1].isdigit() or not head[3].isdigit():
        return None
    if head[2] == "task":
        return None
    try:
        ctx = int(head[0])
        users = int(head[1])
        failed = int(head[3])
    except ValueError:
        return None
    segs: list[list[float] | None] = []
    for seg in parts[1:]:
        toks = seg.split()
        if len(toks) != 4:
            return None
        if all(t in ("-", "—") for t in toks):
            segs.append(None)
            continue
        try:
            segs.append([float(t) for t in toks])
        except ValueError:
            return None
    if len(segs) == 2:
        ttft, tokens = segs
        ttft_post = None
    elif len(segs) == 3:
        ttft, ttft_post, tokens = segs
    else:
        return None
    return {
        "ctx": ctx,
        "users": users,
        "task": head[2],
        "failed": failed,
        "ttft": ttft,
        "ttft_post": ttft_post,
        "tokens": tokens,
        "itl": None,
        "tpot": None,
    }


def parse_chat_table(text: str) -> tuple[str, list[dict]]:
    """Parse a benchmark_chat.py --output file (Markdown .md, or legacy .txt).

    Returns (mode, rows).  mode is "multiturn", "single" or "unknown"
    ("multiturn" is surfaced per setup as ``multiturn: True`` by the caller).
    Each row: {ctx, users, task, failed, ttft:[..4], post:[..4] or None,
    tokens:[..4], itl:[..4] or None, tpot:[..4] or None, cache_hit_pct: float
    or None} — the ITL/TPOT groups are present only in newer artifacts (MB-A)
    and read back as None for legacy files; cache_hit_pct (MB-CACHE, percent
    of prompt tokens served from the server cache) likewise reads back as
    None for files without the "cache hit %" column.

    Markdown rows are parsed header-driven: the ``| ctx | ... |`` header row
    names each percentile group, so files with or without the newer column
    groups both render (missing groups → None). Use ``parse_chat_table_full``
    when the arrival mode stamp is needed.
    """
    _mode, rows, _arrival = parse_chat_table_full(text)
    return _mode, rows


def parse_chat_table_full(text: str) -> tuple[str, list[dict], str]:
    """parse_chat_table plus the arrival-mode stamp: returns (mode, rows,
    arrival) with arrival "open" (the file's MODE line says ``arrival=open``
    or its grammar token says open-loop), else "closed" (the default for
    legacy files, which predate the stamp)."""
    lines = [ln.rstrip("\n") for ln in text.splitlines()]
    mode = "unknown"
    joined = "\n".join(lines)
    if "multiturn" in joined and "TTFT turn1" in joined:
        mode = "multiturn"
    elif "TTFT (ms)" in joined or "tokens/s" in joined:
        mode = "single"

    arrival = "closed"
    for ln in lines:
        low = ln.lower()
        if "mode: arrival=open" in low or "arrival_mode: open" in low:
            arrival = "open"
            break

    rows: list[dict] = []
    header: list[str] | None = None
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if _is_md_header_row(cells):
                header = cells
                continue
            row = _parse_md_chat_row(stripped, header)
        else:
            row = _parse_fixed_chat_row(ln)
        if row is not None:
            rows.append(row)
    return mode, rows, arrival


def _is_md_header_row(cells: list[str]) -> bool:
    """True for the ``| ctx | users | task | failed | TTFT ... |`` header row
    (key cells, non-numeric) as opposed to a data row."""
    if len(cells) < 4:
        return False
    if cells[0].lower() != "ctx" or cells[1].lower() != "users":
        return False
    return not cells[0].lstrip("-").isdigit()


def parse_rag_table(text: str) -> dict | None:
    """Scan a RAG scale-benchmark output into a small summary dict.

    Accepts the Markdown transcript (``| key | value |`` rows under
    ``## Benchmark configuration`` / ``## Benchmark results``) and the legacy
    ``key:  value`` lines between the all-caps banner blocks.
    """
    up_text = text.upper()
    if "BENCHMARK CONFIGURATION" not in up_text and "BENCHMARK RESULTS" not in up_text:
        return None
    summary: dict = {"config": {}, "results": {}}
    section = None
    for ln in text.splitlines():
        ln = ln.strip()
        upper = ln.upper()
        if "BENCHMARK CONFIGURATION" in upper:
            section = "config"
            continue
        if "BENCHMARK RESULTS" in upper:
            section = "results"
            continue
        if not ln or "=====" in ln or "---" in ln or ln.startswith(("-", "(")):
            # "-" skips Markdown bullets (e.g. a Notes list at the end of an
            # endpoint-benchmarker report) — their "word: text" shape is prose,
            # not key/value data.
            continue
        if section and ln.startswith("|"):
            cells = [c.strip() for c in ln.strip("|").split("|")]
            if len(cells) != 2 or not cells[0]:
                continue
            # skip the Markdown table header row (| Metric | Value |, ...)
            if cells[1].lower() == "value" and cells[0].lower() in ("key", "metric", "stat"):
                continue
            summary[section][cells[0]] = cells[1]
            continue
        if section and ":" in ln:
            k, _, v = ln.partition(":")
            summary[section][k.strip()] = v.strip()
    if not summary["results"]:
        return None
    return summary


# --------------------------------------------------------------------------
# Memory-estimate artifacts (memory_model.cli --output)
# --------------------------------------------------------------------------


def parse_memory_estimate(text: str) -> dict | None:
    """Recognize a ``memory-estimate`` artifact (``tool: memory-estimate`` row).

    Returns a small summary dict (config + status + scenarios + grid rows)
    or None for other files.
    """
    if "tool | memory-estimate" not in text:
        return None
    summary: dict = {"config": {}, "structure": {}, "scenarios": [], "grid": []}
    section = None
    for ln in text.splitlines():
        s = ln.strip()
        up = s.upper()
        if up.startswith("## MEMORY CONFIGURATION"):
            section = "config"
            continue
        if up.startswith("## MODEL STRUCTURE"):
            section = "structure"
            continue
        if up.startswith("## DEPLOYMENT SCENARIOS"):
            section = "scenarios"
            continue
        if up.startswith("## CAPACITY GRID"):
            section = "grid"
            continue
        if s.startswith("## "):
            section = None
            continue
        if s.startswith("Status:"):
            summary["status"] = s.split(":", 1)[1].strip()
            continue
        if s.startswith("# "):
            summary["title"] = s.lstrip("# ").strip()
            continue
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if all(set(c) <= set("-: ") for c in cells if c):
            continue  # separator row
        if section in ("config", "structure") and len(cells) == 2:
            summary[section][cells[0]] = cells[1]
        elif section == "scenarios" and len(cells) == 2:
            if cells[0].lower() not in ("key", "label", "deployment"):
                summary["scenarios"].append({"label": cells[0], "verdict": cells[1]})
        elif section == "grid" and len(cells) >= 3 and not all(set(c) <= set("-: ") for c in cells):
            if cells[0].lower() == "deployment":
                pass
            else:
                summary["grid"].append(cells)
    if not summary["config"]:
        return None
    return summary


# --------------------------------------------------------------------------
# Filename -> setup metadata
# --------------------------------------------------------------------------


def parse_setup(stem: str) -> dict:
    """Infer the serving setup from a result filename stem."""
    meta: dict[str, Any] = {
        "gpu": None,
        "tier": None,
        "gpu_count": 1,
        "engine": None,
        "mtp": None,
        "weights": None,
        "hicache": None,
        "nvlink": None,
        "replicas": 1,
        "obsolete": False,
        "arrival": "closed",  # closed-loop (unmarked) | open-loop (_ol token)
        "hints": [],
    }
    if stem.startswith("OLD_"):
        meta["obsolete"] = True
        stem = stem[len("OLD_") :]

    tokens = stem.split("_")

    def parse_gpu_token(tok: str) -> None:
        for name, disp, tier in GPU_TOKENS:
            if tok.startswith(name):
                rest = tok[len(name) :]
                meta["gpu"] = disp
                meta["tier"] = tier
                if rest.startswith("x") and rest[1:].isdigit():
                    meta["gpu_count"] = int(rest[1:])
                elif rest.isdigit():
                    meta["gpu_count"] = int(rest)
                return
        meta["hints"].append(tok)

    for tok in tokens:
        low = tok.lower()
        if low in ENGINE_TOKENS:
            meta["engine"] = ENGINE_TOKENS[low]
            continue
        if low in MTP_LABELS:
            meta["mtp"] = MTP_LABELS[low]
            continue
        if low == "hicache":
            meta["hicache"] = "on"
            continue
        m = re.fullmatch(r"hicachex(\d+)", low)
        if m:
            meta["hicache"] = int(m.group(1))
            continue
        m = re.fullmatch(r"replicasx(\d+)", low)
        if m:
            meta["replicas"] = int(m.group(1))
            continue
        nvlink = nvlink_ways(low)
        if nvlink is not None:
            meta["nvlink"] = nvlink
            continue
        if low in WEIGHT_LABELS:
            meta["weights"] = WEIGHT_LABELS[low]
            continue
        if low == "ol":
            # Open-loop arrival stamp (MB-B): closed-loop files stay unmarked.
            meta["arrival"] = "open"
            continue
        if low in _IGNORED_TOKENS:
            continue
        if re.fullmatch(r"x\d+", low):
            continue
        if low == "old":
            meta["obsolete"] = True
            continue
        parse_gpu_token(tok)
    if meta["gpu"] is None and meta["hints"]:
        meta["gpu"] = meta["hints"][-1].upper()
    return meta


# --------------------------------------------------------------------------
# PCAI deployment catalog matching
# --------------------------------------------------------------------------


def discover_catalog() -> Path | None:
    """Locate the Model-Downloader seed_catalog.json near this repo."""
    here = Path(__file__).resolve()
    for root in [here] + list(here.parents):
        for cand in (
            root / "ModelDownloader" / "src" / "model_downloader" / "app" / "seed_catalog.json",
            root
            / "pcai-solutions"
            / "tools"
            / "model-downloader-web"
            / "src"
            / "model_downloader"
            / "app"
            / "seed_catalog.json",
        ):
            if cand.exists():
                return cand
    return None


def load_catalog(path: Path | None) -> list[dict]:
    if not path or not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _cat_spec(entry: dict) -> str | None:
    args = [str(a) for a in entry.get("arguments", [])]
    for i, a in enumerate(args):
        if a == "--speculative-algorithm" and i + 1 < len(args):
            return args[i + 1].upper()
        if a == "--speculative-config" and i + 1 < len(args):
            return args[i + 1]
    return None


def _cat_hicache(entry: dict) -> int | str | None:
    args = [str(a) for a in entry.get("arguments", [])]
    for i, a in enumerate(args):
        if a == "--hicache-ratio" and i + 1 < len(args):
            try:
                return int(float(args[i + 1]))
            except ValueError:
                return None
    if "--enable-hierarchical-cache" in args:
        return "on"
    return None


def _cat_image(entry: dict) -> str:
    return str(entry.get("image", ""))


def match_catalog(model_slug: str, meta: dict, catalog: list[dict]) -> dict | None:
    """Best-effort match of a setup against the deployment catalog."""
    if not catalog:
        return None
    slug_low = model_slug.lower()
    gpu_low = (meta.get("gpu") or "").lower()
    tier = meta.get("tier") or ""
    key_map = {
        "deepseek_v4_flash_0731": "deepseek-v4-flash-0731",
        "qwen_38_27b": "qwen3.8-27b",
        "gemma_4_31b": "gemma-4-31b",
    }
    key = key_map.get(model_slug)
    candidates = []
    for e in catalog:
        name = str(e.get("name", "")).lower()
        cid = str(e.get("catalog_id", "")).lower()
        if not (slug_low in name or slug_low.replace("_", "-") in name) and not (key and (key in name or key in cid)):
            continue
        score = 0
        etier = str(e.get("tier", ""))
        if tier and tier == etier:
            score += 12
        elif gpu_low and (gpu_low in etier or etier in gpu_low) or gpu_low and ("h200" in etier and "h200" in gpu_low):
            score += 10
        eng = (meta.get("engine") or "").lower()
        img = _cat_image(e).lower()
        if eng and eng in img:
            score += 8
        spec = _cat_spec(e)
        if meta.get("mtp"):
            mtp = meta["mtp"].lower()
            if spec and mtp in spec.lower():
                score += 12
        else:
            if spec in (None, "", "none"):
                score += 3
        hc = _cat_hicache(e)
        if meta.get("hicache") is not None:
            want = meta["hicache"]
            if hc == want or (hc == "on" and want == "on"):
                score += 6
            elif want == "on" and hc is not None:
                score += 3
        else:
            if hc in (None, ""):
                score += 3
        # Weight-format preference: when the run's filename declares a weight
        # precision (nvfp4/fp8/bf16/fp16), prefer the catalog entry that
        # matches it so FP8 vs NVFP4 variants don't get conflated.
        wf = meta.get("weights")
        if wf:
            wlow = wf.lower()
            hay = " ".join(
                (
                    str(e.get("name", "")),
                    str((e.get("arguments") or ["", ""])[0]),
                    str(e.get("uri", "")),
                )
            ).lower()
            score += 6 if wlow in hay else -6
        candidates.append((score, e))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    best = dict(candidates[0][1])
    # keep the payload lean: drop huge / redundant catalog fields
    for _k in ("chat_template_contents", "uri", "metadata", "registry", "project", "environment", "version"):
        best.pop(_k, None)
    best["_match_score"] = candidates[0][0]
    return best


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def collect_report_data(
    results_dir: Path,
    catalog_path: Path | None,
    results_label: str = "pcai-solutions/tools/model-benchmarker/results/",
    catalog_label: str | None = "pcai-solutions/tools/model-downloader-web/src/model_downloader/app/seed_catalog.json",
) -> dict:
    """Scan a results dir into the report's data payload (models / rag /
    memory tabs). Refactored out of main() so the pipeline is testable."""
    catalog = load_catalog(catalog_path)

    models: list[dict[str, Any]] = []
    for m in sorted(p for p in results_dir.iterdir() if p.is_dir()):
        slug = m.name
        # Markdown results (benchmark_chat.py --output ...md); legacy .txt
        # files from before the Markdown switch are still picked up.  The
        # writer's transient <name>.partial files never match either suffix.
        files = sorted(p for p in m.iterdir() if p.is_file() and p.suffix in (".md", ".txt"))
        if not files:
            continue
        display = MODEL_NAMES.get(slug, slug.replace("_", " ").title())
        setups = []
        for fp in files:
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                print(f"warn: cannot read {fp}: {e}", file=sys.stderr)
                continue
            stem = fp.stem
            rag = parse_rag_table(text)
            mode, rows = parse_chat_table(text)
            mem = parse_memory_estimate(text)
            if not rows and rag is None and mem is None:
                continue
            meta = parse_setup(stem)
            # MB-B: arrival stamp — the filename token wins, the file's MODE
            # line fills it in for files whose name predates the token.
            if meta.get("arrival") == "closed":
                _m, _r, file_arrival = parse_chat_table_full(text)
                meta["arrival"] = file_arrival
            if mem is not None and not rows and rag is None:
                # memory-estimate artifact: its own kind, minimal metadata
                meta = {
                    "gpu": None,
                    "tier": None,
                    "gpu_count": 1,
                    "engine": None,
                    "mtp": None,
                    "weights": None,
                    "hicache": None,
                    "replicas": 1,
                    "obsolete": False,
                    "hints": [],
                }
                mode = "memory"
                # skip chat-oriented catalog matching (mtp/engine) for
                # memory estimates; their own tables carry the deployment
                cat_entry = None
            elif rag is not None and not rows:
                # RAG scale-benchmark: not a chat-table result
                meta = {
                    "gpu": None,
                    "tier": None,
                    "gpu_count": 1,
                    "engine": None,
                    "mtp": None,
                    "weights": None,
                    "hicache": None,
                    "replicas": 1,
                    "obsolete": False,
                    "hints": [],
                }
                mode = "rag"
            cat_entry = match_catalog(slug, meta, catalog)
            if meta.get("mtp") is None and cat_entry:
                spec = _cat_spec(cat_entry)
                if spec:
                    s = str(spec).upper()
                    for k, lab in (("DFLASH", "DFlash2"), ("DSPARK", "DSPark"), ("EAGLE", "EAGLE"), ("MTP", "MTP")):
                        if k in s:
                            meta["mtp"] = lab
                            break
                else:
                    # catalog entry present but no speculative decoding configured
                    meta["mtp"] = "Disabled"
            elif meta.get("mtp") is None:
                # no catalog matched: keep it explicit that nothing was configured
                meta["mtp"] = "Disabled"
            # Derive the serving engine from the catalog when the filename
            # doesn't say (e.g. "H200Sx4_hicachex2.md" is served by SGLang
            # per its catalog entry, not by vLLM).
            if meta.get("engine") is None and cat_entry:
                img = _cat_image(cat_entry).lower()
                if "sglang" in img:
                    meta["engine"] = "SGLang"
                elif "vllm" in img:
                    meta["engine"] = "vLLM"
            setup = {
                "slug": slug,
                "file": fp.name,
                "mtime": _fmt_mtime(fp),
                "meta": meta,
                "mode": mode,
                "rows": rows,
                "multiturn": mode == "multiturn",
                "arrival": meta.get("arrival", "closed"),
                "catalog": cat_entry,
                "catalog_source": None,  # filled in relative form below
            }
            if rag is not None:
                setup["rag"] = rag
            if mem is not None:
                setup["memory"] = mem
            setups.append(setup)
        if setups:
            models.append({"slug": slug, "name": display, "setups": setups})

    # Split into chat-model results (shown under "Models"), RAG
    # scale-benchmarks (separate "RAG" tab), and memory estimates
    # (separate "Memory" tab) so neither appears as a model in the
    # "All models" view.
    chat_models: list[dict] = []
    rag_models: list[dict] = []
    memory_models: list[dict] = []
    for mdl in models:
        chat = [s for s in mdl["setups"] if "rag" not in s and "memory" not in s]
        rag_setups = [s for s in mdl["setups"] if "rag" in s]
        mem_setups = [s for s in mdl["setups"] if "memory" in s]
        if chat:
            chat_models.append({"slug": mdl["slug"], "name": mdl["name"], "setups": chat})
        if rag_setups:
            rag_models.append({"slug": mdl["slug"], "name": mdl["name"], "setups": rag_setups})
        if mem_setups:
            memory_models.append({"slug": mdl["slug"], "name": mdl["name"], "setups": mem_setups})

    # Display paths are presented in the pcai-solutions/tools/ layout
    # (see the function defaults; main() forwards its --*_label flags).
    catalog_label = catalog_label if catalog_path else None

    for mdl in chat_models + rag_models:
        for s in mdl["setups"]:
            if s.get("catalog_source") is None and catalog_label:
                s["catalog_source"] = catalog_label

    data = {
        "generated": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "results_dir": results_label,
        "catalog": catalog_label,
        "model_count": len(chat_models),
        "setup_count": sum(len(m["setups"]) for m in chat_models),
        "rag_count": sum(len(m["setups"]) for m in rag_models),
        "memory_count": sum(len(m["setups"]) for m in memory_models),
        "models": chat_models,
        "rag_models": rag_models,
        "memory_models": memory_models,
    }
    return data


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", default=None, help="Path to results/ dir (default: beside this script).")
    ap.add_argument("--catalog", default=None, help="Path to Model-Downloader seed_catalog.json (auto-discovered).")
    ap.add_argument("--output", default=None, help="Output HTML path (default: results/benchmark_report.html).")
    ap.add_argument("--title", default="PCAI Model Benchmarks", help="Page title.")
    ap.add_argument("--open", action="store_true", help="Open the report in the default browser.")
    ap.add_argument(
        "--results_label",
        default="pcai-solutions/tools/model-benchmarker/results/",
        help="How to display the results directory in the report (default: pcai-solutions/tools path).",
    )
    ap.add_argument(
        "--catalog_label",
        default="pcai-solutions/tools/model-downloader-web/src/model_downloader/app/seed_catalog.json",
        help="How to display the catalog path in the report (default: pcai-solutions/tools path).",
    )
    args = ap.parse_args(argv)

    script_dir = Path(__file__).resolve().parent
    results_dir = Path(args.results) if args.results else (script_dir.parent.parent / "results")
    results_dir = results_dir.expanduser().resolve()
    if not results_dir.is_dir():
        print(f"error: results dir not found: {results_dir}", file=sys.stderr)
        return 2

    catalog_path = Path(args.catalog).expanduser() if args.catalog else None
    if catalog_path is None:
        catalog_path = discover_catalog()

    data = collect_report_data(
        results_dir, catalog_path, results_label=args.results_label, catalog_label=args.catalog_label
    )
    output = Path(args.output) if args.output else (results_dir / "benchmark_report.html")
    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_html(data, args.title), encoding="utf-8")
    print(f"Report written to {output}")
    print(f"  models: {data['model_count']}   setups: {data['setup_count']}")
    print(f"  catalog: {data['catalog'] or 'none (metadata inferred from filenames)'}")
    if args.open:
        # No shell interpolation: --output is operator-supplied and must not
        # be able to inject commands via quoting.
        try:
            if sys.platform == "darwin":
                subprocess.run(["open", str(output)], check=False)
            else:
                subprocess.Popen(
                    ["xdg-open", str(output)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
        except OSError as exc:
            print(f"warn: could not open browser: {exc}", file=sys.stderr)
    return 0


def _fmt_mtime(fp: Path) -> str:
    try:
        t = fp.stat().st_mtime
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))
    except OSError:
        return ""


# --------------------------------------------------------------------------
# HTML rendering (delegated to _html_template so this file stays light)
# --------------------------------------------------------------------------


def render_html(data: dict, title: str) -> str:
    try:
        from ._html_template import build_html  # type: ignore[import-not-found]
    except ImportError:  # running as a plain script
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from _html_template import build_html  # type: ignore[no-redef]  # fallback import when not run as a package

    return build_html(data, title)


if __name__ == "__main__":
    raise SystemExit(main())
