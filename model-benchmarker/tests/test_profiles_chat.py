"""Chat-profile integration: CLI resolution, tool gaps, E2E, QA gate, artifacts."""

from __future__ import annotations

import asyncio
import sys

import pytest

from model_benchmarker import atomize as A
from model_benchmarker import benchmark_chat as bc
from model_benchmarker import results_to_html as rh
from model_benchmarker import workload_profiles as wp


class _Delta:
    def __init__(self, content="x"):
        self.content = content
        self.reasoning_content = None

    def model_dump(self):
        return {"role": "assistant", "content": self.content}


class _Choice:
    def __init__(self, delta=None):
        self.delta = delta
        self.finish_reason = "length"


class _Usage:
    def __init__(self, n):
        self.completion_tokens = n
        self.prompt_tokens = 100


class _Chunk:
    def __init__(self, delta=None, usage=None):
        self.choices = [_Choice(delta)] if delta is not None else []
        self.usage = usage


class _Stream:
    def __init__(self, n_tokens=8, delay=0.001):
        self.n_tokens = n_tokens
        self.delay = delay

    async def __aiter__(self):
        for _ in range(self.n_tokens):
            await asyncio.sleep(self.delay)
            yield _Chunk(_Delta())
        yield _Chunk(None, _Usage(self.n_tokens))


class _Completions:
    def __init__(self, model):
        self.model = model

    async def create(self, **kwargs):
        self.model.calls.append(kwargs)
        return _Stream()


class FakeModel:
    def __init__(self):
        self.model_name = "fake"
        self.model_usage = "local"
        self.api_key = "k"
        self.calls = []
        self.async_client = type("A", (), {})()
        self.async_client.chat = type("C", (), {})()
        self.async_client.chat.completions = _Completions(self)


def _argv(*extra):
    return [
        "--url",
        "http://m:8000",
        "--number_users",
        "2",
        "--requests_per_user",
        "2",
        "--isl",
        "128",
        "--osl",
        "8",
        "--shared_prefix_tokens",
        "100",
        "--chars_per_token",
        "5.4",
        "--quiet",
        *extra,
    ]


def test_profile_cli_resolution_and_overrides():
    a = bc.parse_args(["--url", "http://x", "--profile", "agentic", "--number_users", "2"])
    p = a.resolved_profile
    assert p.name == "agentic" and p.isl_tokens == 32768 and p.turns == 10
    assert a.requests_per_user == 10 and a.multiturn is True and a.no_nonce is True
    assert bc._parse_sweep_levels(a) == ([32768], [2])
    # smoke-scale override keeps the shared/fresh ratio; explicit --cache off clears it
    b = bc.parse_args(["--url", "http://x", "--profile", "agentic", "--isl", "8192", "--osl", "256"])
    assert b.resolved_profile.shared_prefix_tokens == 7680
    c = bc.parse_args(["--url", "http://x", "--profile", "agentic", "--isl", "8192", "--cache", "off"])
    assert c.resolved_profile.shared_prefix_tokens == 0 and c.resolved_profile.cache == "off"
    d = bc.parse_args(["--url", "http://x", "--profile", "coding"])
    assert d.resolved_profile.isl_tokens == 512 and d.resolved_profile.osl_tokens == 2048
    assert d.multiturn is False and d.no_nonce is False


def test_profile_only_flags_require_profile():
    for flag in (["--isl", "10"], ["--cache", "on"], ["--tool_gap_median_ms", "10"], ["--slo-gate"]):
        with pytest.raises(SystemExit):
            bc.parse_args(["--url", "http://x", *flag])
    with pytest.raises(SystemExit):
        bc.parse_args(["--url", "http://x", "--profile", "agentic", "--max_tokens", "9"])


def test_profile_is_closed_loop_only():
    a = bc.parse_args(["--url", "http://x", "--profile", "agentic", "--arrival_mode", "open", "--request_rate", "1"])
    with pytest.raises(SystemExit, match="closed-loop"):
        bc.validate_args(a)


def test_list_profiles_exits_cleanly(capsys):
    with pytest.raises(SystemExit) as exc:
        bc.parse_args(["--list-profiles"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "agentic" in out and "32768" in out and "e2e_p95<=5000ms" in out


def test_run_concurrency_profile_gap_e2e_and_shared_prefix():
    p = wp.resolve_profile(
        "agentic",
        isl=128,
        osl=8,
        turns=2,
        shared_prefix_tokens=100,
        gap_median_ms=20,
        gap_sigma=0,
        gap_min_ms=0,
        cache="on",
    )
    model = FakeModel()
    task = bc.Task("agentic", "", 8, 1.0)
    res = asyncio.run(bc.run_concurrency(model, [task], 2, 2, 128, None, False, quiet=True, profile=p, seed=11))
    assert [r.turn for r in res] == [1, 2, 1, 2]
    assert all(r.success and r.total_time_s > 0 and r.tokens == 8 for r in res)
    # shared prefix identical across users and turns; fresh suffix differs
    msgs = [c["messages"][0]["content"] for c in model.calls]
    shared = 100 * 5.4
    assert all(len(m) == round(128 * 5.4) for m in msgs)
    assert len({m[: int(shared)] for m in msgs}) == 1
    assert len({m[int(shared) :] for m in msgs}) == 4
    # after_response gap: one 20 ms wait per user (between the two turns),
    # outside the request clock
    assert all(r.gap_s == 0.0 for r in res)


def test_run_concurrency_profile_before_request_gap_and_seed():
    p = wp.resolve_profile("rag", isl=128, osl=8, turns=2, gap_median_ms=15, gap_sigma=0, gap_min_ms=0)
    task = bc.Task("rag", "", 8, 1.0)
    m1, m2 = FakeModel(), FakeModel()
    r1 = asyncio.run(bc.run_concurrency(m1, [task], 2, 2, 128, None, False, quiet=True, profile=p, seed=5))
    asyncio.run(bc.run_concurrency(m2, [task], 2, 2, 128, None, False, quiet=True, profile=p, seed=5))
    assert all(r.gap_where == "before_request" and r.gap_s == 0.015 for r in r1)
    assert [c["messages"][0]["content"] for c in m1.calls] == [c["messages"][0]["content"] for c in m2.calls]
    m3 = FakeModel()
    asyncio.run(bc.run_concurrency(m3, [task], 2, 2, 128, None, False, quiet=True, profile=p, seed=6))
    assert [c["messages"][0]["content"] for c in m1.calls] != [c["messages"][0]["content"] for c in m3.calls]


def test_profile_fingerprint_is_shape_and_gap_sensitive():
    def fp(*extra):
        a = bc.parse_args(["--url", "http://x", "--profile", "agentic", "--number_users", "2", *extra])
        return bc._resume_config_fingerprint(a)

    base = fp()
    assert "profile=agentic" in base and "isl=32768" in base and "cache=on" in base
    assert fp("--cache", "off") != base
    assert fp("--tool_gap_median_ms", "2500") != base
    assert fp("--seed", "7") != base
    # non-profile fingerprints stay byte-identical to the historical format
    a = bc.parse_args(["--url", "http://x", "--number_users", "1"])
    assert bc._resume_config_fingerprint(a) == (
        "arrival=closed|rpu=1|tasks=coding,creative|multiturn=False|no_nonce=False|separate_tasks=False"
    )


def test_profile_main_artifact_e2e_parser_atomizer_and_gate(tmp_path, monkeypatch, capsys):
    out = tmp_path / "agentic.md"
    model = FakeModel()
    monkeypatch.setattr(bc, "build_model", lambda args: model)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark_chat.py",
            "--profile",
            "agentic",
            "--number_users",
            "2",
            "--requests_per_user",
            "2",
            "--isl",
            "128",
            "--osl",
            "8",
            "--shared_prefix_tokens",
            "100",
            "--tool_gap_median_ms",
            "5",
            "--tool_gap_sigma",
            "0",
            "--tool_gap_min_ms",
            "0",
            "--chars_per_token",
            "5.4",
            "--quiet",
            "--slo-gate",
            "--output",
            str(out),
        ],
    )
    asyncio.run(bc.main())
    text = out.read_text(encoding="utf-8")
    assert "- PROFILE: profile=agentic" in text
    assert "- Resume fingerprint: arrival=closed|rpu=2|tasks=agentic|" in text
    assert "E2E P50/P95/P99/P100 (ms)" in text
    assert "QA GATE: PASS" in text
    assert "Status: complete — all 1 requested tests completed" in text
    assert "ignore_eos" in text and "min_tokens" in text
    _mode, rows, _arrival = rh.parse_chat_table_full(text)
    assert len(rows) == 1 and rows[0]["e2e"] and rows[0]["e2e"][0] > 0
    atoms = A.atomize_chat_report(text, str(out), {})
    assert len(atoms) == 1
    assert atoms[0]["profile"] == "agentic" and atoms[0]["load"]["profile"] == "agentic"
    assert atoms[0]["metrics"]["e2e_ms"]["p95"] > 0
    assert atoms[0]["test"]["task"] == "agentic" and atoms[0]["arrival"] == "closed"
    # the artifact can be resumed with the same profile (fingerprint is stamped
    # on fresh profile runs, unlike legacy runs)
    args = bc.parse_args(
        [
            "--url",
            "http://m:8000",
            "--profile",
            "agentic",
            "--number_users",
            "2",
            "--requests_per_user",
            "2",
            "--isl",
            "128",
            "--osl",
            "8",
            "--shared_prefix_tokens",
            "100",
            "--tool_gap_median_ms",
            "5",
            "--tool_gap_sigma",
            "0",
            "--tool_gap_min_ms",
            "0",
            "--chars_per_token",
            "5.4",
            "--resume-from",
            str(out),
        ]
    )
    state = bc._resume_check(args, str(out))
    assert state == {(128, 2): {"agentic"}}


def test_profile_gate_failure_exits_nonzero_after_writing(tmp_path, monkeypatch, capsys):
    out = tmp_path / "fail.md"
    monkeypatch.setattr(bc, "build_model", lambda args: FakeModel())
    monkeypatch.setattr(bc.wp, "evaluate_slo", lambda rows, profile: (False, ["forced SLO failure"]))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark_chat.py",
            "--profile",
            "agentic",
            "--number_users",
            "2",
            "--requests_per_user",
            "2",
            "--isl",
            "128",
            "--osl",
            "8",
            "--shared_prefix_tokens",
            "100",
            "--tool_gap_median_ms",
            "5",
            "--tool_gap_sigma",
            "0",
            "--tool_gap_min_ms",
            "0",
            "--chars_per_token",
            "5.4",
            "--quiet",
            "--slo-gate",
            "--output",
            str(out),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        asyncio.run(bc.main())
    assert exc.value.code == 1
    text = out.read_text(encoding="utf-8")
    assert "QA GATE: FAIL — forced SLO failure" in text
    assert "Status: complete — all 1 requested tests completed" in text  # Status stays atom-derived


def test_baseline_regression_gate_and_loader(tmp_path, monkeypatch, capsys):
    p = wp.get_profile("agentic")
    row = bc.LevelRow(
        ctx=128,
        users=2,
        task="agentic",
        failed=0,
        ttft={"P50": 10.0, "P95": 20.0, "P99": 30.0, "P100": 40.0},
        tps={"P50": 100.0, "P95": 90.0, "P99": 80.0, "P100": 70.0},
        e2e={"P50": 100.0, "P95": 200.0, "P99": 300.0, "P100": 400.0},
    )
    better = bc.LevelRow(
        ctx=128,
        users=2,
        task="agentic",
        failed=0,
        ttft={"P50": 10.0, "P95": 20.0, "P99": 30.0, "P100": 40.0},
        tps={"P50": 95.0, "P95": 90.0, "P99": 80.0, "P100": 70.0},
        e2e={"P50": 100.0, "P95": 200.0, "P99": 300.0, "P100": 400.0},
    )
    assert bc.evaluate_regression([row], [better], p, 10.0) == []
    # E2E p95 +50% and throughput -50% both fail
    worse_e2e = bc.LevelRow(
        ctx=128,
        users=2,
        task="agentic",
        failed=0,
        ttft={"P50": 10.0, "P95": 20.0, "P99": 30.0, "P100": 40.0},
        tps={"P50": 100.0, "P95": 90.0, "P99": 80.0, "P100": 70.0},
        e2e={"P50": 100.0, "P95": 300.0, "P99": 300.0, "P100": 400.0},
    )
    reasons = bc.evaluate_regression([worse_e2e], [row], p, 10.0)
    assert any("e2e_p95 regressed" in r for r in reasons)
    slow_tps = bc.LevelRow(
        ctx=128,
        users=2,
        task="agentic",
        failed=0,
        ttft={"P50": 10.0, "P95": 20.0, "P99": 30.0, "P100": 40.0},
        tps={"P50": 40.0, "P95": 90.0, "P99": 80.0, "P100": 70.0},
        e2e={"P50": 100.0, "P95": 200.0, "P99": 300.0, "P100": 400.0},
    )
    reasons = bc.evaluate_regression([slow_tps], [row], p, 10.0)
    assert any("tokens/s P50 regressed" in r for r in reasons)
    # a current row without a baseline row fails
    reasons = bc.evaluate_regression([row], [], p, 10.0)
    assert any("no baseline row" in r for r in reasons)
    # baseline loader refuses a non-profile artifact and a different profile
    non_profile = tmp_path / "plain.md"
    non_profile.write_text("# plain\n\n| ctx | users | task | failed |\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="not a profile artifact"):
        bc.load_baseline(str(non_profile))
    base_path = tmp_path / "base.md"
    header = (
        "Model: FakeModel name='fake'\nPROFILE: profile=agentic isl=128 osl=8 turns=2 "
        "shared_prefix=100 cache=on gap=none\n"
    )
    bc.write_results_file(
        str(base_path),
        [row],
        run_header=header,
        summary_head="",
        summary_note="",
        multiturn=True,
        show_e2e=True,
        status="complete",
    )
    name, rows = bc.load_baseline(str(base_path))
    assert name == "agentic" and len(rows) == 1 and rows[0].e2e is not None
    # main: a baseline whose TTFT/throughput are impossibly good makes the gate FAIL
    bad = tmp_path / "badbase.md"
    bad_row = bc.LevelRow(
        ctx=128,
        users=2,
        task="agentic",
        failed=0,
        ttft={"P50": 0.001, "P95": 0.001, "P99": 0.001, "P100": 0.001},
        tps={"P50": 100000.0, "P95": 100000.0, "P99": 100000.0, "P100": 100000.0},
        e2e={"P50": 0.001, "P95": 0.001, "P99": 0.001, "P100": 0.001},
    )
    bc.write_results_file(
        str(bad),
        [bad_row],
        run_header=header,
        summary_head="",
        summary_note="",
        multiturn=True,
        show_e2e=True,
        status="complete",
    )
    out = tmp_path / "run.md"
    monkeypatch.setattr(bc, "build_model", lambda args: FakeModel())
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark_chat.py",
            "--profile",
            "agentic",
            "--number_users",
            "2",
            "--requests_per_user",
            "2",
            "--isl",
            "128",
            "--osl",
            "8",
            "--shared_prefix_tokens",
            "100",
            "--tool_gap_median_ms",
            "5",
            "--tool_gap_sigma",
            "0",
            "--tool_gap_min_ms",
            "0",
            "--chars_per_token",
            "5.4",
            "--quiet",
            "--slo-gate",
            "--baseline",
            str(bad),
            "--output",
            str(out),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        asyncio.run(bc.main())
    assert exc.value.code == 1
    text = out.read_text(encoding="utf-8")
    assert "QA GATE: FAIL" in text and "regressed" in text
    assert "BASELINE:" in text


def test_probe_rate_gate_uses_req_s_not_tokens_per_s():
    p = wp.get_profile("probe")

    def _r(rate):
        return bc.LevelRow(
            ctx=10,
            users=16,
            task="probe",
            failed=0,
            ttft={"P50": 1.0, "P95": 2.0, "P99": 3.0, "P100": 4.0},
            tps={"P50": 1.0, "P95": 1.0, "P99": 1.0, "P100": 1.0},
            achieved_rate=rate,
        )

    assert bc.evaluate_regression([_r(55.0)], [_r(60.0)], p, 10.0) == []
    reasons = bc.evaluate_regression([_r(50.0)], [_r(60.0)], p, 10.0)
    assert any("req/s regressed" in r for r in reasons)
    # no req/s (e.g. legacy baseline / non-profile artifact) cannot pass
    reasons = bc.evaluate_regression([_r(55.0)], [_r(None)], p, 10.0)
    assert any("req/s unmeasurable" in r for r in reasons)


def test_probe_main_records_req_s_and_parses(tmp_path, monkeypatch):
    out = tmp_path / "probe.md"
    monkeypatch.setattr(bc, "build_model", lambda args: FakeModel())
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark_chat.py",
            "--profile",
            "probe",
            "--number_users",
            "2",
            "--quiet",
            "--slo-gate",
            "--output",
            str(out),
        ],
    )
    asyncio.run(bc.main())
    text = out.read_text(encoding="utf-8")
    assert "| req/s |" in text  # scalar column is emitted for profile runs
    _mode, rows, _arrival = rh.parse_chat_table_full(text)
    assert len(rows) == 1 and rows[0]["achieved_rate"] > 0
    atoms = A.atomize_chat_report(text, str(out), {})
    assert atoms[0]["metrics"]["achieved_rate_rps"] > 0
    assert "rps" in A.atom_to_compare_metrics(atoms[0])
    assert "QA GATE: PASS" in text


def test_evaluate_qa_gate_reports_missing_and_failures():
    p = wp.get_profile("chat")
    row = bc.LevelRow(
        ctx=1024,
        users=1,
        task="chat",
        failed=1,
        ttft={"P50": 100.0, "P95": 200.0, "P99": 300.0, "P100": 400.0},
        tps={"P50": 10.0, "P95": 9.0, "P99": 8.0, "P100": 7.0},
        tpot={"P50": 10.0, "P95": 20.0, "P99": 30.0, "P100": 40.0},
    )
    ok, reasons = bc.evaluate_qa_gate([row], [(1024, 1, "chat"), (1024, 2, "chat")], p)
    assert not ok
    assert any("missing tests" in r for r in reasons)
    assert any("failed request" in r for r in reasons)
