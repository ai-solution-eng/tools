---
name: audit-wave
description: 'Use when running a multi-agent audit, a zone-partitioned remediation wave, or any large parallel-agent change — and when deciding whether a big change is safe to release. Implements the audit → consolidate → zone-partitioned remediation → 2 cross-validation waves → perf → release arc. Do NOT use for a single-file or single-zone change — use cross-validate alone.'
---

# audit-wave (multi-agent audit → remediation → release)

## The arc

`audit → consolidate → remediate (zone-partitioned) → cross-validate ×2 → perf → release`, all in one day.

Two reference runs: **2026-10-02** (one large service repo, v5.3.2: 2×P0 + 11×P1 found; final 974 passed / 1 skipped / 0 failed, from an 842 passed / 6 failed / 1 skipped baseline) and **2026-12-11** (a 169-dirty-file tree, ~40k LOC: 9 auditors = 3 models × 3 dims, 6 zone implementers + Z7 integration, 1 conditional P0 + 12 P1 + 24 P2 + 22 P3, 3 rework rounds fixing ~20 wave defects, final 1968 passed / 0 failed; memory 2bb8af13).

Do not skip a phase to save time. Each phase's cost was paid back by defects the previous phase could not see.

| Phase | Agents | Output | Gate to leave |
|---|---|---|---|
| 1 Audit | 5 subagents (or 9 = 3 models × 3 dims) + lead | per-area findings | every claim spot-checked |
| 2 Consolidate | lead | one report (`documentation/AUDIT-<date>.md`) | findings severity-ranked, evidence quoted |
| 3 Remediate | N implementers, disjoint zones (+ one integration owner) | fixes + tests | zone diff reviewed vs HEAD |
| 4 Cross-validate | 2 waves, direction-matched | defects in the fresh fixes | findings fixed or recorded as accepted residuals |
| 5 Release | lead | green suite, tag | `release-verify` |

## Phase 1 — audit

- **Split by breadth vs depth — or cross 3 models × 3 dims.** 2026-10-02: 5 subagents; one family took breadth (API/identity, input processors, helm/deployment), a second depth (MCP tool surface, data-core perf/correctness). 2026-12-11: 9 auditors (`aud-{feat,perf,sec}-{deepseek,inkling,qwen}`), each dimension run on all three models. Breadth finds surfaces; depth finds mechanisms. 3–5 auditors is the sweet spot for a report every finding gets read; 9 works when the tree is large and the lead triages.
- **Model-pin each subagent by `provider` + `model` together.** Pinning one alone is not a pin. Resolve ids with `list_subagent_models` before spawning — a stale id is refused or routes wrong. 2026-12-11 used provider `pcai-model-endpoint-subagent` with `Deepseek-V4.1-Flash-1017`, `Inkling-2-Small`, `Qwen4-35B-A3B`; `pcai-model-endpoint-flow` is the Lead route and NOT an allowed pin (see Deployment values).
- **Audits are read-only for the auditor — say so explicitly in the prompt.** Pair it with the git prohibition: "read-only for you" alone does NOT stop a write (see `guard-uncommitted-work`).
- **Spot-check EVERY subagent claim before believing it.** 2026-10-02: 26/26 lead spot-checks held, 2 over-claims corrected (a claimed `tar.gz` archive-bomb chain was false — the extractor caps it; a gitignored credential module was NOT in the tarballs). 2026-12-11: 2 over-claims corrected (`dast_intensity` scales payloads 4/8/16; `AEGIS_REPO_CACHE_DIR` has a live caller). Reproduce by execution where you can.
- Correct severity freely — but flag the correction inline so the report shows both the claim and the verdict.

### Phase 1 fast path (the condensed recipe)

When the engagement ends at the report — "find the problems now", no remediation wave — this checklist is the whole of phase 1. Load the rest when it continues to phase 3+.

**Pre-spawn checklist, all six, in order — each maps to a real failure:**

1. **Recon the repo layout** — module list + line counts (`wc -l`), so zones are real partitions.
2. **`git status --porcelain` + `git diff --stat HEAD`** — uncommitted work is NORMAL. Record the dirty-file count; every prompt carries the git prohibition regardless (`guard-uncommitted-work`).
3. **`tools.list_agents({})`** — prove the spawn surface is mounted at all.
4. **`tools.list_subagent_models({})`** — a STRING; then `{provider}` for models, then `{provider, model}` for advertised reasoning efforts.
5. **`__schema` the spawn tool** before first use (`await tools.__schema("subagent")`).
6. **Write the roster into `todo_write`** — zone map, model pins, dirty-file count, "lead spot-checks every claim". Team board (DSH 0.2.3-alpha.4): this deployment's profile sets `agent-team.defaultEnabled: true` (2026-11-18), so new root Sessions start with `team_task_*` available; resumed Sessions keep their saved `team/mode`. Verify with `tools.__schema("team_task_create")`; if absent, `todo_write` is the board. The 2026-12-11 wave put its Z1–Z7 tasks and disjoint write scopes on the board via `team_task_create`; this 2026-12-17 review wave ran seven tasks on it.

**Zone partition — breadth vs depth.** Breadth zones go to the calibrated/abstaining cell (auth/identity, policy/sharing, server/API surface); depth zones go to the environment-trained agentic cell (biggest or correctness-critical modules, write paths, caches). Disjoint file lists per zone, "read only these" stated explicitly; record the zone as `write_scopes` on the task, not just in the prompt.

**Snapshot the dirty baseline before spawning — hardlink mesh included.** Dirty trees in this fleet sit on hardlinks: one 2026-12-10 tree had 46/52 files as true hardlinks and another wave saw 29 of 31 changed files detach because the harness write/edit tools replace inodes (memories 1d0aeb48, 9db97ada); 2026-12-11 took `.scratch/pre-remediation-20261211.tar.gz` (2.1 MB) before touching 169 dirty files. Tar the dirty files (or the zones) first; after edits, verify `nlink` and re-link per `shared-file-propagation`.

**The prompt block — paste verbatim into every auditor prompt:**

```
NEVER run git checkout/restore/clean/stash — the user has uncommitted work.
Timeout-wrap every test run.

YOU ARE READ-ONLY: do not edit, create, or delete ANY file. Do not run tests or
anything that writes. Only read files and run read-only git commands.

REPORT FORMAT (final message): for each finding:
[P0|P1|P2|P3] <one-line title> | file:line | quoted source evidence (paste the
actual lines) | why it is a problem | concrete fix suggestion.
P0 = exploitable/data-loss; P1 = likely defect or real perf cliff;
P2 = latent bug/smell; P3 = hardening/nit.
End with "SOLID (verified, keep)" and "TEST GAPS" lists.
Quote evidence — never paraphrase without file:line. Unsure = mark HYPOTHESIS.
```

Rationale per line: the git prohibition is verbatim because "read-only for you" alone does NOT stop a write (2026-10-02 incident); "quoted evidence" is what makes lead spot-checking possible; HYPOTHESIS marking keeps over-claims out of the consolidated report.

**Tell every child its invocation path.** Relay tools are DIRECT top-level `<server>__<tool>` calls (`k8s-ops__list_pods`), promoted with `pcai_tools({action:"describe", server:"<name>"})`; `tools.<server>__<tool>` inside `run_code` is not a function, and `mcp_call` is only the local-MCP fallback. A child told only about `mcp_call` made 29+ calls and stalled (memory d11025f1); the 2026-12-15 loop was ~15–17 placeholder `run_code` programs (memory c7e5311c).

**After the spawn:** verify `list_agents` shows every member addressable and record the names; collect message-first (`agent-teams`); demand each report at a concrete `.scratch/<wave>/<name>.md` path and check it exists on disk — the 2026-12-15 audit wave received relay/proxy/admin/core reports in-conversation with file writes unconfirmed (memory e7149e9d). Silent ~20 min → one `send_message` nudge (an `hf-diff` child produced nothing for ~20 min until nudged — memory 4530360b); `list_agents` before any respawn. Spot-check every claim; expect ~1–2 over-claims per wave.

## Phase 2 — consolidate

- Write ONE report. Per finding: area, claim, **quoted source evidence** (file:line), severity, fix. The reference report's structure — P0 / P1 table / P2 condensed / P3 selected / perf quick-wins / test gaps / what's solid — is worth copying.
- Keep a **"what's solid (verified, keep)"** section. It stops the remediation wave from "fixing" hardened code, and it is evidence the audit actually read the codebase.
- Keep a **"test gaps (why the big ones survived)"** section. It is the cheapest part of the report and it is what stops the same class recurring.
- Cost model: the expensive resource is **human adjudication time** — minimize how often the human must read two full outputs. Consolidate before they are asked to look.

## Phase 3 — remediation

- **Zone-partitioned implementers** — each agent gets a disjoint write zone, and the zone is **recorded on the task** (write scope), not just in the prompt. Overlapping zones are how parallel agents overwrite each other. Add **one integration owner** for shared files: in the 2026-12-11 rounds z11 and z12 both wanted `core/config.py`; the lead took the file to prevent concurrent read-modify-write corruption (memory 1fe61391).
- **EVERY implementer prompt must contain, verbatim:**
  > "Never run git checkout/restore/clean/stash — the user has uncommitted work."
  plus an instruction to **timeout-wrap test runs** (`timeout 120 pytest …`).
- **A stopped agent's partial state must be diff-checked before integrating.** Diff its zone vs HEAD and check mtimes for ongoing writes. Never assume its edits are complete or self-consistent — in the reference run a subagent killed during a long test run left its main module inconsistent.
- **Never run a git state operation as a "cleanup" before integrating.** That is exactly the move that destroyed the work — see the incident below.

### The incident (why the two rules above are not optional)

Reference incident (2026-10-02): a subagent stopped mid-task (killed during a long test run). An attempted rollback **wiped ~1,200 lines of the user's uncommitted work** (the watched-state machinery, ~37 references). It was recovered IN FULL from the hardlink twin, then the agent's small, session-documented layer was re-applied by hand. The gap that allowed it: the audit prompts said "read-only for you", but the **implementers had write access and no git prohibition**. Read `guard-uncommitted-work` before spawning anything that can write.

## Phase 4 — cross-validation waves

- **Direction-matched** (see `cross-validate`): each model reviews the other's + the lead's work — matched to the reviewer's characteristic failure mode. Two waves, because **the first wave reviews the audit fixes and the second reviews the wave-1 fixes plus the perf work** — fresh code is where the new defects are.
- **Two waves caught 19 defects in already-green code** (9 in wave 1, 10 in wave 2). Green tests are not evidence of correctness; they are evidence of coverage, and coverage is what the audit just told you is thin.
- **Name the failure shapes to look for** — these are real catches, and each generalizes:
  - **P0 basename collision** in a hand-re-applied prune guard (one sync spanning two prefixes with the same object name) → **key by `tmp_path`, not basename**. Hand-re-application is where collisions are born.
  - **500-regression:** `SelectionDenied` is a `PermissionError`, **not** a `ValueError` → both the REST (→403) and MCP (→ToolError) handlers needed a new `except` clause. Check the exception's real base class before writing the handler.
  - **`registry_configured()` missed two multi-user shapes** (the access-store flag alone; the trust-proxy-identity flag alone). Enumerate the shapes, then test each — a config predicate is a matrix, not a boolean.
  - **Body-cap bypass via `application/json-patch+json`.** The gate was an exact `== "application/json"` match, but the framework's own detection is **subtype-aware** (`subtype == "json" or subtype.endswith("+json")`) and calls `request.body()` for every Body-typed route regardless of content type. Measured with cap=1 MiB / 8 MiB fed: the subtype pulled the full 8 MiB at up to ~34 MiB peak allocation vs ~4.6 MiB for honest `application/json` (reported as 32× amplification; 15 Body-typed endpoints in scope). **Fix: match the framework's own rule — refuse on the declared length for every non-multipart body, and keep the counting-receive swap scoped.** When you gate on a framework's parse rule, copy the framework's exact predicate.
  - **`_prefix_of` used `rstrip("/")`** → prefix `s3://b/a/` also matched sibling `s3://b/ab/…`. Strip only the exact delimiter; prefix matching is boundary arithmetic.
  - **An empty-listing prune guard stranded legitimately-emptied prefixes forever** — the guard must refuse only when the listing produced *nothing at all* while stored sources exist.
- **Require the reviewer to probe at runtime, not just read.** The wave-2 report measured middleware order from the app's own middleware list, fed real oversized bodies, and confirmed the ~1× cap memory bound on a real uvicorn (+3 MiB RSS against a declared 300 MiB body). It also confirmed the fixes that mattered — say what held, not only what broke.
- **Accept residuals explicitly.** Non-cancellable executor futures, the ⌈N/C⌉×timeout hang bound, the `.part` leak — documented as accepted, not silently dropped.

## Test/CI reliability (the audit's own blind spot)

- **Module-global caches in the core package must be handle-scoped**, or fake backends cross-contaminate between tests.
- **Fakes must key ACL rows by the real PK** (with `allowed` as a VALUE) — otherwise whole PK-bug classes are invisible.
- **A test barrier needs `wait_for`** (or re-sequencing), or regressions hang CI instead of failing.
- **Hung vs erroring tests:** a test that patches a module attribute fails with `AttributeError` at `getattr` when the source function is missing — an error cascade under `-x` **looks like a hang**. Run `pytest -o faulthandler_timeout=60` to get real stack dumps before diagnosing a "hang".
- Stale render-test assertions are normal test drift on every version bump — fix once, don't chase them per release.

## Phase 5 — release

Hand off to `release-verify` for the build/deploy/verify path. Two rules that bite here: the project's build script builds from the **working tree** (uncommitted changes ship; a run fired before edits land bakes the old code), and a pushed tag is **poisoned** — always version-bump.

## Anti-patterns

- Treating the audit as done when the report is written — the report is phase 2 of 5.
- Parallel implementers without disjoint zones, or zones not recorded on the task.
- Letting two implementers read-modify-write one shared file; give it one owner.
- Integrating a stopped agent's zone without a diff.
- One cross-validation wave. The second wave is where the fixes' own defects surface.
- Declaring green tests a verdict. 19 defects were found in already-green code.
- Treating an `[unproven]` playbook as evidence a fix is sound — machines dispose; the gateway auto-scores injected playbooks, so never call `record_playbook_outcome` for them.

## Deployment values to resolve locally

One deployment's concrete values — re-derive locally, never hardcode:

- Target repo: `<your MultimodalRAG checkout>/`, version `v5.3.2`; report at `documentation/AUDIT-2026-10-02.md`. Second run: the `aegis/` package (~40k LOC), report `documentation/AUDIT-2026-12-11.md`, 169 dirty files, backup `.scratch/pre-remediation-20261211.tar.gz`.
- Subagent route (enumerate — ids rot): `pcai-model-endpoint-subagent` with `Deepseek-V4.1-Flash-1017`, `Inkling-2-Small`, `Qwen4-35B-A3B`, `routing`; all `[no-distill]` (`X-PCAI-Conversation: raw`), so children never enter the canonical store or the distiller. `Qwen3.8-27B` is retired (memories 82438505, 363ae6b6); `pcai-model-endpoint-flow` is the Lead route and is refused as a subagent pin by `allowedModels` (verified live 2026-12-17). Model ids are not provider ids — the provider is always `pcai-model-endpoint-subagent`.
- Breadth/depth split: 2026-10-02 used GLM-5.3-Flash for breadth and DeepSeek-V4.1-Flash for depth (GLM retired 2026-11-23); 2026-12-11 instead ran 3 models × 3 dims and had Inkling auditors still running at part-1 end. Keep Inkling off exec-heavy implementer loops (tool-call-as-text — see `cross-validate`).
- Over-claim #2's file: `src/multimodal_rag/utils/pcai_models.py` (gitignored; absent from the shipped tarballs).
- Build script named in Phase 5: `automation.sh`.
