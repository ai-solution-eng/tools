"""Comparison model for the results page's side-by-side run view.

compare.py holds the PURE logic: normalized run summaries (produced by
``RunManager.compare_data`` in runner.py, which owns the path safety) are
merged here into sections of merged rows with per-run cells and delta
columns against the reference run (the first selected run of each kind, or
the caller's explicit ``reference`` pick).

The response shape:

    {
      "runs": [per-run dicts: run_id/kind/target_url/status/started_utc/
               params_label/config/rows/knee/error],
      "sections": [
        {"kind": "endpoint"|"chat",
         "reference_run": "<run_id>",
         "columns": ["rps", "lat_p50_ms", ...],
         "runs": [<run_id>...],          # section's runs, reference first
         "rows": [{"label": "N=4",
                   "cells": {"rps": {"<run_id>": 12.3, ...}, ...},
                   "delta_vs_reference": {"rps": {"<run_id>": 25.0}, ...}}]}
      ],
      "missing": ["<id>", ...]
    }

Delta semantics: percent change vs the reference run's value for the same
label, signed so that a POSITIVE number is always an improvement per the
metric's DIRECTIONS ("higher is better" / "lower is better"). Ties / absent
values / non-numeric metrics produce no delta entry. "info"-direction
metrics (gpu_util_mean) never get deltas.
"""

from __future__ import annotations

import math
from typing import Any, Final

# Which way is "better" per metric. "higher"/"lower" flip the sign of the
# displayed delta; "info" metrics are descriptive and get no delta.
DIRECTIONS: Final[dict[str, str]] = {
    "rps": "higher",
    "tokens_p50": "higher",
    "ttft_turn1_p50_ms": "lower",
    "ttft_post_p50_ms": "lower",
    "lat_p50_ms": "lower",
    "lat_p99_ms": "lower",
    "lat_max_ms": "lower",
    "failed": "lower",
    "success_rate_pct": "higher",
    "gpu_util_mean": "info",
}

# Metrics that may legitimately be absent per row (dash in the UI).
DELTA_SKIP_DIRECTIONS: Final[frozenset[str]] = frozenset({"info"})

# Runs per comparison (2..MAX). Mirrors MAX_CMP in ui/results.html and the
# six-colour series palette there: every compared run keeps its own colour.
MAX_COMPARE_RUNS: Final[int] = 6


def params_label(kind: str, params: dict) -> str:
    """Short one-line label: mode+sweep/N for endpoint runs, users/contexts
    for chat runs. Derived from run_meta params (already redacted at write
    time; no header values are ever read)."""
    p = params or {}

    def _list(key: str) -> str:
        v = p.get(key)
        if v in (None, ""):
            return ""
        if isinstance(v, (list, tuple)):
            return ",".join(str(x) for x in v)
        return str(v).strip()

    if kind == "chat":
        users = _list("number_users")
        ctx = _list("context_length")
        tasks = str(p.get("tasks") or "").strip()
        prof = str(p.get("profile") or "").strip()
        if prof:
            bits = [f"profile={prof}"]
            if users:
                bits.append(f"users={users}")
            if p.get("slo_gate"):
                bits.append("qa-gate")
            return " ".join(bits)
        bits = []
        if users:
            bits.append(f"users={users}")
        if ctx:
            bits.append(f"ctx={ctx}")
        if tasks:
            bits.append(tasks)
        arrival = str(p.get("arrival_mode") or "").strip()
        if arrival:
            bits.append(f"arrival={arrival}")
        return " ".join(bits) if bits else kind
    mode = str(p.get("mode") or "rest").strip()
    sweep = _list("sweep")
    n = _list("N")
    if sweep:
        return f"{mode} sweep={sweep}"
    if n:
        return f"{mode} N={n}"
    return mode


def _num(value: Any) -> float | None:
    """Finite float or None.

    Non-finite values (inf/nan) are dropped rather than passed through: a
    benchmark artifact with a bad cell must render as a dash, never as a 500
    from the JSON encoder (starlette's JSONResponse is allow_nan=False, so ONE
    inf anywhere in the payload kills the whole compare route).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        try:
            num = float(value)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _pct_delta(new: Any, ref: Any) -> float | None:
    """Percent change of ``new`` vs ``ref``, or None when not computable."""
    a, b = _num(new), _num(ref)
    if a is None or b is None or b == 0:
        return None
    return round((a - b) / abs(b) * 100.0, 1)


def _signed_delta(new: Any, ref: Any, direction: str) -> float | None:
    """Delta signed so POSITIVE always means an improvement: for a
    lower-is-better metric, a latency drop (new < ref) flips to positive.
    Returns None for non-numeric/absent/zero-reference pairs."""
    d = _pct_delta(new, ref)
    if d is None:
        return None
    return -d if direction == "lower" else d


def normalize_endpoint_rows(run_json: dict) -> list[dict]:
    """run.json summary.rows -> normalized comparison rows.

    Row shape: {"label": "N=<concurrency>", "metrics": {...}}. Every lat_*
    percentile the run configured is normalized to a ``lat_pNN`` metric key
    (lat_p50_ms, lat_p99_ms, lat_p99.9_ms — the run's own percentile set).
    """
    rows_out: list[dict] = []
    summary = run_json.get("summary") if isinstance(run_json, dict) else None
    raw_rows = summary.get("rows") if isinstance(summary, dict) else None
    if not isinstance(raw_rows, list):
        return rows_out
    for r in raw_rows:
        if not isinstance(r, dict):
            continue
        conc = r.get("concurrency")
        metrics: dict[str, Any] = {}
        for k, v in r.items():
            if k in ("concurrency", "total", "window_s", "avg_results", "avg_bytes"):
                continue  # identity/diagnostic fields, not comparison columns
            if k.startswith("lat_") and k not in ("lat_min", "lat_mean"):
                # lat_p50 -> lat_p50_ms (min/mean stay out; percentiles only)
                metrics[k + "_ms"] = _num(v)
            elif k in DIRECTIONS:
                metrics[k] = _num(v)
        rows_out.append({"label": f"N={conc}", "metrics": metrics})
    return rows_out


def normalize_chat_rows(report_md: str) -> list[dict]:
    """report.md -> normalized comparison rows, one per distinct
    (ctx, users, task) tuple.

    DECOMPOSED through the atom layer (atomize.py): the SAME parse+dedupe
    path that feeds /api/results/atoms and the CLI also produces this
    compare-view shape — one implementation, three consumers. Within one
    file a repeated (ctx, users, task) is a later level of the same test;
    the LAST occurrence wins (atomize.latest_occurrences semantics).
    """
    return normalize_chat_rows_multi([("report.md", report_md)])


def normalize_chat_rows_multi(sources: list[tuple[str, str | None]]) -> list[dict]:
    """Several report.md texts -> ONE normalized row set, additively.

    The results listing FUSES runs of the same experiment even when their
    number_users / context_length ROSTERS differ (runner._fuse_key treats a
    roster as sweep progress, not identity), so one fused entry can hold a
    cold ctx=0 half and a padded ctx=32768 half in different runs. Reading
    only the representative's report.md silently dropped the other half:
    the listing promised additive levels and the compare view showed one
    run's slice.

    sources is [(source_label, report_md_text)] ordered OLDEST RUN FIRST.
    Every atom is re-stamped with one shared source so latest_occurrences
    collapses per TEST CONDITION across runs rather than per run, making a
    condition measured by two runs resolve to the NEWER measurement while a
    condition only one run measured survives either way.
    """
    from model_benchmarker import atomize

    atoms: list[dict] = []
    for source, text in sources:
        if not text:
            continue
        for a in atomize.atomize_chat_report(text, source=source, meta={}):
            # one shared source: dedupe must span the fused group, not the
            # individual file it came from.
            a["source"] = "fused/report.md"
            atoms.append(a)
    return [
        {"label": a["label"], "metrics": atomize.atom_to_compare_metrics(a)} for a in atomize.latest_occurrences(atoms)
    ]


def _columns_for(rows: list[dict]) -> list[str]:
    """Union of metric keys across a kind's rows, first-appearance ordered
    with the DIRECTIONS-known columns leading (stable column order)."""
    known = [k for k in DIRECTIONS if any(k in r["metrics"] for r in rows)]
    unknown: list[str] = []
    for r in rows:
        for k in r["metrics"]:
            if k not in known and k not in unknown:
                unknown.append(k)
    return known + unknown


def _reference_id(runs_data: list[dict], reference: str | None = None) -> str | None:
    """The section's reference run: the caller's explicit pick when it is one
    of the section's runs, else the first selected run of that kind."""
    if not runs_data:
        return None
    ids = [r["run_id"] for r in runs_data]
    if reference and reference in ids:
        return reference
    return ids[0]


def build_comparison(runs_data: list[dict], reference: str | None = None) -> dict:
    """Merge normalized per-run dicts into the comparison payload.

    Rows with the same label are aligned across runs; the union of labels is
    ordered by first appearance (reference run first, then each later run's
    new labels in its own file order). Same-label same-kind runs of DIFFERENT
    kinds never mix — sections are grouped per kind, each with its own
    reference and its own columns.

    ``reference`` (optional) names the run the deltas are computed against.
    It must be one of the compared runs; an unknown id falls back to the
    historical default (the first selected run of that kind). The reference
    is placed FIRST in its section's ``runs`` so "the first column is the
    baseline" stays true in the UI.
    """
    present = [r for r in runs_data if r.get("run_id")]
    sections: list[dict] = []
    for kind in ("endpoint", "chat"):
        kind_runs = [r for r in present if r.get("kind") == kind and r.get("rows")]
        if not kind_runs:
            continue
        ref_id = _reference_id(kind_runs, reference)
        if ref_id is None:  # unreachable: kind_runs is non-empty here
            continue
        # reference first, then the rest in selection order
        run_ids = [ref_id] + [r["run_id"] for r in kind_runs if r["run_id"] != ref_id]
        by_id = {r["run_id"]: r for r in kind_runs}
        ordered = [by_id[rid] for rid in run_ids]
        # union of labels, first appearance across the runs in section order
        labels: list[str] = []
        for r in ordered:
            for row in r["rows"]:
                lab = row["label"]
                if lab not in labels:
                    labels.append(lab)
        by_label: dict[str, dict[str, dict]] = {}
        for r in ordered:
            for row in r["rows"]:
                by_label.setdefault(row["label"], {}).setdefault(r["run_id"], row["metrics"])
        all_rows = []
        for lab in labels:
            per_run = by_label[lab]
            cells: dict[str, dict] = {}
            deltas: dict[str, dict] = {}
            for rid in run_ids:
                metrics = per_run.get(rid) or {}
                for metric, value in metrics.items():
                    # _num at the boundary as well: a non-finite cell must
                    # reach the page as a dash, never as a 500 from the JSON
                    # encoder (JSONResponse is allow_nan=False)
                    cells.setdefault(metric, {})[rid] = _num(value)
            # columns: union across runs for this label — computed at the
            # section level below; here only delta computation
            for metric in cells:
                direction = DIRECTIONS.get(metric)
                if direction in DELTA_SKIP_DIRECTIONS or direction is None:
                    continue
                ref_val = (per_run.get(ref_id) or {}).get(metric)
                if ref_val is None:
                    continue
                for rid in run_ids:
                    if rid == ref_id:
                        continue
                    d = _signed_delta((per_run.get(rid) or {}).get(metric), ref_val, direction)
                    if d is not None:
                        deltas.setdefault(metric, {})[rid] = d
            all_rows.append({"label": lab, "cells": cells, "delta_vs_reference": deltas})
        columns = _columns_for([row for r in ordered for row in r["rows"]])
        sections.append(
            {
                "kind": kind,
                "reference_run": ref_id,
                "runs": run_ids,
                "columns": columns,
                "rows": all_rows,
            }
        )
    return {"runs": runs_data, "sections": sections, "missing": []}


def missing_ids(requested: list[str], runs_data: list[dict]) -> list[str]:
    """Requested ids that resolved to no run on disk (skipped, reported)."""
    found = {r.get("run_id") for r in runs_data}
    return [rid for rid in requested if rid not in found]


def finalize_comparison(runs_data: list[dict], requested: list[str], reference: str | None = None) -> dict:
    """build_comparison + the missing-id list (the route's single entry
    point). Duplicate requested ids collapse to their first position;
    ``reference`` is the caller's optional baseline pick (see
    :func:`build_comparison`)."""
    seen: set[str] = set()
    unique: list[str] = []
    for rid in requested:
        if rid not in seen:
            seen.add(rid)
            unique.append(rid)
    out = build_comparison(runs_data, reference)
    out["missing"] = missing_ids(unique, runs_data)
    return out
