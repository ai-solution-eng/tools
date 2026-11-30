#!/usr/bin/env python3
"""The judge CALIBRATION harness: does the judge agree with a human?

WHY THIS EXISTS (2026-11-24, B1 commit 3). `core/judge.py` (commit 1) scores one turn into cited
`Verdict`s; `scripts/judge_sweep.py` (commit 2) runs it over recorded turns and writes `judge_verdicts`.
Neither answers the one question that decides whether the judge may GATE anything: does it agree with a
human? `documentation/design/agent-judge.md` section 6 makes that a hard gate --

    Phase 2 (calibrated): >=40 hand-labelled turns; agreement >=0.80 per dimension, and the disagreement
    set reviewed once.

-- and section 2 says why: a judge that is wrong is worse than no judge, because a number that LOOKS like
evidence launders a bad change into a green build. Until this harness passes, the judge is inert
(`judge.dailyUsd` stays 0.0 on every site) and no release may read a verdict.

THE LABEL FILE IS NOT SHIPPED, ON PURPOSE. tests/evaluations/judge_calibration.jsonl must be filled in by a
human reading real turns; this repo deliberately contains no such file, and this harness will not create one.
A fabricated fixture would let the 0.80 gate pass on fiction -- the worst outcome available here, because
the gate would then be green forever and nobody would ever re-check it. tests/evaluations/
README-judge-calibration.md documents the format and the workflow for the human; its example lines are
marked illustrative and are NOT valid labels.

THE AGREEMENT RULE (the part that is easy to get wrong). For each labelled turn and each of core/judge's
four dimensions, the judge's ANSWER is derived from its STORED verdict rows:

    a row for that dimension with severity warn|critical   -> FAIL
    rows for that dimension, all severity info             -> PASS
    no row for that dimension, a turn-level `abstain` row  -> ABSTAIN
    no row for that dimension, the turn was assessed       -> PASS (the judge recorded no finding there)
    no row at all (the judge stored nothing for the turn)  -> NO_ANSWER

and agreement is EXACT MATCH against the human's label (pass|fail|abstain). The fourth line is the subtle one:
the harness must measure the judge's JUDGEMENT, not its verbosity. A judge that reports only findings is
asserting "nothing wrong" about the dimensions it did not mention, and reading that omission as NO_ANSWER would
score it ~0 on every clean turn and block a perfectly calibrated judge forever. NO_ANSWER is reserved for a
turn the judge did not assess at all -- and THAT is the fail-closed case. Two consequences are deliberate:

  * NO_ANSWER IS NOT AGREEMENT and it stays in the DENOMINATOR. A judge that scored 1 of 40 turns must not
    clear the floor on the one it scored; excluding silent turns would let an unrun judge look perfect. So
    the denominator is every USABLE labelled turn, always, and the table prints the no-answer count beside
    the score so a low number is explainable rather than mysterious.
  * A HUMAN `abstain` IS A FIRST-CLASS LABEL and matches only a judge ABSTAIN. Design section 6: abstention
    is a legitimate outcome and its RATE is a calibration metric -- a judge that never abstains is not
    calibrated, it is confident. But a human "I cannot tell" answered by a confident judge is a
    DISAGREEMENT, not a pass.

THE CONTAMINATION EXCLUSION (design section 4, and the residual HANDOFF names). The judge reads untrusted
tool results; core/judge.py flags every verdict from a turn whose payloads tripped a HIGH-severity injection
finding with contaminated=true. Such a run is not evidence about judge quality -- the attacker's text may
have steered it -- so the turn is dropped from the DENOMINATOR and COUNTED. Contamination is read over ALL
of the turn's rows, before the prompt-version filter: a contaminated run is not evidence for ANY rubric.

THE FLOOR AND THE THRESHOLD ARE CONSTANTS, NOT KNOBS. MIN_LABELLED_TURNS (40) and AGREEMENT_FLOOR (0.80)
are the design's numbers. Only the threshold has a flag, and it may only TIGHTEN: a value below 0.80 is
refused by argparse, because honouring it would exit 0 and print "the judge may gate" while measuring against
a bar the design never ratified (lowering the floor is a code change to AGREEMENT_FLOOR, so it shows up in
review). There is deliberately no --floor flag for the same reason in the other direction: a gate whose
sample size is dialable is not a gate. --dry exists so the human can check their work
with NO database and no network, through the SAME validation path the real run uses.

FAIL LOUDLY, NEVER SILENTLY PASS. A missing, malformed, duplicated or partial label file, a set under the
floor (before OR after contamination exclusion), verdicts that all belong to another rubric, or a mixed-model
set are all REFUSALS that print no agreement table at all: a calibration that cannot run must never be
readable as a calibration that passed. The one thing this script will not do is print a number it cannot
stand behind.

WHAT IT DOES NOT DO: no INSERT (every statement is a SELECT), no model call, no setting is changed, and it
never gates a release itself -- it REPORTS whether the judge has cleared the floor, for the human to act on.

WHERE TO RUN IT: scripts/ is NOT baked into the gateway image, so run it from a checkout that can reach the
database (the gateway's own PCAI_LLM_DATABASE_URL or PCAI_LLM_DB_*, via Database._connect_kwargs -- the same
config path scripts/agent_eval_report.py and scripts/judge_sweep.py use, never a second copy).

USAGE:

  python scripts/judge_calibrate.py --dry            # validate the label file; no database, no network
  python scripts/judge_calibrate.py                  # the gate: 0.80 per dimension against >=40 turns
  python scripts/judge_calibrate.py --threshold 0.9  # a stricter gate
  python scripts/judge_calibrate.py --prompt-version judge/v1 --model qwen3-8b

Exit codes: 0 = the judge cleared the floor on every dimension (it may gate); 1 = the calibration RAN and at
least one dimension is below the threshold (it may not gate); 2 = REFUSED -- the calibration could not run
honestly (bad labels, under the floor, nothing measured, mixed models, database not configured, or the
quality layer missing); 3 = a FAULT while reading the database. 3 is separate from 1 on purpose: "the judge
is not calibrated" and "the harness could not read the verdicts" are different facts, and only the first is a
statement about the judge.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pcai_llm.core import judge  # noqa: E402
from pcai_llm.db import Database  # noqa: E402

# --- the design's numbers (agent-judge.md section 6) ------------------------
# The floor is TURNS, not rows: four dimension labels per turn, so 40 turns is 160 human decisions. It is a
# constant and not a flag: a gate whose sample size is dialable is not a gate, and lowering it is exactly the
# pressure a failing judge creates.
MIN_LABELLED_TURNS = 40
# Agreement is per DIMENSION and never averaged into one number: the four dimensions fail differently (design
# section 3), and a judge that is good at tool use and bad at task completion must not hide behind a mean.
# Only the threshold is a flag, and only because a STRICTER gate is a safe thing to ask for.
AGREEMENT_FLOOR = 0.80

# --- the label vocabulary --------------------------------------------------
# The human's answer for ONE dimension. Deliberately the same words core/judge.py uses for the judge's
# outcomes: "pass" is the absence of a finding (severity info), "fail" is a finding (warn/critical), and
# "abstain" is judge.ABSTAIN. A human who cannot decide writes abstain -- the harness counts it, it does not
# guess on their behalf.
PASS = "pass"
FAIL = "fail"
ABSTAIN = judge.ABSTAIN
LABEL_VOCABULARY = (PASS, FAIL, ABSTAIN)
# The vocabulary as a human reads it in a refusal message, derived from the tuple so the two cannot drift.
LABEL_VOCABULARY_TEXT = ", ".join(LABEL_VOCABULARY)

# The judge's answer when it stored NO verdict for a dimension: not a vocabulary word, because it is the
# ABSENCE of an answer. It never matches a human label (see the docstring: silence is not agreement), and it
# stays in the denominator.
NO_ANSWER = "no_answer"

# Severities that mean "the judge found a problem". core/judge's vocabulary is (info, warn, critical) and
# INFO is the no-finding level -- an abstention is pinned to info precisely so no severity counter can read it
# as a warning.
FAILING_SEVERITIES = tuple(severity for severity in judge.SEVERITIES if severity != judge.INFO)

# The keys one label line may carry. Extra keys are REFUSED rather than ignored: a misspelt "note" is
# harmless, but a misspelt dimension key would silently leave that dimension unlabelled, which is the exact
# failure this format exists to prevent.
LABEL_KEYS = frozenset({"request_id", "labels", "note"})
# The documented line shape, in ONE place: every refusal can then quote the format the file must have.
LABEL_LINE_SHAPE = '{"request_id": "<id>", "labels": {"<dimension>": "<pass|fail|abstain>", ...}, "note": "<optional>"}'

# Bounds on the printed disagreement list. The review pass is meant to be ONE pass over a 40-80 turn set, so
# the cap only bites on a file far larger than the design asks for (where a huge list would be unreadable
# anyway) and the truncation is stated, never silent.
MAX_DISAGREEMENTS = 200
MAX_CLAIM_CHARS = 200

# The label file's default location: next to the other evaluation fixtures, which is where
# scripts/check_agent_eval.py reads its golden set from.
DEFAULT_LABELS = ROOT / "tests" / "evaluations" / "judge_calibration.jsonl"

# --- exit codes ------------------------------------------------------------
# 3 is separate from 1 on purpose: see the module docstring.
EXIT_OK = 0
EXIT_NOT_CALIBRATED = 1
EXIT_REFUSED = 2
EXIT_FAULT = 3

# Bound on the one connect: a gate must fail visibly rather than hang behind a wedged endpoint (the same
# reasoning as judge_sweep.CONNECT_TIMEOUT_S and tool_approval_admin.CONNECT_TIMEOUT_S).
CONNECT_TIMEOUT_S = 10.0

# --- the statements this script can issue (READ-ONLY) ----------------------
# The verdicts for the labelled turns, in ONE round trip: the label file is the bound on this read (a few
# hundred ids), and per-turn queries would turn a 40-turn calibration into a 40-statement loop. The
# prompt-version and model rules are applied in Python (judge_readings), because they are rules a test must
# pin without a database.
_VERDICTS_SQL = """
SELECT request_id, dimension, severity, claim, confidence, model, prompt_version, contaminated
  FROM judge_verdicts
 WHERE request_id = ANY($1::text[])
 ORDER BY request_id, judged_at, id
"""
# Which labelled turns were EVER traced. Not part of the agreement math -- it separates the two reasons a
# turn has no verdict: the sweep has not reached it yet (a traced turn) or the request_id is not a turn at
# all (a typo, or a trace that aged out of retention). That distinction is the difference between "run the
# sweep" and "fix your label file", which is exactly what one review pass needs to know.
_TRACED_SQL = """
SELECT DISTINCT request_id
  FROM agent_traces
 WHERE request_id = ANY($1::text[])
"""


class CommandError(Exception):
    """A failure the operator must READ: the message, and the exit code it implies."""

    def __init__(self, message: str, code: int = EXIT_REFUSED) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


# NamedTuples, not dataclasses: the repo's way to load a script in a test is
# importlib.spec_from_file_location, and on Python 3.14 a @dataclass module that was never registered in
# sys.modules breaks at class creation (dataclasses resolves the module namespace). A NamedTuple has no such
# dependency, so this script stays loadable by path as well as runnable -- the same reason
# scripts/judge_sweep.py and scripts/agent_eval_report.py use them.
class Label(NamedTuple):
    """ONE hand-labelled turn: the file line, the human's four answers, and the note they left."""

    request_id: str
    labels: dict[str, str]  # dimension -> pass|fail|abstain
    note: str
    line: int  # 1-based line in the label file, so a disagreement is one edit away


class JudgeReading(NamedTuple):
    """The judge's ANSWER for one turn, derived from its stored verdict rows.

    `answers` is dimension -> pass|fail|abstain|no_answer; `notes` is the judge's own words for the
    dimensions it answered (bounded), which is what the disagreement list shows the reviewer. `verdict_rows`
    and `filtered_rows` are counts of rows CONSIDERED and rows skipped by the prompt-version/model filter:
    the second number is how an operator discovers that every stored verdict belongs to an old rubric.
    """

    answers: dict[str, str]
    notes: dict[str, str]
    contaminated: bool
    verdict_rows: int
    filtered_rows: int
    models: tuple[str, ...]


class DimensionScore(NamedTuple):
    """ONE dimension's agreement: the number the 0.80 floor is applied to."""

    dimension: str
    matched: int
    total: int  # every usable labelled turn -- NO_ANSWER stays in (see the docstring)
    no_answer: int
    judge_abstain: int
    human_abstain: int

    @property
    def agreement(self) -> float:
        """matched / total, and 0.0 for an empty set: never 1.0 by default (fail-closed)."""
        return self.matched / self.total if self.total else 0.0


class Disagreement(NamedTuple):
    """One turn x dimension where the human and the judge disagree: the review artifact."""

    request_id: str
    dimension: str
    human: str
    judge: str
    note: str
    claim: str
    line: int


class Calibration(NamedTuple):
    """The whole measurement: per-dimension scores, the exclusions, and the review list."""

    labelled: int
    usable: int
    excluded_contaminated: tuple[str, ...]
    scores: tuple[DimensionScore, ...]
    disagreements: tuple[Disagreement, ...]
    filtered_rows: int
    models: tuple[str, ...]
    unjudged: tuple[str, ...]  # usable turns the judge stored NO verdict for at all


# ---------------------------------------------------------------------------
# the label file: parsing, validation, refusal
# ---------------------------------------------------------------------------


def _object(raw: Any, where: str) -> dict[str, Any]:
    """A label line as a JSON object, or a CommandError naming the line."""
    if not isinstance(raw, dict):
        raise CommandError(f"{where}: must be a JSON OBJECT, got {type(raw).__name__}")
    return raw


def _label_value(raw: Any, dimension: str, where: str) -> str:
    """One dimension label, normalised. Case/whitespace is SPELLING, not vocabulary. PURE.

    The same rule core/judge.py applies to the model output: strip and lower FIRST, then check the closed
    vocabulary -- " Pass " is a human typing naturally, and "passed" is a different word. An unrecognised
    value is REFUSED, never coerced to the nearest known one: a coerced label is a human opinion this
    harness invented.
    """
    if not isinstance(raw, str):
        raise CommandError(
            f"{where}: labels[{dimension!r}] must be a string, got {type(raw).__name__}"
            f" (the vocabulary is {LABEL_VOCABULARY_TEXT})"
        )
    value = raw.strip().lower()
    if value not in LABEL_VOCABULARY:
        raise CommandError(
            f"{where}: labels[{dimension!r}]={raw!r} is not a label: the vocabulary is"
            f" {LABEL_VOCABULARY_TEXT}. pass = this dimension went right, fail = it did not, abstain ="
            " the trace does not let you decide."
        )
    return value


def parse_labels(text: str, *, source: str = "<labels>") -> list[Label]:
    """Parse the label text into `Label`s, or REFUSE the whole file. PURE.

    One JSON object per line, plus blank lines and `#` comments (the JSONL convention
    tests/evaluations/agent_eval_golden.jsonl uses, so the human can leave notes between turns). EVERY
    refusal names the file and the 1-based LINE, because this file is edited by hand and "malformed" without
    a line number is a treasure hunt.
    A PARTIAL line is refused, not accepted: all four dimensions must be labelled. Accepting three would
    compute agreement over a denominator the operator cannot see, and "40 turns" would quietly mean fewer
    than 40 labels for one dimension. A duplicate request_id is refused for the same reason: it would count
    one turn twice, which is how a 39-turn set clears a 40-turn floor.
    """
    labels: list[Label] = []
    seen: dict[str, int] = {}
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        where = f"{source}:{number}"
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CommandError(f"{where}: not valid JSON ({exc.msg} at column {exc.colno})") from exc
        item = _object(raw, where)
        unknown = sorted(set(item) - LABEL_KEYS)
        if unknown:
            raise CommandError(f"{where}: unknown key(s) {unknown}. A line is {LABEL_LINE_SHAPE}")
        request_id = item.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise CommandError(f"{where}: request_id must be a non-empty string, got {request_id!r}")
        request_id = request_id.strip()
        if request_id in seen:
            raise CommandError(
                f"{where}: duplicate request_id {request_id!r} (already labelled on line {seen[request_id]})"
                " -- one turn counted twice is how a short set clears a 40-turn floor"
            )
        raw_labels = item.get("labels")
        if not isinstance(raw_labels, dict):
            raise CommandError(
                f"{where}: labels must be an OBJECT of dimension -> label, got {type(raw_labels).__name__}"
            )
        misspelt = sorted(set(raw_labels) - set(judge.DIMENSIONS))
        if misspelt:
            dimensions = ", ".join(judge.DIMENSIONS)
            raise CommandError(
                f"{where}: unknown dimension(s) {misspelt}. The dimensions are {dimensions}; a misspelt key"
                " is refused rather than ignored, because ignoring it would silently leave that dimension"
                " unlabelled."
            )
        missing = [dimension for dimension in judge.DIMENSIONS if dimension not in raw_labels]
        if missing:
            names = ", ".join(missing)
            raise CommandError(
                f"{where}: missing label(s) for {names} -- every line labels all four dimensions (write"
                " abstain when the trace does not let you decide)"
            )
        note = item.get("note", "")
        if not isinstance(note, str):
            raise CommandError(f"{where}: note must be a string, got {type(note).__name__}")
        seen[request_id] = number
        labels.append(
            Label(
                request_id=request_id,
                labels={
                    dimension: _label_value(raw_labels[dimension], dimension, where) for dimension in judge.DIMENSIONS
                },
                note=note.strip(),
                line=number,
            )
        )
    if not labels:
        raise CommandError(
            f"{source}: no labelled turns found (blank lines and comment lines only). A line is {LABEL_LINE_SHAPE}"
        )
    return labels


def load_labels(path: Path) -> list[Label]:
    """Read and validate the label file. REFUSES rather than creating or guessing. PURE apart from one read.

    A missing file is the NORMAL state of this repo (the labels are human work, not shipped data), so the
    message says what to do rather than just what is wrong -- and it never writes a template, because a
    generated template full of plausible-looking labels is the failure mode this harness exists to prevent.
    """
    if not path.is_file():
        raise CommandError(
            f"the label file is missing: {path}\n"
            "This is EXPECTED on a fresh checkout: tests/evaluations/judge_calibration.jsonl is hand-labelled"
            f" data and is deliberately not shipped. Label {MIN_LABELLED_TURNS}+ turns (see"
            " tests/evaluations/README-judge-calibration.md for the format and the workflow), or point"
            " --labels at an existing file. This harness will NOT create the file: a placeholder that lets"
            " the 0.80 gate pass would be worse than no gate at all."
        )
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise CommandError(
            f"the label file {path} is not valid UTF-8 ({exc.reason} at byte {exc.start}): re-save it as UTF-8"
            " (the file is edited by hand, and a Latin-1 save would otherwise surface as an internal fault)."
        ) from exc
    except OSError as exc:
        raise CommandError(f"cannot read the label file {path}: {exc}") from exc
    return parse_labels(text, source=str(path))


# ---------------------------------------------------------------------------
# the judge side: stored verdict rows -> ONE answer per dimension
# ---------------------------------------------------------------------------


def _field(row: Any, name: str, default: Any = None) -> Any:
    """Read one column from a verdict row (dict, asyncpg Record, or object).

    The same tolerant reader core/judge.py and scripts/judge_sweep.py use, so a fake-DB row, a dict and a
    real Record are all the same evidence.
    """
    getter = getattr(row, "get", None)
    if callable(getter):
        try:
            return getter(name, default)
        except TypeError:  # pragma: no cover - a .get() without a default arg
            pass
    return getattr(row, name, default)


def _text(row: Any, name: str) -> str:
    """One column as text (NULL and a missing column are both empty)."""
    value = _field(row, name, "")
    return "" if value is None else str(value)


def _one_line(text: Any, cap: int = MAX_CLAIM_CHARS) -> str:
    """Collapse to one line and hard-cap with a marker (never silently). PURE."""
    flat = " ".join("" if text is None else str(text).split())
    if len(flat) <= cap:
        return flat
    return flat[: cap - 3] + "..."


def _render_rows(rows: Sequence[Any]) -> str:
    """The judge words for one dimension, bounded: severity, confidence, claim. PURE."""
    parts: list[str] = []
    for row in rows[:3]:
        severity = _text(row, "severity").strip() or "?"
        claim = _one_line(_text(row, "claim")) or "(no claim text)"
        confidence = _field(row, "confidence", None)
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
            parts.append(f"{severity} conf={float(confidence):.2f}: {claim}")
        else:
            parts.append(f"{severity}: {claim}")
    if len(rows) > 3:
        parts.append(f"... {len(rows) - 3} more row(s)")
    return " | ".join(parts)


def _answer(rows: Sequence[Any]) -> str:
    """ONE dimension answer from that dimension rows: fail if any finding, else pass. PURE."""
    if any(_text(row, "severity").strip().lower() in FAILING_SEVERITIES for row in rows):
        return FAIL
    return PASS


def judge_readings(
    rows: Iterable[Any],
    *,
    request_ids: Sequence[str],
    prompt_version: str = judge.PROMPT_VERSION,
    model: str = "",
) -> dict[str, JudgeReading]:
    """Every labelled turn reading, keyed by request_id. PURE (no I/O, no clock, no model).

    THE RULES, in the order they are applied:

    1. CONTAMINATION IS READ FIRST, over every row for the turn and BEFORE the prompt-version/model filter.
       A turn whose payloads tripped a HIGH-severity injection finding is not evidence about judge quality
       for ANY rubric, so a contaminated row from an old rubric still disqualifies the turn.
    2. THE FILTER. A verdict answers the CURRENT rubric question only if the current rubric produced it: a
       judge/v0 row says nothing about judge/v1. Rows from another prompt_version or another model are
       skipped and COUNTED (filtered_rows), because the usual cause of an empty measurement is a rubric
       bump that invalidated every stored verdict, and the operator must be able to see that.
    3. THE ANSWER PER DIMENSION. A row for the dimension wins (warn|critical = FAIL, info = PASS). With no
       row for it, a turn-level `abstain` row means ABSTAIN; with neither, NO_ANSWER. The order matters:
       the judge may abstain on one dimension and score another, and letting a turn-level abstain erase a
       real finding would turn a partially-assessed turn into an unassessed one.

    A turn with NO rows at all still gets a reading (all NO_ANSWER): the caller must never LOSE a labelled
    turn, because a dropped turn is a silently smaller denominator.
    """
    wanted = set(request_ids)
    grouped: dict[str, list[Any]] = {request_id: [] for request_id in wanted}
    for row in rows or ():
        request_id = _text(row, "request_id").strip()
        if request_id in wanted:
            grouped[request_id].append(row)
    return {
        request_id: _reading(grouped[request_id], prompt_version=prompt_version, model=model)
        for request_id in request_ids
    }


def _reading(rows: Sequence[Any], *, prompt_version: str, model: str) -> JudgeReading:
    """ONE turn reading from its stored rows. PURE. See judge_readings for the rules."""
    # Rule 1: contamination over ALL rows, before any filter.
    contaminated = any(bool(_field(row, "contaminated", False)) for row in rows)
    considered: list[Any] = []
    filtered = 0
    for row in rows:
        if prompt_version and _text(row, "prompt_version").strip() != prompt_version:
            filtered += 1
            continue
        if model and _text(row, "model").strip() != model:
            filtered += 1
            continue
        considered.append(row)
    # Rule 3: per-dimension rows first, then the turn-level abstain, then the assessed-turn omission.
    by_dimension: dict[str, list[Any]] = {dimension: [] for dimension in judge.DIMENSIONS}
    abstain_rows: list[Any] = []
    findings = 0
    for row in considered:
        dimension = _text(row, "dimension").strip().lower()
        if dimension in by_dimension:
            by_dimension[dimension].append(row)
            findings += 1
        elif dimension == ABSTAIN:
            abstain_rows.append(row)
    answers: dict[str, str] = {}
    notes: dict[str, str] = {}
    for dimension in judge.DIMENSIONS:
        dimension_rows = by_dimension[dimension]
        if dimension_rows:
            answers[dimension] = _answer(dimension_rows)
            notes[dimension] = _render_rows(dimension_rows)
        elif abstain_rows:
            answers[dimension] = ABSTAIN
            notes[dimension] = _render_rows(abstain_rows)
        elif findings:
            # The judge ASSESSED this turn (it emitted at least one dimension verdict) and recorded no
            # finding for this dimension: that is its PASS, not a missing answer. Reading an omission as
            # NO_ANSWER would make the harness measure the judge's VERBOSITY -- a findings-only judge would
            # score ~0 on every clean turn and could never clear 0.80, however right it was.
            answers[dimension] = PASS
            notes[dimension] = "(no finding recorded for this dimension; the judge assessed the turn)"
        else:
            answers[dimension] = NO_ANSWER
            notes[dimension] = ""
    models: list[str] = []
    for row in considered:
        name = _text(row, "model").strip()
        if name and name not in models:
            models.append(name)
    return JudgeReading(
        answers=answers,
        notes=notes,
        contaminated=contaminated,
        verdict_rows=len(considered),
        filtered_rows=filtered,
        models=tuple(models),
    )


# ---------------------------------------------------------------------------
# the agreement math (PURE: this is the number the 0.80 gate is applied to)
# ---------------------------------------------------------------------------


def _no_reading() -> JudgeReading:
    """The reading of a turn nobody supplied: NO_ANSWER everywhere.

    Fail-closed on purpose: a missing reading must read as "the judge said nothing", never as agreement.
    """
    return JudgeReading(
        answers=dict.fromkeys(judge.DIMENSIONS, NO_ANSWER),
        notes={},
        contaminated=False,
        verdict_rows=0,
        filtered_rows=0,
        models=(),
    )


def score(labels: Sequence[Label], readings: Mapping[str, JudgeReading]) -> Calibration:
    """Compare human labels to judge answers: per-dimension agreement plus the review list. PURE.

    THE DENOMINATOR IS EVERY USABLE TURN, for every dimension -- never "the turns this dimension answered".
    That is the fail-closed rule of this harness: a judge that answered 1 of 40 turns must score 1/40 on that
    dimension, not 1/1. NO_ANSWER is counted in `no_answer` and never in `matched`.

    A contaminated turn is dropped WHOLE (all four dimensions): the run is not evidence about any of them,
    and dropping only the disagreeing dimensions would let contamination be used to RAISE the score.
    """
    excluded: list[str] = []
    usable: list[Label] = []
    for label in labels:
        reading = readings.get(label.request_id)
        if reading is not None and reading.contaminated:
            excluded.append(label.request_id)
            continue
        usable.append(label)
    matched = {dimension: 0 for dimension in judge.DIMENSIONS}
    no_answer = {dimension: 0 for dimension in judge.DIMENSIONS}
    judge_abstain = {dimension: 0 for dimension in judge.DIMENSIONS}
    human_abstain = {dimension: 0 for dimension in judge.DIMENSIONS}
    disagreements: list[Disagreement] = []
    filtered_rows = 0
    models: list[str] = []
    unjudged: list[str] = []
    for label in usable:
        reading = readings.get(label.request_id)
        if reading is None:
            reading = _no_reading()
        filtered_rows += reading.filtered_rows
        for name in reading.models:
            if name not in models:
                models.append(name)
        if all(reading.answers.get(dimension, NO_ANSWER) == NO_ANSWER for dimension in judge.DIMENSIONS):
            unjudged.append(label.request_id)
        for dimension in judge.DIMENSIONS:
            human = label.labels[dimension]
            answer = reading.answers.get(dimension, NO_ANSWER)
            if human == ABSTAIN:
                human_abstain[dimension] += 1
            if answer == ABSTAIN:
                judge_abstain[dimension] += 1
            if answer == NO_ANSWER:
                no_answer[dimension] += 1
            if human == answer:
                matched[dimension] += 1
            else:
                disagreements.append(
                    Disagreement(
                        request_id=label.request_id,
                        dimension=dimension,
                        human=human,
                        judge=answer,
                        note=label.note,
                        claim=reading.notes.get(dimension, ""),
                        line=label.line,
                    )
                )
    scores = tuple(
        DimensionScore(
            dimension=dimension,
            matched=matched[dimension],
            total=len(usable),
            no_answer=no_answer[dimension],
            judge_abstain=judge_abstain[dimension],
            human_abstain=human_abstain[dimension],
        )
        for dimension in judge.DIMENSIONS
    )
    return Calibration(
        labelled=len(labels),
        usable=len(usable),
        excluded_contaminated=tuple(excluded),
        scores=scores,
        disagreements=tuple(disagreements),
        filtered_rows=filtered_rows,
        models=tuple(models),
        unjudged=tuple(unjudged),
    )


def below_floor(calibration: Calibration, threshold: float = AGREEMENT_FLOOR) -> tuple[str, ...]:
    """The dimensions under the threshold, in report order. PURE. Empty means the judge may gate."""
    return tuple(score.dimension for score in calibration.scores if score.agreement < threshold)


def require_floor(usable: int, *, labelled: int, excluded: int = 0) -> None:
    """Refuse a set under the design floor. PURE. A real run calls this TWICE.

    Once on the LABELS, before any database work (a half-labelled file must fail without a connection -- and
    that is what --dry proves), and again on the USABLE count after contamination exclusion. The second call
    is the one that matters: the floor is on turns that are actually evidence, and contamination can only
    lower the count.
    """
    if usable >= MIN_LABELLED_TURNS:
        return
    short = MIN_LABELLED_TURNS - usable
    needed = "is" if short == 1 else "are"
    detail = f"{labelled} labelled turn(s)"
    if excluded:
        detail += f", {excluded} excluded as contaminated"
        remedy = (
            " Contaminated runs are excluded from calibration (design section 4), so label MORE turns than"
            " the floor: the exclusion must not be able to push the set under it."
        )
    else:
        remedy = (
            f" Label {short} more turn(s) in the label file (see"
            " tests/evaluations/README-judge-calibration.md) and re-run."
        )
    raise CommandError(
        f"REFUSED: {usable} usable labelled turn(s) ({detail}) -- the design floor is {MIN_LABELLED_TURNS}"
        f" (agent-judge.md section 6 phase 2), so {short} more {needed} needed. NO agreement was computed:"
        " a calibration that cannot run must not be readable as one that passed." + remedy
    )


def require_measured(calibration: Calibration, *, prompt_version: str = "") -> None:
    """Refuse when the judge stored NO verdict for ANY usable turn. PURE.

    "Agreement 0.000" would be a LIE here: nothing was measured. The usual cause is a rubric bump that
    filtered every stored verdict out, so the message names the filter and the sweep that fills the table.
    """
    if len(calibration.unjudged) < calibration.usable:
        return
    filter_note = f" at prompt_version={prompt_version}" if prompt_version else ""
    raise CommandError(
        f"REFUSED: judge_verdicts holds NO verdict{filter_note} for any of the {calibration.usable} usable"
        f" labelled turn(s); {calibration.filtered_rows} row(s) were filtered out as another rubric or model."
        " Agreement cannot be measured against nothing: run scripts/judge_sweep.py over these turns with the"
        " current rubric, then re-run this gate."
    )


def require_one_model(calibration: Calibration, *, requested: str = "") -> None:
    """Refuse a set that mixes judge models (unless the operator named one). PURE.

    The design picks the CHEAPEST model that clears the floor (agent-judge.md section 5), so agreement is a
    property of ONE model. Averaging two models into one number hides a model swap -- and a swap is exactly
    when the floor has to be re-measured.
    """
    if requested or len(calibration.models) <= 1:
        return
    names = ", ".join(calibration.models)
    raise CommandError(
        f"REFUSED: these turns were judged by {len(calibration.models)} different models ({names})."
        " Agreement is a property of ONE model: re-run with --model <name> to calibrate a specific model."
    )


# ---------------------------------------------------------------------------
# the report: a table, ONE review pass, and the verdict line
# ---------------------------------------------------------------------------


def _disagreement_lines(disagreements: Sequence[Disagreement]) -> list[str]:
    """The review artifact: bounded, and readable without the rest of the report. PURE."""
    if not disagreements:
        return ["DISAGREEMENTS: none -- the judge agreed with every label on every dimension."]
    lines = [
        (
            f"DISAGREEMENTS: {len(disagreements)} -- review them ONCE (design section 6 phase 2). For each"
            " one, decide whether the JUDGE or the LABEL is wrong. Do NOT relabel a turn to launder a"
            " disagreement: a label changed after reading the judge answer is agreement by construction,"
            " not evidence."
        ),
    ]
    for item in disagreements[:MAX_DISAGREEMENTS]:
        lines.append(
            f"  [labels:{item.line}] {item.request_id}  {item.dimension:<16} human={item.human:<8} judge={item.judge}"
        )
        lines.append(f"      judge: {item.claim or '(no verdict stored for this dimension)'}")
        if item.note:
            lines.append(f"      note:  {_one_line(item.note)}")
    if len(disagreements) > MAX_DISAGREEMENTS:
        hidden = len(disagreements) - MAX_DISAGREEMENTS
        lines.append(
            f"  ... {hidden} more disagreement(s) not shown (cap {MAX_DISAGREEMENTS}): a set this bad needs"
            " the rubric or the sweep fixed before review."
        )
    return lines


def report_lines(
    calibration: Calibration,
    *,
    labels_path: str,
    prompt_version: str,
    model: str,
    threshold: float,
    untraced: Sequence[str] = (),
) -> list[str]:
    """The result: exclusions, the per-dimension table, the review list. PURE.

    Nothing here decides the exit code (below_floor does): this is the artifact the operator reads, and the
    summary is worded so a partial pass cannot be quoted as a pass -- "the judge may NOT gate" is in the same
    paragraph as the number.
    """
    lines = [
        f"judge_calibrate: {labels_path}",
        (
            f"  labelled={calibration.labelled}  usable={calibration.usable}"
            f"  contaminated_excluded={len(calibration.excluded_contaminated)}"
        ),
        (
            f"  rubric: prompt_version={prompt_version}  model={model or '(any)'}"
            f"  threshold={threshold:.2f}  floor={MIN_LABELLED_TURNS} usable turns"
        ),
    ]
    if prompt_version != judge.PROMPT_VERSION:
        lines.append(
            f"  NOTE: prompt_version={prompt_version} is NOT the current rubric ({judge.PROMPT_VERSION}):"
            " this measures an OLD rubric, not the judge as it ships."
        )
    if calibration.excluded_contaminated:
        lines.append(
            f"  excluded: {len(calibration.excluded_contaminated)} contaminated turn(s) -- a run the attacker"
            " could steer is not evidence about judge quality (design section 4)"
        )
    if calibration.filtered_rows:
        lines.append(
            f"  filtered: {calibration.filtered_rows} verdict row(s) from another prompt_version or model --"
            " not an answer to this rubric question"
        )
    if calibration.unjudged:
        lines.append(
            f"  not judged: {len(calibration.unjudged)} of {calibration.usable} usable turn(s) have NO verdict"
            " row -- counted as DISAGREEMENT (silence is not agreement; run scripts/judge_sweep.py)"
        )
    if untraced:
        shown = ", ".join(untraced[:5]) + ("..." if len(untraced) > 5 else "")
        lines.append(
            f"  untraced: {len(untraced)} labelled request_id(s) have no agent_traces row (a typo, or a"
            f" trace aged out of retention): {shown}"
        )
    lines.append("")
    lines.append("  dimension        agree  matched  turns  no-ans  j-abst  h-abst  result")
    for dimension_score in calibration.scores:
        matched = f"{dimension_score.matched}/{dimension_score.total}"
        result = "pass" if dimension_score.agreement >= threshold else f"BELOW {threshold:.2f}"
        lines.append(
            f"  {dimension_score.dimension:<16}{dimension_score.agreement:>7.3f}{matched:>9}"
            f"{dimension_score.total:>7}{dimension_score.no_answer:>8}"
            f"{dimension_score.judge_abstain:>8}{dimension_score.human_abstain:>8}  {result}"
        )
    lines.append(
        "  (j-abst = the judge abstained, h-abst = the human wrote abstain, no-ans = the judge stored no verdict)"
    )
    lines.append("")
    below = below_floor(calibration, threshold)
    if below:
        below_text = ", ".join(below)
        cleared = [item.dimension for item in calibration.scores if item.dimension not in below]
        cleared_text = ", ".join(cleared) if cleared else "(none)"
        lines.append(
            f"  NOT CALIBRATED: {len(below)} of {len(calibration.scores)} dimension(s) below"
            f" {threshold:.2f} -- {below_text}. The judge may NOT gate: design section 6 phase 3 requires"
            " every dimension it gates on to clear the floor."
        )
        lines.append(f"  cleared: {cleared_text}")
    else:
        lines.append(
            f"  CALIBRATED: every dimension reaches {threshold:.2f} against {calibration.usable} usable"
            " labelled turn(s). The judge may gate on these dimensions -- ALONGSIDE the deterministic gate,"
            " never instead of it (design section 6 phase 3)."
        )
    lines.append("")
    lines.extend(_disagreement_lines(calibration.disagreements))
    return lines


def dry_report(labels: Sequence[Label], *, labels_path: str) -> list[str]:
    """The --dry artifact: validate the label file, measure NOTHING. PURE.

    This is the human self-check before the database is involved: it proves the file parses, shows the label
    distribution per dimension, and names the two ways a VALID file can still be USELESS -- too few turns, or
    a dimension labelled all-pass (a judge that answers pass to everything would score 1.000 on such a set,
    which is agreement with the SET, not with the judge judgement).
    """
    unique = len({label.request_id for label in labels})
    lines = [
        f"judge_calibrate: dry run -- validating {labels_path} only (NO database, no network, no judge call)",
        f"  labelled: {len(labels)} turn(s), {unique} unique request_id(s)",
        "  labels by dimension:",
    ]
    for dimension in judge.DIMENSIONS:
        counts = Counter(label.labels[dimension] for label in labels)
        lines.append(f"    {dimension:<16} pass={counts[PASS]:<4} fail={counts[FAIL]:<4} abstain={counts[ABSTAIN]}")
        if counts[FAIL] == 0:
            lines.append(
                "        NOTE: no fail label -- this dimension can only measure the judge's FALSE POSITIVES,"
                " never a failure it missed."
            )
        if counts[PASS] == 0:
            lines.append(
                "        NOTE: no pass label -- a judge that answers fail to everything would score 1.000"
                " here. Label turns you believe went well."
            )
    if len(labels) >= MIN_LABELLED_TURNS:
        lines.append(f"  floor: {len(labels)} labelled turn(s) clear the {MIN_LABELLED_TURNS}-turn floor.")
        lines.append(
            "  next: run without --dry to read judge_verdicts and measure (needs the database). Contaminated"
            " turns are excluded, so label a few more than the floor if any turn is flagged."
        )
    else:
        short = MIN_LABELLED_TURNS - len(labels)
        lines.append(
            f"  floor: {len(labels)} of {MIN_LABELLED_TURNS} labelled turn(s) -- {short} more needed before"
            " this file can calibrate anything."
        )
    lines.append("  NOTE: --dry measured NOTHING: it never reads judge_verdicts, so this is not a result.")
    return lines


# ---------------------------------------------------------------------------
# the database: the gateway's OWN configuration, one connection, always closed
# ---------------------------------------------------------------------------


def _connection_kwargs() -> dict[str, Any]:
    """The gateway's OWN connection config (one validation point, never a copy).

    Database._connect_kwargs() is where URL-mode vs discrete-mode is validated, and it is fail-loud with the
    exact missing fields -- the same reason scripts/judge_sweep.py and scripts/agent_eval_report.py call it
    instead of re-reading the environment.
    """
    try:
        return Database._connect_kwargs()
    except RuntimeError as exc:
        raise CommandError(
            f"the database is not configured: {exc}\n"
            "Set PCAI_LLM_DATABASE_URL (the gateway's own URL) or every PCAI_LLM_DB_* variable, then re-run."
            " NOTE: scripts/ is NOT baked into the gateway image, so run this from a checkout that can reach"
            " the database."
        ) from exc


async def _open() -> asyncpg.Connection:
    """Connect with the gateway's own configuration; a fault is a readable error, not a traceback."""
    kwargs = _connection_kwargs()
    try:
        return await asyncpg.connect(timeout=CONNECT_TIMEOUT_S, **kwargs)
    except (OSError, asyncpg.PostgresError) as exc:
        raise CommandError(f"cannot connect to the database: {exc}", code=EXIT_FAULT) from exc


def _missing_quality_layer() -> CommandError:
    """The one schema fault an operator will actually hit on a fresh cluster."""
    return CommandError(
        "the quality-layer tables do not exist (judge_verdicts / agent_traces): this database has never"
        " booted a gateway that ships them, so the judge has never run. Boot the gateway once (its startup"
        " DDL creates them), run scripts/judge_sweep.py, then re-run this gate.",
        code=EXIT_REFUSED,
    )


async def _verdict_rows(conn: asyncpg.Connection, request_ids: Sequence[str]) -> list[Any]:
    """Every stored verdict for the labelled turns. READ-ONLY."""
    try:
        return list(await conn.fetch(_VERDICTS_SQL, list(request_ids)))
    except asyncpg.UndefinedTableError as exc:
        raise _missing_quality_layer() from exc
    except asyncpg.PostgresError as exc:
        raise CommandError(f"the database rejected the verdict read: {exc}", code=EXIT_FAULT) from exc


async def _traced_ids(conn: asyncpg.Connection, request_ids: Sequence[str]) -> set[str]:
    """Which labelled turns were ever traced. READ-ONLY, and a DIAGNOSTIC: never part of the math."""
    try:
        rows = await conn.fetch(_TRACED_SQL, list(request_ids))
    except asyncpg.UndefinedTableError as exc:
        raise _missing_quality_layer() from exc
    except asyncpg.PostgresError as exc:
        raise CommandError(f"the database rejected the trace read: {exc}", code=EXIT_FAULT) from exc
    return {_text(row, "request_id").strip() for row in rows}


# ---------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------


async def _run(args: argparse.Namespace) -> int:
    """Load, measure, report. The PURE parts stay pure; this only wires them to ONE read.

    THE ORDER IS THE FAIL-CLOSED CONTRACT: the label file is validated and the floor checked BEFORE the
    database is opened (so a half-labelled file fails without a connection -- which is also what --dry
    proves), contamination exclusion can only LOWER the usable count and is checked again, and no agreement
    number is printed until the run is known to be a real measurement.
    """
    path = Path(args.labels)
    labels = load_labels(path)
    if args.dry:
        print("\n".join(dry_report(labels, labels_path=str(path))))
        require_floor(len(labels), labelled=len(labels))
        return EXIT_OK
    require_floor(len(labels), labelled=len(labels))
    request_ids = [label.request_id for label in labels]
    conn = await _open()
    try:
        rows = await _verdict_rows(conn, request_ids)
        traced = await _traced_ids(conn, request_ids)
    finally:
        await conn.close()
    readings = judge_readings(rows, request_ids=request_ids, prompt_version=args.prompt_version, model=args.model)
    calibration = score(labels, readings)
    require_floor(
        calibration.usable,
        labelled=calibration.labelled,
        excluded=len(calibration.excluded_contaminated),
    )
    require_measured(calibration, prompt_version=args.prompt_version)
    require_one_model(calibration, requested=args.model)
    untraced = [request_id for request_id in request_ids if request_id not in traced]
    print(
        "\n".join(
            report_lines(
                calibration,
                labels_path=str(path),
                prompt_version=args.prompt_version,
                model=args.model,
                threshold=args.threshold,
                untraced=untraced,
            )
        )
    )
    below = below_floor(calibration, args.threshold)
    if below:
        names = ", ".join(below)
        print(
            f"judge_calibrate: NOT CALIBRATED -- {names} below {args.threshold:.2f}; the judge may not gate",
            file=sys.stderr,
        )
        return EXIT_NOT_CALIBRATED
    return EXIT_OK


# ---------------------------------------------------------------------------
# the CLI
# ---------------------------------------------------------------------------


def _threshold(value: str) -> float:
    """argparse type: a threshold that may only TIGHTEN the design floor. PURE.

    A value below AGREEMENT_FLOOR is refused rather than honoured: it would exit 0 and print "the judge may
    gate" while measuring the judge against a bar the design never ratified. Lowering the floor is a CODE
    change to AGREEMENT_FLOOR, deliberately visible in review -- not a command-line accident.
    """
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a number, got {value!r}") from exc
    if not 0.0 < number <= 1.0:
        raise argparse.ArgumentTypeError(f"must be in (0, 1], got {number}")
    if number < AGREEMENT_FLOOR:
        raise argparse.ArgumentTypeError(
            f"{number} is below the design floor {AGREEMENT_FLOOR}: --threshold may only make the gate"
            " STRICTER. Lowering the floor is a code change to AGREEMENT_FLOOR, so that it shows up in"
            " review instead of in someone history."
        )
    return number


def _non_empty(value: str) -> str:
    """argparse type: a non-empty string (an empty rubric filter would silently match everything)."""
    text = value.strip()
    if not text:
        raise argparse.ArgumentTypeError("must not be empty")
    return text


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """The CLI surface: the labels, the dry run, the threshold, the rubric and the model."""
    ap = argparse.ArgumentParser(
        prog="judge_calibrate.py",
        description=(
            "Measure the behaviour judge's agreement against hand-labelled turns. This is the gate that must"
            " pass before the judge may gate anything (documentation/design/agent-judge.md section 6)."
        ),
        epilog=(
            "Start with --dry: it validates the label file with NO database and no network. A full run needs"
            " the gateway database (PCAI_LLM_DATABASE_URL or PCAI_LLM_DB_*). scripts/ is not in the gateway"
            " image, so run this from a checkout that can reach the database."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--labels",
        default=str(DEFAULT_LABELS),
        metavar="PATH",
        help="the hand-labelled JSONL file (default tests/evaluations/judge_calibration.jsonl)",
    )
    ap.add_argument(
        "--dry",
        "--labels-only",
        dest="dry",
        action="store_true",
        help="validate the label file only: no database, no network, no judge call",
    )
    ap.add_argument(
        "--threshold",
        type=_threshold,
        default=AGREEMENT_FLOOR,
        metavar="F",
        help=(
            f"per-dimension agreement the judge must reach, in [{AGREEMENT_FLOOR:.2f}, 1]"
            f" (default {AGREEMENT_FLOOR:.2f}; the flag may only TIGHTEN the design floor)"
        ),
    )
    ap.add_argument(
        "--prompt-version",
        type=_non_empty,
        default=judge.PROMPT_VERSION,
        metavar="V",
        help=f"only count verdicts from this rubric (default: the current one, {judge.PROMPT_VERSION})",
    )
    ap.add_argument(
        "--model",
        default="",
        metavar="NAME",
        help="only count verdicts from this judge model (required when the stored rows mix models)",
    )
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entry point: parse, run, report a refusal as ONE line and an exit code. NEVER raises."""
    args = _parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except CommandError as exc:
        print(f"judge_calibrate: {exc.message}", file=sys.stderr)
        return exc.code
    except Exception as exc:
        # A fault is a line and a non-zero exit, never a traceback out of a release gate -- and never 0.
        print(f"judge_calibrate: the calibration faulted ({type(exc).__name__}: {exc})", file=sys.stderr)
        return EXIT_FAULT


if __name__ == "__main__":
    raise SystemExit(main())
