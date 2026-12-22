"""Off-peak (demand-shaped) billing evaluator.

WHY: GPU demand is spiky — overnight/weekend windows sit at a fraction of
peak utilization. A tenant burning budget at 3 AM costs the fleet no
foreground capacity, so charging their budget full price wastes headroom.
When enabled, a background evaluator periodically samples an
admin-configurable PromQL (default: avg GPU utilization) through the
REGISTERED prometheus MCP server — in-cluster, behind the same registry +
header resolution every other MCP caller uses — and hysteresis-switches a
low-demand state.

Contract (all fail-safe — the discount must never apply by accident):

* ``fraction()`` is a ZERO-failure sync helper read at every settle moment:
  the configured fraction when the feature is enabled AND the hysteresis
  says low-demand; 1.0 otherwise. A mid-relay flip is honored per iteration
  because each settle reads it fresh.
* ``evaluate_once()`` NEVER raises: missing/disabled registry server,
  connection/timeout/parse failures all land in ``last_error`` with
  ``active=False`` (full price) and a WARNING log. A successful check clears
  the error and stamps the observation.
* Hysteresis band: value < enter_pct -> active; value > exit_pct -> idle;
  between the two -> UNCHANGED (no flapping at the threshold).
* The ledger keeps TRUE tokens/cost (audit); only the BUDGET GATES consume
  fraction-weighted sums (see core.budgets).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from ..config import settings
from ..db import db
from . import registry

log = logging.getLogger(__name__)

# Metadata-call bound (the catalog/15s pattern): a hung prometheus MCP
# server must not park the evaluator loop, and the loop runs in the
# background anyway — a bounded tick keeps state fresh.
_EVAL_TIMEOUT_S = 15.0

# Utilization history kept per evaluator state for the console's utilization
# panel: (ISO-ts, value) pairs of SUCCESSFUL samples. 240 slots ≈ 2 h at the
# default 30 s cadence — enough shape to see a workday's demand curve without
# growing unbounded.
_HISTORY_MAX = 240

# On-demand utilization history (GET /admin/offpeak/history): the 24h/7d chart
# is generated ONLY when an operator clicks — no background polling, no DB
# writes. Windows and range-query steps are fixed server-side so a client
# cannot turn the endpoint into an arbitrary long-range Prometheus scan.
RANGE_WINDOWS = {"24h": timedelta(hours=24), "7d": timedelta(days=7)}
RANGE_STEPS = {"24h": "5m", "7d": "1h"}
# Range-query bound: same metadata-call ceiling as the instant evaluator.
_RANGE_TIMEOUT_S = 15.0

_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_ERROR_TEXT_RE = re.compile(r'parse error|"status":\s*"error"|errorType|Traceback|HTTP [45]\d\d|invalid parameter')


@dataclass
class _State:
    """Module-level evaluator state (the /admin/offpeak snapshot source)."""

    enabled: bool = False  # feature flag as last seen by start()/stop()
    active: bool = False  # hysteresis says LOW-DEMAND right now
    fraction: float = 1.0  # configured fraction while active, else 1.0
    last_value_pct: float | None = None  # last successfully parsed sample
    last_check: str | None = None  # ISO-8601 of the last SUCCESSFUL check
    last_error: str | None = None  # last failure (cleared on success)
    state_since: str | None = None  # when the current active/idle state began
    label: str = "global"  # which evaluator instance this state belongs to
    last_warned_error: str | None = None  # per-state WARNING dedupe
    history: list[tuple[str, float]] = field(default_factory=list)

    def record(self, ts: str, value: float) -> None:
        """Append one successful sample, trimming to the ring size."""
        self.history.append((ts, value))
        if len(self.history) > _HISTORY_MAX:
            del self.history[: len(self.history) - _HISTORY_MAX]

    def history_json(self) -> list[list[Any]]:
        return [[ts, v] for ts, v in self.history]


state = _State()

# Per-model evaluator states: model name -> (promql, state). Built at
# start() from settings.offpeak_model_promql; a model with an entry bills
# by ITS hysteresis (effective_for), everything else by the global state.
_model_evals: dict[str, tuple[str, _State]] = {}

_task: asyncio.Task | None = None

# Hysteresis-band sanity (audit finding 8d): set by start() — False when
# enter_pct >= exit_pct (an inverted band discounts at HIGH demand). While
# False, _apply_state forces full price regardless of the sampled value
# (the evaluator keeps running for observability; billing never discounts).
_band_valid = True


def fraction() -> float:
    """The CURRENT billing fraction — cheap, sync, zero-failure.

    The configured fraction when the feature is enabled AND the evaluator's
    hysteresis state is low-demand; 1.0 in every other case (disabled,
    never-checked, idle, or after any evaluator failure — fail-safe).
    """
    if state.enabled and state.active:
        return state.fraction
    return 1.0


def _clamp_fraction(f: float) -> float:
    """Clamp a configured fraction into (0, 1] (audit finding 8d).

    The discount inputs come from THREE config surfaces (profile REAL column,
    env default, console override) and none carried a CHECK — a fraction of
    0 or negative records full TRUE usage on the ledger while budget gates
    consume ~zero: the full-usage/zero-consumption leak, with demand HIGH.
    0/negative fails safe to FULL PRICE (1.0); >1 clamps to 1.0 (never bill
    more than true usage)."""
    if not (f > 0.0):  # NaN-safe: NaN fails this branch too
        return 1.0
    return float(min(f, 1.0))


def key_fraction(key: Any) -> float:
    """A KEY's configured base fraction (sync, zero-failure).

    Precedence: the key's PROFILE fraction (per-profile commercial knob,
    console-editable, read at authenticate) when set; else the gateway-wide
    env default. Callers pass this into effective() at each settle moment.
    Clamped (finding 8d) — a misconfigured profile fraction can never bill
    zero."""
    pf = getattr(key, "offpeak_fraction", None)
    if pf is not None:
        return _clamp_fraction(float(pf))
    return _clamp_fraction(float(settings.offpeak_fraction))


def effective(base: float) -> float:
    """The fraction a request bills at RIGHT NOW: the key's base fraction
    during an active low-demand window, else 1.0. Fail-safe by construction
    (inactive/disabled/error state -> full price)."""
    if state.enabled and state.active:
        return _clamp_fraction(float(base))
    return 1.0


def model_active(name: str) -> bool | None:
    """PUBLIC read of one model's per-model hysteresis state (load-aware
    cascade head): True = low demand, False = not active/never sampled,
    None = no signal (no eval configured, or the evaluator is off). Pure."""
    ev = _model_evals.get(name)
    return bool(ev[1].active) if ev is not None and ev[1].enabled else None


def effective_for(model: str, base: float) -> float:
    """The fraction a request for THIS MODEL bills at right now: the model's
    own hysteresis state when one is configured
    (settings.offpeak_model_promql), else the global state. Fail-safe by
    construction (inactive/disabled/error -> full price).

    Precedence while the governing evaluator is active: the model's
    console-set ratio override (offpeak_model_config, see set_override)
    first — the panel is the most specific commercial knob for the model —
    then the request's base (profile fraction ?? env default). Both clamped
    (finding 8d)."""
    ev = _model_evals.get(model)
    st = ev[1] if ev else state
    if st.enabled and st.active:
        ov = _overrides.get(model)
        return _clamp_fraction(float(ov)) if ov is not None else _clamp_fraction(float(base))
    return 1.0


# ---------------------------------------------------------------------------
# per-model ratio overrides (console-editable, DB-backed)
# ---------------------------------------------------------------------------
# The Off-peak panel sets a model's pricing ratio; profiles/env remain the
# fallback base for models without one. Cache mirrors the model_costs
# pattern: in-memory, re-read on TTL by the evaluator loop (staleness bound
# for sibling replicas), invalidated on every admin write (instant here),
# loaded at start(). A failed refresh KEEPS the last known ratios — a DB
# blip must never silently reset commercial terms.
_OVERRIDES_TTL = 60.0
_overrides: dict[str, float] = {}
# NEGATIVE INFINITY, not 0.0 (audit 2026-11-10 P3 — the fourth instance of the
# class core/costs.py:22-26 documents as fixed): time.monotonic() is
# uptime-based, so on a host whose uptime is below the TTL the comparison
# "monotonic() - 0.0 > 60" is FALSE at startup and the ratio cache NEVER loads
# — every model then bills at its base fraction until the host crosses 60s of
# uptime, silently ignoring the console's commercial terms.
_overrides_loaded_at = float("-inf")


async def load_overrides(force: bool = False) -> None:
    """Refresh the per-model ratio cache (TTL-bounded; force on write/start)."""
    global _overrides, _overrides_loaded_at
    import time as _t

    if not force and _t.monotonic() - _overrides_loaded_at < _OVERRIDES_TTL:
        return
    try:
        rows = await db.fetch("SELECT model_name, fraction FROM offpeak_model_config")
        _overrides = {r["model_name"]: float(r["fraction"]) for r in rows}
        _overrides_loaded_at = _t.monotonic()
    except Exception as exc:
        log.warning("offpeak: ratio refresh failed (%s) — keeping last known ratios", exc)


async def set_override(model_name: str, fraction: float | None) -> None:
    """Set (fraction) or clear (None) a model's off-peak pricing ratio."""
    if fraction is None:
        await db.execute("DELETE FROM offpeak_model_config WHERE model_name = $1", model_name)
    else:
        await db.execute(
            "INSERT INTO offpeak_model_config (model_name, fraction) VALUES ($1, $2) "
            "ON CONFLICT (model_name) DO UPDATE SET fraction = $2, updated_at = now()",
            model_name,
            float(fraction),
        )
    await load_overrides(force=True)


def _load_model_evals() -> None:
    """(Re)build the per-model evaluator states from settings. Invalid
    entries are skipped with a warning — a typo in one model's query must
    not disable per-model billing for the rest."""
    raw = settings.offpeak_model_promql or {}
    rebuilt: dict[str, tuple[str, _State]] = {}
    for name, promql in raw.items():
        if not isinstance(promql, str) or not promql.strip():
            log.warning("offpeak: ignoring model %r — empty/non-string promql", name)
            continue
        st = _State()
        st.label = name
        rebuilt[name] = (promql, st)
    _model_evals.clear()
    _model_evals.update(rebuilt)


def models_snapshot() -> dict[str, dict[str, Any]]:
    """Per-model evaluator states for the /admin/offpeak snapshot — the
    utilization panel's data source (value, thresholds context via the
    route, state, and the recent-sample history for the sparkline)."""
    return {
        name: {
            "active": st.active,
            "fraction": st.fraction,
            "fraction_override": _overrides.get(name),
            "last_value_pct": st.last_value_pct,
            "last_check": st.last_check,
            "last_error": st.last_error,
            "state_since": st.state_since,
            "promql": promql,
            "history": st.history_json(),
        }
        for name, (promql, st) in sorted(_model_evals.items())
    }


# ---------------------------------------------------------------------------
# result parsing — FIRST float out of an MCP CallToolResult
# ---------------------------------------------------------------------------


def _collect_texts(result: Any) -> list[str]:
    """Flatten an MCP CallToolResult (or a bare str/dict from tests) into
    candidate text blobs, in order."""
    if result is None:
        return []
    if isinstance(result, str):
        return [result]
    blocks = getattr(result, "content", None)
    if not isinstance(blocks, (list, tuple)):
        blocks = [result]
    texts: list[str] = []
    for block in blocks:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text:
            texts.append(text)
        elif isinstance(block, (dict, list, tuple, int, float, bool)):
            texts.append(json.dumps(block, default=str))
        else:
            texts.append(str(block))
    return texts


def _num(value: Any) -> float | None:
    """Parse a scalar as float (strings via the first numeric token)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        m = _NUM_RE.search(value)
        if m:
            try:
                return float(m.group(0))
            except ValueError:  # pragma: no cover - regex guarantees a number
                return None
    return None


def _extract(obj: Any) -> float | None:
    """Pull the sample value out of a parsed JSON payload.

    Prometheus instant-query shape awareness: a vector sample is the PAIR
    [epoch_ts, "value"] — the sample VALUE is the pair's LAST slot (a naive
    "first number in the text" would read the epoch timestamp). Otherwise
    descend into the conventional keys first (value/result/data), then scan.
    """
    if isinstance(obj, bool):
        return None
    if isinstance(obj, (int, float)):
        return float(obj)
    if isinstance(obj, str):
        return _num(obj)
    if isinstance(obj, dict):
        pair = obj.get("value")
        if isinstance(pair, (list, tuple)) and pair:
            tail = _extract(pair[-1])
            if tail is not None:
                return tail
        for key in ("result", "data", "metric"):
            if key in obj:
                found = _extract(obj[key])
                if found is not None:
                    return found
        for value in obj.values():
            found = _extract(value)
            if found is not None:
                return found
        return None
    if isinstance(obj, (list, tuple)):
        # Prometheus [ts, value] sample pair: the value rides last.
        if len(obj) == 2:
            head = _num(obj[0])
            tail = _num(obj[1])
            if head is not None and head >= 1e9 and tail is not None:
                return tail
        for value in obj:
            found = _extract(value)
            if found is not None:
                return found
    return None


def first_float(result: Any) -> float | None:
    """FIRST float from the tool result content; None when nothing parses.

    JSON text (Prometheus vector/scalar payloads) is parsed structurally;
    plain text falls back to the first numeric token — EXCEPT error-shaped
    text (a 400's status code is not a GPU utilization).

    D-3 (audit 2026-10-29): a SUCCESSFUL Prometheus answer with an EMPTY
    result set is NO SAMPLE, not a zero. The response still carries numbers
    (elapsed_ms, seriesFetched), and the old whole-payload fallback read one
    of those as the utilization sample — near zero, below enter_pct, so the
    discount engaged exactly when demand was UNKNOWN. Fail-safe (module
    contract: unknown demand = full price) means empty result -> None.
    """
    for text in _collect_texts(result):
        if _ERROR_TEXT_RE.search(text):
            continue  # error payload — its numbers are status codes, not data
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            data = parsed.get("data")
            if isinstance(data, dict) and data.get("result") == []:
                # Prometheus answered OK but returned zero series: no signal.
                return None
        if parsed is not None:
            found = _extract(parsed)
            if found is not None:
                return found
        if not isinstance(parsed, dict):
            # The regex fallback scans free text / non-dict JSON. On a parsed
            # Prometheus-shaped dict it must NOT run: any number left in a
            # dict we could not find a sample in is response METADATA
            # (elapsed_ms, took, seriesFetched) — D-3.
            m = _NUM_RE.search(text)
            if m:
                try:
                    return float(m.group(0))
                except ValueError:  # pragma: no cover - regex guarantees a number
                    continue
    return None


# ---------------------------------------------------------------------------
# on-demand range parsing — Prometheus matrix -> chart series
# ---------------------------------------------------------------------------

# One sample token in the prometheus MCP RENDERED range format: value@epoch
# (value may be scientific notation; NaN/Inf never match and are skipped).
_RANGE_SAMPLE_RE = re.compile(
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)@([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
)
# A series line starts with the metric name (optional in the renderer when a
# selector has no labels, and PRESENT for raw selectors like
# DCGM_FI_DEV_GPU_UTIL{Hostname=...}) followed by the {...} label block or, for
# a bare metric name, nothing: `[metric]{labels}: value@epoch ...`. The metric
# name is stripped from `labels` so both `{...}` and `metric{...}` normalise to
# the same `{...}` label text.
_RANGE_LABEL_PREFIX_RE = re.compile(
    r"^(?:(?:[a-zA-Z_:][a-zA-Z0-9_:]*)?(\{.*\})|([a-zA-Z_:][a-zA-Z0-9_:]*))\s*:\s*(.*)$"
)
# Truncation notices in the rendered answer: the header's total-vs-shown counts
# and the trailing "... N more series truncated" line. A truncated answer is
# NOT complete data, so history_snapshot surfaces it as the series' error
# instead of silently averaging only the first 20 series.
_RANGE_SERIES_HEADER_RE = re.compile(r"(\d+)\s+series\s+\(showing up to\s+(\d+)\)", re.IGNORECASE)
_RANGE_MORE_TRUNCATED_RE = re.compile(r"(\d+)\s+more series truncated", re.IGNORECASE)


def _finite_float(value: Any) -> float | None:
    """Best-effort FINITE float from a scalar (a bool is never a sample)."""
    if isinstance(value, bool):
        return None
    try:
        out = float(value.strip() if isinstance(value, str) else value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _iso_utc(epoch: float) -> str | None:
    """UTC ISO-8601 with second precision/Z suffix; None if unrepresentable."""
    try:
        return datetime.fromtimestamp(float(epoch), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def _labels_text(metric: dict[str, Any] | None) -> str:
    """Render a Prometheus metric label dict in the text format's {...} form."""
    if not metric:
        return "{}"
    parts: list[str] = []
    for key in sorted(metric):
        val = str(metric[key]).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        parts.append(f'{key}="{val}"')
    return "{" + ", ".join(parts) + "}"


def _parse_range_text(text: str) -> list[dict[str, Any]]:
    """Parse the prometheus MCP's RENDERED range answer. PURE, total.

    The tool renders one series per block, samples as ``value@epoch``; a raw
    selector keeps its metric name before the label block::

        1 series (showing up to 20):
          {}: 8.7656@1797420751 18.1792@1797422551 21.0@1797424351
          {pod="x"}: 1e-05@1797420751 ...
          DCGM_FI_DEV_GPU_UTIL{Hostname="h",device="4"}: 12.5@1797420751 ...
          up: 1@1797420751

    Header/hint lines are ignored; NaN/Inf and malformed samples are skipped.
    A continuation line made only of ``value@epoch`` tokens appends to the
    series above it (a tool may wrap a long series across lines).
    """
    series: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        prefix = _RANGE_LABEL_PREFIX_RE.match(line)
        if prefix:
            labels = (prefix.group(1) or "{}").strip()
            current = {"labels": labels, "points": []}
            series.append(current)
            for value_s, epoch_s in _RANGE_SAMPLE_RE.findall(prefix.group(3)):
                value = _finite_float(value_s)
                epoch = _finite_float(epoch_s)
                if value is not None and epoch is not None:
                    current["points"].append((epoch, value))
            continue
        tokens = line.split()
        if current is not None and tokens and all("@" in token for token in tokens):
            for token in tokens:
                value_s, _, epoch_s = token.partition("@")
                value = _finite_float(value_s)
                epoch = _finite_float(epoch_s)
                if value is not None and epoch is not None:
                    current["points"].append((epoch, value))
    for item in series:
        item["points"].sort(key=lambda pair: pair[0])
    return [item for item in series if item["points"]]


def _parse_range_json(obj: Any) -> list[dict[str, Any]]:
    """Parse the raw Prometheus JSON matrix envelope (``data.result``). PURE, total."""
    if not isinstance(obj, dict) or obj.get("status") not in (None, "success"):
        return []
    data = obj.get("data")
    rows = data.get("result") if isinstance(data, dict) else None
    if rows is None:
        rows = obj.get("result")
    if not isinstance(rows, list):
        return []
    series: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_values = row.get("values")
        if raw_values is None:
            raw_values = row.get("value")  # tolerate a single-sample row
        if not isinstance(raw_values, (list, tuple)):
            continue
        pairs = (
            [raw_values] if len(raw_values) == 2 and not isinstance(raw_values[0], (list, tuple, dict)) else raw_values
        )
        points: list[tuple[float, float]] = []
        for pair in pairs:
            epoch: float | None = None
            value: float | None = None
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                epoch = _finite_float(pair[0])
                value = _finite_float(pair[1])
            elif isinstance(pair, dict):
                epoch = _finite_float(pair.get("timestamp", pair.get("ts", pair.get("t"))))
                value = _finite_float(pair.get("value", pair.get("v")))
            if epoch is not None and value is not None:
                points.append((epoch, value))
        if not points:
            continue
        points.sort(key=lambda pair: pair[0])
        metric = row.get("metric")
        labels = _labels_text(metric if isinstance(metric, dict) else None)
        series.append({"labels": labels, "points": points})
    return series


def parse_range_result(result: Any) -> list[dict[str, Any]]:
    """PURE, TOTAL parser for a prometheus MCP range-query result.

    Handles BOTH shapes the tool can return:

    * the rendered text format (``{}: value@epoch ...`` lines, see
      :func:`_parse_range_text`), and
    * the raw Prometheus JSON matrix envelope (``data.result`` rows carrying
      ``values: [[epoch, value], ...]``; numeric or string values).

    Returns ``[{'labels': str, 'points': [(epoch_float, value_float), ...]},
    ...]`` with each series' points ascending by timestamp. Returns ``[]`` on
    no data / unparseable payloads and never raises.
    """
    try:
        out: list[dict[str, Any]] = []
        for text in _collect_texts(result):
            stripped = text.strip()
            if not stripped:
                continue
            parsed: Any = None
            if stripped[0] in "{[":
                try:
                    parsed = json.loads(stripped)
                except (TypeError, ValueError):
                    parsed = None
            if isinstance(parsed, dict):
                out.extend(_parse_range_json(parsed))
                continue
            if isinstance(parsed, (list, tuple)):
                continue  # a bare JSON array is not a Prometheus envelope
            out.extend(_parse_range_text(text))
        return out
    except Exception:  # pragma: no cover - defensive: parsing is best-effort
        return []


# Public alias: the history endpoint's parser is known by either name.
parse_range_points = parse_range_result


def combine_range_series(series: list[dict[str, Any]]) -> tuple[list[list[Any]], int]:
    """Collapse ONE evaluator's parsed range series into chart points.

    0 series -> ``([], 0)``; 1 series -> its points; >1 -> the per-timestamp
    AVERAGE across all series (a query like ``avg by (gpu)`` returns one
    series per GPU, while the chart is one line per evaluator); ``series_count``
    is always the number of input series. Epochs become UTC ISO-8601 strings:
    ``[[iso_ts, value_float], ...]`` ascending by timestamp.
    """
    if not series:
        return [], 0
    count = len(series)
    if count == 1:
        points: list[list[Any]] = []
        for ts, value in sorted(series[0].get("points", []), key=lambda pair: pair[0]):
            iso = _iso_utc(ts)
            if iso is not None:
                points.append([iso, float(value)])
        return points, 1
    buckets: dict[float, list[float]] = {}
    for item in series:
        for ts, value in item.get("points", []):
            buckets.setdefault(float(ts), []).append(float(value))
    points = []
    for ts in sorted(buckets):
        iso = _iso_utc(ts)
        if iso is None:
            continue
        values = buckets[ts]
        points.append([iso, sum(values) / len(values)])
    return points, count


# ---------------------------------------------------------------------------
# the MCP call (one seam tests can fake) + one evaluation tick
# ---------------------------------------------------------------------------


async def _call_tools(
    url: str,
    headers: dict[str, str],
    tool: str,
    argument_list: list[dict[str, Any]],
    timeout_s: float,
) -> list[Any]:
    """N MCP tool calls over ONE pooled upstream session, CONCURRENTLY.

    Audit P2-11 (BUD-6): monitoring used to build a fresh httpx client + TLS +
    MCP session + initialize() PER query (3 queries every 5 s for load_rows,
    1+3 every 30 s for evaluate_once). routes_mcp's session pool now reuses
    sessions across ticks, and this helper collapses one tick's fan-out onto a
    SINGLE session: the MCP SDK's JSON-RPC dispatcher correlates concurrent
    requests by id, so the gather inside `do` keeps the old concurrency (and
    each request keeps its own timeout via ClientSession's read_timeout) while
    opening one session instead of N.

    Returns one slot per argument dict: the call's result OR the Exception it
    raised (asyncio.gather(return_exceptions=True) semantics), so one bad
    PromQL query cannot poison the others. A failure to OPEN/initialize the
    session propagates (every query failed for the same reason).

    `offpeak._call_tool` remains the single-query seam (history range queries,
    tests); `_call_tools` is the batched monitoring seam.
    """
    from mcp import ClientSession

    from ..api.routes_mcp import _upstream_session  # lazy: avoids import cycles

    async def do(session: ClientSession) -> list[Any]:
        return list(
            await asyncio.gather(
                *(session.call_tool(tool, arguments) for arguments in argument_list),
                return_exceptions=True,
            )
        )

    return await _upstream_session(url, headers, do, timeout_s=timeout_s)


async def _call_tool(
    url: str,
    headers: dict[str, str],
    tool: str,
    arguments: dict[str, Any],
    timeout_s: float,
) -> Any:
    """One MCP tool call over routes_mcp's pooled upstream session — the
    same metadata-timeout pattern (15 s: a hung prometheus must not park the
    evaluator; the session/opener is the monkeypatch seam for tests)."""
    from mcp import ClientSession

    from ..api.routes_mcp import _upstream_session  # lazy: avoids import cycles

    async def do(session: ClientSession) -> Any:
        return await session.call_tool(tool, arguments)

    return await _upstream_session(url, headers, do, timeout_s=timeout_s)


_last_warned_error: str | None = None  # dedupe: WARN per DISTINCT error only


def _fail_state(st: _State, message: str) -> None:
    """Fail-safe ONE evaluator state: idle + full price, error surfaced,
    WARNING logged per DISTINCT signature (per-state dedupe — a tick every
    check_s must not spam an identical WARNING ~2880x/day)."""
    st.active = False
    st.fraction = 1.0
    st.last_error = message
    if message != st.last_warned_error:
        log.warning("offpeak evaluator[%s]: %s", st.label, message)
        st.last_warned_error = message
    else:
        log.debug("offpeak evaluator[%s] (repeat): %s", st.label, message)


def _fail(message: str) -> None:
    """Global-state wrapper for _fail_state (compat)."""
    _fail_state(state, message)


def _apply_eval_result(name: str, st: _State, result: Any) -> None:
    """One target's batch slot -> state switch (isolated, total).

    The per-target semantics are byte-for-byte the sequential loop's: a slot
    exception (transport failure), isError content, and an unparseable result
    all fail safe via _fail_state (that target only — full price + last_error
    + the per-state WARNING dedupe); a good sample rides _apply_state
    (hysteresis, override, history) and logs the same INFO line. Never raises:
    every slot outcome is normalized so one target cannot affect another."""
    if isinstance(result, BaseException):
        _fail_state(st, str(result) or type(result).__name__)
        return
    try:
        # MCP tools may report failure as CONTENT with isError=True (the
        # prometheus server wraps upstream HTTP 4xx/5xx this way). Treating
        # that content as data once made first_float parse "400" out of
        # "Prometheus returned HTTP 400" and bill on an HTTP status code.
        if getattr(result, "isError", False):
            _fail_state(st, "; ".join(_collect_texts(result))[:300] or "tool reported isError")
            return
        value = first_float(result)
        if value is None:
            _fail_state(st, f"no numeric value parsed from {settings.offpeak_tool} result")
            return
        override = _overrides.get(name) if name else None
        _apply_state(st, value, override)
        label = f"offpeak evaluator[{name}]" if name else "offpeak evaluator"
        log.info("%s: value=%.2f active=%s fraction=%.2f", label, value, st.active, st.fraction)
    except Exception as exc:  # pragma: no cover - parsers are total; belt-and-braces
        _fail_state(st, str(exc) or type(exc).__name__)


def _apply_state(st: _State, value: float, override: float | None = None) -> None:
    """Stamp a successful sample through ONE state's hysteresis switch.

    ``override`` is the model's console-set ratio (model states only): the
    state's display fraction reflects what the model would ACTUALLY bill at
    while active, so the panel never shows a number the ledger contradicts.

    An INVERTED band (finding 8d) forces full price regardless of the
    sample — the evaluator's observability surface stays live, billing
    never discounts on a misconfigured band."""
    prev_active = st.active
    if _band_valid:
        if value < settings.offpeak_enter_pct:
            st.active = True
        elif value > settings.offpeak_exit_pct:
            st.active = False
    else:
        st.active = False
    # between enter and exit: hysteresis band — state UNCHANGED (no flap)
    base = override if override is not None else settings.offpeak_fraction
    st.fraction = _clamp_fraction(base) if st.active else 1.0
    st.last_value_pct = value
    st.last_check = datetime.now(UTC).isoformat()
    st.last_error = None
    st.last_warned_error = None  # recovery: a future failure re-warns
    st.record(st.last_check, value)
    if st.active != prev_active or st.state_since is None:
        st.state_since = st.last_check


def _apply(value: float) -> None:
    """Global-state wrapper for _apply_state (compat)."""
    _apply_state(state, value)


async def prometheus_target() -> tuple[str, dict[str, str]]:
    """(url, headers) for the configured prometheus MCP server.

    RAISES when the server is missing or its headers cannot be resolved; the
    caller decides whether that fails one target or a whole snapshot.

    Extracted (2026-10-30) so the off-peak evaluator and core.endpoint_metrics
    resolve the SAME server: two copies of "look the server up in the registry
    and resolve its server-level headers" is how a monitoring panel ends up
    reporting a different cluster than the one the billing discount reads.
    """
    servers = {s["name"]: s for s in await registry.mcp_servers()}
    target = servers.get(settings.offpeak_mcp_server)
    if target is None:
        raise LookupError(f"MCP server {settings.offpeak_mcp_server!r} is not in the enabled registry")
    from ..api.routes_mcp import resolve_mcp_headers  # lazy: avoids import cycles

    headers = await resolve_mcp_headers(target, key_id=None)  # server-level only
    return target["url"], headers


async def evaluate_once() -> None:
    """One evaluation tick. NEVER raises.

    Resolves the configured server ONCE, then samples the global query AND
    every per-model query (settings.offpeak_model_promql) — each through its
    own hysteresis state. A failure in one query fails ONLY that state
    (full price + last_error); a server-resolution failure fails them all.
    Per-model queries exist because the global GPU average dilutes a busy
    model's utilization with every other GPU in the cluster (live: GLM's 4
    GPUs at ~90% averaged down to ~22% by 12 idle ones).
    """
    targets: list[tuple[str, str, _State]] = [("", settings.offpeak_promql, state)]
    for name, (promql, mst) in sorted(_model_evals.items()):
        targets.append((name, promql, mst))

    if not settings.offpeak_enabled:
        for _name, _promql, st in targets:
            st.enabled = False
            st.active = False
            st.fraction = 1.0
            st.last_error = None
        return
    for _name, _promql, st in targets:
        st.enabled = True

    # TTL-bounded refresh of the console-set ratios (no-op within the TTL):
    # sibling replicas converge within a cadence, the writing pod instantly.
    await load_overrides()

    try:
        url, headers = await prometheus_target()
    except Exception as exc:
        for _name, _promql, st in targets:
            _fail_state(st, str(exc) or type(exc).__name__)
        return

    # REMEDIATION P5 + audit P2-11: the per-target fetches still run
    # CONCURRENTLY (asyncio.gather over the MCP calls, each with its own
    # _EVAL_TIMEOUT_S bound) but now ride ONE pooled upstream session per tick
    # instead of a fresh TLS/MCP session per query. Error isolation is
    # identical to the sequential version: a failed slot (exception, isError
    # content, unparseable result) lands in that target's _State via
    # _fail_state, and other targets keep their results. A session-open failure
    # fails every target safe with that reason. (CancelledError of the tick
    # itself still propagates through await.)
    try:
        results = await _call_tools(
            url,
            headers,
            settings.offpeak_tool,
            [{"query": promql} for _name, promql, _st in targets],
            _EVAL_TIMEOUT_S,
        )
    except Exception as exc:
        for _name, _promql, st in targets:
            _fail_state(st, str(exc) or type(exc).__name__)
        return
    # _call_tools returns one slot per target (result or Exception). A short /
    # malformed batch still fails the missing states SAFE rather than raising
    # out of a NEVER-raises evaluator.
    for idx, (name, _promql, st) in enumerate(targets):
        if isinstance(results, list) and idx < len(results):
            _apply_eval_result(name, st, results[idx])
        else:
            _fail_state(st, f"evaluator batch returned no result for {name or 'global'}")


# ---------------------------------------------------------------------------
# on-demand utilization history (GET /admin/offpeak/history)
# ---------------------------------------------------------------------------


def _state_view(st: Any | None) -> dict[str, Any]:
    """State fields for one history entry; an absent evaluator state reads as
    never-sampled (None / idle / full price)."""
    if st is None:
        return {"last_value_pct": None, "active": False, "fraction": 1.0}
    return {"last_value_pct": st.last_value_pct, "active": st.active, "fraction": st.fraction}


def _range_truncation_note(result: Any) -> str | None:
    """A named warning when the rendered range answer was truncated.

    The MCP range renderer caps output at 20 series and says so in the header
    (``76 series (showing up to 20):``) and/or a trailing
    ``... 56 more series truncated`` line. Plotting/averaging only the first 20
    without saying so is a biased chart, so the caller turns this into the
    series' error (the points still render)."""
    for text in _collect_texts(result):
        header = _RANGE_SERIES_HEADER_RE.search(text)
        if header and int(header.group(1)) > int(header.group(2)):
            return (
                f"prometheus returned {header.group(1)} series; only the first "
                f"{header.group(2)} were plotted (narrow the query)"
            )
        more = _RANGE_MORE_TRUNCATED_RE.search(text)
        if more:
            return f"prometheus range output truncated: {more.group(1)} more series not plotted (narrow the query)"
    return None


async def _range_one(
    promql: str,
    url: str,
    headers: dict[str, str],
    start: str,
    end: str,
    step: str,
) -> tuple[list[list[Any]], int, str | None]:
    """One evaluator's range fetch + parse -> (points, series_count, error)."""
    try:
        result = await _call_tool(
            url,
            headers,
            settings.offpeak_range_tool,
            {"query": promql, "start": start, "end": end, "step": step},
            _RANGE_TIMEOUT_S,
        )
    except Exception as exc:
        return [], 0, str(exc) or type(exc).__name__
    if getattr(result, "isError", False):
        return [], 0, "; ".join(_collect_texts(result))[:300] or "tool reported isError"
    try:
        parsed = parse_range_result(result)
        points, count = combine_range_series(parsed)
        note = _range_truncation_note(result)
        if note is not None:
            return points, count, note
        if not points:
            # An error-shaped payload returned WITHOUT isError=True (e.g. a raw
            # Prometheus {"status":"error"} JSON block) must be named as an
            # error, not silently read as "no samples in this window".
            for text in _collect_texts(result):
                if _ERROR_TEXT_RE.search(text):
                    return [], 0, text.strip()[:300] or "prometheus range query error"
        return points, count, None
    except Exception as exc:  # pragma: no cover - parser is total; belt-and-braces
        return [], 0, f"range result parse failed: {exc}"


async def history_snapshot(window: str) -> dict[str, Any]:
    """On-demand utilization history for the console's 24h/7d chart.

    Generated ONLY when called (the route is operator-clicked): resolves the
    configured prometheus MCP server, range-queries the global evaluator query
    and every per-model evaluator query CONCURRENTLY, and returns chart-ready
    ``[[iso_ts, value], ...]`` points per evaluator plus the live hysteresis
    snapshot fields. No background polling, no DB writes.

    NEVER raises for Prometheus/parse/network failures: an unresolvable
    server or unset range tool returns ``available=False`` with a top-level
    error and a per-entry error; a single failing query only fails its own
    entry. Raises ``ValueError`` for an unknown window (the route maps 400).
    """
    if window not in RANGE_WINDOWS:
        raise ValueError(f"unknown window {window!r}; expected one of {', '.join(sorted(RANGE_WINDOWS))}")
    now = datetime.now(UTC)
    since = now - RANGE_WINDOWS[window]
    until = now
    step = RANGE_STEPS[window]
    since_iso = since.isoformat()
    until_iso = until.isoformat()
    tool = settings.offpeak_range_tool

    # Targets: the global evaluator, then per-model evaluators sorted by name
    # (matching models_snapshot). Before start() the per-model states may not
    # be built yet: derive the entry from settings and use never-sampled state.
    raw_models = settings.offpeak_model_promql or {}
    model_targets: dict[str, tuple[str, _State | None]] = {}
    for name in sorted(set(raw_models) | set(_model_evals)):
        ev = _model_evals.get(name)
        if ev is not None:
            model_targets[name] = (ev[0], ev[1])
            continue
        promql = raw_models.get(name)
        if isinstance(promql, str) and promql.strip():
            model_targets[name] = (promql, None)
    targets: list[tuple[str, str, _State | None]] = [("global", settings.offpeak_promql, state)]
    targets.extend((name, promql, mst) for name, (promql, mst) in model_targets.items())

    url = ""
    headers: dict[str, str] = {}
    error: str | None = None
    if not tool or not str(tool).strip():
        error = "offpeak_range_tool is not configured"
    else:
        try:
            url, headers = await prometheus_target()
        except Exception as exc:
            error = str(exc) or type(exc).__name__

    results: list[tuple[list[list[Any]], int, str | None]] = []
    if error is not None:
        results = [([], 0, error) for _ in targets]
    else:
        try:
            slots = await asyncio.gather(
                *(_range_one(promql, url, headers, since_iso, until_iso, step) for _name, promql, _st in targets),
                return_exceptions=True,
            )
        except Exception as exc:  # pragma: no cover - each slot catches its own failure
            slots = [exc] * len(targets)
        for slot in slots:
            if isinstance(slot, BaseException):
                results.append(([], 0, str(slot) or type(slot).__name__))
            else:
                results.append(slot)

    entries: dict[str, dict[str, Any]] = {}
    for (name, promql, st), (points, count, entry_error) in zip(targets, results, strict=True):
        entry: dict[str, Any] = {"label": name, "promql": promql, "points": points, "series_count": count}
        entry.update(_state_view(st))
        if name != "global":
            entry["fraction_override"] = _overrides.get(name)
        entry["error"] = entry_error
        entries[name] = entry
    global_entry = entries.pop("global")

    return {
        "window": window,
        "since": since_iso,
        "until": until_iso,
        "step": step,
        "enabled": bool(settings.offpeak_enabled),
        "available": error is None,
        "error": error,
        "source": {"mcp_server": settings.offpeak_mcp_server, "tool": tool},
        "enter_pct": settings.offpeak_enter_pct,
        "exit_pct": settings.offpeak_exit_pct,
        "fraction": fraction(),
        "default_fraction": settings.offpeak_fraction,
        "global": global_entry,
        "models": entries,
    }


# ---------------------------------------------------------------------------
# background loop (lifespan-owned)
# ---------------------------------------------------------------------------


async def _loop() -> None:
    """Evaluate, sleep check_s, repeat. evaluate_once swallows its own
    failures, but the wrapper catches anyway so the loop can never die —
    a dead evaluator would silently pin billing at whichever state it
    died in."""
    while True:
        try:
            await evaluate_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - defensive belt-and-braces
            log.exception("offpeak evaluator loop tick failed unexpectedly")
        await asyncio.sleep(max(settings.offpeak_check_s, 0.1))


async def start() -> None:
    """Start the background evaluator (idempotent)."""
    global _task
    if _task is not None and not _task.done():
        return
    # Hysteresis-band validation (audit finding 8d): enter >= exit makes
    # nearly EVERY value "active" (the band inverts) — the discount would
    # apply at high demand, the exact accident the fail-safe design forbids.
    # Refuse to arm the discount: force fraction 1.0 for the run and warn
    # loudly (the feature stays up for observability; billing stays full).
    global _band_valid
    _band_valid = settings.offpeak_enter_pct < settings.offpeak_exit_pct
    if not _band_valid:
        log.warning(
            "offpeak: offpeak_enter_pct (%.1f) >= offpeak_exit_pct (%.1f) — the hysteresis band is "
            "inverted and would discount at HIGH demand; billing is FORCED FULL PRICE until the "
            "band is fixed (per-model overrides still clamp to [0,1])",
            settings.offpeak_enter_pct,
            settings.offpeak_exit_pct,
        )
    _load_model_evals()
    await load_overrides(force=True)  # console-set ratios live from the first tick
    state.enabled = True
    if not _band_valid:
        state.fraction = 1.0
    _task = asyncio.create_task(_loop(), name="offpeak-evaluator")
    log.info(
        "offpeak evaluator started: server=%r tool=%r promql=%r enter=%.1f exit=%.1f fraction=%.2f check_s=%.1f",
        settings.offpeak_mcp_server,
        settings.offpeak_tool,
        settings.offpeak_promql,
        settings.offpeak_enter_pct,
        settings.offpeak_exit_pct,
        settings.offpeak_fraction,
        settings.offpeak_check_s,
    )


async def stop() -> None:
    """Cancel the evaluator and drop back to full price (idempotent)."""
    global _task, _band_valid
    task = _task
    _task = None
    _band_valid = True
    state.enabled = False
    state.active = False
    state.fraction = 1.0
    # Per-model states too (audit finding: stop() only reset the global
    # state — per-model evaluators kept enabled=True/active=<last>, so
    # effective_for kept discounting after a "stop")
    for _promql, mst in _model_evals.values():
        mst.enabled = False
        mst.active = False
        mst.fraction = 1.0
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def reset() -> None:
    """Test seam: back to pristine module state (no task, full price)."""
    global _task, state, _overrides, _overrides_loaded_at, _band_valid
    if _task is not None and not _task.done():
        _task.cancel()
    _task = None
    state = _State()
    _overrides = {}
    _overrides_loaded_at = float("-inf")  # -inf, never 0.0 — see _OVERRIDES_TTL
    _band_valid = True
    for _promql, mst in _model_evals.values():
        mst.enabled = False
        mst.active = False
        mst.fraction = 1.0
