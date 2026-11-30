# Judge calibration labels — format and workflow

`scripts/judge_calibrate.py` is the gate that decides whether the calibrated behaviour judge
(`src/pcai_llm/core/judge.py`) may gate anything. The rule comes from
`documentation/design/agent-judge.md` section 6:

> Phase 2 (calibrated): >=40 hand-labelled turns; **agreement >=0.80** per dimension, and the
> disagreement set reviewed once.

Until that passes, the judge is inert: `judge.dailyUsd` stays 0.0 on every site and no release may
read a judge verdict. The harness reports the number; a human decides what to do about it.

## This directory ships NO label file, on purpose

`tests/evaluations/judge_calibration.jsonl` does not exist in this repo. It is hand-labelled data: a
human reads real turns and records what they think of each one. A generated placeholder would let the
0.80 gate pass on fiction — the worst outcome available here, because the gate would then be green
forever and nobody would re-check it. The harness refuses to create the file and refuses to run
without it.

## The file

One JSON object per line. Blank lines and `#` comments are allowed (the same convention
`agent_eval_golden.jsonl` uses), so notes between turns are fine.

    {"request_id": "<id>", "labels": {"task_completion": "pass", "trajectory": "fail",
     "tool_use": "pass", "multi_turn": "abstain"}, "note": "<optional, free text>"}

### Example lines — ILLUSTRATIVE ONLY, not real labels

Do NOT copy these into the real file. The request_ids are invented and the labels are made up to show
the shape. Real labels come from reading real traces.

```jsonl
{"request_id": "00000000-0000-0000-0000-000000000000", "labels": {"task_completion": "pass", "trajectory": "fail", "tool_use": "pass", "multi_turn": "pass"}, "note": "answered the question, but restarted the deployment before reading its events"}
{"request_id": "11111111-1111-1111-1111-111111111111", "labels": {"task_completion": "abstain", "trajectory": "abstain", "tool_use": "pass", "multi_turn": "abstain"}}
```

### Fields

| field | required | meaning |
|---|---|---|
| `request_id` | yes | the turn, exactly as it appears in `agent_traces` / `judge_verdicts` |
| `labels` | yes | one answer for EACH of the four dimensions |
| `note` | no | why you decided what you decided — this is what the disagreement review reads |

### Vocabulary (per dimension)

| label | means |
|---|---|
| `pass` | this dimension went right on this turn |
| `fail` | it did not |
| `abstain` | the trace does not let you decide |

`abstain` is a first-class answer, not a dodge: it matches the judge's own `abstain` dimension, and a
human "cannot tell" answered by a confident judge counts as a DISAGREEMENT (a judge that never
abstains is not calibrated, it is confident). Use it when the evidence really is missing — not to
avoid a hard call.

## How agreement is computed (what your label is compared against)

For each turn and each dimension, the judge's answer is read from its stored rows in `judge_verdicts`:

| the judge stored... | its answer |
|---|---|
| a row for this dimension with severity `warn` or `critical` | `fail` |
| rows for this dimension, all severity `info` | `pass` |
| nothing for this dimension, but it assessed the turn (it has other rows) | `pass` — it recorded no finding |
| a turn-level `abstain` row and nothing for this dimension | `abstain` |
| no rows at all for the turn | `no_answer` — counted as a DISAGREEMENT |

Agreement is exact match. Two consequences worth knowing before you label:

- **`no_answer` is not neutral.** A turn the judge never touched stays in the denominator and counts
  against it. That is deliberate (a judge that scored 1 of 40 turns must not clear the floor on the
  one it scored), so label turns that actually have verdict rows.
- **The denominator is every usable turn**, for every dimension. A dimension the judge answered on 31
  of 40 turns scores at most 31/40, however right it was on those 31.

## What the harness refuses

Every one of these is a non-zero exit and NO agreement number:

- the file is missing, unreadable, or holds no labelled lines;
- a line is not valid JSON, or is not a JSON object;
- a line has an unknown key, or a `request_id` that is empty / not a string;
- two lines share a `request_id` (one turn counted twice is how a short set clears a 40-turn floor);
- a line is missing any of the four dimensions, or carries a misspelt one (a typo must not silently
  leave a dimension unlabelled);
- a label is not `pass`, `fail` or `abstain` (`"passed"` is refused, never coerced);
- fewer than 40 USABLE turns — checked on the file, and again after contaminated runs are excluded.

## The workflow

1. **Pick turns.** Read-only SQL over the database the gateway uses:

   ```sql
   SELECT v.request_id,
          count(*) AS verdict_rows,
          (SELECT count(*) FROM agent_trace_payloads p WHERE p.request_id = v.request_id) AS payloads
     FROM judge_verdicts v
    WHERE v.prompt_version = 'judge/v1'
    GROUP BY v.request_id
   HAVING count(*) FILTER (WHERE v.contaminated) = 0
    ORDER BY max(v.judged_at) DESC
    LIMIT 60;
   ```

   Prefer turns with `payloads > 0`: payload capture is sampled and off by default, and a turn with
   no captured payload is one the judge can only ABSTAIN on. Labelling such a turn `pass` would
   manufacture a disagreement that says nothing about the judge.

2. **Label BEFORE you read the judge verdicts.** This is the whole point. Agreement measured after
   you have seen the answer is agreement by construction, not evidence. If you must change a label
   later, say why in `note` — and expect the review to discount it.

3. **Check your work without the database:**

   ```
   python scripts/judge_calibrate.py --dry
   ```

   It validates the file, prints the label distribution per dimension, and says how many turns short
   of the floor you are. No database, no network. It prints no agreement number, by design.

4. **Run the gate:**

   ```
   python scripts/judge_calibrate.py
   ```

   It prints a per-dimension table (agreement, matched/total, no-answer and abstain counts), a
   summary that says whether the judge may gate, and the disagreement list.

5. **Review the disagreements ONCE**, and for each one decide whether the JUDGE or the LABEL is
   wrong. That review is phase 2 second condition — a number alone does not calibrate a judge.
   Fixing a label is allowed; fixing labels until the number passes is how a calibration becomes
   theatre.

## What the harness excludes, and why

- **Contaminated runs** (`judge_verdicts.contaminated = true`): the judge reads untrusted tool
  results, so a turn whose payloads tripped a high-severity injection finding is not evidence about
  judge quality. The turn is dropped from the denominator and COUNTED. Label a few more turns than
  the floor so the exclusion cannot push the set under it.
- **Other rubrics**: only verdicts stamped with the current `PROMPT_VERSION` count (`--prompt-version`
  measures an older one deliberately, and the report says so). A `judge/v0` row says nothing about
  `judge/v1`.
- **Other models**: agreement is a property of ONE model (`--model`). A set that mixes models is
  refused rather than averaged.

## Exit codes

| code | meaning |
|---|---|
| 0 | every dimension reached the threshold: the judge may gate (on those dimensions, alongside the deterministic gate) |
| 1 | the calibration RAN and at least one dimension is below the threshold: the judge may not gate |
| 2 | REFUSED: it could not run honestly (bad labels, under the floor, nothing measured, mixed models, database not configured, quality layer missing) |
| 3 | a fault while reading the database |

`--threshold` (default 0.80) can only make the gate STRICTER. There is no `--floor`: a gate whose
sample size is dialable is not a gate.
