---
name: memory-curation
description: Use when a memory store looks bloated or noisy, when recall returns transcript junk instead of facts, before a destructive migration or rebuild, for periodic hygiene, or when asked to "remember this" durably. Covers audit, dedupe, prune, rebuild, verify, backup, recall hygiene and playbook curation. NOT for session distillation — the gateway distiller writes memories; see memory-pipeline-health.
---

# Memory curation (the gateway distiller writes; this skill keeps the store honest)

## Find the store first — never hardcode its name

The RAG server resolves the memory dataset from the **identity**, not this skill: `X-Memory-Dataset` header → the caller's saved ★ binding → `MEMORY_DATASET` env → an explicit `dataset_name` argument, which applies **only when nothing above resolves**. An explicit name that **disagrees** with a resolved binding is **refused** (a prompt-injection guard, not a bug). So **discover the store; do not assume it**:

- `list_memories` with **no** `dataset_name` — its first line names the resolved store (`N memory(ies) in '<name>' (newest first)`). That is the discovery call; `search_memory` / `add_memory` / `delete_memory` / `forget_session` / `recall_playbooks` resolve identically (omit the argument). `memory_status` reports whether the CURRENT caller can write its memory.
- `get_dataset_info` is the **exception**: its `dataset_name` is required and is *not* binding-resolved — pass the discovered name. It is the source of the live `document_count`.
- Binding: `GET /api/access/selections` returns `memory_dataset`; `set_memory_dataset` sets the ★. Pass `dataset_name` **only** when the user names a *specific* store — a hardcoded name retargets the call or is refused.

## The distiller is gateway-side — do not rebuild or misconfigure it

The live writer is the gateway's own distiller in `PCAI_LLM`, not a DSH plugin: `core/distiller.py` (transcript → `[MEMORY INDEX | project: … | type: session-summary | topics: …]` document, map-reduce), `core/distill_schedule.py` (housekeeping sweep over due canonical rows), `core/memory_write.py` (MCP `add_memory` write), `api/routes_distill.py` (`POST /v1/distill`, `/v1/distill/conversations/{id}`). Payloads carry `metadata.source = "gateway:distiller"` (`SOURCE_LABEL`; live memories show `Source: gateway:distiller`), plus `kind`, `session_id` and `prompt_version` (`dsh-2026-11-10`).

- **The DSH plugin `@deepseek-ai/dsh-session-memory-distiller` is NOT configured in `profiles/web/cordis.patch.yml`** (2026-12-17 check: only a `package.json` dependency/symlink; no plugin entry in the patch). Do not hunt for a `provider`/`model`/`debounceMs` block there, and do not cite the plugin as the live writer.
- Only **canonical conversations** are distilled. A route sending `X-PCAI-Conversation: raw` — the subagent route does — never enters the canonical store, so nothing on it is ever due. The Lead/main route is the one distilled; never "fix" capture by pointing a model at the subagent route.
- What the gateway already does, with no help from you: on quiet/housekeeping it rebuilds the transcript, distills it into `## What we did` / `## Key decisions & rationale` / `## Gotchas` / `## How to proceed`, then POSTs `add_memory` with `metadata.kind = "project-summary"`. Map-reduce constants: `MAX_HISTORY_CHARS` 8,000,000 · `MAP_CHUNK_CHARS` 200,000 · `MAX_MAP_CHUNK_CHARS` 700,000 · `MAX_MAP_CHUNKS` 24, adaptive so the WHOLE transcript is covered. On failure, `PCAI_LLM_DISTILLER_RAW_FALLBACK` decides: `true` writes the raw transcript as `kind: "session_history"`; `false` (G2, 2026-12-17) leaves the row due and retries.
- Runtime knobs (2026-12-17 G2): `PCAI_LLM_DISTILLER_ENABLED=true`, memory server `mm-rag`, tool `add_memory`, probe `memory_status`, `PCAI_LLM_DISTILLER_MIN_DOC_CHARS=100` (body floor; below it the write is skipped and the row stays due), `PCAI_LLM_CANONICAL_SKIP_TITLE_REQUESTS=true`, `PCAI_LLM_DISTILLER_RAW_FALLBACK=false`, `PCAI_LLM_DISTILLER_GATE_BACKOFF_S=900`, `PCAI_LLM_DISTILLER_MAX_TOKENS=16384`. The summarizer model, off-peak gate, quiet window and output cap are DB-backed runtime config (admin Memory Distiller panel); the model defaults to empty = the calling key's own routing. Env is not the whole story.

**Do not write a distill pipeline, a session summarizer, or a "remember this session" script.** This skill owns the other half: audit, dedupe, prune, rebuild, verify, backup, recall hygiene. Diagnosing the feed (sweep, attachment, extraction, writes) is `memory-pipeline-health`; changing the distiller is ordinary repo work in the gateway (`PCAI_LLM`).

## First check when recall gets noisy

| Symptom | Cause | Action |
|---|---|---|
| Store fills with `session_history` transcript chunks; recall returns fragments | `PCAI_LLM_DISTILLER_RAW_FALLBACK=true` on failing distills | set it false (G2 has false) and fix the distill failure; rows retry instead of landing 100+ chunks |
| Nothing is written at all | distiller off (env or runtime `enabled`), key unattached, or sweep not running | `memory_status` for the key + `PCAI_LLM_DISTILLER_ENABLED`; run `memory-pipeline-health` |
| Near-identical docs from a few sessions | Chunker bug — embedding dedup cannot see it | Text-ratio dedup, not cosine |
| Same content under different session ids | Session forks | Keep the longest fork per cluster (lossless) |
| Playbooks read `0/0 (unproven)` | not scored yet: scoring off, no usable `agent_eval` verdict, or the procedure never rendered into a scored turn | see Playbook memory; check `gateway_playbook_scores_total{outcome}` |

## Count before you touch anything

- **`list_memories` is genuinely newest-first now** (server-side `order_by` on `metadata.memory_ts`, keyset cursor; 2026-12-17 live: `5 memory(ies) in 'andrew-bydlon-memory' (newest first)` + `next_cursor`). It is the newest-N, not a sort over a random slice — page the newest window and harvest `memory_id`, `kind`, `ts`, `session`, preview. `session_history` is hidden unless `include_session_history=true` or `kind=session_history`; `limit` max 200.
- Live count: `get_dataset_info` → `document_count` — **re-read it, never reuse this number**; it moves as the distiller writes. Dated observation (2026-12-17): 748 docs; 693 total with 130 playbooks was recorded 2026-12-13.
- Full corpus: `GET /api/datasets/{name}/export` → a `.tar.gz` with `meta.json` (password hash stripped), `documents.jsonl` (`{"id","payload"}` NDJSON), and `files/`. Header `X-RAG-Api-Key`; dataset routes also need `X-Dataset-Password` when the store is protected. Sweep scripts read `documents.jsonl` — the only view with true generation, chunk-count, and text-ratio data.

## Back up before any destructive step

Non-negotiable — the pre-Aug-19 memory loss is the precedent. A rebuild with no export is data loss.

1. Export first (the tar.gz above). Keep the parsed corpus too — the memory-ops directory holds the curated cards, distilled per-project summaries, gap sessions, `fact-cards.json`, and the plan JSONs.
2. Restore: `POST /api/admin/datasets/import` (multipart `file`, or JSON `{"s3_uri": ...}`). **The export carries no vectors — a restore re-embeds**, so it is not a byte-identical rollback.
3. Run every script WITHOUT `--apply` first and diff its plan against the export.

## The bloat root causes (reference incident, 2026-09-09: 1,044 docs, only ~196 curated)

1. **Sliding-window chunker bug.** During the Sep-5 mass flush the chunker advanced its cursor ~48 chars against a ~29.5k-char window; the three biggest sessions each stored 62–164 near-identical copies of the same block while declaring 3,126 / 1,168 / 809 chunks. Text ratio 0.9997–0.9999, but embedding cosine landed **just under 0.995** — ingest dedup passed them all.
2. **Mass re-flush after a harness/plugin update** — ~600 chunks in 10 minutes (Sep 5 16:06–16:16 UTC); count went 429 (Sep 3) → 1,043 (Sep 9).
3. **Session forks** — each fork gets a new session id and flushes its inherited transcript, creating cross-session duplicates. A fork's transcript is a superset of the parent's kept content, so **keeping the longest fork per cluster is lossless.**
4. **Subagent fan-out** — one project-summary per conversation once meant an agent team of N subagents produced N near-identical memories (2026-10-22: 19 summaries of one RRF investigation in 100 s; 41% of a 940-doc store was cross-session duplication). The subagent route now sends `X-PCAI-Conversation: raw` and writes no canonical row, so agent teams cannot recur it.

After the 2026-09-09 sweep: 648 docs = 196 curated + 452 `session_history` across 300 sessions, zero cross-session near-dups; remaining 0.9+ pairs are within-session header/prompt repeats — benign, leave them.

## Dedup rules

- Ingest gate is cosine ≥ `RAG_DEDUP_THRESHOLD` (default `0.995`) — `add_memory` auto-skips near-dups, so a re-add can be a silent no-op. Always read `stored_ids`; never assume the count landed.
- **Cosine alone misses root cause #1.** Compare TEXT: normalize whitespace, then `difflib.SequenceMatcher` ratio ≥ ~0.999 on the body, grouped by `session_id` + `memory_ts` generation. Within a session keep the newest generation; across fork clusters keep the longest.
- **Lifecycle pass:** `consolidate_memories` is report-only by default (`dry_run=true`); apply deletes only records that are ALL: below the decay floor, never accessed, and NOT a protected kind. Playbooks are protected (`PROTECTED_KINDS=("playbook",)`) and are never auto-archived. Decay scores are written back as a payload patch; contradictions are ALWAYS report-only — show them, do not resolve them.
- `delete_memory` is **explicit-IDs-only by design** — you cannot delete what you have not listed. Split memories need every chunk id. Delete in a loop: list → match → delete → repeat until nothing is found.

## Playbook memory (procedural — the counters are server-owned)

- A playbook is an ordinary memory doc with `memory_kind = "playbook"` (read `metadata.memory_kind` or `kind`): `task_signature`, `applies_when`, `steps`, `failure_modes`, `outcome` + `outcome_source` (`inferred`, never self-assessed), `playbook_key`, `evidence_ref`, and the server-owned `success_count` / `fail_count`. **Never edit the counters in a doc** — only `record_playbook_outcome` increments them.
- **Scoring is AUTOMATIC since 2026-12-12** (gateway v4.8.1; running v4.8.2 on 2026-12-17): at relay turn completion the gateway scores every playbook id rendered into this turn's `## Recalled playbooks` block from the deterministic `agent_eval` verdict — `clean` → success; any of `tool_error`, `not_granted`, `loop`, `step_budget` → fail; no usable verdict → skipped. Up to 3 ids, deduped per `(thread, memory id)` for 1h in process (approximate across replicas), fail-open; observe `gateway_playbook_scores_total{outcome}`.
- **NEVER call `record_playbook_outcome` for an injected playbook** — the gateway already increments it and a manual score double-counts. The only legitimate manual write is a playbook you fetched with `recall_playbooks` and APPLIED although it was never injected; even then, at most one deliberate call. Scoring needs no mm-rag grant from you.
- Read path: `recall_playbooks(task=..., k=3)` — omit `dataset_name`/`password`; returns proven-first with counters (`N/M`), `[unproven]` = 0/0 sorted last, and an explicit disagreement note when two procedures share a task signature. `requireMatch` is ON in G2 (`PCAI_LLM_PLAYBOOK_INJECT_REQUIRE_MATCH=true`): only lexically matched procedures are injected, so **an absent `## Recalled playbooks` block is normal**, not an outage.
- Curating playbooks: drop **superseded** variants only — a lower-value duplicate whose task-signature token overlap is ≥ 0.29 with a richer same-session sibling (the 2026-12-13 pass dropped 8 superseded variants and kept the proven records). **Unproven-but-unique playbooks are NOT junk** — a 131→92 drop was over-aggressive and was reverted. `consolidate_memories` never auto-archives playbooks; retire one only by human decision.
- Ranking is empirical, not similarity: a proven procedure outranks an untried one; two playbooks with the same task signature but different steps both come back — report the disagreement, do not average. Live 2026-12-17 16:49Z: `gateway_playbook_scores_total{outcome="success"}` was 20 since the current gateway pods started, while a `recall_playbooks` query for memory-curation still returned three `0/0 (unproven)` records ranked last (`unproven playbooks sort last`) — normal: a counter moves only for procedures that rendered into a scored turn.

## Tooling (the deployment's memory-ops directory)

Locate it before citing it (reference locations in the fenced section); the script NAMES are the recall value. **Sweep/analysis** — `analyze2.py` (generation, zombie, and near-dup analysis over `documents.jsonl`), `measure.py` (stored vs declared chunk counts per session), `verify_copies.py` (per-chunk text-ratio evidence). **Rebuild**:

| Script | What it does |
|---|---|
| `rebuild-via-gateway.py` | list all memory_ids → delete all → re-add the normalized set. Destructive; run from the operator's host terminal (it needs the admin key, not the MCP path) |
| `purge-transcripts.py` | purge transcript-fragment memories (dry-run default; `--apply` to delete) |
| `dedup-sweep.py` | content-duplicate memories (same body, different headers/sessions); keeps the newest. Idempotent |
| `sweep-untagged.py` | delete untagged docs only when a tagged twin exists; untagged docs with no twin are kept |
| `renormalize.py` | delete old-format docs and re-ingest the normalized set (needs the RAG API key + memory password; REST via `kubectl port-forward` to bypass the gateway) |
| `final-cleanup.py` | full clear-and-re-add cycle for a multi-generation store (dry-run default; `--apply`) |

Reuse instead of regenerating: the master index, the curated cards, `fact-cards.json`, and the plan JSONs (`reingest-plan-*.json`, `store-fixpoint.json`, `preserve-docs.json`).

## PROJECT MAP principle (settled 2026-10-02 — do not re-litigate)

The dataset is a **PROJECT MAP** — *what we worked on / how to access it / how to proceed* — built from distilled per-project summaries + atomic fact cards + a WHO/themes card. **Not raw transcripts.** Transcripts stay local (`$DSH_HOME/sessions/`) or in backup exports. Chunking: 8192 tokens default.

## Recall hygiene (what a good memory looks like)

- Every doc opens with `[MEMORY INDEX | project: <slug> | type: <type> | topics: a,b,c]` — the header is embedded, so topic queries hit it directly. Keep the slug one of the known project slugs.
- One fact per card; 3–8 lowercase topics; exact paths, digests, versions, error strings verbatim.
- Metadata `kind` values observed: `project-summary`, `fact-card`, `methodology`, `correction`, `note`, `playbook`; `session_history` is machine-written only (the distiller's fallback path). `source` distinguishes auto-distilled (`gateway:distiller`) from curated (`dsh-curation`) — a useful recall/audit signal.

## Verify after any migration

1. `get_dataset_info` `document_count` matches the plan (accounting for auto-skipped dupes).
2. Run 5–7 probe queries through `search_memory`; the right document must land at #1 (the reference rebuild scored 7/7 at rrf 1.0 — hold that bar). Then re-export and re-run the dup analysis: zero cross-session dups.

## Gotchas

- Gateway surfaces are HYBRID (2026-12-17). **Relay:** promote `mm-rag` once with `pcai_tools({action:"describe", server:"mm-rag"})`, then call `mm-rag__list_memories`, `mm-rag__search_memory`, `mm-rag__delete_memory`, … DIRECTLY at top level. Promotion is per API key in Postgres, ttl 3600s rolling, survives gateway restarts; grants are re-read per request, and granted ≠ offered. **Local MCP client:** `mcp__pcai-llm-gateway__mcp_catalog` / `mcp__pcai-llm-gateway__mcp_call`, callable ONLY inside `run_code` as `tools["..."]`; same gate chain. Use it when a relay tool is missing/unpromoted or a program needs the call; never call both for the same effect. Relay names never exist in the tools object; `mcp__` names are never top-level.
- `/tmp` does not persist between bash tool calls — make every verification one self-contained call.
- Never run `git checkout` / `restore` / `clean` / `stash` anywhere (see `guard-uncommitted-work`).
- `forget_session(session_id)` deletes ONLY that session's `session_history` docs — the tool for a session with sensitive material. It never touches curated memories.
- The store may be password-protected (`has_password`); when it is, dataset routes need `X-Dataset-Password`. In-store deletion is irreversible; the export is the only recovery, and it restores by re-embedding.
- The retired `lessons-loop` skill (preserved in `~/.dsh/skills-retired/2026-11-16/`) owned the **sql-lessons / sql-lessons-candidates** promotion gate — a different store and lifecycle; do not conflate it with memory-store curation. Before a destructive rebuild, apply `guard-uncommitted-work` to anything on disk and run `cross-validate` on the delete/keep plan when large.

## Deployment values to resolve locally

Resolve your own equivalents (see PORTABILITY.md) before using any of these.

- Memory dataset: **discover it, never hardcode it.** `list_memories` with no `dataset_name` names the resolved store on its first line; the name comes from your identity's ★ binding or `RAG_MEMORY_DATASET` in the DSH env file.
- Gateway relay: call the `pcai_tools` tool DIRECTLY (a normal tool call, not inside `run_code`) with `{action:"describe", server:"mm-rag"}` to promote that server; its tools are then directly callable for the rest of the turn. `{action:"list"}` returns every server and tool with a one-line summary. Memory tools on `mm-rag`: `list_memories`, `search_memory`, `add_memory`, `delete_memory`, `forget_session`, `get_dataset_info`, `memory_status`, `recall_playbooks`, `record_playbook_outcome`, `consolidate_memories`.
- Distiller (gateway-side, `PCAI_LLM`): `src/pcai_llm/core/{distiller,distill_schedule,memory_write,distiller_config,playbook,playbook_score}.py` and `src/pcai_llm/api/routes_distill.py`; env on the gateway Deployment (`PCAI_LLM_DISTILLER_*`, `PCAI_LLM_CANONICAL_SKIP_TITLE_REQUESTS`, `PCAI_LLM_PLAYBOOK_*`). Runtime edits go through the admin Memory Distiller panel (DB-backed `distiller_config`), not the DSH profile; the DSH profile configures NO distiller plugin.
- Memory-ops dirs: a sweep/analysis dir and a rebuild dir of your own (the rebuild dir also holds `install-mapreduce.fish` and `plugin-build/`). Rebuild key `PCAI_LLM_ADMIN_KEY`; `renormalize.py` also wants `RAG_API_KEY` + `RAG_MEMORY_PASSWORD`.
- Parsed corpus (2026-10-04): `curated/` 570 md, `distilled/` 39 md, `dsh-gap/` 81 md, `fact-cards.json`. 2026-10-02 rebuild scored 7/7 probes at rrf 1.0.
