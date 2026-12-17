---
name: cross-validate
description: 'Use when doing coding, kube/cluster, or other consequential work with two or more models available, when the user asks for cross-validation, a second opinion, or an ensemble review. Implements a tiered, direction-matched ensemble and roster maintenance when a cell changes. NOT for a multi-agent audit or remediation wave (audit-wave) or for spawning/collecting teammates (agent-teams).'
---

# Cross-validate (tiered model ensemble)

## Authority order (never inverted)

1. **Machines** — dry-runs, logs, file contents, `kubectl`, tests. Models propose; machines dispose.
2. **Cross-model review** — the OTHER cell reviews this work at decision points only.
3. **Primary execution** — the task-shaped model does the work.

A model may never override a log line, a dry-run result, or a file. Agreement between models is weak evidence on shared-training facts; go to machines for load-bearing claims.

## Precondition: the ensemble only works if the cells are ANTI-CORRELATED

Two models whose failure modes overlap fail *together*, and their agreement becomes false confirmation. Before adopting a pair, check that each model's **failure** rows are the other's **strong** rows. If both fail the same things, they are one model twice — **skip the ensemble and lean on the machine layer harder.** Diagnose it from per-row benchmark data — see "Keeping the roster honest" below.

## Direction-matched reviews (do not symmetrize)

Classify each cell by posture, then pair the reviewer so its strength targets the primary's weakness:

| The primary fails by | Reviewer should be | Review targets |
|---|---|---|
| **Confident assertion** (low abstention; invents APIs/flags/paths, wrong versions) | a **calibrated/abstaining** model | unsupported factual claims, invented APIs/flags/paths, wrong versions, unverifiable system behavior |
| **Under-exploration** (high abstention; shallow execution) | an **environment-trained agentic** model | missed steps, unhandled failure modes, plans that die on a real terminal |

Running the review in the wrong direction wastes the ensemble: a confident model reviewing facts just agrees confidently. Review **at decision points only** — claims, diffs, plans, conclusions — not a full independent re-derivation by default.

## Procedure

1. **Propose**: do the task in this session (you are the primary; your session's model sets the direction).
2. **Review**: delegate ONE review subagent at a decision point:
   - Supply `provider` and `model` **together** — pinning one alone is not a pin. **Enumerate the actually registered providers with `list_subagent_models` before spawning**; ids are deployment-specific and a stale id is refused or routes wrong.
   - Verify the pin is allowed: the profile's `subagent-model-selection-settings.allowedModels` (enabled) lists exactly `Deepseek-V4.1-Flash-1017`, `Inkling-2-Small`, `Qwen4-35B-A3B`, `routing` — anything else, including both `Qwen3.8-27B` and the Lead route, is refused with `LLM provider ... is not allowed by the current subagent model selection setting` (verified live 2026-12-17, including `{provider: 'pcai-model-endpoint-flow'}`).
   - Review prompt template: "You are the FACTUAL-INTEGRITY reviewer (or EXECUTION-COMPLETENESS reviewer). The producing model tends to [assert confidently when uncertain | under-explore]. For each concrete problem: quote the claim, state the correction if confident, else UNVERIFIABLE. No style comments. If clean, reply exactly REVIEW-CLEAN. ARTIFACT: <artifact>"
   - Keep review effort **LOW** — verbose models turn a diff review into an essay; long reviews are pure cost. All four pinned cells advertise `off|minimal|medium|high|max` (default `max`) — set it deliberately and record it.
   - Some models stall before doing tool work. If a review stalls, convert the artifact into a list of **machine-verifiable claims** and check them directly — the machine layer outranks model review anyway.
3. **Verdict**:
   - `REVIEW-CLEAN` → proceed to machines (dry-run/logs/tests) before any apply.
   - Flags raised → resolve each against machine sources; if a flag is consequential and unresolved, escalate.
4. **Escalate (only on consequential disagreement)**: independent re-derivation by the other cell, then adjudicate point-by-point against machine evidence — never by which output sounds more confident.

## Kube/cluster addendum

- Any manifest change: run the dry-run/plan step FIRST, read per-document verdicts, then apply bound to the planned bytes. See `cluster-triage` for the fail-closed apply contract.
- RCA questions: cite log lines / metrics / events **by quote**. When the two cells are peers at RCA, run BOTH derivations only when the first pass fails to converge.

## Anti-patterns

- **Always-on dual execution** — pays double for ~90% agreement; reserve re-derivation for escalations.
- **Symmetric reviews** — "each checks the other" discards the anti-correlation you are paying for.
- **Model-over-machine** — citing a model against a log line, dry-run, or file.
- **Agreement-as-proof** — two models agreeing is weak on shared-training facts.
- **Reviewing at max effort** — the pins default to `max`; reviews belong at low–mid.
- **Pinning an unrostered cell** — refused at spawn; check `allowedModels` first, not after.
- **An exec-heavy primary on Inkling** — its tool calls leak as prose; use Deepseek for the loop.

## Operational notes

- Models with thinking enabled may need a **generous `max_tokens`** — a small budget can return *empty content* with the budget spent on the reasoning trace. Empty content = retry with more budget or lower effort, **not** a refusal.
- **Tool-call-as-text is an Inkling-2-Small failure mode.** Measured over 2,521 DSH sessions: 9/3,084 messages (0.29%, ~1-in-343) carried the tool call as preformed JSON in prose with `finish_reason: stop`; 17% of its stops were silently dropped tool calls and 22% of sessions lost ≥1 turn; its SGLang serve is the only tool-calling model in `seed_catalog.json` without `--enable-auto-tool-choice`, and `reasoning: max` plausibly worsens it (memory 30638825). Prefer `Deepseek-V4.1-Flash-1017` for exec-heavy structured loops; keep Inkling on review. A prose-JSON or empty Inkling turn is a dropped tool call: retry it (or switch cells), do not read it as a refusal.
- Endpoint URLs, tokens and auth live in the project's model-catalog module — that is the single source of auth truth, not this skill.
- Self-signed ingress: set a CA bundle env var for CLI runs (see the fenced section).
- **Postures drift between model versions.** Re-verify the direction table against fresh per-row benchmark data whenever either cell is upgraded (see "Keeping the roster honest").

## Keeping the roster honest

The direction table above is a claim about CURRENT model versions. It rots quietly: reviews start agreeing too easily, or a cell's failures stop matching its recorded posture. Re-derive it whenever a cell is upgraded, replaced, or re-postured — and when adopting a new pair.

**Source of truth.** The ensemble *method* lives in a method doc (reference: `MODEL_CROSS_VALIDATION.md`); update ONLY its "current instantiation" section when the roster changes, then re-sync the direction table here — this skill duplicates those conclusions. A runnable implementation may accompany it (reference: `ensemble_flow.py`, `flow` / `review` / `escalate` subcommands, `--dry` prints the calls without sending).

**Diagnose from per-row data, never the composite.** A composite index hides the posture you need:

| Row | What it tells you |
|---|---|
| Hallucination / non-hallucination rate | **Calibration posture.** Low non-hallucination % = confident asserter; high = abstainer. |
| Agentic tool rows (terminal/SaaS/workflow) vs knowledge rows (documents, recall, no-tools) | **Where training concentrated.** Big spread = environment-trained scalpel; flat rows = generalist. |

**The adoption gate (anti-correlation).** Their *failure* rows must be each other's *strong* rows. If both fail the same rows they are one model twice — skip the ensemble and lean on the machine layer harder (more dry-runs, logs, tests). Same-lineage or same-posture pairs agree falsely; agreement between them is not evidence.

**Adopting a new pair:** read each candidate's per-row data and classify posture and training concentration → run the anti-correlation test (fail = do not adopt for that domain) → derive the direction table → record the date, the source rows, and the effort the posture was measured at → update the table here.

**After a cell changes:** re-derive the table from fresh per-row data → re-run the anti-correlation test (fail = retire the ensemble for that domain, do not "try it anyway") → rewrite the instantiation section only, noting date and source rows → re-check the effort dials, because posture is recorded **at a given effort**, not intrinsically.

**Effort-dial surface.** Models with a numeric effort knob change posture with the dial. Record which effort reviews run at; a verdict at high effort is not comparable to one at low. Reviews run low–mid — overthinking a diff review is pure cost.

**Empty is not refusal.** A thinking-enabled model with a small `max_tokens` budget can return **empty content** with the budget spent on the reasoning trace. That means retry with more budget or lower effort — not a refusal, and not "the model had nothing to say".

**Known duplication hazard.** The loaded `~/.dsh/skills/<name>/SKILL.md` is read-only from agent sessions, and repo copies drift with no installer: `pcai-solutions/internal-projects/dsh-share/skills/` (last touched 2026-10-06) and `pcai-solutions/tools/skills/` (2026-11-04) are both stale against the loaded 2026-11-23 copy (verified 2026-12-17). Pin the loaded copy as canonical (it is what agents read); diff before trusting a repo copy; re-sync is a host-side job. The stale backups beside the loaded copies (`SKILL.md.bak-20261123-inkling` for this skill and for `audit-wave`) are never to be edited or trusted.

## Deployment values to resolve locally

One deployment's values — re-derive locally:

- Cells (model ids, not provider ids — the provider is always `pcai-model-endpoint-subagent`):
  `Deepseek-V4.1-Flash-1017` (confident asserter; AA-Omniscience non-hallucination 36–39%) and `Inkling-2-Small` (accuracy pick; AA non-hallucination 73%, HLE-Diamond 29%, GDP.pdf 25%).
  Direction: Inkling reviews DeepSeek's facts and conclusions; DeepSeek validates Inkling's changes against a real build/test — Inkling is the roster's weakest executor (Terminal-Bench 4.0 13%, AutomationBench 46%) and its tool-call-as-text rate makes it unfit for exec loops (Operational notes), so it reviews, it does not run the loop. The kube-RCA pair quoted here before (ITBench 51% vs 47%) was GLM's; re-derive it before quoting — it does not carry over.
  **`Qwen4-35B-A3B`** (admitted 2026-12-10, memory 82438505) has **no per-row snapshot on file yet** — do not seat it in a direction cell until posture data is in; it replaced `Qwen3.8-27B` (memories 82438505, 363ae6b6), which is retired (memory 9d7300c6) and refused by `allowedModels`. `routing` is a gateway cascade alias, never a reviewer.
- Providers — two routes, not interchangeable. Spawn the ensemble on `pcai-model-endpoint-subagent` (`[no-distill]`; children send `X-PCAI-Conversation: raw` and never enter the canonical store): it is the default spawn route and the only allowed one. `pcai-model-endpoint-flow` is the Lead route — NOT an allowed subagent pin (`allowedModels` refuses it; verified live 2026-12-17 with `list_subagent_models({provider: 'pcai-model-endpoint-flow'})`). Distillation is gateway-side in this deployment (the DSH `session-memory-distiller` plugin is not mounted in the profile), so do not chase a DSH route for it — and do not pin the Lead route for any other reason.
- Enumerate before pinning: `list_subagent_models({})` (only granted providers), `({provider})` for models + effort list, `({provider, model})` for per-model efforts (all four pins: `off|minimal|medium|high|max`, default `max`, verified live 2026-12-17). A pin rejected by `allowedModels` names "the current subagent model selection setting" — the fix is the profile's setting (host-side, user's job), never a guess.
- Method doc + runnable implementation: `ModelDeploymentApproaches/MODEL_CROSS_VALIDATION.md` and `ensemble_flow.py` (update only its §6 when the roster changes). `Qwen3.8-27B` was retired 2026-12-11 (memory 9d7300c6); residual names in tracked values/examples are cleanup, not a pinnable cell.
- Auth/TLS: endpoints in `ModelBenchmarker/src/model_benchmarker/utils/pcai_models.py`; `REMOTE_CA_BUNDLE=$DSH_HOME/hpe-private-ssl-ca.pem`.
