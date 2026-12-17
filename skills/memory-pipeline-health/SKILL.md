---
name: memory-pipeline-health
description: Use when asked whether automatic memory feeding is working, when the memory count seems stuck, when a session should have produced memories but did not, or for a periodic health check of the capture-sweep-distill-write pipeline. Verifies the gateway distiller and playbook inject/score loop end to end. NOT for deduping or pruning a bloated store (memory-curation) or releasing an image.
---

# Memory pulse-check (is the automatic feed actually feeding?)

The pipeline has FIVE stages, each with its own silent failure mode:

capture -> sweep select -> attachment gate -> transcript extraction -> add_memory write

A failure at ANY stage looks identical to the user: the count is not moving. Diagnose stage by stage; do not skip to fixes. The live writer is the **gateway-side** distiller in `PCAI_LLM`; the DSH `@deepseek-ai/dsh-session-memory-distiller` plugin is NOT configured in `profiles/web/cordis.patch.yml` (2026-12-17) — do not debug the plugin as the live writer.

## Stage 1 — gates (config + attachment)

1. Gateway Deployment env: `PCAI_LLM_DISTILLER_ENABLED=true` (master switch — off leaves `/v1/distill` UNMOUNTED, indistinguishable from never deployed), `PCAI_LLM_DISTILLER_MEMORY_SERVER=mm-rag`, `..._MEMORY_TOOL=add_memory`, `..._MEMORY_PROBE_TOOL=memory_status`, `PCAI_LLM_DISTILLER_MIN_DOC_CHARS=100`, `PCAI_LLM_CANONICAL_SKIP_TITLE_REQUESTS=true`, `PCAI_LLM_DISTILLER_RAW_FALLBACK=false` (G2), `PCAI_LLM_DISTILLER_GATE_BACKOFF_S=900`, `PCAI_LLM_DISTILLER_MAX_TOKENS=16384`. Runtime `enabled` / `model` / `offpeak_only` / `debounce_minutes` / `max_tokens` are DB-backed (`distiller_config`, admin Memory Distiller panel) — check those too, not just env (2026-12-17: enabled).
2. The key must be memory-ATTACHED: the memory server is an enabled row in the MCP registry, AND the backend probe (`memory_status`) answers `memory_available` + `writable` for THIS key's credential merge. `mm-rag__memory_status({})` is the caller-side check. An unattached key gets HTTP 200 `{"ok": false, "inert": true}` — a harmless no-op, never a 5xx.
3. The conversation must have been CAPTURED as canonical: a route sending `X-PCAI-Conversation: raw` (the subagent route does) writes no canonical row → never distilled. Only non-raw traffic (Lead/main route, ordinary gateway calls) is due.

## Stage 2 — the sweep is selecting

On the gateway pod: `grep 'distill sweep'`. Healthy: `distill sweep: N conversation rows + M canonical rows due, K attempted, W written`.
- No such lines: housekeeping loop dead, distiller off, or the off-peak gate closed (the sweep waits for off-peak; explicit `/v1/distill` calls ignore the gate).
- due>0 attempted=0: rows gate-skipped or leased by another replica — read the skip lines. `distill sweep: N row(s) claimed by another replica - skipped this pass` is normal under HPA scale-out with the lease claim.
- `distill sweep: budget 120.0s exhausted after N of M due — deferring the rest` (or `... before canonical rows`): normal under backlog — one pass covered part of the due set; the rest stay due.
- Metrics: `gateway_distill_due_rows{path="conversations"|"canonical"}` (sustained > 0 = stalled); `gateway_distill_last_write_timestamp_seconds` (stale = the feed stopped end to end).

## Stage 3 — extraction renders (the silent starver)

The classic failure: `canonical distill thread=…: transcript collapsed to N body chars from M messages` or `scheduled distill conv=…: transcript collapsed to N body chars - deferring 900s`. History: type==text-only filtering missed Responses-native part types (`input_text`/`output_text`) and reasoning summaries (fixed 2026-10-11); double-encoded rows (a JSONB string instead of an array, or a char-spread list) collapsed even harder (fixed same day). If a collapse line fires on a CURRENT build, the `shape sample` line under it names the surviving gap (roles + content types, no bytes). Fix the extractor; NEVER mark a collapsed row distilled (a marker with no write = permanent silent data loss; the gate-skip backoff keeps the row in the due set).
- **Body floor:** a write under `PCAI_LLM_DISTILLER_MIN_DOC_CHARS` is skipped, not written — `memory write skipped: body is N chars ... under the 100-char floor` — and the row stays due. A stub/title memory in the store means the floor or the title guard is off.
- **Title calls:** `PCAI_LLM_CANONICAL_SKIP_TITLE_REQUESTS=true` keeps the aux session-title requests out of capture. One-line "session summary" memories whose whole body is a title = that guard is off or a title row slipped through (look for the title-row backoff warning).
- **Raw fallback:** G2 `PCAI_LLM_DISTILLER_RAW_FALLBACK=false` → a failed distill leaves the row due and retries; if `true`, the raw transcript is written as `session_history` and mm-rag CHUNKS it into 100+ fragments. A `session_history` flood = raw fallback on + failing distills.

## Stage 4 — writes land (ok=True)

`grep 'ok=True'` on the gateway pod. Each line = one add_memory write for the CALLER KEY's memory dataset: `scheduled distill conv=<id> ok=True detail=<…>` and `canonical distill thread=<id> ok=True detail=<…>`. ok=False: read `detail` — registry missing vs RAG 4xx vs timeout vs near-duplicate suppression. Repeated ok=False on one thread = a stuck row; check the memory server pod.
- `gateway_distill_writes_total{path,outcome}` — `outcome="ok"|"failed"|"skipped"`; a rising `failed` rate is visible before the store stalls. `skipped` covers gate skips, noise skips and suppressed duplicates; only a real write counts `ok` and advances `gateway_distill_last_write_timestamp_seconds`.
- Live 2026-12-17 16:49Z spot check (2 gateway pods, steady state): 4 ok / 12 skipped since pod start; last write 254 s / 1,869 s before the check; due 0 conversation + 1 canonical (one pod). Values move as the distiller writes — use them as a shape, not a target.

## Stage 5 — the dataset grows

`get_dataset_info(document_count)`: snapshot, compare an hour later. Healthy under active chat: plus 1..3 docs per distilled session (mm-rag chunks long summaries). Flat count while ok=True lines exist = writes land in a DIFFERENT dataset than the one watched — each key writes to its identity-bound memory dataset; `memory_status` names it and `list_memories`'s first line names it. Dated observation (2026-12-17): 748 docs in `andrew-bydlon-memory`. Store cleanup is memory-curation.

## Stage 6 — procedural memory (inject + score)

- **Inject (read half):** `PCAI_LLM_PLAYBOOK_INJECT_ENABLED=true`, `K=3`, `MAX_CHARS=2000`, `TIMEOUT_MS=3000`, `PCAI_LLM_PLAYBOOK_INJECT_REQUIRE_MATCH=true` (G2). With requireMatch ON only lexically matched playbooks are injected — **an absent `## Recalled playbooks` block is NORMAL**. Metrics `gateway_playbook_injections_total{outcome}`: `injected`, `no_match` (healthy — nothing matched), `already_present` (turn already carried a block; never injected twice), `empty_recall`, `timeout`, `error`, `no_client`, `no_task`. Recall is fail-open: a timeout costs the block, never the turn. Live 2026-12-17: already_present 1,838, injected 29.
- **Score (write half):** `PCAI_LLM_PLAYBOOK_SCORE_ENABLED=true`, `TOOL=record_playbook_outcome`, `MAX_IDS=3`, `DEDUPE_TTL_S=3600`. At relay turn completion the gateway scores every playbook id rendered into the turn from the deterministic `agent_eval` verdict — `clean` → `success`; any of `tool_error`, `not_granted`, `loop`, `step_budget` → `fail`; no usable verdict → `skipped`. `gateway_playbook_scores_total{outcome}`: `success`/`fail` (the store accepted a counter increment), `duplicate` (in-process dedupe), `skipped`, `no_client`, `error`; fail-open, dedupe approximate across replicas. Live 2026-12-17: success 20 since pod start; a `recall_playbooks` query matching only never-scored procedures correctly returned `0/0 (unproven)` records, ranked last (`unproven playbooks sort last`).
- **NEVER call `record_playbook_outcome` yourself for injected playbooks** — the gateway already increments it and a manual score double-counts (and is the self-grading the design avoids). You need no mm-rag grant for the gateway to score.
- **Dated scale (2026-12-13):** 130 playbooks in the store; the distiller wrote 55 docs/24h (`gateway_distill_writes_total{outcome="ok"}`); 2,587 injections/24h. `0/0 (unproven)` on every playbook was the pre-2026-12-12 symptom (no scoring call sites) — fixed.

## Known-failure catalogue (2026-10-09..11 production + 2026-12 playbook fixes)

| Symptom in logs | Root cause | Status |
|---|---|---|
| collapsed to 17 chars, many messages | part-type filter / double-encoded rows | fixed (extractor hardening + recovery) |
| collapsed + marker written (old builds) | marked-distilled on empty render | fixed (deferral + epoch sentinel) |
| thread distilled twice, summaries seconds apart | HPA scale-out: N pods sweep, no claim | fixed (lease claim upsert) |
| thread re-distilled every turn | no content-hash skip | fixed (distilled_content_hash) |
| rows never due again | marker default now() beat row state | fixed (epoch sentinel on gate-skip INSERT) |
| prune deleted un-distilled rows | prune ignored gate-skip state | fixed (gate_failed_at IS NULL guard) |
| `0/0 (unproven)` on every playbook | scoring had zero call sites | fixed 2026-12-12 (automatic `agent_eval` scoring; G2 opts in) |
| unrelated procedures injected every turn | whole-store fallback when nothing matched | fixed: `requireMatch=true` in G2 (2026-12-12); kills the fallback that would manufacture false success evidence |
| title-only "session summary" memories | aux title calls captured as conversations | fixed 2026-10-17: `PCAI_LLM_CANONICAL_SKIP_TITLE_REQUESTS=true` |
| 100+ transcript fragments from one failed distill | raw fallback on | G2 sets `rawFallback: false` (2026-10-10) |

When a NEW failure appears, add its row here - the catalogue is the skill's memory.

## Duplicate pairs (dedup belongs to memory-curation)

Pre-lease duplicate summaries (same session, same kind, seconds apart) are FUNCTIONAL duplicates with DIFFERENT wording (independent LLM generations) - text-similarity dedupe will NOT catch them; identify by session + kind + timestamp proximity. Deleting stored memories is a memory-curation operation (it owns id mapping and safety rails) - hand the cleanup there once the lease fix is deployed; do not improvise deletions during a pulse check.

## The 60-second recipe (run in order)

1. `get_dataset_info` for the resolved store: snapshot `document_count`; `memory_status` says whether the key can write.
2. `list_memories({limit: 5})` — its first line names the store; the newest items show what is landing now (genuinely newest-first since the P1-4 fix).
3. Prometheus: `sum by (outcome) (gateway_distill_writes_total)`, `gateway_distill_due_rows`, `time() - gateway_distill_last_write_timestamp_seconds`, `sum by (outcome) (gateway_playbook_injections_total)`, `sum by (outcome) (gateway_playbook_scores_total)`.
4. Logs on the gateway pod: `distill sweep` (attempted vs written), then `ok=True`/`ok=False` lines and any collapse / shape-sample / floor / raw-fallback lines.
5. `get_dataset_info` again: did the count move by roughly the ok=True count (times chunking)?
6. Verdict: moving = healthy. Flat + ok=True = wrong dataset watched. Flat + no ok=True = extraction or gate stage. No sweep lines = housekeeping/offpeak stage, or the master switch.

Verification truth chain for a JUST-DEPLOYED fix: pod image tag → running version → env values on the Deployment → stage 2-4 log lines and the metrics above. A deployed tag is a claim, not evidence (release-verify owns the full chain).

## Boundaries

- Store cleanup, dedupe, prune, playbook curation: memory-curation.
- Image build and rollout verification chain: release-verify.
- Distiller code/config is gateway-side (`PCAI_LLM`: `api/routes_distill.py`, `core/distiller.py`, `core/distill_schedule.py`, `core/memory_write.py`, `core/distiller_config.py`, `core/playbook*.py`; admin Memory Distiller panel for runtime config). The DSH `@deepseek-ai/dsh-session-memory-distiller` plugin is NOT configured in the profile — do not debug it as the live writer; harness profile/plugin changes are harness-update.
- Deleting memories during a pulse check: NEVER. Diagnose, then hand to memory-curation.
