"""On-demand off-peak utilization history (GET /admin/offpeak/history).

The Off-peak tab's 24h/7d chart is generated at request time from the
registered prometheus MCP server's range-query tool. These tests pin the two
things that can silently lie:

* the range-result parser -- BOTH the rendered text format (value@epoch) and
  the raw Prometheus JSON matrix envelope (a parser that understands only one
  shape renders "no data" as if the fleet were idle), and
* the snapshot contract -- window/step/tool arguments, ISO points,
  per-evaluator state fields, and failure isolation (an unreachable server is
  a named available=false answer; one bad model query never blanks the rest).

No live network: offpeak._call_tool (the MCP session seam) and
prometheus_target / the registry are faked, and settings are monkeypatched.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_admin
from pcai_llm.config import settings
from pcai_llm.core import offpeak, registry

ADMIN_HEADERS = {"Authorization": "Bearer admin-secret-123"}
T0 = 1730000000.0
T1 = 1730003600.0
ISO_T0 = "2024-10-27T03:33:20Z"
ISO_T1 = "2024-10-27T04:33:20Z"


@pytest.fixture(autouse=True)
def clean_offpeak_state(monkeypatch: pytest.MonkeyPatch):
    """Every test starts/ends pristine (no background task, no stale models)."""
    offpeak.reset()
    monkeypatch.setattr(offpeak, "_model_evals", {})
    yield offpeak.state
    offpeak.reset()


def _result(*texts: str, is_error: bool = False) -> Any:
    """The mcp CallToolResult shape (text blocks + isError flag)."""
    return SimpleNamespace(isError=is_error, content=[SimpleNamespace(text=t) for t in texts])


def _json_result(payload: Any, *, is_error: bool = False) -> Any:
    return _result(json.dumps(payload), is_error=is_error)


def _range_text(*lines: str) -> str:
    """Rendered text-format range output: header/series lines joined by newlines."""
    return "\n".join(lines)


def _fake_registry(monkeypatch: pytest.MonkeyPatch, servers: list[dict[str, Any]]) -> None:
    async def fake_servers() -> list[dict[str, Any]]:
        return servers

    monkeypatch.setattr(registry, "mcp_servers", fake_servers)


def _fake_target(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Fake prometheus_target (the registry/header resolution seam)."""
    resolved: list[dict[str, Any]] = []

    async def fake_target() -> tuple[str, dict[str, str]]:
        resolved.append({"called": True})
        return "http://prometheus.svc:9090", {"X-Prom": "1"}

    monkeypatch.setattr(offpeak, "prometheus_target", fake_target)
    return resolved


def _fake_call(monkeypatch: pytest.MonkeyPatch, responder: Any) -> list[dict[str, Any]]:
    """Replace offpeak._call_tool with a scripted sync responder; records calls."""
    calls: list[dict[str, Any]] = []

    async def fake_call(
        url: str, headers: dict[str, str], tool: str, arguments: dict[str, Any], timeout_s: float
    ) -> Any:
        calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "tool": tool,
                "arguments": dict(arguments),
                "timeout_s": timeout_s,
            }
        )
        return responder(arguments)

    monkeypatch.setattr(offpeak, "_call_tool", fake_call)
    return calls


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    *,
    models: dict[str, str] | None = None,
    promql: str = "global_gpu",
    range_tool: str = "prom_query_range",
) -> None:
    monkeypatch.setattr(settings, "offpeak_enabled", True)
    monkeypatch.setattr(settings, "offpeak_promql", promql)
    monkeypatch.setattr(settings, "offpeak_model_promql", dict(models or {}))
    monkeypatch.setattr(settings, "offpeak_mcp_server", "prometheus")
    monkeypatch.setattr(settings, "offpeak_range_tool", range_tool)
    monkeypatch.setattr(settings, "offpeak_enter_pct", 20.0)
    monkeypatch.setattr(settings, "offpeak_exit_pct", 35.0)
    monkeypatch.setattr(settings, "offpeak_fraction", 0.5)


def _client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret-123")
    app = FastAPI()
    app.include_router(routes_admin.router)
    return TestClient(app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# parse_range_result: rendered text format
# ---------------------------------------------------------------------------


def test_parse_text_single_series_with_header() -> None:
    result = _result(
        _range_text(
            "1 series (showing up to 20):",
            "  {}: 8.7656@1797420751 18.1792@1797422551 21.0@1797424351",
        )
    )
    assert offpeak.parse_range_result(result) == [
        {"labels": "{}", "points": [(1797420751.0, 8.7656), (1797422551.0, 18.1792), (1797424351.0, 21.0)]}
    ]


def test_parse_text_metric_name_prefixed_and_bare_metric_series() -> None:
    """Raw selectors render as `METRIC{labels}: samples` (and an unlabelled
    metric as `METRIC: samples`). A parser that requires the line to START with
    `{` returns [] for those — a valid query drawing an empty chart."""
    result = _result(
        _range_text(
            "2 series (showing up to 20):",
            '  DCGM_FI_DEV_GPU_UTIL{Hostname="pcai-se-scs04.hst.lab",device="4"}: 10.57@100 20.5@200',
            "  up: 1@100",
        )
    )
    assert offpeak.parse_range_result(result) == [
        {"labels": '{Hostname="pcai-se-scs04.hst.lab",device="4"}', "points": [(100.0, 10.57), (200.0, 20.5)]},
        {"labels": "{}", "points": [(100.0, 1.0)]},
    ]


def test_parse_text_multiple_series_labels_sorted_points_and_hint_ignored() -> None:
    result = _result(
        _range_text(
            "2 series (showing up to 20):",
            '  {pod="a"}: 20@200 10@100',
            '  {pod="b", job="gpu"}: 30@100',
            "Hint: use a narrower range for fewer points.",
        )
    )
    assert offpeak.parse_range_result(result) == [
        {"labels": '{pod="a"}', "points": [(100.0, 10.0), (200.0, 20.0)]},
        {"labels": '{pod="b", job="gpu"}', "points": [(100.0, 30.0)]},
    ]


def test_parse_text_skips_nan_inf_and_reads_scientific_notation() -> None:
    result = _result(
        _range_text(
            "1 series (showing up to 20):",
            '  {gpu="0"}: NaN@100 +Inf@200 -Inf@300 1.5e-05@400 2E+3@500',
        )
    )
    assert offpeak.parse_range_result(result) == [
        {"labels": '{gpu="0"}', "points": [(400.0, 1.5e-05), (500.0, 2000.0)]},
    ]


def test_parse_text_continuation_line_appends_to_previous_series() -> None:
    result = _result(_range_text("1 series (showing up to 20):", '  {pod="a"}: 1@100 2@200', "  3@300"))
    assert offpeak.parse_range_result(result) == [
        {"labels": '{pod="a"}', "points": [(100.0, 1.0), (200.0, 2.0), (300.0, 3.0)]},
    ]


def test_parse_text_headers_hints_and_empty_output_yield_no_series() -> None:
    assert offpeak.parse_range_result(_result(_range_text("1 series (showing up to 20):"))) == []
    assert offpeak.parse_range_result(_result(_range_text("No data for this range."))) == []
    assert offpeak.parse_range_result(_result("")) == []
    assert offpeak.parse_range_result(None) == []


# ---------------------------------------------------------------------------
# parse_range_result: raw Prometheus JSON matrix
# ---------------------------------------------------------------------------


def test_parse_json_matrix_string_and_numeric_values() -> None:
    payload = {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {"metric": {"pod": "a", "gpu": "0"}, "values": [[T1, "20.5"], [T0, 10]]},
                {"metric": {}, "values": [[T0, "1e-3"], [T1, "NaN"]]},
            ],
        },
    }
    assert offpeak.parse_range_result(_json_result(payload)) == [
        {"labels": '{gpu="0", pod="a"}', "points": [(T0, 10.0), (T1, 20.5)]},
        {"labels": "{}", "points": [(T0, 0.001)]},
    ]


def test_parse_json_matrix_tolerates_missing_status_and_outer_wrapper() -> None:
    unwrapped = {"result": [{"metric": {"pod": "a"}, "values": [[T0, 5.0]]}]}
    assert offpeak.parse_range_result(_json_result(unwrapped)) == [
        {"labels": '{pod="a"}', "points": [(T0, 5.0)]},
    ]
    data_only = {"data": {"resultType": "matrix", "result": [{"values": [[T0, "7"]]}]}}
    assert offpeak.parse_range_result(_json_result(data_only)) == [
        {"labels": "{}", "points": [(T0, 7.0)]},
    ]


def test_parse_json_error_empty_and_non_envelope_are_empty() -> None:
    assert offpeak.parse_range_result(_json_result({"status": "error", "error": "bad query"})) == []
    assert offpeak.parse_range_result(_json_result({"status": "success", "data": {"result": []}})) == []
    assert offpeak.parse_range_result(_json_result({"status": "success", "data": {"result": "nope"}})) == []
    assert offpeak.parse_range_result(_json_result([1, 2, 3])) == []


def test_parse_result_flattens_multiple_content_blocks() -> None:
    json_block = json.dumps(
        {"status": "success", "data": {"result": [{"metric": {"pod": "a"}, "values": [[T0, "1"]]}]}}
    )
    text_block = _range_text("1 series (showing up to 20):", '  {pod="b"}: 2@1730000000')
    assert offpeak.parse_range_result(_result(json_block, text_block)) == [
        {"labels": '{pod="a"}', "points": [(T0, 1.0)]},
        {"labels": '{pod="b"}', "points": [(T0, 2.0)]},
    ]


# ---------------------------------------------------------------------------
# combine_range_series: one evaluator's series -> chart points
# ---------------------------------------------------------------------------


def test_combine_range_series_empty_single_and_average() -> None:
    assert offpeak.combine_range_series([]) == ([], 0)

    single = [{"labels": "{}", "points": [(T1, 20.0), (T0, 10.0)]}]
    assert offpeak.combine_range_series(single) == ([[ISO_T0, 10.0], [ISO_T1, 20.0]], 1)

    multi = [
        {"labels": '{gpu="0"}', "points": [(T0, 10.0), (T1, 30.0)]},
        {"labels": '{gpu="1"}', "points": [(T0, 20.0), (T1, 50.0)]},
    ]
    points, count = offpeak.combine_range_series(multi)
    assert count == 2
    assert points == [[ISO_T0, 15.0], [ISO_T1, 40.0]]


def test_parse_then_combine_produces_chart_ready_points() -> None:
    result = _json_result(
        {
            "status": "success",
            "data": {
                "result": [
                    {"metric": {"gpu": "0"}, "values": [[T0, "10"], [T1, "20"]]},
                    {"metric": {"gpu": "1"}, "values": [[T0, "20"], [T1, "40"]]},
                ]
            },
        }
    )
    points, count = offpeak.combine_range_series(offpeak.parse_range_result(result))
    assert count == 2 and points == [[ISO_T0, 15.0], [ISO_T1, 30.0]]


# ---------------------------------------------------------------------------
# history_snapshot: targets, args, state fields, ISO points
# ---------------------------------------------------------------------------


def _range_for_query(query: str) -> Any:
    if query == "global_gpu":
        return _json_result(
            {
                "status": "success",
                "data": {
                    "resultType": "matrix",
                    "result": [
                        {"metric": {"gpu": "0"}, "values": [[T0, "10"], [T1, "20"]]},
                        {"metric": {"gpu": "1"}, "values": [[T0, "20"], [T1, "40"]]},
                    ],
                },
            }
        )
    if query == "q-glm":
        return _result(_range_text("1 series (showing up to 20):", "  {}: 5@1730000000 10@1730003600"))
    if query == "q-qwen":
        return _result(_range_text("1 series (showing up to 20):", '  {pod="q"}: 90@1730000000'))
    raise AssertionError(f"unexpected query {query!r}")


def test_history_snapshot_global_and_models_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, models={"GLM-5.3-Flash": "q-glm", "Qwen/Qwen3.8-27B": "q-qwen"})
    monkeypatch.setattr(
        offpeak,
        "_model_evals",
        {
            "GLM-5.3-Flash": (
                "q-glm",
                offpeak._State(label="GLM-5.3-Flash", enabled=True, active=True, fraction=0.5, last_value_pct=10.0),
            ),
            "Qwen/Qwen3.8-27B": (
                "q-qwen",
                offpeak._State(label="Qwen/Qwen3.8-27B", enabled=True, active=False, fraction=1.0, last_value_pct=90.0),
            ),
        },
    )
    monkeypatch.setattr(offpeak, "_overrides", {"GLM-5.3-Flash": 0.4})
    offpeak.state.enabled = True
    offpeak.state.active = True
    offpeak.state.fraction = 0.5
    offpeak.state.last_value_pct = 12.5
    _fake_target(monkeypatch)
    calls = _fake_call(monkeypatch, lambda args: _range_for_query(args["query"]))

    snap = asyncio.run(offpeak.history_snapshot("24h"))

    assert set(snap) == {
        "window",
        "since",
        "until",
        "step",
        "enabled",
        "available",
        "error",
        "source",
        "enter_pct",
        "exit_pct",
        "fraction",
        "default_fraction",
        "global",
        "models",
    }
    assert snap["window"] == "24h"
    assert snap["step"] == "5m"
    assert snap["enabled"] is True
    assert snap["available"] is True and snap["error"] is None
    assert snap["source"] == {"mcp_server": "prometheus", "tool": "prom_query_range"}
    assert snap["enter_pct"] == 20.0 and snap["exit_pct"] == 35.0
    assert snap["fraction"] == 0.5 and snap["default_fraction"] == 0.5
    since = datetime.fromisoformat(snap["since"])
    until = datetime.fromisoformat(snap["until"])
    assert until - since == timedelta(hours=24)
    assert abs((datetime.now(UTC) - until).total_seconds()) < 120

    assert snap["global"] == {
        "label": "global",
        "promql": "global_gpu",
        "points": [[ISO_T0, 15.0], [ISO_T1, 30.0]],
        "series_count": 2,
        "last_value_pct": 12.5,
        "active": True,
        "fraction": 0.5,
        "error": None,
    }
    assert list(snap["models"]) == ["GLM-5.3-Flash", "Qwen/Qwen3.8-27B"]
    assert snap["models"]["GLM-5.3-Flash"] == {
        "label": "GLM-5.3-Flash",
        "promql": "q-glm",
        "points": [[ISO_T0, 5.0], [ISO_T1, 10.0]],
        "series_count": 1,
        "last_value_pct": 10.0,
        "active": True,
        "fraction": 0.5,
        "fraction_override": 0.4,
        "error": None,
    }
    assert snap["models"]["Qwen/Qwen3.8-27B"] == {
        "label": "Qwen/Qwen3.8-27B",
        "promql": "q-qwen",
        "points": [[ISO_T0, 90.0]],
        "series_count": 1,
        "last_value_pct": 90.0,
        "active": False,
        "fraction": 1.0,
        "fraction_override": None,
        "error": None,
    }

    assert len(calls) == 3
    by_query = {c["arguments"]["query"]: c for c in calls}
    assert set(by_query) == {"global_gpu", "q-glm", "q-qwen"}
    for c in calls:
        assert c["url"] == "http://prometheus.svc:9090"
        assert c["headers"] == {"X-Prom": "1"}
        assert c["tool"] == "prom_query_range"
        assert c["timeout_s"] == 15.0
        assert set(c["arguments"]) == {"query", "start", "end", "step"}
        assert c["arguments"]["start"] == snap["since"]
        assert c["arguments"]["end"] == snap["until"]
        assert c["arguments"]["step"] == "5m"


def test_history_snapshot_7d_window_step_and_custom_range_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, range_tool="custom_range_tool")
    _fake_target(monkeypatch)
    calls = _fake_call(
        monkeypatch, lambda args: _result(_range_text("1 series (showing up to 20):", "  {}: 12@1730000000"))
    )
    snap = asyncio.run(offpeak.history_snapshot("7d"))
    assert snap["window"] == "7d" and snap["step"] == "1h"
    assert snap["available"] is True and snap["error"] is None
    assert snap["source"] == {"mcp_server": "prometheus", "tool": "custom_range_tool"}
    assert snap["models"] == {}
    assert snap["global"]["promql"] == "global_gpu"
    assert snap["global"]["points"] == [[ISO_T0, 12.0]]
    assert snap["global"]["series_count"] == 1 and snap["global"]["error"] is None
    assert len(calls) == 1
    c = calls[0]
    assert c["tool"] == "custom_range_tool"
    assert c["arguments"] == {
        "query": "global_gpu",
        "start": snap["since"],
        "end": snap["until"],
        "step": "1h",
    }
    since = datetime.fromisoformat(snap["since"])
    until = datetime.fromisoformat(snap["until"])
    assert until - since == timedelta(days=7)


def test_history_snapshot_derives_model_entries_before_start(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, models={"M": "q-m"})
    _fake_target(monkeypatch)

    def responder(args: dict[str, Any]) -> Any:
        if args["query"] == "q-m":
            return _result(_range_text("1 series (showing up to 20):", "  {}: 3@1730000000"))
        return _result(_range_text("1 series (showing up to 20):", "  {}: 9@1730000000"))

    _fake_call(monkeypatch, responder)
    snap = asyncio.run(offpeak.history_snapshot("24h"))
    assert snap["models"] == {
        "M": {
            "label": "M",
            "promql": "q-m",
            "points": [[ISO_T0, 3.0]],
            "series_count": 1,
            "last_value_pct": None,
            "active": False,
            "fraction": 1.0,
            "fraction_override": None,
            "error": None,
        }
    }
    assert snap["global"]["points"] == [[ISO_T0, 9.0]]


def test_history_snapshot_fetches_targets_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, models={"M": "q-m"})
    _fake_target(monkeypatch)
    started = 0

    async def run() -> dict[str, Any]:
        gate = asyncio.Event()

        async def fake_call(
            url: str, headers: dict[str, str], tool: str, arguments: dict[str, Any], timeout_s: float
        ) -> Any:
            nonlocal started
            started += 1
            if started >= 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), timeout=2.0)
            return _result(_range_text("1 series (showing up to 20):", "  {}: 5@1730000000"))

        monkeypatch.setattr(offpeak, "_call_tool", fake_call)
        return await offpeak.history_snapshot("24h")

    snap = asyncio.run(run())
    assert started == 2
    assert snap["available"] is True and snap["error"] is None
    assert snap["global"]["points"] == [[ISO_T0, 5.0]]
    assert snap["models"]["M"]["points"] == [[ISO_T0, 5.0]]
    assert snap["global"]["error"] is None and snap["models"]["M"]["error"] is None


# ---------------------------------------------------------------------------
# failure isolation: never raise; named errors per target
# ---------------------------------------------------------------------------


def test_history_snapshot_target_failure_is_named_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, models={"M": "q-m"})
    _fake_registry(monkeypatch, [])  # configured server absent -> LookupError
    calls = _fake_call(monkeypatch, lambda args: pytest.fail("no MCP call when the target cannot resolve"))
    snap = asyncio.run(offpeak.history_snapshot("24h"))
    assert snap["available"] is False
    assert snap["error"] is not None and "not in the enabled registry" in snap["error"]
    assert snap["global"] == {
        "label": "global",
        "promql": "global_gpu",
        "points": [],
        "series_count": 0,
        "last_value_pct": None,
        "active": False,
        "fraction": 1.0,
        "error": snap["error"],
    }
    assert snap["models"] == {
        "M": {
            "label": "M",
            "promql": "q-m",
            "points": [],
            "series_count": 0,
            "last_value_pct": None,
            "active": False,
            "fraction": 1.0,
            "fraction_override": None,
            "error": snap["error"],
        }
    }
    assert calls == []


def test_history_snapshot_target_exception_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)

    async def boom() -> tuple[str, dict[str, str]]:
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(offpeak, "prometheus_target", boom)
    calls = _fake_call(monkeypatch, lambda args: pytest.fail("must not call MCP after target failure"))
    snap = asyncio.run(offpeak.history_snapshot("24h"))
    assert snap["available"] is False
    assert snap["error"] == "registry exploded"
    assert snap["global"]["error"] == "registry exploded" and snap["global"]["points"] == []
    assert calls == []


def test_history_snapshot_empty_range_tool_reports_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, range_tool="")
    resolved = _fake_target(monkeypatch)
    calls = _fake_call(monkeypatch, lambda args: pytest.fail("must not query when the range tool is unset"))
    snap = asyncio.run(offpeak.history_snapshot("24h"))
    assert snap["available"] is False
    assert "offpeak_range_tool" in (snap["error"] or "")
    assert snap["source"] == {"mcp_server": "prometheus", "tool": ""}
    assert snap["global"]["error"] == snap["error"] and snap["global"]["points"] == []
    assert calls == [] and resolved == []


def test_history_snapshot_isolates_per_series_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, models={"bad": "q-bad", "iserr": "q-iserr", "good": "q-good"})
    _fake_target(monkeypatch)
    long_error = "Prometheus returned HTTP 400: " + "x" * 500

    def responder(args: dict[str, Any]) -> Any:
        q = args["query"]
        if q == "global_gpu":
            return _result(_range_text("1 series (showing up to 20):", "  {}: 7@1730000000"))
        if q == "q-bad":
            raise ConnectionError("prometheus unreachable")
        if q == "q-iserr":
            return _result(long_error, is_error=True)
        if q == "q-good":
            return _json_result(
                {"status": "success", "data": {"result": [{"metric": {"pod": "p"}, "values": [[T0, "42"]]}]}}
            )
        raise AssertionError(f"unexpected query {q!r}")

    calls = _fake_call(monkeypatch, responder)
    snap = asyncio.run(offpeak.history_snapshot("24h"))

    assert snap["available"] is True and snap["error"] is None
    assert snap["global"]["points"] == [[ISO_T0, 7.0]]
    assert snap["global"]["error"] is None
    assert list(snap["models"]) == ["bad", "good", "iserr"]
    bad = snap["models"]["bad"]
    assert bad["points"] == [] and bad["series_count"] == 0
    assert bad["error"] is not None and "prometheus unreachable" in bad["error"]
    iserr = snap["models"]["iserr"]
    assert iserr["points"] == [] and iserr["series_count"] == 0
    assert iserr["error"] == long_error[:300]
    good = snap["models"]["good"]
    assert good["points"] == [[ISO_T0, 42.0]] and good["series_count"] == 1 and good["error"] is None
    assert len(calls) == 4


@pytest.mark.parametrize(
    "result",
    [
        _result("no usable data here"),
        _result(""),
        None,
        _json_result({"status": "success", "data": {"result": []}}),
    ],
)
def test_history_snapshot_unparseable_results_are_empty_not_errors(
    monkeypatch: pytest.MonkeyPatch, result: Any
) -> None:
    _configure(monkeypatch)
    _fake_target(monkeypatch)
    _fake_call(monkeypatch, lambda args: result)
    snap = asyncio.run(offpeak.history_snapshot("24h"))
    assert snap["available"] is True and snap["error"] is None
    assert snap["global"]["points"] == [] and snap["global"]["series_count"] == 0
    assert snap["global"]["error"] is None


def test_history_snapshot_error_shaped_result_is_named_not_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error payload returned WITHOUT isError=True must be named, not read
    as 'the fleet was idle' (an error JSON block, or error-shaped text)."""
    _configure(monkeypatch)
    _fake_target(monkeypatch)
    for result in (
        _json_result({"status": "error", "error": "bad query"}),
        _result("Prometheus returned HTTP 400: bad query"),
    ):
        _fake_call(monkeypatch, lambda args, _r=result: _r)
        snap = asyncio.run(offpeak.history_snapshot("24h"))
        assert snap["global"]["points"] == [] and snap["global"]["series_count"] == 0
        assert snap["global"]["error"], "error-shaped payload must surface an error"


def test_history_snapshot_truncated_series_are_flagged_not_silently_averaged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP range renderer caps output at 20 series; averaging only those
    without saying so is a biased chart. The entry keeps the plotted points but
    carries a truncation error naming the total."""
    _configure(monkeypatch)
    _fake_target(monkeypatch)
    lines = ["76 series (showing up to 20):"] + [f'  {{gpu="{i}"}}: {i}@100' for i in range(20)]
    lines.append("... 56 more series truncated (narrow the query)")
    _fake_call(monkeypatch, lambda args: _result(_range_text(*lines)))
    snap = asyncio.run(offpeak.history_snapshot("24h"))
    entry = snap["global"]
    assert entry["series_count"] == 20 and entry["points"] == [["1970-01-01T00:01:40Z", 9.5]]
    assert entry["error"] and "76 series" in entry["error"] and "first 20" in entry["error"]
    assert snap["available"] is True and snap["error"] is None


def test_history_snapshot_raw_selector_series_are_plotted(monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end: a metric-name-prefixed range line reaches points[] (the
    shipped G2 per-model queries are avg(...) so they render `{}:`, but a raw
    DCGM selector must not produce an empty chart)."""
    _configure(monkeypatch)
    _fake_target(monkeypatch)
    _fake_call(
        monkeypatch,
        lambda args: _result(
            _range_text(
                "1 series (showing up to 20):",
                '  DCGM_FI_DEV_GPU_UTIL{Hostname="h",device="4"}: 12.5@100 30@200',
            )
        ),
    )
    snap = asyncio.run(offpeak.history_snapshot("24h"))
    assert snap["global"]["points"] == [["1970-01-01T00:01:40Z", 12.5], ["1970-01-01T00:03:20Z", 30.0]]
    assert snap["global"]["error"] is None


def test_history_snapshot_unknown_window_raises_value_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)
    resolved = _fake_target(monkeypatch)
    calls = _fake_call(monkeypatch, lambda args: pytest.fail("must not query for an unknown window"))
    for bad in ("1h", "", "24H", "30d"):
        with pytest.raises(ValueError, match="unknown window"):
            asyncio.run(offpeak.history_snapshot(bad))
    assert resolved == [] and calls == []


# ---------------------------------------------------------------------------
# GET /admin/offpeak/history route + /admin/help listing
# ---------------------------------------------------------------------------


def test_admin_offpeak_history_route_windows_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, models={"M": "q-m"})
    _fake_target(monkeypatch)
    monkeypatch.setattr(
        offpeak,
        "_model_evals",
        {"M": ("q-m", offpeak._State(label="M", enabled=True, active=False, fraction=1.0, last_value_pct=33.0))},
    )

    def responder(args: dict[str, Any]) -> Any:
        if args["query"] == "q-m":
            return _result(_range_text("1 series (showing up to 20):", "  {}: 33@1730000000"))
        return _result(_range_text("1 series (showing up to 20):", "  {}: 11@1730000000"))

    calls = _fake_call(monkeypatch, responder)
    tc = _client(monkeypatch)

    assert tc.get("/admin/offpeak/history").status_code == 401

    r = tc.get("/admin/offpeak/history", headers=ADMIN_HEADERS)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["window"] == "24h" and body["step"] == "5m"
    assert body["available"] is True and body["error"] is None
    assert body["global"]["points"] == [[ISO_T0, 11.0]]
    assert body["models"]["M"]["points"] == [[ISO_T0, 33.0]]
    assert body["models"]["M"]["last_value_pct"] == 33.0
    assert len(calls) == 2

    r = tc.get("/admin/offpeak/history?window=7d", headers=ADMIN_HEADERS)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["window"] == "7d" and body["step"] == "1h"
    assert len(calls) == 4
    assert {c["arguments"]["step"] for c in calls[2:]} == {"1h"}
    assert {c["arguments"]["query"] for c in calls[2:]} == {"global_gpu", "q-m"}

    calls.clear()
    r = tc.get("/admin/offpeak/history?window=1h", headers=ADMIN_HEADERS)
    assert r.status_code == 400
    assert "unknown window" in r.json()["detail"]
    assert calls == [], "an invalid window must be rejected before any Prometheus query"


def test_admin_offpeak_history_route_reports_unavailable_not_500(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)
    _fake_registry(monkeypatch, [])
    tc = _client(monkeypatch)
    r = tc.get("/admin/offpeak/history", headers=ADMIN_HEADERS)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["available"] is False
    assert body["error"] is not None and "not in the enabled registry" in body["error"]
    assert body["global"]["error"] == body["error"] and body["global"]["points"] == []


def test_admin_help_lists_offpeak_history(monkeypatch: pytest.MonkeyPatch) -> None:
    tc = _client(monkeypatch)
    r = tc.get("/admin/help", headers=ADMIN_HEADERS)
    assert r.status_code == 200, r.text
    endpoints = r.json()["endpoints"]
    assert "GET    /admin/offpeak" in endpoints
    assert "GET    /admin/offpeak/history" in endpoints
