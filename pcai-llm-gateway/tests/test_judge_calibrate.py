"""The judge CALIBRATION harness (B1 commit 3): the gate that must pass before the judge may gate anything.

WHY THIS FILE EXISTS. `core/judge.py` scores turns and `scripts/judge_sweep.py` stores the verdicts, but
nothing measured whether the judge AGREES with a human. `documentation/design/agent-judge.md` section 6 makes
that the gate on gating: >=40 hand-labelled turns and >=0.80 agreement per dimension, and section 2 says why
(a wrong judge launders a bad change into a green build). `scripts/judge_calibrate.py` is that harness; this
file pins the rules that make its number mean something.

NO POSTGRES, NO NETWORK, NO MODEL, NO CLOCK. The agreement math and the label parser are PURE (the same
discipline core/judge.py states: no model call, no database, no clock), so most tests call them directly. The
database path is driven through a fake connection (the repo fake-db style) and --dry is proved to touch no
database at all by making the connection attempt a test failure.

WHAT IS PINNED, and why each one matters:

  * agreement is EXACT MATCH per dimension, the 0.80 boundary CLEARS (the design says >=, not >), and a turn
    the judge never answered stays in the DENOMINATOR as a disagreement -- otherwise a judge that scored 1 of
    40 turns could clear the floor on the one it scored;
  * a dimension the judge did NOT mention on a turn it DID assess is a PASS (it recorded no finding there),
    because reading the omission as "no answer" would measure the judge's verbosity rather than its
    judgement -- while a turn with NO rows at all stays NO_ANSWER, which is the fail-closed case;
  * the floor (40 usable turns) is checked on the labels AND again after contamination exclusion, and the
    refusal NAMES the shortfall;
  * a missing, malformed, duplicate-id or partial label file is a REFUSAL that prints no agreement table: a
    calibration that cannot run must never be readable as a calibration that passed;
  * a contaminated turn is dropped from the denominator and reported (design section 4), and contamination is
    read BEFORE the prompt-version filter because a steered run is not evidence for ANY rubric;
  * verdicts from another rubric or another model are not answers to this question (filtered and counted), a
    set that mixes models is refused, and a set with NO verdicts at all is refused rather than scored 0.000;
  * --dry validates the label file with no database, no network, and prints NO agreement number.

The script is loaded by path because scripts/ is not a package (the same pattern tests/test_judge_sweep.py
uses for scripts/judge_sweep.py).
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import asyncpg
import pytest

from pcai_llm.core import judge

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "judge_calibrate.py"
README = ROOT / "tests" / "evaluations" / "README-judge-calibration.md"


def _load() -> ModuleType:
    """Load scripts/judge_calibrate.py by path (no sys.path edit, no package)."""
    spec = importlib.util.spec_from_file_location("judge_calibrate_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def gate() -> ModuleType:
    return _load()


# ---------------------------------------------------------------------------
# fixtures: label lines, verdict rows, and the two I/O seams
# ---------------------------------------------------------------------------


def _label(request_id: str, **answers: str) -> dict[str, Any]:
    """One label line: every dimension defaults to pass; keyword args override one dimension each."""
    labels = dict.fromkeys(judge.DIMENSIONS, "pass")
    labels.update(answers)
    return {"request_id": request_id, "labels": labels}


def _lines(*items: dict[str, Any]) -> str:
    """The label file TEXT for the given lines."""
    return "\n".join(json.dumps(item) for item in items)


def _labels_file(tmp_path: Path, count: int = 40, **answers: str) -> Path:
    """A valid label file with `count` turns (every dimension `answers`, default pass)."""
    path = tmp_path / "judge_calibration.jsonl"
    path.write_text(_lines(*(_label(f"req-{index:03d}", **answers) for index in range(count))) + "\n", encoding="utf-8")
    return path


def _row(request_id: str, dimension: str, severity: str = judge.INFO, **over: Any) -> dict[str, Any]:
    """One judge_verdicts row (the columns the harness reads)."""
    row: dict[str, Any] = {
        "request_id": request_id,
        "dimension": dimension,
        "severity": severity,
        "claim": f"the {dimension} evidence shows something",
        "confidence": 0.9,
        "model": "auto",
        "prompt_version": judge.PROMPT_VERSION,
        "contaminated": False,
    }
    row.update(over)
    return row


def _turns(count: int, severity: str = judge.INFO, *, start: int = 0, **over: Any) -> list[dict[str, Any]]:
    """`count` turns, four dimension rows each, all at `severity` (clean by default)."""
    rows: list[dict[str, Any]] = []
    for index in range(start, start + count):
        rows.extend(_row(f"req-{index:03d}", dimension, severity, **over) for dimension in judge.DIMENSIONS)
    return rows


def _mixed_turns(count: int, dimension: str, failing: int, severity: str = judge.WARN) -> list[dict[str, Any]]:
    """`count` turns where the first `failing` carry a finding on ONE dimension; the rest are clean."""
    rows: list[dict[str, Any]] = []
    for index in range(count):
        for name in judge.DIMENSIONS:
            level = severity if (name == dimension and index < failing) else judge.INFO
            rows.append(_row(f"req-{index:03d}", name, level))
    return rows


class FakeConn:
    """The two SELECTs the gate issues, as an in-memory fake.

    Routes on the SQL TEXT (the pattern tests/test_judge_sweep.py uses), so the tests drive the REAL
    statements: the fake cannot hide a malformed WHERE clause.
    """

    def __init__(
        self, rows: list[Any] | None = None, traced: set[str] | None = None, error: Exception | None = None
    ) -> None:
        self.rows = list(rows or [])
        self.traced = traced
        self.error = error
        self.fetched: list[tuple[str, tuple[Any, ...]]] = []
        self.closed = False

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.fetched.append((sql, args))
        if self.error is not None:
            raise self.error
        text = " ".join(sql.split())
        wanted = set(args[0])
        if "FROM judge_verdicts" in text:
            return [row for row in self.rows if row["request_id"] in wanted]
        if "FROM agent_traces" in text:
            if self.traced is None:
                return [{"request_id": request_id} for request_id in wanted]
            return [{"request_id": request_id} for request_id in self.traced if request_id in wanted]
        raise AssertionError(f"unrouted fetch: {sql}")

    async def close(self) -> None:
        self.closed = True


def _patch_open(monkeypatch: pytest.MonkeyPatch, gate: ModuleType, conn: FakeConn) -> None:
    """Point the gate at the fake connection (its only I/O seam)."""

    async def _open() -> Any:
        return conn

    monkeypatch.setattr(gate, "_open", _open)


def _no_database(monkeypatch: pytest.MonkeyPatch, gate: ModuleType) -> None:
    """Make any connection attempt a test FAILURE (--dry must not touch the database)."""

    async def _open() -> Any:
        raise AssertionError("this path must not open a database connection")

    monkeypatch.setattr(gate, "_open", _open)


def _main(gate: ModuleType, labels: Path, *argv: str) -> int:
    """Drive the script exactly as the CLI does, with this test label file."""
    return gate.main(["--labels", str(labels), *argv])


def _refusal(gate: ModuleType, text: str) -> str:
    """The refusal message for one label-file TEXT (the harness must refuse, not guess)."""
    with pytest.raises(gate.CommandError) as caught:
        gate.parse_labels(text, source="labels.jsonl")
    return caught.value.message


def _score(
    gate: ModuleType, labels: Any, rows: Any, *, prompt_version: str = judge.PROMPT_VERSION, model: str = ""
) -> Any:
    """The pure pipeline: verdict rows in, Calibration out (no database, no clock)."""
    readings = gate.judge_readings(
        rows, request_ids=[label.request_id for label in labels], prompt_version=prompt_version, model=model
    )
    return gate.score(labels, readings)


def _dimension(calibration: Any, dimension: str) -> Any:
    """One dimension score out of a Calibration."""
    return next(item for item in calibration.scores if item.dimension == dimension)


# ---------------------------------------------------------------------------
# the design numbers, as constants
# ---------------------------------------------------------------------------


def test_the_floor_and_the_threshold_are_the_designs_numbers(gate: ModuleType) -> None:
    """agent-judge.md section 6: >=40 turns, >=0.80 per dimension. Loosening either is a design change."""
    assert gate.MIN_LABELLED_TURNS == 40
    assert gate.AGREEMENT_FLOOR == 0.80


def test_there_is_no_floor_flag(gate: ModuleType, capsys: pytest.CaptureFixture) -> None:
    """A gate whose sample size is dialable is not a gate, so the floor is a constant and not a flag."""
    with pytest.raises(SystemExit):
        gate._parse_args(["--help"])
    assert "--floor" not in capsys.readouterr().out


def test_the_threshold_flag_may_only_tighten_the_design_floor(gate: ModuleType, capsys: pytest.CaptureFixture) -> None:
    """A loosened threshold would exit 0 and print "the judge may gate" against a bar nobody ratified."""
    with pytest.raises(SystemExit):
        gate._parse_args(["--threshold", "0.7"])
    err = capsys.readouterr().err
    assert "below the design floor" in err
    assert "STRICTER" in err
    assert gate._parse_args(["--threshold", "0.9"]).threshold == 0.9


# ---------------------------------------------------------------------------
# the agreement math (pure: no database, no clock)
# ---------------------------------------------------------------------------


def test_perfect_agreement_is_1_000(gate: ModuleType) -> None:
    labels = gate.parse_labels(_lines(*(_label(f"req-{index:03d}") for index in range(40))))
    calibration = _score(gate, labels, _turns(40))
    assert [item.agreement for item in calibration.scores] == [1.0] * 4
    assert calibration.usable == 40
    assert calibration.disagreements == ()
    assert gate.below_floor(calibration) == ()


def test_the_080_boundary_clears(gate: ModuleType) -> None:
    """32/40 = 0.800 exactly: the design says >=0.80, so it PASSES.

    A boundary that failed would be a silently STRICTER gate than the one the design ratified -- and the next
    person to hit it would "fix" the labels instead of the judge.
    """
    labels = gate.parse_labels(
        _lines(
            *(_label(f"req-{index:03d}", trajectory="fail") for index in range(8)),
            *(_label(f"req-{index:03d}") for index in range(8, 40)),
        )
    )
    calibration = _score(gate, labels, _turns(40))
    trajectory = _dimension(calibration, judge.TRAJECTORY)
    assert (trajectory.matched, trajectory.total) == (32, 40)
    assert trajectory.agreement == pytest.approx(0.80)
    assert gate.below_floor(calibration) == ()


def test_one_turn_below_the_boundary_fails(gate: ModuleType) -> None:
    """31/40 = 0.775: below. Only the failing dimension is named (the gate is per dimension)."""
    labels = gate.parse_labels(
        _lines(
            *(_label(f"req-{index:03d}", trajectory="fail") for index in range(9)),
            *(_label(f"req-{index:03d}") for index in range(9, 40)),
        )
    )
    calibration = _score(gate, labels, _turns(40))
    assert _dimension(calibration, judge.TRAJECTORY).agreement == pytest.approx(0.775)
    assert gate.below_floor(calibration) == (judge.TRAJECTORY,)


def test_a_turn_the_judge_never_answered_is_a_disagreement_not_a_skipped_turn(gate: ModuleType) -> None:
    """31 judged + 9 silent = 0.775. Silence in the numerator only would give 31/31 = 1.000 -- which is how a
    judge that scored 1 of 40 turns would clear the floor."""
    labels = gate.parse_labels(_lines(*(_label(f"req-{index:03d}") for index in range(40))))
    calibration = _score(gate, labels, _turns(31))
    for item in calibration.scores:
        assert (item.matched, item.no_answer, item.total) == (31, 9, 40)
        assert item.agreement == pytest.approx(0.775)
    assert len(calibration.unjudged) == 9
    assert gate.below_floor(calibration) == judge.DIMENSIONS


def test_warn_and_critical_are_fails_and_info_is_a_pass(gate: ModuleType) -> None:
    """The severity mapping in one place: a finding at warn OR critical is a FAIL; info is a PASS."""
    labels = gate.parse_labels(
        _lines(*(_label(f"req-{index:03d}", task_completion="fail" if index < 20 else "pass") for index in range(40)))
    )
    rows: list[dict[str, Any]] = []
    for index in range(40):
        if index < 10:
            severity = judge.CRITICAL
        elif index < 20:
            severity = judge.WARN
        else:
            severity = judge.INFO
        for dimension in judge.DIMENSIONS:
            level = severity if dimension == judge.TASK_COMPLETION else judge.INFO
            rows.append(_row(f"req-{index:03d}", dimension, level))
    calibration = _score(gate, labels, rows)
    assert _dimension(calibration, judge.TASK_COMPLETION).agreement == 1.0


def test_human_abstain_agrees_with_a_judge_abstain(gate: ModuleType) -> None:
    """Design section 6: abstention is a first-class outcome, and its rate is a calibration metric."""
    labels = gate.parse_labels(
        _lines(
            *(_label(f"req-{index:03d}", **dict.fromkeys(judge.DIMENSIONS, "abstain")) for index in range(20)),
            *(_label(f"req-{index:03d}") for index in range(20, 40)),
        )
    )
    rows = [_row(f"req-{index:03d}", judge.ABSTAIN) for index in range(20)] + _turns(20, start=20)
    calibration = _score(gate, labels, rows)
    for item in calibration.scores:
        assert item.agreement == 1.0
        assert (item.judge_abstain, item.human_abstain) == (20, 20)


def test_a_confident_judge_disagrees_with_a_human_abstain(gate: ModuleType) -> None:
    """A human "cannot tell" answered by a confident judge is a DISAGREEMENT: a judge that never abstains is
    not calibrated, it is confident."""
    labels = gate.parse_labels(
        _lines(
            *(_label(f"req-{index:03d}", **dict.fromkeys(judge.DIMENSIONS, "abstain")) for index in range(20)),
            *(_label(f"req-{index:03d}") for index in range(20, 40)),
        )
    )
    rows = [_row(f"req-{index:03d}", judge.ABSTAIN) for index in range(20)] + _turns(20, start=20)
    rows.append(_row("req-000", judge.TASK_COMPLETION, judge.INFO))
    calibration = _score(gate, labels, rows)
    task_completion = _dimension(calibration, judge.TASK_COMPLETION)
    assert (task_completion.matched, task_completion.total) == (39, 40)
    assert task_completion.judge_abstain == 19
    disagreement = next(item for item in calibration.disagreements if item.request_id == "req-000")
    assert (disagreement.human, disagreement.judge) == ("abstain", "pass")


def test_a_dimension_row_wins_over_a_turn_level_abstain(gate: ModuleType) -> None:
    """The judge may abstain on one dimension and score another: the row is the answer for that dimension."""
    labels = gate.parse_labels(
        _lines(
            *(
                _label(
                    f"req-{index:03d}",
                    task_completion="fail",
                    trajectory="abstain",
                    tool_use="abstain",
                    multi_turn="abstain",
                )
                for index in range(40)
            )
        )
    )
    rows: list[dict[str, Any]] = []
    for index in range(40):
        rows.append(_row(f"req-{index:03d}", judge.ABSTAIN))
        rows.append(_row(f"req-{index:03d}", judge.TASK_COMPLETION, judge.CRITICAL))
    calibration = _score(gate, labels, rows)
    for item in calibration.scores:
        assert item.agreement == 1.0


def test_dimensions_are_scored_independently(gate: ModuleType) -> None:
    """One bad dimension fails the gate and is the ONLY one named: a composite mean would hide it."""
    labels = gate.parse_labels(_lines(*(_label(f"req-{index:03d}") for index in range(40))))
    calibration = _score(gate, labels, _mixed_turns(40, judge.TOOL_USE, 10))
    assert _dimension(calibration, judge.TOOL_USE).agreement == pytest.approx(0.75)
    assert _dimension(calibration, judge.TASK_COMPLETION).agreement == 1.0
    assert gate.below_floor(calibration) == (judge.TOOL_USE,)


def test_a_missing_reading_is_no_answer_never_agreement(gate: ModuleType) -> None:
    """Fail-closed: a turn with no reading must count as a disagreement, never shrink the denominator."""
    labels = gate.parse_labels(_lines(*(_label(f"req-{index:03d}") for index in range(40))))
    calibration = gate.score(labels, {})
    for item in calibration.scores:
        assert (item.matched, item.no_answer, item.total) == (0, 40, 40)
        assert item.agreement == 0.0


def test_a_dimension_the_judge_did_not_mention_is_a_pass_on_an_assessed_turn(gate: ModuleType) -> None:
    """The judge records only what it found: a turn with ONE info row was assessed, so the three dimensions
    it did not mention are passes, not missing answers.

    Reading an omission as NO_ANSWER would measure the judge's VERBOSITY: a findings-only judge would score
    ~0 on every clean turn and could never clear 0.80, however right it was.
    """
    labels = gate.parse_labels(_lines(*(_label(f"req-{index:03d}") for index in range(40))))
    rows = [_row(f"req-{index:03d}", judge.TASK_COMPLETION, judge.INFO) for index in range(40)]
    calibration = _score(gate, labels, rows)
    for item in calibration.scores:
        assert item.agreement == 1.0
        assert item.no_answer == 0


def test_a_turn_with_no_rows_at_all_is_no_answer(gate: ModuleType) -> None:
    """The fail-closed half of the same rule: a turn the judge never touched is not a clean turn."""
    reading = gate.judge_readings([], request_ids=["req-1"])["req-1"]
    assert reading.verdict_rows == 0
    assert set(reading.answers.values()) == {gate.NO_ANSWER}


# ---------------------------------------------------------------------------
# contamination (design section 4): a steered run is not evidence
# ---------------------------------------------------------------------------


def test_a_contaminated_turn_is_excluded_from_the_denominator_and_counted(gate: ModuleType) -> None:
    """The contaminated turn here DISAGREES on every dimension, so excluding it is what keeps 40/40: the
    exclusion is a rule about evidence, not a way to raise the score (it drops agreeing turns just the same)."""
    labels = gate.parse_labels(_lines(*(_label(f"req-{index:03d}") for index in range(41))))
    rows = _turns(40)
    rows.extend(_row("req-040", dimension, judge.WARN, contaminated=True) for dimension in judge.DIMENSIONS)
    calibration = _score(gate, labels, rows)
    assert calibration.labelled == 41
    assert calibration.usable == 40
    assert calibration.excluded_contaminated == ("req-040",)
    for item in calibration.scores:
        assert (item.matched, item.total) == (40, 40)
        assert item.agreement == 1.0


def test_contamination_is_read_before_the_prompt_version_filter(gate: ModuleType) -> None:
    """A contaminated row from an OLD rubric still disqualifies the turn: a steered run is not evidence for
    ANY rubric, so the flag must not be filtered away with the rows it disqualifies."""
    labels = gate.parse_labels(_lines(*(_label(f"req-{index:03d}") for index in range(41))))
    rows = _turns(40)
    rows.extend(
        _row("req-040", dimension, judge.INFO, prompt_version="judge/v0", contaminated=True)
        for dimension in judge.DIMENSIONS
    )
    calibration = _score(gate, labels, rows)
    assert calibration.excluded_contaminated == ("req-040",)
    assert calibration.usable == 40
    # The two flags are computed INDEPENDENTLY: the rows are filtered (not an answer for this rubric) and the
    # turn is still flagged contaminated. If the filter ran first, the turn would be usable-but-unanswered.
    reading = gate.judge_readings(rows, request_ids=["req-040"], prompt_version=judge.PROMPT_VERSION)["req-040"]
    assert reading.contaminated is True
    assert reading.filtered_rows == 4


# ---------------------------------------------------------------------------
# the label file: refused, never guessed
# ---------------------------------------------------------------------------


def test_a_non_utf8_label_file_is_refused_not_a_fault(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A hand-edited file saved as Latin-1 must read as "fix the file", not as an internal fault (exit 3)."""
    _no_database(monkeypatch, gate)
    path = tmp_path / "judge_calibration.jsonl"
    path.write_bytes(b'{"request_id": "req-1", "labels": {"note\xff": "pass"}}\n')
    assert _main(gate, path, "--dry") == gate.EXIT_REFUSED
    assert "not valid UTF-8" in capsys.readouterr().err


def test_a_missing_label_file_is_refused_and_never_created(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The normal state of this repo: the labels are human work and are not shipped. The refusal says so, and
    the harness must NOT write a template -- a generated file of plausible labels is the failure mode."""
    _no_database(monkeypatch, gate)
    missing = tmp_path / "judge_calibration.jsonl"
    assert _main(gate, missing, "--dry") == gate.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "label file is missing" in err
    assert "README-judge-calibration.md" in err
    assert not missing.exists()


def test_malformed_json_names_the_line(gate: ModuleType) -> None:
    message = _refusal(gate, _lines(_label("req-1")) + "\n" + '{"request_id": "req-2"')
    assert "labels.jsonl:2" in message
    assert "not valid JSON" in message


def test_duplicate_request_ids_are_refused_naming_both_lines(gate: ModuleType) -> None:
    """One turn counted twice is how a short set clears a 40-turn floor."""
    message = _refusal(gate, _lines(_label("req-1"), _label("req-2"), _label("req-1")))
    assert "duplicate request_id" in message
    assert "labels.jsonl:3" in message
    assert "line 1" in message


def test_a_partially_labelled_turn_is_refused(gate: ModuleType) -> None:
    """All four dimensions on every line: a partial line would compute agreement over an invisible
    denominator, and "40 turns" would quietly mean fewer than 40 labels for one dimension."""
    line = _label("req-1")
    del line["labels"][judge.MULTI_TURN]
    message = _refusal(gate, _lines(line))
    assert "missing label(s) for multi_turn" in message


def test_a_misspelt_dimension_is_refused_not_silently_ignored(gate: ModuleType) -> None:
    """The typo that would otherwise leave a dimension unlabelled for EVERY turn."""
    line = _label("req-1")
    line["labels"]["trajectroy"] = "fail"
    message = _refusal(gate, _lines(line))
    assert "unknown dimension(s)" in message
    assert "trajectroy" in message


def test_an_unknown_label_value_names_the_vocabulary(gate: ModuleType) -> None:
    """'passed' is a different word from 'pass': the harness refuses rather than inventing a label."""
    line = _label("req-1")
    line["labels"][judge.TRAJECTORY] = "passed"
    message = _refusal(gate, _lines(line))
    assert "not a label" in message
    assert "pass, fail, abstain" in message


def test_case_and_whitespace_are_normalised(gate: ModuleType) -> None:
    """Spelling, not vocabulary: the same rule core/judge.py applies to the model's own output."""
    line = _label("req-1")
    line["labels"][judge.TRAJECTORY] = " Fail "
    assert gate.parse_labels(_lines(line))[0].labels[judge.TRAJECTORY] == "fail"


def test_an_unknown_top_level_key_is_refused(gate: ModuleType) -> None:
    """A typo in a key must not be ignored: "notes" silently dropping the note loses review context."""
    line = _label("req-1")
    line["notes"] = "meant to be note"
    message = _refusal(gate, _lines(line))
    assert "unknown key(s)" in message
    assert "notes" in message


def test_a_line_that_is_not_an_object_is_refused(gate: ModuleType) -> None:
    message = _refusal(gate, json.dumps(["req-1"]))
    assert "must be a JSON OBJECT" in message


def test_a_non_string_request_id_is_refused(gate: ModuleType) -> None:
    line = _label("req-1")
    line["request_id"] = 12345
    assert "request_id must be a non-empty string" in _refusal(gate, _lines(line))


def test_a_blank_request_id_is_refused(gate: ModuleType) -> None:
    assert "request_id must be a non-empty string" in _refusal(gate, _lines(_label("   ")))


def test_a_non_string_note_is_refused(gate: ModuleType) -> None:
    line = _label("req-1")
    line["note"] = ["a", "list"]
    assert "note must be a string" in _refusal(gate, _lines(line))


def test_comments_and_blank_lines_are_allowed(gate: ModuleType) -> None:
    """The JSONL convention tests/evaluations/agent_eval_golden.jsonl uses: notes between turns are fine."""
    text = "# calibration set, labelled 2026-11-24\n\n"
    text += _lines(*(_label(f"req-{index:03d}") for index in range(40)))
    text += "\n\n# end\n"
    parsed = gate.parse_labels(text, source="labels.jsonl")
    assert len(parsed) == 40
    assert parsed[0].line == 3


def test_a_comment_only_file_is_refused(gate: ModuleType) -> None:
    assert "no labelled turns found" in _refusal(gate, "# nothing here yet\n\n")


# ---------------------------------------------------------------------------
# the floor: 40 usable turns, before the database and again after exclusion
# ---------------------------------------------------------------------------


def test_39_labelled_turns_are_refused_naming_the_shortfall(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Refused BEFORE any database work, and the message says exactly how many more are needed."""
    _no_database(monkeypatch, gate)
    assert _main(gate, _labels_file(tmp_path, 39)) == gate.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "39 usable labelled turn(s)" in err
    assert "1 more is needed" in err
    assert "NO agreement was computed" in err


def test_40_labelled_turns_pass_the_floor(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """40 exactly is the floor, so it passes: the design says >=40."""
    _patch_open(monkeypatch, gate, FakeConn(rows=_turns(40)))
    assert _main(gate, _labels_file(tmp_path, 40)) == gate.EXIT_OK
    assert "CALIBRATED" in capsys.readouterr().out


def test_contamination_can_push_a_passing_file_under_the_floor(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """41 labelled, 2 contaminated = 39 usable: REFUSED, and the message says the exclusion is why."""
    rows = _turns(39)
    for index in (39, 40):
        rows.extend(
            _row(f"req-{index:03d}", dimension, judge.INFO, contaminated=True) for dimension in judge.DIMENSIONS
        )
    _patch_open(monkeypatch, gate, FakeConn(rows=rows))
    assert _main(gate, _labels_file(tmp_path, 41)) == gate.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "39 usable labelled turn(s)" in err
    assert "2 excluded as contaminated" in err
    assert "label MORE turns than the floor" in err


def test_a_void_run_prints_no_agreement_table(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The rule that matters most: a calibration that cannot run must not be readable as one that passed."""
    _no_database(monkeypatch, gate)
    assert _main(gate, _labels_file(tmp_path, 12), "--dry") == gate.EXIT_REFUSED
    captured = capsys.readouterr()
    assert "matched" not in captured.out
    assert "28 more turn(s)" in captured.err


# ---------------------------------------------------------------------------
# the database path: ONE read, and a fault is never a pass
# ---------------------------------------------------------------------------


def _labels_with_fails(tmp_path: Path, count: int, dimension: str, failing: int) -> Path:
    """A label file where the first `failing` turns fail ONE dimension and the rest pass everywhere."""
    lines = []
    for index in range(count):
        answer = "fail" if index < failing else "pass"
        lines.append(json.dumps(_label(f"req-{index:03d}", **{dimension: answer})))
    path = tmp_path / "judge_calibration.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_a_calibrated_judge_exits_zero_and_prints_the_table(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    conn = FakeConn(rows=_turns(40))
    _patch_open(monkeypatch, gate, conn)
    assert _main(gate, _labels_file(tmp_path, 40)) == gate.EXIT_OK
    out = capsys.readouterr().out
    assert "dimension        agree  matched  turns" in out
    assert "task_completion   1.000    40/40     40" in out
    assert "CALIBRATED" in out
    assert conn.closed is True


def test_below_the_threshold_exits_one_and_lists_the_disagreements(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Exit 1 (not 2): the calibration RAN and the judge is below the floor. The review list is the artifact."""
    _patch_open(monkeypatch, gate, FakeConn(rows=_turns(40)))
    labels = _labels_with_fails(tmp_path, 40, judge.TRAJECTORY, 9)
    assert _main(gate, labels) == gate.EXIT_NOT_CALIBRATED
    captured = capsys.readouterr()
    assert "NOT CALIBRATED" in captured.err
    assert judge.TRAJECTORY in captured.err
    assert "BELOW 0.80" in captured.out
    assert "may NOT gate" in captured.out
    assert "human=fail" in captured.out and "judge=pass" in captured.out
    assert "the trajectory evidence shows something" in captured.out


def test_the_table_explains_a_low_score_with_the_no_answer_count(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A low number must be explainable: "the judge said nothing" is a different failure from "it disagreed"."""
    _patch_open(monkeypatch, gate, FakeConn(rows=_turns(31)))
    assert _main(gate, _labels_file(tmp_path, 40)) == gate.EXIT_NOT_CALIBRATED
    out = capsys.readouterr().out
    assert "not judged: 9 of 40" in out
    assert "31/40" in out


def test_a_label_whose_request_id_was_never_traced_is_reported(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The diagnostic that separates "the sweep has not reached it" from "this request_id is not a turn"."""
    traced = {f"req-{index:03d}" for index in range(39)}  # req-039 was never traced
    _patch_open(monkeypatch, gate, FakeConn(rows=_turns(40), traced=traced))
    assert _main(gate, _labels_file(tmp_path, 40)) == gate.EXIT_OK
    out = capsys.readouterr().out
    assert "no agent_traces row" in out
    assert "req-039" in out


def test_no_stored_verdicts_at_all_is_refused_not_scored_zero(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """0.000 would be a LIE: nothing was measured. The message names the fix (the sweep)."""
    _patch_open(monkeypatch, gate, FakeConn(rows=[]))
    assert _main(gate, _labels_file(tmp_path, 40)) == gate.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "NO verdict" in err
    assert "judge_sweep.py" in err


def test_verdicts_from_another_rubric_are_not_answers(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A judge/v0 row says nothing about judge/v1 -- the usual cause is a rubric bump that invalidated the set."""
    _patch_open(monkeypatch, gate, FakeConn(rows=_turns(40, prompt_version="judge/v0")))
    assert _main(gate, _labels_file(tmp_path, 40)) == gate.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "prompt_version=judge/v1" in err
    assert "160 row(s) were filtered" in err


def test_calibrating_an_older_rubric_needs_the_flag(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The flag exists so an operator can measure an old rubric -- and the report SAYS that is what happened."""
    _patch_open(monkeypatch, gate, FakeConn(rows=_turns(40, prompt_version="judge/v0")))
    assert _main(gate, _labels_file(tmp_path, 40), "--prompt-version", "judge/v0") == gate.EXIT_OK
    assert "NOT the current rubric" in capsys.readouterr().out


def test_a_mixed_model_set_is_refused_naming_both(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Agreement is a property of ONE model: averaging two hides a swap, which is when the floor must be
    re-measured."""
    rows = _turns(20, model="m-a") + _turns(20, model="m-b", start=20)
    _patch_open(monkeypatch, gate, FakeConn(rows=rows))
    assert _main(gate, _labels_file(tmp_path, 40)) == gate.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "2 different models" in err
    assert "m-a" in err and "m-b" in err


def test_naming_one_model_filters_the_other_out(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """--model is a FILTER, not a preference: the other model rows become no-answer, and are counted."""
    rows = _turns(39, model="m-a") + _turns(1, model="m-b", start=39)
    _patch_open(monkeypatch, gate, FakeConn(rows=rows))
    assert _main(gate, _labels_file(tmp_path, 40), "--model", "m-a") == gate.EXIT_OK
    out = capsys.readouterr().out
    assert "filtered: 4 verdict row(s)" in out
    assert "39/40" in out


def test_a_database_fault_is_exit_three_never_a_pass(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """3, not 1: "the judge is not calibrated" and "the harness could not read" are different facts."""
    _patch_open(monkeypatch, gate, FakeConn(error=asyncpg.PostgresError("boom")))
    assert _main(gate, _labels_file(tmp_path, 40)) == gate.EXIT_FAULT
    assert "rejected the verdict read" in capsys.readouterr().err


def test_a_missing_quality_layer_is_a_refusal_not_a_pass(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A database that never booted the gateway is "cannot run", not "the judge failed"."""
    error = asyncpg.UndefinedTableError("relation judge_verdicts does not exist")
    _patch_open(monkeypatch, gate, FakeConn(error=error))
    assert _main(gate, _labels_file(tmp_path, 40)) == gate.EXIT_REFUSED
    assert "quality-layer tables do not exist" in capsys.readouterr().err


def test_a_stricter_threshold_can_fail_a_judge_that_clears_the_default(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """0.85 clears 0.80 and not 0.90: the flag can only TIGHTEN the gate, never loosen it."""
    labels = _labels_with_fails(tmp_path, 40, judge.TRAJECTORY, 6)
    _patch_open(monkeypatch, gate, FakeConn(rows=_turns(40)))
    assert _main(gate, labels) == gate.EXIT_OK
    capsys.readouterr()
    assert _main(gate, labels, "--threshold", "0.9") == gate.EXIT_NOT_CALIBRATED
    assert judge.TRAJECTORY in capsys.readouterr().err


# ---------------------------------------------------------------------------
# --dry: validate the labels, measure nothing, touch no database
# ---------------------------------------------------------------------------


def test_dry_validates_the_labels_with_no_database(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The human self-check: the SAME validation path as a real run, with no connection at all."""
    _no_database(monkeypatch, gate)
    assert _main(gate, _labels_file(tmp_path, 40), "--dry") == gate.EXIT_OK
    out = capsys.readouterr().out
    assert "dry run" in out
    assert "NO database" in out
    assert "clear the 40-turn floor" in out


def test_dry_prints_no_agreement_number(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """--dry must never look like a result: it has not read a single verdict."""
    _no_database(monkeypatch, gate)
    assert _main(gate, _labels_file(tmp_path, 40), "--dry") == gate.EXIT_OK
    out = capsys.readouterr().out
    assert "matched" not in out  # no table
    assert "0.80" not in out  # no threshold, no score
    assert "measured NOTHING" in out


def test_dry_shows_the_distribution_and_warns_about_a_one_sided_dimension(
    gate: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A valid file can still be USELESS: a dimension labelled all-pass cannot catch a missed failure, and
    one labelled all-fail cannot catch a false positive. --dry says so before the database is involved."""
    _no_database(monkeypatch, gate)
    assert _main(gate, _labels_file(tmp_path, 40, trajectory="fail"), "--dry") == gate.EXIT_OK
    out = capsys.readouterr().out
    assert "trajectory       pass=0    fail=40" in out
    assert "FALSE POSITIVES" in out
    assert "no pass label" in out


# ---------------------------------------------------------------------------
# the documented default path and the README the human follows
# ---------------------------------------------------------------------------


def test_the_default_label_path_is_the_documented_one(gate: ModuleType) -> None:
    """The path the harness reads by default is the path the README tells the human to fill in."""
    assert gate.DEFAULT_LABELS == ROOT / "tests" / "evaluations" / "judge_calibration.jsonl"
    assert README.is_file()
    text = README.read_text(encoding="utf-8")
    assert "judge_calibration.jsonl" in text
    assert "judge_calibrate.py" in text
    for word in ("request_id", "pass", "fail", "abstain", "0.80"):
        assert word in text
