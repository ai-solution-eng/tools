"""The playbook EVIDENCE loop: score what was injected, from the verdict, fail open.

WHY THIS FILE EXISTS (2026-12-12): the gateway already injected recalled playbooks
into the system prefix of every relay turn and already computed a deterministic
per-turn verdict at completion (core.agent_eval: not_granted | tool_error | loop |
step_budget | clean). Nothing ever wrote the playbook counters back, so the store
was 100% unproven (0/0), ranking degenerated to newest-first, and the newest three
procedures were injected - and, with this loop, would have been SCORED - into
unrelated turns. core.playbook_score is the missing write half.

What is pinned here, because each half can go green while the feature is dead:
  1. the verdict -> outcome rule (clean = success, every known failure = fail,
     anything unrecognised = SKIP, never an invented outcome), for BOTH the
     dataclass and the dict verdict shapes;
  2. score_injected behaviour: one call per id, the cap, the per-thread dedupe
     (the store counter INCREMENTS - it is not idempotent), the TTL, and that a
     failing id neither stops the next id nor raises;
  3. the metric vocabulary is a closed enum pinned to the module that produces it;
  4. STRUCTURAL GUARDS in routes_proxy: the call site EXISTS, is flag-guarded, and
     is SKIPPED on a client handback. The fleet has already shipped a "knob
     flipped, zero call sites, zero rows forever" bug (agent_eval), so existence
     is asserted from the AST - a unit-tested module with no caller is dead code
     that every green test above happily certifies.

No database, no network: the MCP writer is an injected fake, exactly as
core.playbook_injection stubs the recall callable.
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from pcai_llm.config import Settings, settings
from pcai_llm.core import agent_eval, playbook, playbook_score

SRC = Path(__file__).resolve().parents[1] / "src"
PROXY = SRC / "pcai_llm" / "api" / "routes_proxy.py"
TOOLRELAY = SRC / "pcai_llm" / "core" / "toolrelay.py"


def _verdict(name: str, *, tool_calls: int | None = 2) -> Any:
    """One agent_eval Verdict (the REAL dataclass, not a lookalike).

    A clean verdict carries agent_eval's real detail shape {"steps": N,
    "tool_calls": M}; tool_calls defaults to 2 (a turn that executed tools) so
    the ordinary success tests exercise the tool-evidence path. Pass
    tool_calls=0 for a final-answer-only clean turn; tool_calls=None writes the
    empty detail "{}" (no evidence fields at all).
    """
    if name == "clean" and tool_calls is not None:
        detail = json.dumps({"steps": 3, "tool_calls": tool_calls})
    else:
        detail = "{}"
    return agent_eval.Verdict(name, "reason", detail)


def _dict_verdict(name: str, *, tool_calls: int | None = 2) -> Any:
    """The dict shape a replay/report path hands in (both are tolerated)."""
    if name == "clean" and tool_calls is not None:
        detail = json.dumps({"steps": 3, "tool_calls": tool_calls})
    else:
        detail = "{}"
    return {"verdict": name, "reason": "reason", "detail": detail}


class _Score:
    """Stub MCP writer: records (memory_id, outcome, note) and scripts answers."""

    def __init__(self, answer: Any = '{"status": "recorded"}', *, raises: set[str] | None = None) -> None:
        self.answer = answer
        self.raises = raises or set()
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(self, memory_id: str, outcome: str, note: str) -> str:
        self.calls.append((memory_id, outcome, note))
        if memory_id in self.raises:
            raise RuntimeError("memory store down")
        return str(self.answer)


def _scores_seen() -> dict[str, float]:
    """Every label value gateway_playbook_scores_total currently carries.

    Read through collect() so the test also proves the series is in the DEFAULT
    registry under the name an operator scrapes (a typo in the metric name would
    pass a direct-attribute test and be invisible on /metrics).
    """
    from prometheus_client import REGISTRY

    seen: dict[str, float] = {}
    for family in REGISTRY.collect():
        if family.name != "gateway_playbook_scores":
            continue
        for sample in family.samples:
            if sample.name == "gateway_playbook_scores_total":
                seen[str(sample.labels["outcome"])] = sample.value
    return seen


def _delta(before: dict[str, float], after: dict[str, float], outcome: str) -> float:
    return after.get(outcome, 0.0) - before.get(outcome, 0.0)


def _total_delta(before: dict[str, float], after: dict[str, float]) -> float:
    keys = set(before) | set(after)
    return sum(after.get(key, 0.0) - before.get(key, 0.0) for key in keys)


@pytest.fixture(autouse=True)
def _fresh_dedupe() -> Any:
    """One test cannot see another's dedupe window (it is module-level state)."""
    playbook_score._DEDUPE.clear()
    yield
    playbook_score._DEDUPE.clear()


def _score(ids: list[str], verdicts: Any, *, client: Any, thread_id: str = "thread-1", request_id: str = "rid-1") -> None:
    asyncio.run(
        playbook_score.score_injected(
            ids, verdicts, score=client, request_id=request_id, thread_id=thread_id
        )
    )


# ---------------------------------------------------------------------------
# 1. verdict -> outcome (the ONE inference this loop is allowed to make)
# ---------------------------------------------------------------------------


def test_clean_turn_with_tool_calls_is_success() -> None:
    """A clean turn that EXECUTED at least one tool call is success evidence."""
    assert playbook_score.outcome_for_verdicts([_verdict("clean", tool_calls=1)]) == "success"
    assert playbook_score.outcome_for_verdicts([_verdict("clean", tool_calls=2)]) == "success"
    assert playbook_score.outcome_for_verdicts([_dict_verdict("clean", tool_calls=1)]) == "success"
    # a dict detail is tolerated for replay/report callers
    assert playbook_score.outcome_for_verdicts([{"verdict": "clean", "detail": {"tool_calls": 3}}]) == "success"
    # an Iterable that is not a re-iterable sequence (generator) reads the same
    assert playbook_score.outcome_for_verdicts(v for v in [_verdict("clean", tool_calls=1)]) == "success"
    assert playbook_score.outcome_for_verdicts(v for v in [_verdict("clean", tool_calls=0)]) is None


def test_clean_turn_without_tool_evidence_is_skipped() -> None:
    """2026-12-18: a clean verdict with zero executed tool calls (the typical
    final-answer-only terminal request) is NO USABLE SIGNAL - never success."""
    assert playbook_score.outcome_for_verdicts([_verdict("clean", tool_calls=0)]) is None
    assert playbook_score.outcome_for_verdicts([_dict_verdict("clean", tool_calls=0)]) is None
    # an empty detail (no tool_calls field at all) is equally no evidence
    assert playbook_score.outcome_for_verdicts([_verdict("clean", tool_calls=None)]) is None
    assert playbook_score.outcome_for_verdicts([{"verdict": "clean", "detail": {}}]) is None
    assert playbook_score.outcome_for_verdicts([{"verdict": "clean", "detail": '{"steps": 2}'}]) is None
    # junk detail / non-numeric counts never become success
    assert playbook_score.outcome_for_verdicts([{"verdict": "clean", "detail": "not json"}]) is None
    assert playbook_score.outcome_for_verdicts([{"verdict": "clean", "detail": '{"tool_calls": "2"}'}]) is None
    assert playbook_score.outcome_for_verdicts([{"verdict": "clean", "detail": '{"tool_calls": true}'}]) is None
    assert playbook_score.outcome_for_verdicts([{"verdict": "clean", "detail": '{"tool_calls": 0}'}]) is None


def test_require_tool_evidence_false_restores_the_old_clean_success() -> None:
    """ROLLBACK: the knob off restores the pre-2026-12-18 clean -> success exactly."""
    verdict = _verdict("clean", tool_calls=0)
    assert playbook_score.outcome_for_verdicts([verdict], require_tool_evidence=False) == "success"
    assert (
        playbook_score.outcome_for_verdicts(
            [_dict_verdict("clean", tool_calls=0)], require_tool_evidence=False
        )
        == "success"
    )
    # explicit True still gates it
    assert playbook_score.outcome_for_verdicts([verdict], require_tool_evidence=True) is None


def test_require_tool_evidence_knob(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings knob drives the default (True = gated, False = old rule)."""
    monkeypatch.setattr(settings, "playbook_score_require_tool_evidence", False)
    assert playbook_score.outcome_for_verdicts([_verdict("clean", tool_calls=0)]) == "success"
    monkeypatch.setattr(settings, "playbook_score_require_tool_evidence", True)
    assert playbook_score.outcome_for_verdicts([_verdict("clean", tool_calls=0)]) is None


def test_final_answer_only_clean_turn_is_skipped() -> None:
    """The DSH terminal request is often one assistant answer and ZERO tool rows:
    agent_eval says clean with tool_calls=0 -> the evidence loop must SKIP it,
    not bank a success for a procedure the turn never exercised. A turn that did
    execute a tool call earns the success."""
    final_only = [{"iteration": 1, "phase": "chat", "server": "", "tool": "", "status": "ok"}]
    verdicts = agent_eval.score(final_only)
    assert [v.verdict for v in verdicts] == ["clean"]
    assert json.loads(verdicts[0].detail) == {"steps": 1, "tool_calls": 0}
    assert playbook_score.outcome_for_verdicts(verdicts) is None
    with_tool = final_only + [
        {"iteration": 1, "phase": "tool", "server": "mm-rag", "tool": "search_memory", "status": "ok"}
    ]
    tool_verdicts = agent_eval.score(with_tool)
    assert json.loads(tool_verdicts[0].detail) == {"steps": 2, "tool_calls": 1}
    assert playbook_score.outcome_for_verdicts(tool_verdicts) == "success"


@pytest.mark.parametrize("name", sorted(playbook_score.FAIL_VERDICTS))
def test_every_known_failure_is_fail(name: str) -> None:
    """A turn that did not finish cleanly is evidence AGAINST the procedure that
    was injected to make it finish cleanly - both verdict shapes."""
    assert playbook_score.outcome_for_verdicts([_verdict(name)]) == "fail"
    assert playbook_score.outcome_for_verdicts([_dict_verdict(name)]) == "fail"


def test_fail_wins_a_mixed_turn() -> None:
    """Multi-verdict turns are normal (loop + tool_error) and fail wins."""
    verdicts = [_verdict("clean"), _verdict("loop")]
    assert playbook_score.outcome_for_verdicts(verdicts) == "fail"
    assert playbook_score.outcome_for_verdicts([_verdict("step_budget"), _verdict("tool_error")]) == "fail"


def test_no_verdicts_is_no_signal() -> None:
    """Empty is NOT success: nothing was scored, so nothing may be written."""
    assert playbook_score.outcome_for_verdicts([]) is None
    assert playbook_score.outcome_for_verdicts(None) is None


def test_unknown_verdict_names_are_no_signal() -> None:
    """A vocabulary this module does not understand must not invent evidence
    (a future verdict is a DELIBERATE decision here, not an automatic success)."""
    assert playbook_score.outcome_for_verdicts([_verdict("something_new")]) is None
    assert playbook_score.outcome_for_verdicts([_verdict("clean"), _verdict("something_new")]) is None
    assert playbook_score.outcome_for_verdicts([None, 7, "junk"]) is None  # type: ignore[list-item]


# ---------------------------------------------------------------------------
# 2. score_injected: the calls, the cap, the dedupe, the fail-open
# ---------------------------------------------------------------------------


def test_one_call_per_injected_id_and_the_note_names_the_verdicts() -> None:
    client = _Score()
    before = _scores_seen()
    _score(["m1", "m2"], [_verdict("clean")], client=client, request_id="rid-42")
    after = _scores_seen()
    assert [call[0] for call in client.calls] == ["m1", "m2"]
    assert [call[1] for call in client.calls] == ["success", "success"]
    note = client.calls[0][2]
    assert "agent_eval" in note and "clean" in note, note
    assert "request=rid-42" in note, note
    assert len(note) <= playbook_score.NOTE_MAX_CHARS
    assert _delta(before, after, "success") == 2


def test_final_answer_only_clean_scores_nothing_and_ticks_skipped() -> None:
    """A clean turn with 0 tool calls must write no counter and report skipped."""
    client = _Score()
    before = _scores_seen()
    _score(["m1", "m2"], [_verdict("clean", tool_calls=0)], client=client)
    after = _scores_seen()
    assert client.calls == []
    assert _delta(before, after, "skipped") == 1
    assert _delta(before, after, "success") == 0


def test_require_tool_evidence_knob_off_scores_a_tool_call_free_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the rollback knob OFF, a tool-call-free clean writes success again."""
    monkeypatch.setattr(settings, "playbook_score_require_tool_evidence", False)
    client = _Score()
    _score(["m1"], [_verdict("clean", tool_calls=0)], client=client)
    assert [call[1] for call in client.calls] == ["success"]


def test_a_failing_turn_writes_fail_for_every_id() -> None:
    """Fail verdicts are UNCHANGED by the tool-evidence gate: a real observed
    failure still marks every rendered id fail even with no detail fields."""
    client = _Score()
    before = _scores_seen()
    _score(["m1", "m2"], [_verdict("tool_error")], client=client)
    after = _scores_seen()
    assert [call[1] for call in client.calls] == ["fail", "fail"]
    assert _delta(before, after, "fail") == 2


def test_dedupe_suppresses_the_second_score_of_the_same_thread() -> None:
    """The store counter INCREMENTS: a handback continuation re-injecting the
    same procedure must not score it twice in one conversation."""
    client = _Score()
    _score(["m1"], [_verdict("clean")], client=client, thread_id="t-dup")
    before = _scores_seen()
    _score(["m1"], [_verdict("clean")], client=client, thread_id="t-dup")
    after = _scores_seen()
    assert len(client.calls) == 1, "the store must be called once per (thread, id)"
    assert _delta(before, after, "duplicate") == 1
    assert _delta(before, after, "success") == 0


def test_a_different_thread_scores_again() -> None:
    client = _Score()
    _score(["m1"], [_verdict("clean")], client=client, thread_id="t-a")
    _score(["m1"], [_verdict("clean")], client=client, thread_id="t-b")
    assert len(client.calls) == 2


def test_the_dedupe_window_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same thread, TTL passed: the outcome is scored again (a genuinely new
    turn). The clock is a seam (playbook_score._now), so no sleeping."""
    monkeypatch.setattr(settings, "playbook_score_dedupe_ttl_s", 60)
    clock = [1_000.0]
    monkeypatch.setattr(playbook_score, "_now", lambda: clock[0])
    client = _Score()
    _score(["m1"], [_verdict("clean")], client=client, thread_id="t-ttl")
    clock[0] += 59
    _score(["m1"], [_verdict("clean")], client=client, thread_id="t-ttl")
    assert len(client.calls) == 1, "inside the TTL the id must still be suppressed"
    clock[0] += 2
    _score(["m1"], [_verdict("clean")], client=client, thread_id="t-ttl")
    assert len(client.calls) == 2, "past the TTL the id must be scored again"


def test_the_cap_limits_ids_scored_per_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "playbook_score_max_ids", 2)
    client = _Score()
    _score(["m1", "m2", "m3", "m4"], [_verdict("clean")], client=client)
    assert [call[0] for call in client.calls] == ["m1", "m2"]


def test_a_zero_cap_scores_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Documented rollback: the call site goes inert without flipping the flag.

    Inert means NO metric at all - including "skipped" for a tool-call-free
    clean verdict (the common DSH terminal-turn shape; regression caught by
    reviewer-gateway: the outcome report used to run before the cap check)."""
    monkeypatch.setattr(settings, "playbook_score_max_ids", 0)
    client = _Score()
    before = _scores_seen()
    _score(["m1", "m2"], [_verdict("clean")], client=client)
    after = _scores_seen()
    assert client.calls == []
    assert _total_delta(before, after) == 0, "a deliberate no-op reports no outcome"
    # maxIds=0 + clean(tool_calls=0): must NOT tick SCORE_SKIPPED (or anything)
    before = _scores_seen()
    _score(["m1"], [_verdict("clean", tool_calls=0)], client=client)
    after = _scores_seen()
    assert client.calls == []
    assert _delta(before, after, "skipped") == 0, "maxIds=0 must not report skipped"
    assert _total_delta(before, after) == 0, "maxIds=0 must report no outcome at all"


def test_a_failing_id_does_not_stop_the_next_and_never_raises() -> None:
    """FAIL OPEN: one bad id is one error tick and ONE log line; the rest of the
    turn's ids are still scored, and the request is untouched."""
    client = _Score(raises={"m1"})
    before = _scores_seen()
    _score(["m1", "m2"], [_verdict("clean")], client=client)
    after = _scores_seen()
    assert [call[0] for call in client.calls] == ["m1", "m2"]
    assert _delta(before, after, "error") == 1
    assert _delta(before, after, "success") == 1


def test_an_empty_answer_is_a_failed_write_not_a_success() -> None:
    """The relay binder answers "" for every transport/MCP-error path, so falsy
    text means the counter was NOT incremented."""
    client = _Score(answer="")
    before = _scores_seen()
    _score(["m1"], [_verdict("clean")], client=client)
    after = _scores_seen()
    assert _delta(before, after, "error") == 1
    assert _delta(before, after, "success") == 0
    assert playbook_score._DEDUPE == {}, "a failed write must not suppress a retry"


def test_no_client_is_counted_not_silently_ignored() -> None:
    """The loop is on but the memory server is not registered: that is the one
    outcome an operator must see (the fix is a registry row)."""
    before = _scores_seen()
    _score(["m1"], [_verdict("clean")], client=None)
    after = _scores_seen()
    assert _delta(before, after, "no_client") == 1


def test_no_verdict_signal_is_skipped_and_writes_nothing() -> None:
    client = _Score()
    before = _scores_seen()
    _score(["m1"], [], client=client)
    after = _scores_seen()
    assert client.calls == []
    assert _delta(before, after, "skipped") == 1


def test_no_ids_is_not_an_outcome() -> None:
    """A turn that injected nothing has nothing to score; it must not tick a
    counter an operator reads as "scoring happened"."""
    client = _Score()
    before = _scores_seen()
    _score([], [_verdict("clean")], client=client)
    after = _scores_seen()
    assert client.calls == []
    assert _total_delta(before, after) == 0


def test_duplicate_ids_inside_one_request_are_collapsed() -> None:
    client = _Score()
    _score(["m1", "m1"], [_verdict("clean")], client=client)
    assert [call[0] for call in client.calls] == ["m1"]


# ---------------------------------------------------------------------------
# 3. the vocabulary + the defaults (the rollback posture)
# ---------------------------------------------------------------------------


def test_metric_score_vocabulary_matches_the_module() -> None:
    """core.playbook_score classifies the outcome but the tuple lives beside the
    counter; this pins the two copies equal so drift is a red test, not a series
    that silently loses an outcome."""
    from pcai_llm.core import metrics

    assert tuple(playbook_score.SCORE_OUTCOMES) == tuple(metrics.PLAYBOOK_SCORE_OUTCOMES)
    assert len(set(metrics.PLAYBOOK_SCORE_OUTCOMES)) == len(metrics.PLAYBOOK_SCORE_OUTCOMES)
    for outcome in metrics.PLAYBOOK_SCORE_OUTCOMES:
        assert outcome == outcome.lower() and " " not in outcome, outcome
    assert len(metrics.PLAYBOOK_SCORE_OUTCOMES) <= 10


def test_injection_vocabulary_includes_no_match() -> None:
    """require-match refused the store's fallback: a distinct outcome, pinned
    through the same cross-module equality the metrics suite asserts."""
    from pcai_llm.core import metrics

    assert playbook.INJECTION_NO_MATCH in playbook.INJECTION_OUTCOMES
    assert tuple(playbook.INJECTION_OUTCOMES) == tuple(metrics.PLAYBOOK_INJECTION_OUTCOMES)


def test_new_knobs_default_to_the_shipped_behaviour() -> None:
    """The tracked default must change NOTHING: every new knob is off/benign."""
    s = Settings()
    assert s.playbook_score_enabled is False
    assert s.playbook_inject_require_match is False
    assert s.playbook_score_tool == "record_playbook_outcome"
    assert s.playbook_score_max_ids == 3
    assert s.playbook_score_timeout_ms == 3000
    assert s.playbook_score_dedupe_ttl_s == 3600
    # 2026-12-18: the tool-evidence gate is ON by default (a clean turn with no
    # executed tool call is no evidence); False is the documented rollback.
    assert s.playbook_score_require_tool_evidence is True
    assert playbook_score.SCORE_TOOL_DEFAULT == s.playbook_score_tool


# ---------------------------------------------------------------------------
# 4. STRUCTURAL GUARDS in routes_proxy (the fleet's "dead call site" pattern)
# ---------------------------------------------------------------------------


def _proxy_tree() -> ast.Module:
    return ast.parse(PROXY.read_text(encoding="utf-8"))


#: Either entry point counts as "the loop is wired": score_injected is the
#: awaited core, schedule_injected is the background wrapper the relay calls so a
#: memory hop cannot hold the response open. A call site of EITHER is the thing
#: whose absence made agent_eval dead code.
_SCORE_ENTRY_POINTS = frozenset({"score_injected", "schedule_injected"})


def _score_injected_calls(tree: ast.Module) -> list[ast.Call]:
    calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if (
            isinstance(fn, ast.Attribute)
            and fn.attr in _SCORE_ENTRY_POINTS
            and isinstance(fn.value, ast.Name)
            and fn.value.id == "playbook_score"
        ):
            calls.append(node)
    return calls


def test_routes_proxy_actually_calls_the_scorer() -> None:
    """agent_eval shipped with a flag, a table, unit tests and NO call site:
    flipping the knob wrote nothing, forever. A unit-tested scorer with no caller
    is dead code every green test above certifies, so the caller is asserted."""
    calls = _score_injected_calls(_proxy_tree())
    assert calls, (
        "playbook_score.score_injected has no call site in routes_proxy.py: the evidence loop would "
        "be dead code and playbook_score_enabled=true would write zero counters"
    )


def test_the_score_call_site_is_flag_guarded_and_handback_guarded() -> None:
    """Both gates must be in the SAME `if`: (a) settings.playbook_score_enabled,
    so the default deployment does nothing, and (b) not handback_seen, because a
    client-handback request is NOT the turn - scoring it would record success for
    work that has not happened yet and the dedupe would suppress the real score."""
    tree = _proxy_tree()
    guarded: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test_src = ast.dump(node.test)
        if "playbook_score_enabled" not in test_src:
            continue
        if not _score_injected_calls(ast.Module(body=list(node.body), type_ignores=[])):
            continue
        guarded.append(test_src)
        assert "handback" in test_src, (
            "the score call is not guarded on the handback marker: a client-handback "
            "request would be scored as if the turn had finished (manufactured success)"
        )
        assert "traced_steps" in test_src, (
            "the score call is not guarded on the traced-step count: agent_eval answers [clean] "
            "for an EMPTY row set, so a turn whose trace rows never landed would bank a false "
            "SUCCESS for every injected procedure (cross-review 2026-12-12)"
        )
    assert guarded, "no score_injected call is guarded by settings.playbook_score_enabled"


def test_the_verdicts_are_computed_once_for_both_consumers() -> None:
    """agent_eval and the evidence loop must read the SAME verdict list at the
    same completion point - two evaluations could disagree (the turn recorded
    clean for one consumer and failing for the other) and cost two DB reads."""
    src = PROXY.read_text(encoding="utf-8")
    tree = ast.parse(src)
    # Exactly one evaluate_turn CALL in the proxy (the definition lives in agent_eval).
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "evaluate_turn"
    ]
    assert len(calls) == 1, f"expected ONE evaluate_turn call, found {len(calls)}"
    # Its result must be REUSED: assigned to a name (not discarded), so the
    # evidence loop scores from the same evaluation.
    reused = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for sub in ast.walk(node.value):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "evaluate_turn"
            ):
                reused = "verdicts" in ast.dump(node.targets[0])
    assert reused, "evaluate_turn's verdicts are discarded - the evidence loop cannot reuse them"


def test_the_client_helper_is_imported_from_the_relay_binding() -> None:
    """One credential path: the score writer must reuse toolrelay's memory-server
    binder, never build its own upstream session in the routes layer."""
    src = PROXY.read_text(encoding="utf-8")
    assert "from ..core.toolrelay import _playbook_score_client" in src
    assert "playbook_score," in src, "the decision module must be imported at module scope"


def test_every_handback_terminal_marks_the_request() -> None:
    """The handback skip is only as good as the markers it reads: a FUTURE third
    handback terminal that forgets handback_out.append would be scored as a
    terminal turn (manufactured success), and no behavioural test above would see
    it. So the count of handback terminals and of markers must stay equal."""
    tree = ast.parse(TOOLRELAY.read_text(encoding="utf-8"))
    terminals = 0
    markers = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == "handback":
            terminals += 1
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "append"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "handback_out"
        ):
            markers += 1
    assert terminals == 2, (
        f"expected the 2 known handback terminals, found {terminals}: a new terminal needs a "
        "handback_out.append AND an update to this guard"
    )
    assert markers == terminals, (
        f"{terminals} handback terminal(s) but {markers} handback_out marker(s): at least one "
        "handback request would be scored as if the turn had finished there"
    )


# ---------------------------------------------------------------------------
# 5. background scheduling: the score must never hold the response open
# ---------------------------------------------------------------------------


def test_schedule_injected_scores_without_the_caller_awaiting() -> None:
    """The relay SCHEDULES and returns: the write is a network hop to the memory
    server and the generator returning is what closes the stream, so awaiting it
    would put a memory-server stall between [DONE] and the connection closing.
    The score must still land - and the task must be REFERENCED while in flight
    (asyncio holds only a weak reference; an unreferenced task can be collected)."""
    seen: list[tuple[str, str]] = []

    async def client(memory_id: str, outcome: str, note: str) -> str:
        await asyncio.sleep(0)
        seen.append((memory_id, outcome))
        return "ok"

    async def factory() -> Any:
        return client

    async def main() -> bool:
        started = playbook_score.schedule_injected(
            ["m-1"], [_verdict("clean")], client_factory=factory, request_id="rid-1", thread_id="t-1"
        )
        assert playbook_score._BG_TASKS, "an in-flight scoring task must be referenced"
        await playbook_score.drain_background()
        return started

    assert asyncio.run(main()) is True
    assert seen == [("m-1", "success")]
    assert not playbook_score._BG_TASKS, "the reference must be dropped when the task finishes"


def test_schedule_injected_without_a_running_loop_is_a_no_op() -> None:
    """A sync caller (or no loop) must not raise: the turn never depends on this."""

    async def factory() -> Any:  # pragma: no cover - never called
        return None

    assert (
        playbook_score.schedule_injected(
            ["m-1"], [_verdict("clean")], client_factory=factory, request_id="rid-2"
        )
        is False
    )


def test_a_binder_fault_never_escapes_the_background_task() -> None:
    """Resolving the memory server is inside the task, so its fault is the task's:
    it must be absorbed, not raised into a request that has already answered."""

    async def boom() -> Any:
        raise RuntimeError("registry down")

    async def main() -> None:
        playbook_score.schedule_injected(
            ["m-1"], [_verdict("clean")], client_factory=boom, request_id="rid-3"
        )
        await playbook_score.drain_background()

    asyncio.run(main())  # completing without an exception IS the assertion


def test_a_concurrent_duplicate_is_claimed_before_the_write_await() -> None:
    """The store counter INCREMENTS, so two same-thread requests must never both
    score one playbook. Check-then-await-then-remember left a window: a second
    request passed the check while the first was suspended in the network hop
    (cross-review 2026-12-12 - proven with a two-task PoC: writer called twice).
    The claim is taken BEFORE the await, so the second call sees a duplicate."""
    calls: list[str] = []
    release = asyncio.Event()

    async def slow(memory_id: str, outcome: str, note: str) -> str:
        calls.append(memory_id)
        await release.wait()
        return "ok"

    async def main() -> None:
        first = asyncio.ensure_future(
            playbook_score.score_injected(
                ["m-1"], [_verdict("clean")], score=slow, request_id="r1", thread_id="t-1"
            )
        )
        await asyncio.sleep(0)  # let the first call reach its await
        await playbook_score.score_injected(
            ["m-1"], [_verdict("clean")], score=slow, request_id="r2", thread_id="t-1"
        )
        release.set()
        await first

    asyncio.run(main())
    assert calls == ["m-1"], "the second concurrent call must be suppressed by the claim"


def test_a_failed_write_hands_the_claim_back() -> None:
    """The claim exists to stop a duplicate, not to bury a fault: a write that did
    not land must not suppress the next legitimate attempt for the whole TTL."""
    attempts: list[str] = []

    async def flaky(memory_id: str, outcome: str, note: str) -> str:
        attempts.append(memory_id)
        return "" if len(attempts) == 1 else "ok"

    async def main() -> None:
        for request_id in ("r1", "r2"):
            await playbook_score.score_injected(
                ["m-1"], [_verdict("clean")], score=flaky, request_id=request_id, thread_id="t-1"
            )

    asyncio.run(main())
    assert attempts == ["m-1", "m-1"], "a write that did not land must not suppress the next attempt"


def test_scoring_runs_off_the_response_path() -> None:
    """Structural: the relay must SCHEDULE the score, never await it at the call
    site. An awaited call here would block the stream close on a memory hop."""
    tree = _proxy_tree()
    awaited = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr in _SCORE_ENTRY_POINTS
        and isinstance(node.value.func.value, ast.Name)
        and node.value.func.value.id == "playbook_score"
    ]
    assert not awaited, (
        "routes_proxy AWAITS the playbook scorer: a slow memory server would hold every relayed "
        "response open between the last chunk and the stream closing - schedule it instead"
    )
