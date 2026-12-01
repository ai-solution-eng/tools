"""The operator report reads the JUDGE too: per-dimension counts, abstain share,
contamination, and the worst recent judged turns.

WHY THIS FILE EXISTS (2026-11-24, handoff residual "the judge is invisible in the
operator report"). scripts/agent_eval_report.py read `agent_eval_verdicts` and
`agent_trace_payloads` but not `judge_verdicts`, so once the judge sweep starts writing
rows an operator saw NOTHING from the second half of the quality layer. The report now
reads it (read-only: no model call, no re-scoring, no writes), and this file pins:

  1. the JUDGE READS are SELECTs against judge_verdicts, wired into the report;
  2. the section renders every dimension in core.judge vocabulary order (zeros
     included) plus an unknown dimension, exactly as the deterministic section does;
  3. the ABSTAIN SHARE is over verdict rows and the CONTAMINATED count is over judged
     turns - the two numbers calibration depends on (design §6: abstention is a
     calibration metric; a contaminated run is excluded from calibration);
  4. the worst-turns ranking excludes abstain rows (core.judge: every reader must
     branch on dimension == abstain BEFORE counting findings) and FLAGS contaminated
     turns instead of hiding them;
  5. a zero-row window renders its empty state without crashing and names the knobs.

The script is loaded by path, the repo pattern for scripts/ (tests/test_trace_payloads.py
section 11 owns the deterministic half of the same report). No database is touched: the
connection is a fixture-routing fake.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from pcai_llm.core import judge


def _load_script(name: str) -> Any:
    """Load scripts/<name>.py as a module by path (no sys.path edit, no package)."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _judge_row(
    request_id: str,
    dimension: str,
    severity: str,
    claim: str,
    *,
    contaminated: bool = False,
    minutes_ago: int = 0,
) -> dict[str, Any]:
    """One judge_verdicts row as _JUDGE_RECENT_SQL returns it."""
    return {
        "request_id": request_id,
        "dimension": dimension,
        "severity": severity,
        "claim": claim,
        "contaminated": contaminated,
        "judged_at": datetime(2026, 11, 23, 18, 0, 0, tzinfo=UTC) - timedelta(minutes=minutes_ago),
    }


def _counts_row(
    dimension: str, rows: int, turns: int, *, info: int = 0, warn: int = 0, critical: int = 0
) -> dict[str, Any]:
    """One judge_verdicts-per-dimension row as _JUDGE_COUNTS_SQL returns it."""
    return {"dimension": dimension, "rows": rows, "turns": turns, "info": info, "warn": warn, "critical": critical}


def _judge_total(rows: int, turns: int, contaminated: int = 0, newest: Any = None) -> dict[str, Any]:
    """The window totals as _JUDGE_TOTAL_SQL returns them."""
    return {"rows": rows, "turns": turns, "contaminated": contaminated, "newest": newest}


# ---------------------------------------------------------------------------
# 1. the judge reads: SELECT-only, against judge_verdicts, wired into _run
# ---------------------------------------------------------------------------


def test_judge_reads_are_select_only_and_read_the_judge_table() -> None:
    """The report never writes and never scores: every JUDGE statement is a SELECT
    against judge_verdicts (the same rule the deterministic statements follow)."""
    module = _load_script("agent_eval_report")
    statements = [value for name, value in vars(module).items() if name.startswith("_JUDGE_") and name.endswith("_SQL")]
    assert len(statements) == 3, "counts, window totals, and the bounded recent-rows read"
    for sql in statements:
        head = " ".join(sql.split()).upper()
        assert head.startswith("SELECT"), head
        assert "JUDGE_VERDICTS" in head, "a judge read must read the judge table"
        for forbidden in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "DROP", "ALTER", "CREATE"):
            assert re.search(rf"\b{forbidden}\b", head) is None, f"{forbidden} in a read-only report: {head}"


# ---------------------------------------------------------------------------
# 2. per-dimension counts, abstain share, contamination
# ---------------------------------------------------------------------------


def test_judge_counts_list_every_dimension_in_vocabulary_order() -> None:
    """All five values are listed (zeros included) in core.judge vocabulary order, so
    "the judge never scored trajectory" is visible instead of an absent row."""
    module = _load_script("agent_eval_report")
    rows = [
        _counts_row("task_completion", 3, 2, info=1, warn=2),
        _counts_row("abstain", 2, 2, info=2),
    ]
    out = module.format_judge_counts(rows, _judge_total(5, 4), days=7)
    positions = [out.index(dimension) for dimension in judge.DIMENSION_VOCABULARY]
    assert positions == sorted(positions), "the report order is core.judge.DIMENSION_VOCABULARY"
    assert "trajectory" in out and "0 row(s)" in out
    assert "4 turn(s) judged" in out


def test_judge_counts_show_the_abstain_share_and_contaminated_turns() -> None:
    """The two calibration numbers: abstain share over VERDICT ROWS (an abstention is a
    row, and the share is what says the judge is willing to admit ignorance), and
    contaminated turns over JUDGED TURNS (what calibration must exclude)."""
    module = _load_script("agent_eval_report")
    rows = [
        _counts_row("task_completion", 6, 5, info=2, warn=3, critical=1),
        _counts_row("abstain", 2, 2, info=2),
    ]
    newest = datetime(2026, 11, 23, 18, 0, 0, tzinfo=UTC)
    out = module.format_judge_counts(rows, _judge_total(8, 10, contaminated=3, newest=newest), days=7)
    assert "25.0%" in out, "2 abstain rows of 8 verdict rows"
    assert "(2 of 8 verdict row(s))" in out
    assert "30.0%" in out, "3 contaminated turns of 10 judged turns"
    assert "(3 of 10 judged turn(s); excluded from calibration)" in out
    assert "2026-11-23 18:00:00+00:00" in out, "the newest-verdict timestamp is the freshness read"


def test_judge_counts_severity_split_excludes_abstain() -> None:
    """An abstention is pinned to severity info by core.judge so no severity-counting
    reader can mistake it for a warning - so the split must exclude abstain rows."""
    module = _load_script("agent_eval_report")
    rows = [
        _counts_row("task_completion", 4, 4, info=1, warn=2, critical=1),
        _counts_row("abstain", 2, 2, info=2),
    ]
    out = module.format_judge_counts(rows, _judge_total(6, 6), days=7)
    severity_line = next(line for line in out.splitlines() if line.strip().startswith("severity"))
    assert "critical 1" in severity_line and "warn 2" in severity_line
    assert "info 1" in severity_line, "the abstain rows own two info rows and must not be counted here"
    assert "abstain excluded" in severity_line


def test_judge_counts_flag_an_unknown_dimension() -> None:
    """The vocabulary is closed by the DDL; a row outside it (legacy, hand-written) is
    shown as UNKNOWN rather than silently folded into a known dimension."""
    module = _load_script("agent_eval_report")
    out = module.format_judge_counts([_counts_row("vibes", 1, 1, info=1)], _judge_total(1, 1), days=7)
    assert "vibes" in out and "NOT in the dimension vocabulary" in out


def test_judge_counts_empty_window_names_the_knobs() -> None:
    """An empty judge section is an ANSWER: the judge is OFF by default and the section
    says which knobs must be on, instead of printing nothing an operator can misread."""
    module = _load_script("agent_eval_report")
    out = module.format_judge_counts([], _judge_total(0, 0), days=7)
    assert "no judge verdict rows in the window" in out
    assert "judge_enabled" in out and "judge_daily_usd" in out
    # A NULL totals row (pre-boot/empty) must not crash either.
    assert "no judge verdict rows in the window" in module.format_judge_counts([], None, days=7)


# ---------------------------------------------------------------------------
# 3. the worst recent JUDGED turns
# ---------------------------------------------------------------------------


def test_judge_ranking_excludes_abstain_rows() -> None:
    """core.judge: every reader must branch on dimension == abstain BEFORE counting
    findings. An abstention is not a finding, so it can never rank a turn as "worst"."""
    module = _load_script("agent_eval_report")
    rows = [
        _judge_row("req-abstain", "abstain", "info", "insufficient_evidence: no payloads captured"),
        _judge_row("req-info", "task_completion", "info", "the answer matches the ask"),
        _judge_row("req-bad", "trajectory", "critical", "gave up after one tool error"),
    ]
    turns = module.rank_judge_turns(rows, 10)
    assert [turn.request_id for turn in turns] == ["req-bad", "req-info"]
    assert turns[0].severity == 2, "critical ranks highest (info 0, warn 1, critical 2)"
    assert turns[0].findings == (("trajectory", "critical", "gave up after one tool error"),)


def test_judge_ranking_is_severity_then_weight_then_recency() -> None:
    """Same two-key shape as the deterministic ranking: one CRITICAL finding outranks a
    turn carrying several warnings, then the sum, then recency."""
    module = _load_script("agent_eval_report")
    rows = [
        _judge_row("req-many", "tool_use", "warn", "one warning", minutes_ago=1),
        _judge_row("req-many", "trajectory", "warn", "another warning", minutes_ago=1),
        _judge_row("req-critical", "task_completion", "critical", "answered the wrong question", minutes_ago=30),
        _judge_row("req-old", "multi_turn", "warn", "lost the thread", minutes_ago=90),
    ]
    turns = module.rank_judge_turns(rows, 10)
    assert [turn.request_id for turn in turns] == ["req-critical", "req-many", "req-old"]
    assert turns[1].weight == 2 and len(turns[1].findings) == 2
    assert turns[2].weight == 1, "a single warning still ranks below the heavier turn"


def test_judge_ranking_is_total_and_deterministic() -> None:
    """Equal severity, weight and timestamp still order by request_id, so a re-run
    prints the same report (and a test can assert on it)."""
    module = _load_script("agent_eval_report")
    rows = [
        _judge_row("req-b", "tool_use", "warn", "same finding"),
        _judge_row("req-a", "tool_use", "warn", "same finding"),
    ]
    assert [turn.request_id for turn in module.rank_judge_turns(rows, 10)] == ["req-a", "req-b"]
    assert len(module.rank_judge_turns(rows, 1)) == 1, "--limit caps the ranking"


def test_judge_ranking_carries_the_contaminated_flag() -> None:
    """Contamination is per TURN (core.judge stamps it on every row of a run whose
    payloads tripped the injection scan). The ranking must carry it so the report can
    flag the turn - calibration excludes it, and hiding it would hide the reason."""
    module = _load_script("agent_eval_report")
    rows = [
        _judge_row("req-bad", "task_completion", "critical", "steered verdict", contaminated=True),
        _judge_row("req-bad", "trajectory", "warn", "second claim", contaminated=True),
        _judge_row("req-ok", "task_completion", "info", "fine"),
    ]
    turns = module.rank_judge_turns(rows, 10)
    assert turns[0].request_id == "req-bad" and turns[0].contaminated is True
    assert turns[1].contaminated is False
    out = module.format_judge_turns(turns, days=7, scanned=3, judged_turns=2)
    assert "CONTAMINATED (excluded from calibration)" in out
    assert out.count("CONTAMINATED") == 1, "only the contaminated turn is flagged"


def test_judge_turns_empty_states_are_distinct() -> None:
    """ "Nothing judged" and "judged but all abstained" are different answers; the report
    says which one it is rather than printing an empty section."""
    module = _load_script("agent_eval_report")
    nothing = module.format_judge_turns([], days=7, scanned=0, judged_turns=0)
    assert "no judge verdict rows in the window" in nothing
    all_abstain = module.format_judge_turns([], days=7, scanned=5, judged_turns=5)
    assert "every judged turn abstained" in all_abstain and "5 turn(s) judged" in all_abstain


# ---------------------------------------------------------------------------
# 4. end to end: one connection, every section, zero-row window included
# ---------------------------------------------------------------------------


class _FakeReportConn:
    """Every read the report issues, routed by statement text.

    Seven statements: deterministic counts/total/recent, judge counts/total/recent,
    payload health. Routing on the statement text keeps the fake honest - a read the
    script stops issuing (or starts issuing without a fixture) shows up here.
    """

    def __init__(
        self,
        *,
        counts: Any = (),
        total: Any = None,
        recent: Any = (),
        judge_counts: Any = (),
        judge_total: Any = None,
        judge_recent: Any = (),
        payload: Any = None,
    ) -> None:
        self.counts = list(counts)
        self.total = total
        self.recent = list(recent)
        self.judge_counts = list(judge_counts)
        self.judge_total = judge_total
        self.judge_recent = list(judge_recent)
        self.payload = payload
        self.statements: list[str] = []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.closed = False

    async def fetch(self, sql: str, *params: Any) -> list[Any]:
        self.statements.append(sql)
        self.calls.append((sql, params))
        if "FROM judge_verdicts" in sql:
            return self.judge_counts if "GROUP BY dimension" in sql else self.judge_recent
        if "GROUP BY verdict" in sql:
            return self.counts
        return self.recent

    async def fetchrow(self, sql: str, *params: Any) -> Any:
        self.statements.append(sql)
        if "FROM judge_verdicts" in sql:
            return self.judge_total
        if "FROM agent_trace_payloads" in sql:
            return self.payload
        return self.total

    async def close(self) -> None:
        self.closed = True


def _install_conn(monkeypatch: pytest.MonkeyPatch, module: Any, conn: Any) -> None:
    """Point the script's _open() at a fake connection (no database is touched)."""

    async def _open() -> Any:
        return conn

    monkeypatch.setattr(module, "_open", _open)


def test_report_renders_the_judge_section_end_to_end(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """All five sections print from ONE connection: the deterministic half, the judge's
    counts and worst turns, and payload health; the connection closes."""
    module = _load_script("agent_eval_report")
    conn = _FakeReportConn(
        counts=[{"verdict": "tool_error", "rows": 2, "turns": 2}],
        total={"turns": 5},
        recent=[_judge_row("req-det", "tool_error", "info", "unused")],
        judge_counts=[
            _counts_row("task_completion", 3, 2, info=1, warn=2),
            _counts_row("abstain", 1, 1, info=1),
        ],
        judge_total=_judge_total(4, 3, contaminated=1, newest=datetime(2026, 11, 23, 18, 0, 0, tzinfo=UTC)),
        judge_recent=[_judge_row("req-judged", "trajectory", "critical", "gave up early", contaminated=True)],
        payload={"rows": 0},
    )
    _install_conn(monkeypatch, module, conn)
    assert module.main(["--days", "3", "--limit", "2"]) == 0
    out = capsys.readouterr().out
    assert "agent quality layer report -- window: last 3 day(s)" in out
    assert "judge verdicts, last 3 day(s)" in out
    assert "task_completion" in out and "abstain" in out
    assert "25.0%" in out, "1 abstain row of 4 verdict rows"
    assert "33.3%" in out, "1 contaminated turn of 3 judged turns"
    assert "worst recent judge verdicts" in out
    assert "req-judged" in out and "gave up early" in out
    assert "CONTAMINATED (excluded from calibration)" in out
    assert "agent_trace_payloads" in out
    assert "judge_enabled=" in out
    assert conn.closed is True
    assert len(conn.statements) == 7, "four deterministic reads, three judge reads, one payload read"
    assert all(" ".join(sql.split()).upper().startswith("SELECT") for sql in conn.statements)
    # The severity split is BOUND from core.judge.SEVERITIES (whose order is pinned by
    # tests/test_judge.py), never re-spelled in the SQL text: a reordered or renamed
    # vocabulary must move the parameters, not silently label the wrong column.
    counts_call = next(params for sql, params in conn.calls if "GROUP BY dimension" in sql)
    assert counts_call[1:] == judge.SEVERITIES, "days first, then the severity vocabulary in order"


def test_report_with_zero_judge_rows_does_not_crash(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The judge is OFF by default, so the ordinary first run has ZERO judge rows. That
    must be a normal report with an explainable empty judge section - not a crash and
    not a silent omission."""
    module = _load_script("agent_eval_report")
    conn = _FakeReportConn(
        counts=[],
        total={"turns": 0},
        recent=[],
        judge_counts=[],
        judge_total=None,
        judge_recent=[],
        payload=None,
    )
    _install_conn(monkeypatch, module, conn)
    assert module.main([]) == 0
    out = capsys.readouterr().out
    assert "no judge verdict rows in the window" in out
    assert "no judge verdict rows in the window - nothing to rank" in out
    assert "trace_payload_sampling" in out
    assert conn.closed is True
