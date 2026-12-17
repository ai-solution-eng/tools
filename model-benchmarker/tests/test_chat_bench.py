"""Tests for the chat-mode parity upgrade (MB-A..MB-D):

* MB-A — ITL/TPOT: GapHistogram bucket math on synthetic delta streams,
  max_stall, TPOT with usage-token precedence, burst-guard flagging;
* MB-B — mode stamping: filename ``_ol`` token, run-header MODE lines,
  round-trip through the results_to_html parser, mixed-mode compare
  refusal, header-driven parsing of legacy 12/16-column files;
* MB-C — open-loop arrivals: Poisson rate sanity over a seeded run,
  burstiness shapes, multiturn contradiction guard;
* MB-D — goodput: predicates over crafted per-request records
  (all-meet / some-fail / failed-not-counted), SLO header stamping,
  max goodput-satisfying load.

The fake model replays scripted deltas with real asyncio.sleep delays, so
the gap recorder sees a genuine event loop clock.
"""

from __future__ import annotations

import asyncio
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from model_benchmarker import benchmark_chat as bc  # noqa: E402
from model_benchmarker.benchmark_chat import (  # noqa: E402
    GapHistogram,
    ITLSummary,
    LevelRow,
    RequestResult,
    Task,
    _arrival_schedule,
    _interarrival_s,
    compute_goodput,
    format_table_markdown,
    max_goodput_level,
    parse_args,
    parse_goodput_spec,
    print_table,
    run_open_loop,
    stream_once,
)

_RESULTS_TO_HTML = SRC / "model_benchmarker" / "results_to_html.py"
sys.path.insert(0, str(_RESULTS_TO_HTML.parent))
import results_to_html as rh  # noqa: E402

# ---------------------------------------------------------------------------
# Fake OpenAI-compatible stream
# ---------------------------------------------------------------------------


class FakeDelta:
    def __init__(self, content=None, reasoning=None):
        self.content = content
        self.reasoning_content = reasoning
        self.reasoning = reasoning  # some servers use `reasoning` (model_extra)

    def model_dump(self):
        return {
            "role": "assistant",
            "content": self.content,
            "reasoning_content": self.reasoning_content,
        }


class _Choice:
    def __init__(self, delta):
        self.delta = delta


class _Usage:
    def __init__(self, n):
        self.completion_tokens = n


class _Chunk:
    def __init__(self, delta, usage=None):
        self.choices = [_Choice(delta)] if delta is not None else []
        self.usage = usage


class _FakeStream:
    """Replays (delay_s, delta|None, usage|None) events on the real loop."""

    def __init__(self, events):
        self._events = events

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for delay, delta, usage in self._events:
            if delay > 0:
                await asyncio.sleep(delay)
            yield _Chunk(delta, usage)


class _FakeCompletions:
    def __init__(self, stream):
        self._stream = stream

    async def create(self, **kwargs):
        return self._stream


class FakeModel:
    def __init__(self, events):
        self.model_name = "fake-model"
        self.api_key = "k"
        self.async_client = type("AC", (), {})()
        self.async_client.chat = type("C", (), {})()
        self.async_client.chat.completions = _FakeCompletions(_FakeStream(events))


def _deltas_at(*gaps_ms, usage_tokens=None, first_delay_ms=5.0):
    """Events: first delta after first_delay_ms, then the given gaps (ms)."""
    events = [(first_delay_ms / 1000.0, FakeDelta(content="t0"), None)]
    for g in gaps_ms:
        events.append((g / 1000.0, FakeDelta(content="tok"), None))
    if usage_tokens is not None:
        events.append((0.0, None, _Usage(usage_tokens)))
    return events


def _task(**kw) -> Task:
    defaults = {"name": "t", "prompt": "p", "max_tokens": 100, "temperature": 1.0}
    defaults.update(kw)
    return Task(**defaults)


# ---------------------------------------------------------------------------
# MB-A: GapHistogram math
# ---------------------------------------------------------------------------


class TestGapHistogram:
    def test_counts_and_edges(self):
        h = GapHistogram()
        h.record(0.005)  # 5 ms
        h.record(0.05)  # 50 ms
        h.record(0.5)  # 500 ms
        assert h.n == 3
        assert h.max_gap_ms == pytest.approx(500.0)
        assert h.total_ms == pytest.approx(555.0)
        assert sum(h.counts) == 3
        # log-spaced edges: 5ms and 500ms land in different buckets
        assert len(h.counts) == bc.ITL_BUCKETS

    def test_clipping_extremes(self):
        h = GapHistogram()
        h.record(0.00001)  # 0.01 ms < low edge
        h.record(120.0)  # 120 s > high edge
        assert h.n == 2
        assert h.counts[0] == 1 and h.counts[-1] == 1
        assert h.max_gap_ms == pytest.approx(120_000.0)

    def test_negative_gap_ignored(self):
        h = GapHistogram()
        h.record(-0.5)
        assert h.n == 0

    def test_merge(self):
        a = GapHistogram()
        a.record(0.01)
        a.record(0.02)
        b = GapHistogram()
        b.record(0.03)
        a.merge(b)
        assert a.n == 3
        assert a.max_gap_ms == pytest.approx(30.0)
        assert a.total_ms == pytest.approx(60.0)
        assert sum(a.counts) == 3

    def test_merge_rejects_different_edges(self):
        # Different bucket counts are refused (the module binds edges at
        # import, so a mismatched bucket count is the reachable mismatch).
        a = GapHistogram()
        b = GapHistogram()
        b.counts = [0] * (bc.ITL_BUCKETS + 8)
        with pytest.raises(ValueError):
            a.merge(b)

    def test_percentiles_bounded_by_edges(self):
        import random

        h = GapHistogram()
        rng = random.Random(42)
        for _ in range(2000):
            h.record(rng.uniform(0.002, 2.0))  # 2ms..2s
        pcts = h.percentiles()
        assert set(pcts) == {"P50", "P95", "P99", "P100"}
        for v in pcts.values():
            assert bc.ITL_EDGES_MS[0] <= v <= bc.ITL_EDGES_MS[-1]
        # ascending
        assert pcts["P50"] <= pcts["P95"] <= pcts["P99"] <= pcts["P100"]
        # P100 approximates the true max within log-bucket granularity
        assert 0.5 * h.max_gap_ms <= pcts["P100"] <= 2.0 * h.max_gap_ms
        # P50 within a factor 1.5 of the true median (1.001 s) — log-bucket
        # quantization at 96 buckets over 5.8 decades is ~7% per bucket
        assert abs(pcts["P50"] - 1001.0) / 1001.0 < 0.5

    def test_percentiles_empty(self):
        assert GapHistogram().percentiles() == {}

    def test_memory_is_fixed_buckets(self):
        # The 1.5M-floats math: a full mixed-task level must stay O(buckets).
        import random

        h = GapHistogram()
        rng = random.Random(7)
        for _ in range(64 * 24576):  # 1.57M gaps — a full worst-case level
            h.record(rng.uniform(0.005, 0.5))
        assert len(h.counts) == 96
        assert h.n == 64 * 24576


# ---------------------------------------------------------------------------
# MB-A: stream_once gap recording / TPOT / burst guard
# ---------------------------------------------------------------------------


class TestStreamOnceITL:
    def test_gaps_recorded_per_text_delta(self):
        res = asyncio.run(stream_once(FakeModel(_deltas_at(10, 10, 10, 10, usage_tokens=5)), _task()))
        assert res.success
        assert res.itl.hist.n == 4  # 5 deltas → 4 gaps
        assert res.itl.max_stall_ms == pytest.approx(10.0, abs=3.0)
        assert res.itl.tpot_ms == pytest.approx(10.0, abs=3.0)
        assert not res.burst_guarded

    def test_dual_field_delta_counts_once(self):
        # A delta carrying BOTH content and reasoning_content used to fall in
        # `elif reasoning:` — the gap recorder must not depend on branch order.
        events = [
            (0.005, FakeDelta(content="a", reasoning="r0"), None),
            (0.010, FakeDelta(content="b", reasoning="r1"), None),
            (0.010, FakeDelta(content="c"), None),
        ]
        res = asyncio.run(stream_once(FakeModel(events), _task()))
        assert res.itl.hist.n == 2  # 3 text-bearing deltas → 2 gaps
        assert res.itl.max_stall_ms == pytest.approx(10.0, abs=3.0)

    def test_gap_independent_of_branch_order(self):
        # reasoning-only stream: same gap math through the reasoning branch
        events = [
            (0.005, FakeDelta(reasoning="r0"), None),
            (0.010, FakeDelta(reasoning="r1"), None),
            (0.020, FakeDelta(reasoning="r2"), None),  # the stall
        ]
        res = asyncio.run(stream_once(FakeModel(events), _task()))
        assert res.itl.hist.n == 2
        assert res.itl.max_stall_ms == pytest.approx(20.0, abs=3.0)
        assert res.ttft_s == pytest.approx(0.005, abs=0.003)

    def test_tpot_usage_token_precedence(self):
        # usage says 11 tokens (5 deltas + extra), so TPOT uses 11, not 5.
        events = _deltas_at(10, 10, 10, 10, usage_tokens=11)
        res = asyncio.run(stream_once(FakeModel(events), _task()))
        assert res.tokens == 11
        # TPOT = (t_end − first_token)/(11−1); 4 gaps of ~10ms + stream end
        # ≈ 42ms → ~4.2ms per token
        assert 2.0 <= res.itl.tpot_ms <= 8.0
        # without usage, tokens = delta count → TPOT ≈ the 10ms gaps
        res2 = asyncio.run(stream_once(FakeModel(_deltas_at(10, 10, 10, 10)), _task()))
        assert res2.tokens == 5
        assert res2.itl.tpot_ms == pytest.approx(10.0, abs=3.0)

    def test_tpot_none_for_single_token(self):
        res = asyncio.run(stream_once(FakeModel(_deltas_at(usage_tokens=1)), _task()))
        assert res.itl.tpot_ms is None
        assert res.itl.hist.n == 0

    def test_burst_guard_flagged(self):
        # Whole response in one burst: gen_time < 0.05 × total → guard fires.
        events = [
            (0.200, FakeDelta(content="all-at-once"), None),  # TTFT only
            (0.0001, FakeDelta(content="x"), _Usage(2)),
        ]
        res = asyncio.run(stream_once(FakeModel(events), _task()))
        assert res.burst_guarded
        assert res.itl.tpot_approximate
        assert res.itl.hist.n == 1  # raw gaps still recorded

    def test_itl_raw_not_inheriting_fallback(self):
        # Under the burst guard, gen_time is rewritten to total_time — the
        # ITL histogram must stay raw (gaps unchanged), only TPOT flagged.
        events = [
            (0.200, FakeDelta(content="a"), None),
            (0.001, FakeDelta(content="b"), _Usage(2)),
        ]
        res = asyncio.run(stream_once(FakeModel(events), _task()))
        assert res.burst_guarded
        assert res.itl.max_stall_ms == pytest.approx(1.0, abs=2.0)
        assert res.itl.max_stall_ms < 200.0  # not the 200ms+total fallback

    def test_last_gap_and_failure_shape(self):
        res = asyncio.run(stream_once(FakeModel(_deltas_at(10, 10, 10, 10)), _task()))
        assert res.itl.last_gap_ms is not None

        # failed request: no ITL at all
        class BoomModel(FakeModel):
            async def _boom(self):
                pass

        events = [(0.005, None, None)]  # no delta → first_token None path
        res2 = asyncio.run(stream_once(FakeModel(events), _task()))
        assert res2.success  # still succeeds with fallback TTFT

    def test_debug_stream_extra_fields(self, capsys):
        class ExtraDelta(FakeDelta):
            def model_dump(self):
                return {"role": "assistant", "content": None, "reasoning_content": None}

        # text under a non-standard field: model_extra path records the gap too
        class _ExtraChunk(_Chunk):
            def __init__(self):
                d = FakeDelta()
                d.__pydantic_extra__ = {"reasoning": "x"}
                self.choices = [_Choice(d)]
                self.usage = None

        class _S:
            def __init__(self):
                self._i = 0

            def __aiter__(self):
                return self

            def __anext__(self):
                if self._i > 1:
                    raise StopAsyncIteration
                self._i += 1
                return _delayed(self._i)

        async def _delayed(i):
            await asyncio.sleep(0.01)
            return _ExtraChunk()

        class _M(FakeModel):
            def __init__(self):
                FakeModel.__init__(self, [])
                self.async_client.chat.completions = _FakeCompletions(_S())

        res = asyncio.run(stream_once(_M(), _task(), debug_stream=True))
        assert res.success
        assert res.itl.hist.n == 1  # both deltas were text-bearing


# ---------------------------------------------------------------------------
# MB-A: level aggregation + table emission
# ---------------------------------------------------------------------------


def _mk_result(**kw) -> RequestResult:
    defaults = {
        "success": True,
        "task": "t",
        "turn": 1,
        "ttft_s": 0.1,
        "tokens": 10,
        "tokens_per_s": 50.0,
        "burst_guarded": False,
    }
    defaults.update(kw)
    return RequestResult(**defaults)


class TestLevelAggregation:
    def test_row_fields(self):
        h1 = GapHistogram()
        for g in (0.01, 0.02, 0.03):
            h1.record(g)
        r1 = _mk_result(itl=ITLSummary(hist=h1, tpot_ms=15.0))
        r2 = _mk_result(itl=ITLSummary(hist=GapHistogram(), tpot_ms=None), turn=2, ttft_s=0.05)
        row = bc.build_level_rows(
            ctx=0,
            users=4,
            task_name="t",
            group=[r1, r2],
            group_fail=0,
            multiturn=True,
            slo=None,
        )[0]
        assert isinstance(row, LevelRow)
        assert row.max_stall_ms == pytest.approx(30.0)
        assert row.tpot["P50"] == pytest.approx(15.0)
        assert row.itl_mean_ms == pytest.approx(20.0)
        assert row.arrival == "closed"
        assert row.goodput is None

    def test_burst_fraction_and_tpot_exclusion(self):
        bursty = _mk_result(itl=ITLSummary(hist=GapHistogram(), tpot_ms=1.0, tpot_approximate=True), burst_guarded=True)
        normal = _mk_result(itl=ITLSummary(hist=GapHistogram(), tpot_ms=20.0))
        row = bc.build_level_rows(ctx=0, users=1, task_name="t", group=[bursty, normal], group_fail=0, multiturn=False)[
            0
        ]
        assert row.burst_guarded_frac == pytest.approx(0.5)
        assert row.tpot["P50"] == pytest.approx(20.0)  # burst-guarded excluded

    def test_markdown_round_trip_with_itl(self):
        row = LevelRow(
            ctx=0,
            users=2,
            task="coding",
            failed=0,
            ttft={"P50": 100.0, "P95": 110.0, "P99": 120.0, "P100": 130.0},
            tps={"P50": 33.0, "P95": 32.0, "P99": 31.0, "P100": 30.0},
            itl={"P50": 12.0, "P95": 13.0, "P99": 14.0, "P100": 15.0},
            tpot={"P50": 11.0, "P95": 11.5, "P99": 12.0, "P100": 12.5},
        )
        md = format_table_markdown([row])
        lines = md.splitlines()
        header = lines[0]
        # COMPACT format (one cell per metric group; fits GitHub width)
        assert "ITL P50/P95/P99/P100 (ms)" in header and "TPOT P50/P95/P99/P100 (ms)" in header
        cells = [c.strip() for c in lines[2].strip("|").split("|")]
        # 4 keys + TTFT + tokens/s + ITL + TPOT + prefill tok/s + cache hit %
        # (compact, single-turn)
        assert len(cells) == 10
        assert "cache hit %" in header
        assert cells[4] == "100.0 / 110.0 / 120.0 / 130.0"  # TTFT group
        assert cells[5] == "33.0 / 32.0 / 31.0 / 30.0"  # tokens/s group
        assert cells[6] == "12.0 / 13.0 / 14.0 / 15.0"  # ITL group (extended)
        assert cells[7] == "11.0 / 11.5 / 12.0 / 12.5"  # TPOT group
        assert cells[9] == "-"  # cache unmeasurable: no prompt tokens reported
        parsed = rh._parse_md_chat_row(lines[2], lines[0].strip("|").split("|"))
        assert parsed["ttft"] == [100.0, 110.0, 120.0, 130.0]
        assert parsed["tokens"] == [33.0, 32.0, 31.0, 30.0]
        assert parsed["itl"] == [12.0, 13.0, 14.0, 15.0]
        assert parsed["tpot"] == [11.0, 11.5, 12.0, 12.5]
        assert parsed["cache_hit_pct"] is None

    def test_markdown_round_trip_all_groups(self):
        row = LevelRow(
            ctx=32768,
            users=32,
            task="mixed",
            failed=2,
            ttft={"P50": 19000.0, "P95": 35000.0, "P99": 36000.0, "P100": 36500.0},
            ttft_post={"P50": 600.0, "P95": 900.0, "P99": 1000.0, "P100": 1100.0},
            tps={"P50": 91.5, "P95": 84.0, "P99": 82.5, "P100": 78.9},
            itl={"P50": 11.0, "P95": 25.0, "P99": 90.0, "P100": 1500.0},
            tpot={"P50": 10.9, "P95": 20.0, "P99": 55.0, "P100": 90.0},
            cached_tokens=7330,
            prompt_tokens_total=10000,
            cache_hit_rate=0.733,
        )
        md = format_table_markdown([row], multiturn=True)
        lines = md.splitlines()
        cells = [c.strip() for c in lines[2].strip("|").split("|")]
        # multiturn compact: 4 keys + TTFT + TTFT-post + tokens/s + ITL + TPOT
        # + prefill tok/s (MB-PREFILL) + cache hit % (MB-CACHE)
        assert len(cells) == 11
        assert cells[-1] == "73.3"  # cache hit rate, percent
        parsed = rh._parse_md_chat_row(lines[2], lines[0].strip("|").split("|"))
        assert parsed["ctx"] == 32768 and parsed["failed"] == 2
        assert parsed["ttft"][0] == 19000.0 and parsed["tokens"][0] == 91.5
        assert parsed["ttft_post"][0] == 600.0
        assert parsed["itl"][2] == 90.0 and parsed["tpot"][3] == 90.0
        assert parsed["cache_hit_pct"] == pytest.approx(73.3)

    def test_markdown_round_trip_multiturn(self):
        row = LevelRow(
            ctx=0,
            users=2,
            task="coding",
            failed=0,
            ttft={"P50": 1, "P95": 2, "P99": 3, "P100": 4},
            ttft_post={"P50": 0.5, "P95": 0.6, "P99": 0.7, "P100": 0.8},
            tps={"P50": 9, "P95": 8, "P99": 7, "P100": 6},
            itl={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
            tpot={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
        )
        md = format_table_markdown([row], multiturn=True)
        cells = [c.strip() for c in md.splitlines()[2].strip("|").split("|")]
        assert len(cells) == 11  # ...+ cache hit % column (MB-CACHE)
        parsed = rh._parse_md_chat_row(md.splitlines()[2], md.splitlines()[0].strip("|").split("|"))
        assert parsed["itl"] == [1.0, 1.0, 1.0, 1.0]
        assert parsed["tpot"] == [1.0, 1.0, 1.0, 1.0]
        assert parsed["cache_hit_pct"] is None

    def test_markdown_none_group_compact_dash(self):
        """A None group renders as ONE dash cell and parses back as None."""
        row = LevelRow(
            ctx=0,
            users=1,
            task="x",
            failed=0,
            ttft={"P50": 1.0, "P95": 2.0, "P99": 3.0, "P100": 4.0},
            ttft_post=None,
            tps={"P50": 9.0, "P95": 8.0, "P99": 7.0, "P100": 6.0},
        )
        md = format_table_markdown([row], multiturn=True, extended=False)
        cells = [c.strip() for c in md.splitlines()[2].strip("|").split("|")]
        assert len(cells) == 8  # 4 keys + ttft + ttft_post(dash) + tokens + cache(dash)
        assert cells[5] == "-"
        assert cells[7] == "-"  # cache column always present, dash when unmeasurable
        parsed = rh._parse_md_chat_row(md.splitlines()[2], md.splitlines()[0].strip("|").split("|"))
        assert parsed["ttft_post"] is None
        assert parsed["tokens"] == [9.0, 8.0, 7.0, 6.0]
        assert parsed["cache_hit_pct"] is None

    def test_print_table_dashes_for_none_groups(self, capsys):
        row = LevelRow(ctx=0, users=1, task="x", failed=0, ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1})
        print_table([row])
        out = capsys.readouterr().out
        assert row.itl is None
        assert out.count("-") >= 8  # two dash groups (tokens/s is set? no — None too)

    def test_quiet_documented_pairing(self):
        # The --quiet help must document that stdout backpressure distorts ITL.
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                parse_args(["--help"])
        except SystemExit:
            pass
        assert "ITL" in buf.getvalue()


# ---------------------------------------------------------------------------
# MB-CACHE: server-reported cached prompt tokens (cache hit rate)
# ---------------------------------------------------------------------------


class _UsageFull:
    """usage block carrying prompt_tokens and a prompt_tokens_details block."""

    def __init__(self, completion, prompt=None, details=None):
        self.completion_tokens = completion
        self.prompt_tokens = prompt
        self.prompt_tokens_details = details


class _DetailsObj:
    def __init__(self, cached_tokens):
        self.cached_tokens = cached_tokens


def _usage_events(details=None, prompt=1000):
    """A two-token stream ending in a full usage block."""
    return [
        (5.0 / 1000.0, FakeDelta(content="t0"), None),
        (10.0 / 1000.0, FakeDelta(content="t1"), None),
        (0.0, None, _UsageFull(2, prompt, details)),
    ]


class TestCacheHitRate:
    def test_details_absent_is_none_and_no_crash(self):
        # usage block without prompt_tokens_details (most engines) -> None,
        # no crash, prompt/completion still captured.
        res = asyncio.run(stream_once(FakeModel(_usage_events(details=None)), _task()))
        assert res.success
        assert res.prompt_tokens == 1000
        assert res.cached_tokens is None

    def test_details_object_and_dict_forms(self):
        obj = asyncio.run(stream_once(FakeModel(_usage_events(details=_DetailsObj(400))), _task()))
        assert obj.cached_tokens == 400
        dct = asyncio.run(stream_once(FakeModel(_usage_events(details={"cached_tokens": 250})), _task()))
        assert dct.cached_tokens == 250

    def test_details_none_or_garbage_is_none(self):
        garbage = asyncio.run(stream_once(FakeModel(_usage_events(details={"cached_tokens": "many"})), _task()))
        assert garbage.cached_tokens is None  # never crashes on a mangled field
        negative = asyncio.run(stream_once(FakeModel(_usage_events(details=_DetailsObj(-5))), _task()))
        assert negative.cached_tokens is None

    def test_level_row_cache_hit_rate(self):
        r1 = _mk_result(prompt_tokens=4000, cached_tokens=1600)
        r2 = _mk_result(prompt_tokens=4000, cached_tokens=2400)
        row = bc.build_level_rows(ctx=0, users=2, task_name="t", group=[r1, r2], group_fail=0, multiturn=False)[0]
        assert row.cached_tokens == 4000
        assert row.prompt_tokens_total == 8000
        assert row.cache_hit_rate == pytest.approx(0.5)

    def test_level_row_divide_by_zero_guarded(self):
        # No usage block at all: rate is unmeasurable (None), not a
        # ZeroDivisionError, and no cached count was measured either.
        row = bc.build_level_rows(ctx=0, users=1, task_name="t", group=[_mk_result()], group_fail=0, multiturn=False)[0]
        assert row.cached_tokens is None
        assert row.prompt_tokens_total == 0
        assert row.cache_hit_rate is None

    def test_unreported_cache_is_unmeasurable_not_zero(self):
        """The SGLang shape: usage carries prompt_tokens but the engine never
        populates prompt_tokens_details.cached_tokens.  Reporting that as 0.0%
        reads as "prefix caching is off" and sends the operator after a flag
        that is already correct — it is an absent measurement, not a miss."""
        r1 = _mk_result(prompt_tokens=4000)
        r2 = _mk_result(prompt_tokens=6000)
        row = bc.build_level_rows(ctx=0, users=2, task_name="t", group=[r1, r2], group_fail=0, multiturn=True)[0]
        assert row.cached_tokens is None
        assert row.prompt_tokens_total == 10000  # the prompt side WAS reported
        assert row.cache_hit_rate is None

    def test_measured_zero_stays_distinct_from_unreported(self):
        """A reported 0 is a finding; an absent field is not.  They must not
        collapse into the same number."""
        row = bc.build_level_rows(
            ctx=0,
            users=1,
            task_name="t",
            group=[_mk_result(prompt_tokens=4000, cached_tokens=0)],
            group_fail=0,
            multiturn=True,
        )[0]
        assert row.cached_tokens == 0
        assert row.cache_hit_rate == pytest.approx(0.0)

    def test_partial_reporting_uses_the_reporting_subset(self):
        """The denominator must not be diluted by requests that reported
        nothing, or a mostly-blind run understates a healthy cache."""
        reported = _mk_result(prompt_tokens=1000, cached_tokens=500)
        silent = _mk_result(prompt_tokens=9000)
        row = bc.build_level_rows(
            ctx=0, users=2, task_name="t", group=[reported, silent], group_fail=0, multiturn=False
        )[0]
        assert row.cached_tokens == 500
        assert row.prompt_tokens_total == 10000  # all-requests total is kept
        assert row.cache_hit_rate == pytest.approx(0.5)  # 500/1000, not 500/10000

    def test_markdown_renders_dash_for_unreported_cache(self):
        row = LevelRow(
            ctx=0,
            users=1,
            task="t",
            failed=0,
            ttft={"P50": 1.0, "P95": 1.0, "P99": 1.0, "P100": 1.0},
            tps={"P50": 9.0, "P95": 9.0, "P99": 9.0, "P100": 9.0},
            prompt_tokens_total=1000,
        )
        md = format_table_markdown([row])
        cells = [c.strip() for c in md.splitlines()[2].strip("|").split("|")]
        assert cells[-1] == "-"

    def test_markdown_carries_the_cache_column(self):
        row = LevelRow(
            ctx=0,
            users=1,
            task="t",
            failed=0,
            ttft={"P50": 1.0, "P95": 1.0, "P99": 1.0, "P100": 1.0},
            tps={"P50": 9.0, "P95": 9.0, "P99": 9.0, "P100": 9.0},
            cached_tokens=733,
            prompt_tokens_total=1000,
            cache_hit_rate=0.733,
        )
        md = format_table_markdown([row])
        header = md.splitlines()[0]
        assert "cache hit %" in header
        cells = [c.strip() for c in md.splitlines()[2].strip("|").split("|")]
        assert cells[-1] == "73.3"
        parsed = rh._parse_md_chat_row(md.splitlines()[2], header.strip("|").split("|"))
        assert parsed["cache_hit_pct"] == pytest.approx(73.3)

    def test_print_table_cache_column(self, capsys):
        row = LevelRow(
            ctx=0,
            users=1,
            task="t",
            failed=0,
            ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
            cache_hit_rate=0.25,
        )
        print_table([row])
        out = capsys.readouterr().out
        assert "cache%" in out
        assert "25.0%" in out

    def test_cache_note_zero_rate_only(self):
        # Measured zero (prompt reported, none cached) -> the config note.
        zero = LevelRow(
            ctx=0,
            users=1,
            task="t",
            failed=0,
            ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
            cached_tokens=0,  # MEASURED zero: the field was reported, nothing hit
            prompt_tokens_total=8000,
        )
        note = bc._cache_note([zero])
        assert "cache hit rate is exactly 0" in note
        assert "--enable-cache-report" in note
        # A run with actual cache hits -> no note.
        hit = LevelRow(
            ctx=0,
            users=1,
            task="t",
            failed=0,
            ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
            cached_tokens=100,
            prompt_tokens_total=8000,
            cache_hit_rate=0.0125,
        )
        assert bc._cache_note([hit]) == ""
        # Unmeasurable (no prompt tokens) -> no note either.
        blind = LevelRow(ctx=0, users=1, task="t", failed=0, ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1})
        assert bc._cache_note([blind]) == ""

    def test_cache_note_suppressed_when_reuse_is_impossible(self):
        """XV-DS-1: the default sweep nonces every prompt, so a zero rate is the
        design — claiming "the engine may not be reporting" sent operators after
        a flag that was already correct on every default run."""
        zero = LevelRow(
            ctx=0,
            users=1,
            task="t",
            failed=0,
            ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
            cached_tokens=0,
            prompt_tokens_total=8000,
        )
        note = bc._cache_note([zero], cache_possible=False)
        assert "by construction" in note
        assert "--no-nonce" in note
        # The misconfiguration wording must NOT appear in this mode.
        assert "--enable-cache-report" not in note

    def test_cache_note_unreported_is_not_a_zero(self):
        """Prompt tokens with no cached-token count earns the unmeasurable
        note and must NOT claim a measured zero."""
        row = LevelRow(
            ctx=0,
            users=1,
            task="t",
            failed=0,
            ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
            prompt_tokens_total=8000,
        )
        assert row.cached_tokens is None
        note = bc._cache_note([row])
        assert "unmeasurable" in note
        assert "exactly 0" not in note
        assert "--enable-cache-report" not in note

    def test_cache_note_unreported_is_silent_when_reuse_is_impossible(self):
        """A nonced run cannot reuse a prefix, so an absent measurement there
        is not worth a note either."""
        row = LevelRow(
            ctx=0,
            users=1,
            task="t",
            failed=0,
            ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
            prompt_tokens_total=8000,
        )
        assert bc._cache_note([row], cache_possible=False) == ""

    def test_cache_reuse_possible_reads_the_sweep_flags(self):
        assert bc._cache_reuse_possible(SimpleNamespace(no_nonce=True, multiturn=False)) is True
        assert bc._cache_reuse_possible(SimpleNamespace(no_nonce=False, multiturn=True)) is True
        assert bc._cache_reuse_possible(SimpleNamespace(no_nonce=False, multiturn=False)) is False
        # Missing attributes must not explode a run.
        assert bc._cache_reuse_possible(SimpleNamespace()) is False

    def test_resume_seed_rows_restore_cache_rate(self):
        md = (
            "| ctx | users | task | failed | TTFT P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 | cache hit % |\n"
            "|:---|:---|:---|:---|---:|---:|---:|\n"
            "| 0 | 1 | t | 0 | 100.0 / 110.0 / 120.0 / 130.0 | 33.0 / 32.0 / 31.0 / 30.0 | 25.0 |\n"
        )
        rows = bc._resume_seed_rows(md)
        assert len(rows) == 1
        assert rows[0].cache_hit_rate == pytest.approx(0.25)
        # a legacy artifact without the column stays unmeasurable
        md_legacy = md.replace(" | cache hit % |", " |").replace("| 25.0 |", "|")
        rows_legacy = bc._resume_seed_rows(md_legacy)
        assert rows_legacy[0].cache_hit_rate is None


# ---------------------------------------------------------------------------
# MB-B: mode stamping + parser round trip
# ---------------------------------------------------------------------------


class TestModeStamping:
    def test_parse_setup_ol_token(self):
        meta = rh.parse_setup("H200x4_ol")
        assert meta["arrival"] == "open"
        assert meta["gpu"] == "NVIDIA H200 (PCIe)" and meta["gpu_count"] == 4
        # closed-loop stays the default for unmarked files
        assert rh.parse_setup("H200x4")["arrival"] == "closed"
        assert rh.parse_setup("OLD_H200x4")["arrival"] == "closed"
        # combined grammar still works
        meta = rh.parse_setup("H200_sglang_dflash2_hicachex3_replicasx3_ol")
        assert meta["arrival"] == "open" and meta["engine"] == "SGLang"

    def test_parse_setup_nvlink_topology(self):
        # 4x H200 on a G2 medium: two NVLink pairs, not an 8-way box
        meta = rh.parse_setup("H200x4_NVLink2_hicachex6")
        assert meta["gpu"] == "NVIDIA H200 (PCIe)" and meta["gpu_count"] == 4
        assert meta["nvlink"] == 2 and meta["hicache"] == 6
        assert meta["hints"] == []  # consumed as topology, not left unknown
        # the other spellings in the committed tree
        assert rh.parse_setup("H200x8_8waynvlink_hicache_1TB")["nvlink"] == 8
        assert rh.parse_setup("H200x4_nvlinkx2")["nvlink"] == 2
        # unmarked files make no topology claim
        assert rh.parse_setup("H200x4")["nvlink"] is None

    def test_header_mode_lines_closed(self, capsys):
        args = parse_args(["--url", "http://x", "--number_users", "1"])
        # Extract the MODE: arrival line from a main()-style header build.
        # parse_args is shared; the header assembly lives in main(), so build
        # it the same way through a dry-run: check the flag default instead.
        assert args.arrival_mode == "closed"

    def test_run_header_open_mode_line(self, tmp_path, capsys):
        # Build the header exactly as main() does, via the module's own code
        # path: emulate by calling write_results_file with an open-loop header
        # and asserting the stamped lines land in the artifact.
        row = LevelRow(ctx=0, users=1, task="t", failed=0, ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1})
        header = (
            "Model: FakeModel name='fake' tasks=[t(1)] request_rate=5.0 req/s level_duration=2.0s context_lengths=[0]\n"
            "MODE: arrival=open — requests issued on a schedule at 5.0 req/s (burstiness inf), levels are 2.0s arrival windows; TTFT includes server-side queueing by design. NOT comparable to closed-loop runs."
        )
        out = tmp_path / "H200x4_ol.md"
        bc.write_results_file(str(out), [row], run_header=header, summary_head="", summary_note="", status="complete")
        text = out.read_text()
        assert "MODE: arrival=open" in text

    def test_parse_chat_table_full_arrival(self):
        text = (
            "# H200x4_ol\n\n"
            "- Model: X\n"
            "- MODE: arrival=open — requests issued on a schedule at 5 req/s (burstiness inf), levels are 2.0s arrival windows.\n"
            "- MODE: arrival=closed\n\n"
            "| ctx | users | task | failed | TTFT P50 (ms) | TTFT P95 (ms) | TTFT P99 (ms) | TTFT P100 (ms) | tokens/s P50 | tokens/s P95 | tokens/s P99 | tokens/s P100 |\n"
            "|:---|:---|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|\n"
            "| 0 | 1 | t | 0 | 1.0 | 1.0 | 1.0 | 1.0 | 2.0 | 2.0 | 2.0 | 2.0 |\n"
        )
        _mode, rows, arrival = rh.parse_chat_table_full(text)
        assert arrival == "open"
        assert len(rows) == 1
        # and a closed-loop file without the stamp reads back closed
        text2 = text.replace("MODE: arrival=open", "MODE: prewarm")
        _m, _r, arrival2 = rh.parse_chat_table_full(text2)
        assert arrival2 == "closed"

    def test_format_then_parse_round_trip(self):
        rows = [
            LevelRow(
                ctx=32768,
                users=32,
                task="mixed",
                failed=2,
                ttft={"P50": 19000.0, "P95": 35000.0, "P99": 36000.0, "P100": 36500.0},
                tps={"P50": 91.5, "P95": 84.0, "P99": 82.5, "P100": 78.9},
                itl={"P50": 11.0, "P95": 25.0, "P99": 90.0, "P100": 1500.0},
                tpot={"P50": 10.9, "P95": 20.0, "P99": 55.0, "P100": 90.0},
            )
        ]
        md = format_table_markdown(rows)
        lines = md.splitlines()
        parsed = rh._parse_md_chat_row(lines[2], lines[0].strip("|").split("|"))
        assert parsed["ctx"] == 32768 and parsed["failed"] == 2
        assert parsed["ttft"][0] == 19000.0
        assert parsed["itl"][2] == 90.0 and parsed["tpot"][3] == 90.0

    def test_legacy_files_still_parse(self):
        results_dir = SRC.parent.parent / "results"
        legacy = sorted(results_dir.glob("*/*.md"))
        if not legacy:
            pytest.skip("committed results tree not present")
        for f in legacy:
            text = f.read_text()
            _mode, rows = rh.parse_chat_table(text)
            for row in rows:
                assert set(row) >= {"ctx", "users", "task", "failed", "ttft", "tokens"}
                assert row["itl"] is None and row["tpot"] is None  # legacy: no ITL groups

    def test_legacy_fixed_width_rows(self):
        ln = "     0      1    coding      0 |       930.6       930.6       930.6       930.6 |       331.1       318.0       317.6       317.5"
        row = rh._parse_fixed_chat_row(ln)
        assert row["ttft"][0] == 930.6 and row["tokens"][3] == 317.5
        assert row["itl"] is None

    def test_mixed_mode_compare_refusal_in_template(self):
        template = (_RESULTS_TO_HTML.parent / "_html_template.py").read_text()
        assert "Mixed arrival modes selected" in template
        # the refusal keys off the arrival stamp, not the filename
        assert "s.meta&&s.meta.arrival" in template


# ---------------------------------------------------------------------------
# MB-C: open-loop arrivals
# ---------------------------------------------------------------------------


class TestOpenLoop:
    def test_expovariate_mean_rate(self):
        rng = __import__("random").Random(1234)
        gaps = [_interarrival_s(rng, 50.0, math.inf) for _ in range(20000)]
        mean = sum(gaps) / len(gaps)
        assert mean == pytest.approx(1 / 50.0, rel=0.05)

    def test_gamma_burstiness_shapes(self):
        import random

        rng = random.Random(99)
        # cv of gamma(k=b, theta=1/(b·R)) is 1/b
        for b in (0.5, 2.0, 4.0):
            gaps = [_interarrival_s(rng, 100.0, b) for _ in range(50000)]
            mean = sum(gaps) / len(gaps)
            var = sum((g - mean) ** 2 for g in gaps) / len(gaps)
            cv = (var**0.5) / mean
            assert mean == pytest.approx(1 / 100.0, rel=0.05)
            assert cv == pytest.approx(1 / b, rel=0.2)

    def test_invalid_burstiness(self):
        with pytest.raises(ValueError):
            _interarrival_s(__import__("random").Random(1), 10.0, 0.0)
        with pytest.raises(ValueError):
            _interarrival_s(__import__("random").Random(1), 0.0, math.inf)

    def test_arrival_schedule_window_and_cap(self):
        rng = __import__("random").Random(5)
        offsets = _arrival_schedule(rng, 20.0, math.inf, 1.0)
        assert all(0 <= t <= 1.0 for t in offsets)
        assert len(offsets) == pytest.approx(20, rel=0.5)  # ~rate×window
        # cap honored
        offsets_capped = _arrival_schedule(__import__("random").Random(5), 1000.0, math.inf, 5.0, max_requests=50)
        assert len(offsets_capped) == 50
        # deterministic under the same seed
        a = _arrival_schedule(__import__("random").Random(5), 20.0, 2.0, 1.0)
        b = _arrival_schedule(__import__("random").Random(5), 20.0, 2.0, 1.0)
        assert a == b

    def test_seeded_run_achieves_mean_rate(self):
        # A seeded Poisson run at 40 req/s over a 1s window issues ~40
        # requests; the achieved rate (incl. drain) is reported and positive.
        class OneTokModel:
            def __init__(self):
                self.model_name = "fake"
                self.api_key = "k"
                self.async_client = type("AC", (), {})()
                self.async_client.chat = type("C", (), {})()
                self.async_client.chat.completions = _OneTokCompletions()

        class _OneTokCompletions:
            async def create(self, **kwargs):
                return _FakeStream([(0.001, FakeDelta(content="x"), _Usage(1))])

        async def go():
            return await run_open_loop(
                OneTokModel(),
                [_task()],
                rate=40.0,
                window_s=1.0,
                quiet=True,
                seed=7,
                pool_max=128,
            )

        results, achieved, duration = asyncio.run(go())
        assert len(results) == pytest.approx(40, rel=0.4)
        assert achieved > 0
        assert all(r.success for r in results)
        # the level runs until every issued request completes; the last
        # arrival is inside the window, so duration is window − ~last gap
        assert duration >= 0.5

    def test_run_open_loop_returns_rate_and_duration(self):
        class OneTokModel:
            def __init__(self):
                self.model_name = "fake"
                self.api_key = "k"
                self.async_client = type("AC", (), {})()
                self.async_client.chat = type("C", (), {})()
                self.async_client.chat.completions = _OneTokCompletions()

        class _OneTokCompletions:
            async def create(self, **kwargs):
                return _FakeStream([(0.001, FakeDelta(content="x"), _Usage(1))])

        async def go():
            return await run_open_loop(
                OneTokModel(), [_task(max_tokens=1)], rate=25.0, window_s=0.5, quiet=True, seed=3
            )

        results, achieved, duration = asyncio.run(go())
        assert len(results) > 0
        assert achieved > 0 and duration > 0.4
        assert all(r.turn == 1 for r in results)

    def test_multiturn_open_loop_guard(self):
        # The contradiction guard must reject multiturn + open before any traffic.
        args = parse_args(["--url", "http://x", "--arrival_mode", "open", "--request_rate", "5", "--multiturn"])
        with pytest.raises(SystemExit, match="closed-loop only"):
            bc.validate_args(args)

    def test_request_rate_requires_open(self):
        args = parse_args(["--url", "http://x", "--request_rate", "5"])
        with pytest.raises(SystemExit, match="only with --arrival_mode open"):
            bc.validate_args(args)
        args = parse_args(["--url", "http://x", "--burstiness", "2"])
        with pytest.raises(SystemExit, match="only with --arrival_mode open"):
            bc.validate_args(args)
        args = parse_args(["--url", "http://x", "--arrival_mode", "open"])
        with pytest.raises(SystemExit, match="requires a positive --request_rate"):
            bc.validate_args(args)
        args = parse_args(
            ["--url", "http://x", "--arrival_mode", "open", "--request_rate", "5", "--level_duration", "0"]
        )
        with pytest.raises(SystemExit, match="level_duration"):
            bc.validate_args(args)

    def test_closed_mode_still_validates(self):
        args = parse_args(["--url", "http://x", "--multiturn", "--requests_per_user", "2"])
        bc.validate_args(args)  # no raise

    def test_poisson_alias_for_open(self):
        args = parse_args(["--url", "http://x", "--arrival_mode", "poisson", "--request_rate", "5", "--multiturn"])
        with pytest.raises(SystemExit, match="closed-loop only"):
            bc.validate_args(args)  # normalizes to open, then the multiturn guard fires
        assert args.arrival_mode == "open"

    def test_inflight_cap_surfaced(self, capsys):
        class OneTokModel:
            def __init__(self):
                self.model_name = "fake"
                self.api_key = "k"
                self.async_client = type("AC", (), {})()
                self.async_client.chat = type("C", (), {})()
                self.async_client.chat.completions = _OneTokCompletions()

        class _OneTokCompletions:
            async def create(self, **kwargs):
                return _FakeStream([(0.001, FakeDelta(content="x"), _Usage(1))])

        asyncio.run(
            run_open_loop(
                OneTokModel(), [_task(max_tokens=1)], rate=50.0, window_s=0.2, quiet=False, seed=1, pool_max=128
            )
        )
        out = capsys.readouterr().out
        assert "in-flight cap" in out
        assert "min(rate×timeout, pool 128)" in out


def parse_args_validation(**kw):
    """(kept for the helpers below) Minimal validation stub."""
    if kw.get("request_rate"):
        raise SystemExit("--request_rate applies only with --arrival_mode open.")
    if kw.get("arrival_open_no_rate"):
        raise SystemExit("--arrival_mode open requires a positive --request_rate (req/s).")
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# MB-D: goodput
# ---------------------------------------------------------------------------


def _slo(spec: str):
    return parse_goodput_spec(spec)


def _req(ttft_ms: float, tpot_ms: float | None, *, success=True, burst=False, gaps=None) -> RequestResult:
    h = GapHistogram()
    for g in gaps or ():
        h.record(g / 1000.0)
    return RequestResult(
        success=success,
        task="t",
        ttft_s=ttft_ms / 1000.0,
        tokens=10,
        itl=ITLSummary(hist=h, tpot_ms=tpot_ms, tpot_approximate=burst),
        burst_guarded=burst,
    )


class TestGoodput:
    def test_spec_parsing(self):
        assert _slo("ttft<=2000,tpot<=50") == [("ttft", "<=", 2000.0), ("tpot", "<=", 50.0)]
        assert _slo("ITL<=99.9") == [("itl_p99", "<=", 99.9)]
        assert _slo("max_stall<=500") == [("max_stall", "<=", 500.0)]
        with pytest.raises(SystemExit):
            _slo("ttft<2000")  # strict < not accepted
        with pytest.raises(SystemExit):
            _slo("latency<=2000")  # unknown metric
        with pytest.raises(SystemExit):
            _slo("")

    def test_all_meet(self):
        results = [_req(500, 20), _req(900, 40)]
        joint, each = compute_goodput(results, _slo("ttft<=2000,tpot<=50"))
        assert joint == 1.0
        assert each == {"ttft": 1.0, "tpot": 1.0}

    def test_some_fail(self):
        results = [_req(500, 20), _req(5000, 20), _req(500, 90)]
        joint, each = compute_goodput(results, _slo("ttft<=2000,tpot<=50"))
        # r1 misses ttft, r2 misses tpot → only r0 has goodput
        assert joint == pytest.approx(1 / 3)
        assert each["ttft"] == pytest.approx(2 / 3)
        assert each["tpot"] == pytest.approx(2 / 3)

    def test_failed_requests_not_goodput(self):
        ok = [_req(500, 20) for _ in range(3)]
        failed = [_req(0, None, success=False) for _ in range(7)]
        joint, _ = compute_goodput(ok + failed, _slo("ttft<=2000"))
        # 3 successes all meet; the 7 failures are NOT misses (vLLM convention)
        assert joint == 1.0
        # and they ARE countable separately via the row's failed column
        row = bc.build_level_rows(ctx=0, users=1, task_name="t", group=ok, group_fail=len(failed), multiturn=False)[0]
        assert row.failed == 7 and row.n_requests == 3

    def test_burst_guarded_tpot_excluded_ttft_counted(self):
        ok = [_req(500, 1.0, burst=True), _req(500, 20.0)]
        joint, each = compute_goodput(ok, _slo("ttft<=2000,tpot<=50"))
        # burst request: excluded from the tpot predicate (not a miss), still
        # counted for ttft
        assert each["ttft"] == 1.0
        assert each["tpot"] == 1.0  # only the one judged request
        assert joint == 1.0
        # TPOT-only SLO with ALL burst-guarded → joint None (nobody judged)
        joint2, each2 = compute_goodput([_req(500, 1.0, burst=True)], _slo("tpot<=50"))
        assert joint2 is None and each2 == {}

    def test_itl_p99_predicate(self):
        # request A: gaps 10ms x9 → P99 ≈ 10ms; request B: one 500ms stall
        a = _req(100, None, gaps=[10] * 9)
        b = _req(100, None, gaps=[10] * 9 + [500])
        joint, each = compute_goodput([a, b], _slo("itl<=99.9"))
        assert each["itl_p99"] == pytest.approx(0.5)
        assert joint == pytest.approx(0.5)

    def test_max_goodput_level(self):
        def row(ctx, users, gp):
            return LevelRow(
                ctx=ctx,
                users=users,
                task="t",
                failed=0,
                ttft={},
                goodput=gp,
                goodput_each={"ttft": gp},
            )

        rows = [row(0, 1, 1.0), row(0, 4, 0.95), row(0, 32, 0.5), row(32768, 1, 0.99)]
        best = max_goodput_level(rows, 0.9)
        assert best is not None and (best.ctx, best.users) == (32768, 1)
        assert max_goodput_level([row(0, 1, 0.5)], 0.9) is None

    def test_goodput_printed_and_stamped(self, tmp_path, capsys):
        # Artifact header stamps the SLO thresholds (mandatory) — write a file
        # via main()-equivalent plumbing and check the GOODPUT SLOs line.
        header = "Model: FakeModel\nGOODPUT SLOs: ttft<=2000ms, tpot<=50ms — goodput = fraction of successful requests meeting ALL SLOs; failed requests are not goodput (counted separately); burst-guarded requests (approximate TPOT) are excluded from TPOT predicates, counted for TTFT."
        out = tmp_path / "H200.md"
        row = LevelRow(
            ctx=0,
            users=1,
            task="t",
            failed=0,
            ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
            goodput=1.0,
            goodput_each={"ttft": 1.0, "tpot": 1.0},
            n_requests=1,
        )
        bc.write_results_file(
            str(out),
            [row],
            run_header=header,
            summary_head="",
            summary_note="",
            status="complete — all 1 requested tests completed",
        )
        text = out.read_text()
        assert "GOODPUT SLOs: ttft<=2000ms, tpot<=50ms" in text
        # thresholds are mandatory: the goodput fraction never appears without them
        assert "goodput = fraction of successful requests meeting ALL SLOs" in text
        bc.print_goodput_table([row])
        out2 = capsys.readouterr().out
        assert "100%" in out2 and "ttft=100%" in out2

    def test_goodput_cell_variants(self):
        r = LevelRow(ctx=0, users=1, task="t", failed=0, ttft={})
        assert bc.goodput_cell(r) == "-"
        r.goodput = 0.5
        assert bc.goodput_cell(r) == "50%"
        r.goodput_each = {"ttft": 1.0, "tpot": 0.5}
        assert "100/50" in bc.goodput_cell(r)


# ---------------------------------------------------------------------------
# End-to-end: artifact write → parse → report
# ---------------------------------------------------------------------------


class TestEndToEndArtifact:
    def _write_open_loop_artifact(self, tmp_path: Path) -> Path:
        rows = [
            LevelRow(
                ctx=0,
                users=1,
                task="coding",
                failed=0,
                ttft={"P50": 100.0, "P95": 110.0, "P99": 120.0, "P100": 130.0},
                tps={"P50": 33.0, "P95": 32.0, "P99": 31.0, "P100": 30.0},
                itl={"P50": 12.0, "P95": 13.0, "P99": 14.0, "P100": 15.0},
                tpot={"P50": 11.0, "P95": 11.5, "P99": 12.0, "P100": 12.5},
                goodput=1.0,
                goodput_each={"ttft": 1.0, "tpot": 1.0},
                n_requests=1,
                arrival="open",
                request_rate=5.0,
                achieved_rate=4.8,
            ),
        ]
        header = (
            "Model: FakeModel name='qwen' usage=True tasks=[coding(max_tokens=100)] "
            "request_rate=5.0 req/s level_duration=2.0s context_lengths=[0]\n"
            "MODE: arrival=open — requests issued on a schedule at 5.0 req/s (burstiness inf), "
            "levels are 2.0s arrival windows; TTFT includes server-side queueing by design. "
            "NOT comparable to closed-loop runs.\n"
            "GOODPUT SLOs: ttft<=2000ms, tpot<=50ms — goodput = fraction of successful requests "
            "meeting ALL SLOs; failed requests are not goodput (counted separately); "
            "burst-guarded requests (approximate TPOT) are excluded from TPOT predicates, "
            "counted for TTFT.\n"
            "tokens/s = completion_tokens / time-from-first-token-to-stream-end (TTFT excluded); "
            "ITL/TPOT (ms) come from per-request gap histograms."
        )
        out = tmp_path / "results" / "qwen_38_27b" / "H200x4_ol.md"
        out.parent.mkdir(parents=True)
        bc.write_results_file(
            str(out),
            rows,
            run_header=header,
            summary_head="x:",
            summary_note="y",
            status="complete — all 1 requested tests completed",
        )
        return tmp_path

    def test_open_loop_artifact_round_trip(self, tmp_path):
        root = self._write_open_loop_artifact(tmp_path)
        text = (root / "results" / "qwen_38_27b" / "H200x4_ol.md").read_text()
        _mode, rows, arrival = rh.parse_chat_table_full(text)
        assert arrival == "open"
        assert rows[0]["itl"] == [12.0, 13.0, 14.0, 15.0]
        assert rows[0]["tpot"] == [11.0, 11.5, 12.0, 12.5]
        # filename grammar: _ol token → arrival=open
        assert rh.parse_setup("H200x4_ol")["arrival"] == "open"

    def test_report_stamps_and_refusal_data(self, tmp_path):
        root = self._write_open_loop_artifact(tmp_path)
        closed = root / "results" / "qwen_38_27b" / "H200x4.md"
        closed.write_text(
            "# H200x4\n\n- MODE: arrival=closed\n\n"
            "| ctx | users | task | failed | TTFT P50 (ms) | TTFT P95 (ms) | TTFT P99 (ms) | TTFT P100 (ms) "
            "| tokens/s P50 | tokens/s P95 | tokens/s P99 | tokens/s P100 |\n"
            "|:---|:---|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|\n"
            "| 0 | 1 | coding | 0 | 100.0 | 110.0 | 120.0 | 130.0 | 33.0 | 32.0 | 31.0 | 30.0 |\n"
        )
        out = root / "report.html"
        rc = rh.main(["--results", str(root / "results"), "--output", str(out), "--catalog", ""])
        assert rc == 0
        html = out.read_text()
        assert "Mixed arrival modes selected" in html  # refusal wired
        assert "open-loop" in html
        import json
        import re

        m = re.search(r"const DATA = (\{.*?\});\n", html, re.DOTALL)
        data = json.loads(m.group(1).replace("<\\/", "</"))
        stamps = {(s["file"], s["meta"]["arrival"]) for mdl in data["models"] for s in mdl["setups"]}
        assert ("H200x4.md", "closed") in stamps and ("H200x4_ol.md", "open") in stamps


class TestResume:
    """MB-E resume: the atoms in --output decide what is already done;
    guardrails refuse model/url/run-shape mismatches; --resume-force overrides.

    A file's "Status: complete" is NOT one of those guardrails: it describes the
    roster of the run that wrote it, so a bigger roster (the 128-concurrency
    case) must resume the new tests instead of refusing.
    """

    PARTIAL_MD = (
        "# partial sweep\n\n"
        "- Model: FakeModel name='deepseek-v41-flash'\n"
        "- MODE: arrival=closed\n"
        "Status: in progress — 1/2 levels completed (last updated 2026-10-02 12:00:00)\n\n"
        "| ctx | users | task | failed | TTFT P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 |\n"
        "|:---|:---|:---|:---|---:|---:|\n"
        "| 0 | 1 | coding | 0 | 100.0 / 110.0 / 120.0 / 130.0 | 300.0 / 290.0 / 280.0 / 270.0 |\n"
        "| 0 | 4 | coding | 2 | 200.0 / 210.0 / 220.0 / 230.0 | 40.0 / 39.0 / 38.0 / 37.0 |\n"
    )

    # the same header, but the table carries BOTH tasks for users 1,4 — i.e.
    # the file really does cover every test the default _args() asks for,
    # while claiming completeness. Only THIS shape may be refused.
    FULL_MD = (
        "# full sweep\n\n"
        "- Model: FakeModel name='deepseek-v41-flash'\n"
        "- MODE: arrival=closed\n"
        "Status: complete — all 4 requested tests completed (last updated 2026-10-02 12:00:00)\n\n"
        "| ctx | users | task | failed | TTFT P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 |\n"
        "|:---|:---|:---|:---|---:|---:|\n"
        "| 0 | 1 | coding | 0 | 100.0 / 110.0 / 120.0 / 130.0 | 300.0 / 290.0 / 280.0 / 270.0 |\n"
        "| 0 | 1 | creative | 0 | 101.0 / 111.0 / 121.0 / 131.0 | 301.0 / 291.0 / 281.0 / 271.0 |\n"
        "| 0 | 4 | coding | 2 | 200.0 / 210.0 / 220.0 / 230.0 | 40.0 / 39.0 / 38.0 / 37.0 |\n"
        "| 0 | 4 | creative | 0 | 201.0 / 211.0 / 221.0 / 231.0 | 41.0 / 40.0 / 39.0 / 38.0 |\n"
    )

    def _args(self, tmp_path, **kw):
        out = tmp_path / "sweep.md"
        out.write_text(self.PARTIAL_MD, encoding="utf-8")
        argv = [
            "--url",
            "http://m:8000",
            "--number_users",
            kw.get("users", "1,4"),
            "--requests_per_user",
            "5",
            "--tasks",
            kw.get("tasks", "coding,creative"),
            "--context_length",
            "0",
            "--output",
            str(out),
            "--resume",
        ]
        if kw.get("model"):
            argv += ["--model", kw["model"]]
        if kw.get("force"):
            argv += ["--resume-force"]
        return bc.parse_args(argv), out

    def test_skip_map_and_seeded_rows(self, tmp_path):
        args, out = self._args(tmp_path)
        state = bc._resume_check(args)
        assert state == {(0, 1): {"coding"}, (0, 4): {"coding"}}
        # the union seeding: existing measurements rebuild as LevelRows
        seeded = bc._resume_seed_rows(out.read_text(encoding="utf-8"))
        assert [(r.ctx, r.users, r.task) for r in seeded] == [(0, 1, "coding"), (0, 4, "coding")]
        assert seeded[0].ttft["P50"] == 100.0 and seeded[1].failed == 2

    def test_expected_tests_are_the_atom_set(self, tmp_path):
        """The completeness unit is the (ctx, users, task) ATOM, so adding a
        128-user level to a completed 64-max roster is new tests, not "the same
        run" — the exact shape the operator hit on the deepseek 128 test."""
        args, _out = self._args(tmp_path, users="1,64,128")
        expected = bc._expected_tests(args)
        assert expected == [
            (0, 1, "coding"),
            (0, 1, "creative"),
            (0, 64, "coding"),
            (0, 64, "creative"),
            (0, 128, "coding"),
            (0, 128, "creative"),
        ]
        present = {(0, 1, "coding"), (0, 1, "creative"), (0, 64, "coding"), (0, 64, "creative")}
        status = bc._completion_status(expected, present)
        assert status.startswith("incomplete — 4/6 requested tests completed")
        assert "ctx=0 users=128 coding, creative" in status
        assert not status.startswith("complete")
        assert bc._completion_status(expected, set(expected)) == "complete — all 6 requested tests completed"

    def test_complete_file_missing_a_requested_test_is_resumed(self, tmp_path, capsys):
        """REGRESSION (the 128-concurrency sweep): a file marked "Status:
        complete" whose roster predates the requested level must be RESUMED for
        the missing atoms. Before the fix the gate exited with "is marked
        complete — nothing to resume", i.e. a 1,4,32,64 sweep could never grow
        a 128 level."""
        args, out = self._args(tmp_path)
        out.write_text(
            self.PARTIAL_MD.replace("in progress — 1/2 levels completed", "complete — all 2 requested tests completed"),
            encoding="utf-8",
        )
        state = bc._resume_check(args)  # must NOT raise
        assert state == {(0, 1): {"coding"}, (0, 4): {"coding"}}
        printed = capsys.readouterr().out
        assert "says 'Status: complete'" in printed
        assert "missing 2 of the 4 tests" in printed
        assert "ctx=0 users=1 creative" in printed

    def test_complete_file_covering_every_requested_test_refused(self, tmp_path):
        """Full coverage is the ONLY case where a complete file is a no-op:
        every (ctx, users, task) this run would take is already in the file, so
        an in-place rewrite could only re-emit rows that were just re-read."""
        args, out = self._args(tmp_path)
        out.write_text(self.FULL_MD, encoding="utf-8")
        with pytest.raises(SystemExit, match="already holds all 4 tests"):
            bc._resume_check(args)

    def test_full_coverage_into_a_new_output_still_copies(self, tmp_path, capsys):
        """--resume-from into a DIFFERENT --output (the webapp's shape) keeps
        the union-copy path: there is nothing to measure, but the new artifact
        is still written from the source rows."""
        src = tmp_path / "prior.md"
        src.write_text(self.FULL_MD, encoding="utf-8")
        args, _out = self._args(tmp_path)
        args.resume_from = str(src)
        args.output = str(tmp_path / "new.md")
        state = bc._resume_check(args, str(src))  # no raise
        assert state == {(0, 1): {"coding", "creative"}, (0, 4): {"coding", "creative"}}
        assert "nothing to resume" in capsys.readouterr().out

    def test_force_overrides_the_full_coverage_refusal(self, tmp_path):
        args, out = self._args(tmp_path, force=True)
        out.write_text(self.FULL_MD, encoding="utf-8")
        # --resume-force skips the coverage gate entirely: re-run everything
        assert bc._resume_check(args) == {(0, 1): {"coding", "creative"}, (0, 4): {"coding", "creative"}}

    def test_empty_file_refused(self, tmp_path):
        args, out = self._args(tmp_path)
        out.write_text("# nothing\n\n(no levels completed yet)\n", encoding="utf-8")
        with pytest.raises(SystemExit, match="no completed test rows"):
            bc._resume_check(args)

    def test_model_mismatch_refused(self, tmp_path):
        args, _out = self._args(tmp_path, model="qwen3.8-27b")
        with pytest.raises(SystemExit, match="model mismatch"):
            bc._resume_check(args)

    def test_url_mismatch_refused(self, tmp_path):
        args, out = self._args(tmp_path)
        out.write_text(self.PARTIAL_MD.replace("Status:", "- URL: http://other:9999\nStatus:"), encoding="utf-8")
        with pytest.raises(SystemExit, match="target mismatch"):
            bc._resume_check(args)

    def test_fingerprint_mismatch_refused(self, tmp_path):
        args, out = self._args(
            tmp_path, users="1,4,8"
        )  # different sweep than rpu? no—users not in fingerprint; change rpu instead
        # fingerprint covers requests_per_user: rewrite the file's stamped fingerprint
        text = out.read_text(encoding="utf-8")
        fp = bc._resume_config_fingerprint(
            bc.parse_args(
                [
                    "--url",
                    "http://m:8000",
                    "--number_users",
                    "1",
                    "--requests_per_user",
                    "9",
                    "--tasks",
                    "coding,creative",
                ]
            )
        )
        out.write_text(text.replace("Status:", f"- Resume fingerprint: {fp}\nStatus:"), encoding="utf-8")
        with pytest.raises(SystemExit, match="run-shape mismatch"):
            bc._resume_check(args)

    def test_fingerprint_covers_load_and_sampling(self, tmp_path):
        base = ["--url", "http://m:8000", "--number_users", "1", "--tasks", "coding"]
        a = bc.parse_args(base + ["--requests_per_user", "5"])
        b = bc.parse_args(base + ["--requests_per_user", "9"])
        assert bc._resume_config_fingerprint(a) != bc._resume_config_fingerprint(b)
        c = bc.parse_args(base + ["--requests_per_user", "5", "--temperature", "0.2"])
        assert bc._resume_config_fingerprint(a) != bc._resume_config_fingerprint(c)
        d = bc.parse_args(base + ["--requests_per_user", "5", "--arrival_mode", "open", "--request_rate", "3.0"])
        assert bc._resume_config_fingerprint(d) != bc._resume_config_fingerprint(a)
        # request-semantics flags are part of the shape (MB-E review finding:
        # multiturn/no_nonce/separate_tasks change what the numbers MEAN)
        e = bc.parse_args(base + ["--requests_per_user", "5", "--multiturn"])
        assert bc._resume_config_fingerprint(e) != bc._resume_config_fingerprint(a)
        f = bc.parse_args(base + ["--requests_per_user", "5", "--no-nonce"])
        assert bc._resume_config_fingerprint(f) != bc._resume_config_fingerprint(a)
        g = bc.parse_args(base + ["--requests_per_user", "5", "--separate_tasks"])
        assert bc._resume_config_fingerprint(g) != bc._resume_config_fingerprint(a)

    def test_resume_stamp_lands_in_artifact(self, tmp_path):
        """A resumed run's rewrite carries URL + fingerprint bullets, so the
        NEXT resume re-validates against them."""
        args, out = self._args(tmp_path)
        header = (
            "Model: FakeModel name='deepseek-v41-flash'\n"
            f"URL: {args.url}\n"
            f"Resume fingerprint: {bc._resume_config_fingerprint(args)}\n"
        )
        row = LevelRow(
            ctx=0,
            users=8,
            task="creative",
            failed=0,
            ttft={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
            tps={"P50": 1, "P95": 1, "P99": 1, "P100": 1},
        )
        bc.write_results_file(
            str(out),
            [row],
            run_header=header,
            summary_head="",
            summary_note="",
            status="in progress — 1/2 levels completed",
        )
        # now a resume against the REWRITTEN file validates cleanly — the
        # bullets survived the rewrite, so the chain keeps its guardrails
        state = bc._resume_check(args)
        assert (0, 8) in state and state[(0, 8)] == {"creative"}
        # (the UNION of old+new levels is the resume run's own doing: main()
        # seeds rows from the file before the sweep — covered by the e2e test)


class TestSweepCompleteness:
    """End-to-end: the artifact Status line is derived from the atoms the sweep
    actually measured.

    Regression for the 128-concurrency run: users 1,4,32,64 measured fine, the
    128 level timed out on every request, and the file was still stamped
    "Status: complete — all N levels completed" because the status was assigned
    BEFORE the sweep and a level that appends no rows still counted as
    completed. A later resume then refused with "is marked complete — nothing to
    resume", so the missing 128 numbers could never be filled in.
    """

    @staticmethod
    def _engine(*, fail_at: int = 0):
        """Stand-in for run_concurrency: every requested task succeeds at a
        level unless the level concurrency is >= fail_at, where every request
        fails (the saturated-server shape)."""
        calls: list[tuple[int, tuple[str, ...]]] = []

        async def run(
            model,
            tasks,
            n_users,
            requests_per_user,
            context_length=0,
            extra_body=None,
            debug_stream=False,
            multiturn=False,
            no_nonce=False,
            quiet=False,
        ):
            calls.append((n_users, tuple(t.name for t in tasks)))
            if fail_at and n_users >= fail_at:
                return [_mk_result(success=False, task=t.name, error="Request timed out.") for t in tasks]
            return [_mk_result(success=True, task=t.name) for t in tasks for _ in range(2)]

        return run, calls

    def _run(self, monkeypatch, argv, *, fail_at=0):
        real_parse = bc.parse_args
        monkeypatch.setattr(bc, "parse_args", lambda: real_parse(argv))
        monkeypatch.setattr(bc, "build_model", lambda args: SimpleNamespace(model_name="fake", model_usage="local"))
        engine, calls = self._engine(fail_at=fail_at)
        monkeypatch.setattr(bc, "run_concurrency", engine)
        asyncio.run(bc.main())
        return calls

    SWEEP = (
        "--url",
        "http://m:8000",
        "--number_users",
        "1,4,128",
        "--context_length",
        "0",
        "--requests_per_user",
        "5",
        "--tasks",
        "coding,creative",
        "--separate_tasks",
    )

    def test_failed_level_cannot_be_reported_complete(self, tmp_path, monkeypatch, capsys):
        """A level whose requests ALL fail appends no rows, so the artifact must
        say so — and name the tests that are missing."""
        out = tmp_path / "sweep.md"
        calls = self._run(monkeypatch, [*self.SWEEP, "--output", str(out), "--quiet"], fail_at=128)
        # the 128 level was attempted (once per task, --separate_tasks) and
        # produced nothing; the 1 and 4 levels produced rows.
        assert [n for n, _tasks in calls] == [1, 1, 4, 4, 128, 128]
        text = out.read_text(encoding="utf-8")
        assert "Status: incomplete — 4/6 requested tests completed" in text
        assert "ctx=0 users=128 coding, creative" in text
        assert "Status: complete" not in text  # the bug: this used to be written
        assert len(bc._resume_atoms(text)) == 4
        printed = capsys.readouterr().out
        assert "produced NO measurements" in printed
        assert "WARNING: incomplete — 4/6 requested tests completed" in printed

    def test_resume_measures_only_the_missing_level_and_completes(self, tmp_path, monkeypatch):
        """The operator's next move: resume the incomplete file with the 128
        level in the roster. Only the missing level is measured, the source's
        rows ride along, and the union artifact is honestly complete."""
        src = tmp_path / "prior.md"
        prior_args = bc.parse_args([*self.SWEEP, "--output", str(src)])
        header = (
            "Model: FakeModel name='deepseek-v4.1-flash'\n"
            "MODE: arrival=closed\n"
            f"URL: {prior_args.url}\n"
            f"Resume fingerprint: {bc._resume_config_fingerprint(prior_args)}\n"
        )
        rows = [
            LevelRow(
                ctx=0,
                users=u,
                task=t,
                failed=0,
                ttft={"P50": 1000.0, "P95": 1100.0, "P99": 1200.0, "P100": 1300.0},
                tps={"P50": 40.0, "P95": 39.0, "P99": 38.0, "P100": 37.0},
            )
            for u in (1, 4)
            for t in ("coding", "creative")
        ]
        bc.write_results_file(
            str(src),
            rows,
            run_header=header,
            summary_head="",
            summary_note="",
            status="complete — all 4 requested tests completed",
        )
        out = tmp_path / "sweep.md"
        calls = self._run(monkeypatch, [*self.SWEEP, "--output", str(out), "--resume-from", str(src), "--quiet"])
        # only the 128 atoms were measured (one pass per task)
        assert [n for n, _tasks in calls] == [128, 128]
        text = out.read_text(encoding="utf-8")
        assert "Status: complete — all 6 requested tests completed" in text
        assert len(bc._resume_atoms(text)) == 6


class TestResumeFromWebappPath:
    """Adversarial-review BUG 1 regression: the webapp emits ONLY
    --resume-from (never --resume). The main() gate must accept both forms —
    before the fix, --resume-from argv silently re-ran everything with
    guardrails dead."""

    PARTIAL_MD = (
        "# partial sweep\n\n"
        "- Model: FakeModel name='deepseek-v41-flash'\n"
        "- URL: http://m:8000\n"
        "- Resume fingerprint: arrival=closed|rpu=2|tasks=coding,creative|multiturn=False|no_nonce=False|separate_tasks=False\n"
        "Status: in progress — 1/2 levels completed\n\n"
        "| ctx | users | task | failed | TTFT P50/P95/P99/P100 (ms) | tokens/s P50/P95/P99/P100 |\n"
        "|:---|:---|:---|:---|---:|---:|\n"
        "| 0 | 1 | coding | 0 | 100.0 / 110.0 / 120.0 / 130.0 | 300.0 / 290.0 / 280.0 / 270.0 |\n"
    )

    def _src(self, tmp_path):
        src = tmp_path / "prior.md"
        src.write_text(self.PARTIAL_MD, encoding="utf-8")
        return src

    def test_resume_from_alone_gates_and_seeds(self, tmp_path):
        """The exact argv the webapp's build_chat_argv emits: --resume-from
        WITHOUT --resume. The gate must fire, guardrails must run, union
        seeding must happen."""
        src = self._src(tmp_path)
        out = tmp_path / "new.md"
        args = bc.parse_args(
            [
                "--url",
                "http://m:8000",
                "--number_users",
                "1,2",
                "--requests_per_user",
                "2",
                "--tasks",
                "coding,creative",
                "--output",
                str(out),
                "--resume-from",
                str(src),
            ]
        )
        args.extra_body = {}
        # the main()-gate predicate, exactly as main() computes it now:
        resume_active = bool((args.resume or args.resume_from) and not args.resume_force)
        assert resume_active and (args.output or args.resume_from)
        state = bc._resume_check(args, args.resume_from)
        assert state == {(0, 1): {"coding"}}
        seeded = bc._resume_seed_rows(src.read_text(encoding="utf-8"))
        assert [(r.ctx, r.users, r.task) for r in seeded] == [(0, 1, "coding")]

    def test_resume_from_guardrails_enforced(self, tmp_path):
        """With the gate fixed, a --resume-from run with a WRONG fingerprint
        must be REFUSED (this was the silent data-corruption path)."""
        src = self._src(tmp_path)
        args = bc.parse_args(
            [
                "--url",
                "http://m:8000",
                "--number_users",
                "1",
                "--requests_per_user",
                "9",  # rpu mismatch
                "--tasks",
                "coding,creative",
                "--output",
                str(tmp_path / "n.md"),
                "--resume-from",
                str(src),
            ]
        )
        with pytest.raises(SystemExit, match="run-shape mismatch"):
            bc._resume_check(args, str(src))

    def test_force_disables_the_gate(self, tmp_path):
        src = self._src(tmp_path)
        args = bc.parse_args(
            [
                "--url",
                "http://m:8000",
                "--number_users",
                "1",
                "--requests_per_user",
                "2",
                "--tasks",
                "coding,creative",
                "--output",
                str(tmp_path / "n.md"),
                "--resume-from",
                str(src),
                "--resume-force",
            ]
        )
        assert not bool((args.resume or args.resume_from) and not args.resume_force)


# ---------------------------------------------------------------------------
# --remote must be in effect before the constructor's auto-discovery
# ---------------------------------------------------------------------------


def test_build_model_applies_remote_before_auto_discovery(monkeypatch):
    """A local-mode first discovery against a TLS-untrusted ingress fails and
    negative-caches the URL; model.remote() afterwards cannot rescue it for
    non-.serving URLs (same base URL). The constructor must get the usage."""
    import argparse
    import types

    seen: dict = {}

    class FakeChat:
        def __init__(self, url_remote="", api_key="", model_usage="local"):
            seen["model_usage"] = model_usage
            self.url_remote = url_remote
            self.api_key = api_key
            self.model_usage = model_usage
            self.model_name = ""

        def remote(self):
            self.model_usage = "remote"

        def _discover_model_name(self):
            seen["discovered_with"] = self.model_usage
            return "fake-model"

    fake_mod = types.ModuleType("model_benchmarker.utils.pcai_model_classes")
    fake_mod.ChatModel = FakeChat  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "model_benchmarker.utils.pcai_model_classes", fake_mod)

    args = argparse.Namespace(
        model_class_name=None,
        url="https://gw.example.net",
        api_key="k",
        api_key_file=None,
        remote=True,
        model=None,
    )
    model = bc.build_model(args)
    assert seen["model_usage"] == "remote"  # construction, not a later remote()
    assert model.model_name == "fake-model"
