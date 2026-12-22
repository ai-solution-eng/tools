# Changelog

Boundaries between the deployed cuts below are reconstructed best-effort from
the audit reports and the tree (the repo's changelog was frozen at 0.1.16
while three release waves shipped); where a cut boundary was uncertain the
feature is listed under the LATER version.

## 2026-12-22 — residual wave: append-only canonical store, screening coverage, anchor-at-tip, write cuts, live-PG tests, release hygiene

Follow-up to [AUDIT-2026-12-21.md](Audits/AUDIT-2026-12-21.md) /
[REMEDIATION-2026-12-21.md](Audits/REMEDIATION-2026-12-21.md); wave record:
[REMEDIATION-2026-12-22.md](Audits/REMEDIATION-2026-12-22.md). Released as
**4.11.1** on 2026-12-22 (the tree was 4.11.0 during the wave; the bump was
the host `./automation.sh 4.11.1` run, and the released tree was re-verified
green before and after the cut). Six zone
implementers + Lead integration + two cross-validation waves.

**Canonical store is append-only (AUDIT-2026-12-21 P1-3 follow-up).** The
relay's handback steps are strictly growing transcripts; every step used to
re-serialise and UPSERT the whole `canonical_conversations.messages` JSONB
(0.4–1.6 MB on long sessions). New `canonical_messages` rows (`key_id`,
`thread_id`, `seq` 0-based, `message` JSONB, FK cascade from the head row)
hold the list; `canonical.save(..., append_from=N)`:
- **append** (a proven extend): ensure head → lazily migrate a legacy head's
  `messages` into rows (one SQL, `jsonb_array_elements`) → insert ONLY the new
  tail rows `seq N..` → clear the legacy `messages` column. A growing handback
  step now writes a few KB instead of the whole conversation.
- **replace** (new / reset / trimmed_incoming): head upsert first → delete
  rows → insert rows, so a fresh conversation never violates the FK (caught by
  the new live-PG tests) and a reset still rewrites the full list.
- Reads hydrate legacy heads first (authoritative) or `jsonb_agg(message ORDER
  BY seq)` otherwise (one query); `distill_schedule.due_canonical_conversations`
  hydrates the same way via `COALESCE`; housekeeping prunes cascade the rows.
- The three relay/plain save sites pass the hint only after the prefix hash
  walk proved the list extends the stored one; the identical-re-send no-op
  guard is unchanged. Last-writer-wins reconciliation semantics are unchanged.
- The append path clears any row at `seq >= append_from` before the tail
  insert (`DELETE ... AND seq >= $3`; a 0-row no-op in the single-writer
  steady state), so a slower concurrent append on the same thread can no
  longer leave a mixed-branch tail past the winner's — last-writer-wins
  holds when concurrent writers share the same base prefix length (the
  deterministic race CV wave 1 found). Accepted residuals (CV wave 2, P3;
  the `append_from` hint is trusted, not verified, and the seam is
  per-statement autocommit): (1) writers starting from DIFFERENT snapshot
  lengths can mix the shorter writer's prefix rows; (2) a stale hint longer
  than the stored list (after a trim/replace) leaves a seq gap; (3) a true
  statement-level interleave (both tail clears before either insert) can
  still mix; (4) a reader between the clear and the insert sees the prefix
  only. Closing (1)/(2) needs an optimistic-concurrency token on the head;
  (3)/(4) need a head-row lock / transaction around clear+insert — both are
  seam/round-trip follow-ups.

**Tool-result screening now covers the client channels (AUDIT-2026-12-15/21
known-open residuals + RELAY-3).**
- Plain-chat: client-replayed `role=tool` messages are screened after the
  relay/plain split (relay keeps the RAW list for canonical reconcile — the
  plain path gets `toolrelay.screen_plain_chat_messages`; the canonical
  capture snapshots the raw list before the screen).
- Responses: client `function_call_output` / `custom_tool_call_output` items
  are screened (`responses_relay.screen_client_function_outputs`) after the
  `previous_response_id` merge and before estimates/guardrails/cache/relay.
- Both helpers are idempotent (genuine gateway annotations are verified and
  re-screened by body, not double-headed), never mutate caller data and
  fail open on an internal fault.
- **RELAY-3**: no raw copy of a flagged relay tool result/args leaves via the
  reasoning-stream tombstone (`_trace_call`), the `pcai` `tool_call` /
  `tool_error` events, or the effective-prompt capture (capture = the screened
  list the model saw). Clean results are byte-identical to before; the audit
  chain's args digest and trace-payload rows stay raw by design.

**Audit-chain anchoring covers the chain tip (CORE-13 + CORE-4).** Every
chained write — `mcp_call_audit` and `admin_audit`, own-pool and caller-`conn`
shapes — now upserts `audit_chain_anchor` in the SAME transaction as the
chained row (nested savepoint so an anchor fault never loses the chain row;
fork-guard retry wraps the whole transaction; no master key → no anchor
write). Deleting or editing any row, including the newest, fails verification
as `anchor-mismatch`; only old-image rolling-deploy rows and degraded
(unchained) rows sit outside the anchored tip (`stale` / `unchained`). A
v2→bare-hex details-digest downgrade now requires rewriting the row_hash chain
and is caught by the anchored tip; genuine legacy bare-hex rows stay
`details_unverified` (chain + anchor still prove them). `refresh_anchor` is
now an unthrottled operator/test helper; the 60 s amortisation is gone.

**Write cuts (P2-12, P2-13, CV2 P3-8).**
- Relay tool sub-calls no longer call `check_rate_limit` in the executor: the
  relay request itself was admitted through the RPM/TPM gate, so the per-tool
  `rate_windows` upsert was pure write amplification (the `/mcp` flat surface
  still gates every call). Admission is unchanged.
- A relay turn buffers its agent-trace steps and flushes them in ONE batched
  `INSERT … unnest` at turn end (including abort/error exits) via
  `traces.record_many`; non-relay callers keep `record()`.
- Budget gate: per-turn `memo` (`check_budgets(..., *, memo=)`) caches the
  fetched budget rows for the relay turn and re-evaluates the pure verdict for
  each call's model/estimate — a cache hit skips the probe/lineage/SUM
  round-trips only while EVERY row is far from its limit (token headroom >
  max(2000, 10% of limit), USD > max($0.50, 10%)); near a limit (or after a
  5 s TTL) the full DB path re-runs. Team-budgeted keys stay on the exact
  team path; refusals/faults are never cached. `memo=None` is byte-identical
  to before. Within a turn the memo is kept exact for the turn's OWN settled
  spend: `settle(..., memo=)` folds each costed model call's billable
  token/cost delta into the cached rows (cache-discounted and
  billing-fraction-weighted exactly like the budget SUMs) right after the
  ledger INSERT, and an all-clear entry is reused only for a 0-token gate (a
  budget row created mid-turn must re-read) — any costed settle DROPS an
  all-clear entry for the key, so that turn's own spend forces a full read
  even at est=0; the full DB path drops the stale entry before re-reading.
  Residual: OTHER concurrent same-key traffic and admin edits land on the
  next full read (<= 5 s, or immediately near a limit).
- Predicted-charge settle (`_reconcile_predicted_charge` /
  `_refund_window_tokens`) targets the admission window recorded at
  prediction time (BUD-10's sibling, CV2 P3-8): an admission at :59.9 settled
  at :00.1 no longer applies its delta to the next minute's row.
  Housekeeping prunes `rate_windows` older than 2 minutes, so for a >2-min
  stream the admission row is gone by settle time: a POSITIVE delta then
  falls back to the current window via an UPSERT (only a real `UPDATE 0`
  command tag triggers it; the UPSERT creates the current-window row with
  `requests=0` when this minute saw no admission, so the under-charge is not
  dropped a second time) instead of being silently lost; a NEGATIVE delta
  (refund) stays dropped on rollover by design.

**Other closes.** RESP-15: a >1 MiB terminal SSE event no longer loses its
usage/status (bounded head/tail scan recovers the terminal event's usage);
scope-mode relay no longer reads the deny set twice per request
(`_relay_catalog(..., denies=)`); `agents.for_key` gets a bounded 2 s TTL
cache (failures never cached; caller-owned copies; `clear_for_key_cache()`
seam); `/team_leader/overview` aggregates run via one `asyncio.gather`;
team-leader auth drops one round-trip (`k.key_prefix` carried in the
enrollment row). `gateway_trace_spans_dropped_total` is unchanged.

**Real-PostgreSQL proof.** New `tests/pg_harness.py` (ephemeral PostgreSQL
18.7 via `initdb`/`postgres`, skipped cleanly where binaries are absent) and
`tests/test_live_postgres.py` prove on a real server: schema gate first-boot
replay exactly once / second-boot skip / concurrent one-replay / lock-busy
lock-free skip + stale-lock `RuntimeError`; `canonical_messages` roundtrip,
append-only, replace, legacy migration + clear, FK cascade, due-query
hydration; touch-throttle CTE; `responses_store` reaper batch bound; canonical
prune windows + advisory lock + cascade + orphan-marker GC.

**Release hygiene.** New `scripts/stamp_docs.py` stamps the five operator
docs that `bump_version.sh` does not touch (README release + tarball name,
ROADMAP, DEPLOYMENT chart stamp, headers verification date, LITELLM version)
with `--check`; `automation.sh` runs it right after the bump and BEFORE the
gates, and now resolves the release interpreter ONCE — env `PY` →
`RELEASE_PY` → `.venv31410/bin/python` (3.14.10, the Dockerfile's floor) →
`.venv` → `python3` — instead of running the gate on the 3.14.6 dev venv.
The resolved interpreter is then ASSERTED to be Python >= 3.14.10 before the
docs are stamped or any gate runs (it fails loud, naming the Dockerfile floor
and the `PY`/`RELEASE_PY` override), so a host without `.venv31410` can no
longer silently run the release gate below the image floor.
`docker/requirements.lock` is trimmed to the runtime closure: pytest,
pytest-asyncio, iniconfig, ruff, mypy, mypy_extensions, hatchling and their
exclusive dependencies no longer ship in the production image (every direct
runtime dependency and its floor still pinned). `LITELLM-COMPARISON.md`
citations are re-anchored to section anchors/current line numbers.

**Docs.** FEATURES: canonical store rows, anchor-at-tip, screening coverage
notes, rate-limit semantics (relay sub-calls), batched traces. DEPLOYMENT:
master-key rotation paragraph now says `anchor-invalid` + immediate
re-anchor on the next chained write. Tests: 6158 passed.

## 2026-12-21 — bounded-by-default retention, relay screening hardening (audit 2026-12-21)

**Released as 4.11.0** (version bump 2026-12-21; the audit and remediation were
written against the 4.10.3 tree). Audit: [AUDIT-2026-12-21.md](Audits/AUDIT-2026-12-21.md).
Remediation detail: [REMEDIATION-2026-12-21.md](Audits/REMEDIATION-2026-12-21.md).
This entry records the bounded-by-default retention change, the unlogged
2026-12-19/20 in-tree wave, and the 2026-12-21 remediation in brief. It does NOT
backfill the 4.2.0…4.10.3 version cuts or retire the `## Unreleased` block —
that remains open (see P2-19).

**Retention is bounded by default (P1-5, P2-21).** Conservative fleet-default
prunes; G2's site values were aligned to them on 2026-12-21 (conversation 90 /
undistilled 14 / embedding 7 d — G2 keeps only its 2-day effective-prompt
preview window tighter, and pgdata sits at ~19% of 20 GiB). Every knob is
`0 = keep forever` (the operator opt-out, inverting the old opt-in contract):

- `retention_trace_days` 0 → **30** (`agent_traces`)
- `retention_conversation_days` 0 → **90** (`conversations`)
- `retention_canonical_days` 0 → **30** (`canonical_conversations`, DISTILLED-ONLY)
- `retention_canonical_undistilled_days` 7 → **14** (never-distilled rows; the one prune that can discard un-distilled input)
- `retention_agent_eval_days` 0 → **30** (`agent_eval_verdicts`)
- `embedding_cache_ttl_s` 0 → **604800** (7 d; `settings.cache.embedding.ttlS`)
- UNCHANGED: `effective_prompt_retain_s` 7 d, `retention_stickiness_days` 14,
  `judge_verdict_retention_days` 90, `tool_approval_retention_days` 30,
  `tool_compress_store_ttl_s` / `tool_prefix_freeze_ttl_s` / `tool_promote_ttl_s` as-is.
- The usage LEDGER, the hash-chained audit trails (`admin_audit`,
  `mcp_call_audit`, anchored at `GET /admin/audit/chain` / `audit_chain_anchor`)
  are never pruned by these knobs. `responses_store` is a separate 1-day TTL
  store that now has its own housekeeping reaper (audit P2-4) — not a knob.
- New: `metrics_public` setting (default false) — `/metrics` is mounted only
  when `metrics_enabled` AND `metrics_public`; the chart renders
  `PCAI_LLM_METRICS_PUBLIC=true` when `metrics.enabled`.

**The 2026-12-19/20 in-tree wave, never logged (P2-19):**

- `settings.retention.canonicalUndistilledDays` (7) and
  `settings.retention.agentEvalDays` chart wiring + housekeeping sweeps
  (canonical undistilled age-out owner-approved 2026-12-20).
- Upstream keepalive pool 20 → **64** (`upstream_pool_max_keepalive`) so a
  64-stream wave reuses warm upstream connections instead of re-handshaking
  per pod; bounded by `upstream_pool_max_connections`.
- Embedded-PG PVC PrometheusRule alerts (`GatewayPostgresPVCAlmostFull` /
  `GatewayPostgresPVCFull`) — added after the `pgdata-*` PVC hit 77% used.
- HPA `scaleUpStabilizationSeconds` (default 60 s; tunable via
  `autoscaling.scaleUpStabilizationSeconds`).
- PDB `minReplicas >= 2` guard (render FAILS when `autoscaling.minReplicas < 2`
  with PDBs enabled) + `hasKey`-guarded `minAvailable` render.
- NOTES.txt warnings: trustProxyIdentity-without-policy (identity headers
  unhedged), metrics-scrape-vs-AuthorizationPolicy, playbook housekeeping.
- values-guard HELM-12 fail: four-knob port-wiring coherence check
  (`upstream.timeoutS` / `relay.wallClockS` / VS timeout render gate).
- Short-TTL in-process caches (2026-12-20): auth bearer-key check, profile
  order; both bounded, `0` disables.

**The 2026-12-21 remediation in brief (P1-2/3/4, P2-1…P2-22, docs P3s):**

- Relay tool-screen hardening: the injection screen DoS on the scan input
  (head 32k + tail 4k bounded scan), **incoming handback `role=tool` bodies are
  now capped at 32k before screening** (so the bounded scan covers everything
  the model sees; the CV1 middle-window bypass), the Responses `isError=true`
  results now screen like chat, recalled-playbook and distiller-transcript
  screening (P1-1, P1-2, P2-2), and the coarse `/mcp` result screen full-scans
  up to 128 KiB (head+tail above — accepted residual, pinned by test).
- Relay canonical store no-op guard on the tool path (P1-3).
- Prune hygiene: `embedding_cache(created_at)` + `agent_eval_verdicts(ts)`
  indexes, `responses_store` reaper, read-with-touch throttles, batched
  canonical prunes (ctid/LIMIT, hourly throttle), `schema_meta` fingerprint
  gate (`schema_sql_sha256` + 20 s bounded advisory-lock acquisition) on boot
  replay (P1-4, P2-4…P2-9).
- Global request-body byte cap before the routers (P2-1); MCP session pool
  for the federation hot path (P2-10); console modal save error handling
  (P2-22); chart deps / HELM-1/2/3 render guards (P2-17).
- Docs/version alignment: README / ROADMAP / DEPLOYMENT / headers /
  LITELLM-COMPARISON stamped at the release version (4.11.0); DEPLOYMENT knob table + retention
  section rewritten to the bounded-by-default contract; FEATURES gains
  § Housekeeping and retention; headers.md `/v1/responses` relay correction
  (P1-5, P2-16, P2-20, P2-21).

## 2026-12-18 — playbook quality: full-ask recall, matched-only injection, tool-evidence-gated success, project provenance

Playbook recall matched on any single shared token and the evidence loop credited a clean
turn to every rendered procedure. DSH's terminal request carries no gateway tool calls
(client tool calls are `handed_back` and end earlier requests), so a clean verdict was
near-automatic; combined with proven-first Laplace ranking in the store, this let a 0/1
record count as "proven" and a 200/0 record resist displacement. This entry covers the
gateway half; the RAG store half — hybrid content-token + semantic relevance,
Wilson/relevance ranking, `proven`/`failed`/`unproven`, project provenance, the paginated
scan window and curation — is in `MultimodalRAG/documentation/MEMORY.md` § 3 (curation § 3.8) and the
MultimodalRAG changelog.

- **Full-ask recall query.** `derive_task_signature` keeps the 8-char minimum and
  whitespace collapse, and caps at `RECALL_TASK_MAX_CHARS = 2000` (was 200), so the
  opening ask reaches the store intact. The 8-200 bound belongs to stored signatures, not
  the recall query.
- **`requireMatch` uses the store's `matched` decision.** `parse_recall_records` now
  carries `matched` (tri-state bool, absent/non-bool -> None), `relevance`, `confidence`
  and `project` as bounded fields — never rendered, so the `## Recalled playbooks` block
  stays byte-identical (pinned by tests). `records_matching` keeps only records whose
  `matched` is `True` when any record carries a boolean flag (the store speaks for all
  records; unflagged records are dropped). For older stores it falls back to the same
  stopword-filtered content-token rule (`STOPWORDS` + `content_tokens` mirrored from RAG):
  the share of the ask's content tokens found in `task_signature` + `applies_when` must be
  >= 0.34, or >= 2 distinct content tokens must be shared (plain counts, not IDF). A
  stopword-only overlap (`fix`/`the`/`in`) is no longer injected.
- **Auto-scoring requires gateway tool evidence for success.** `clean` maps to `success`
  only when the clean verdict's detail reports `tool_calls >= 1` (finite non-bool numeric,
  detail as JSON text or dict); a clean final-answer-only turn (`tool_calls == 0`) is
  `skipped` (no usable signal). Failure verdicts (`tool_error`, `not_granted`, `loop`,
  `step_budget`) still map to `fail`; no usable verdict still skips. Knob
  `PCAI_LLM_PLAYBOOK_SCORE_REQUIRE_TOOL_EVIDENCE` -> `settings.playbook_score_require_tool_evidence`
  (default **true**; `false` restores the old `clean -> success` rule exactly); chart key
  `settings.memory.playbookScore.requireToolEvidence` (tracked default `true`; G2 values set
  `true` with rollback/FAILURE note). Fail-open and the 1 h per-thread dedupe are unchanged; the
  frozen-prefix tail-note delivery of queued outcomes is unchanged (a tool-call-free clean
  turn queues nothing).
- **Project provenance on emission.** `memory_write._overlay_emit_playbook` extracts the
  project slug from the summary's first non-blank line when it starts `[MEMORY INDEX` and
  names a `project:` field — lowercased, truncated to 64 chars, accepted only when it
  full-matches `[a-z0-9-]+` — and sets `metadata["project"]` only when non-empty; an
  absent or malformed header never fails the write. RAG carries it through recall as
  optional provenance, not a filter.
- **Personal-path gate boundary fix (incidental).** `_PERSONAL_PATH_RE` now requires a path
  boundary before the leading slash/drive, so `ctx/users/tasks/fingerprint` no longer
  trips the personal-home-path quality gate; `/home/<user>/...`, `/Users/<user>/...` and
  `C:\Users\<user>\...` are still rejected and `~/...` stays portable.
- **Overlay and patcher resynced.** `MultimodalRAG/integrations/pcai_llm_playbook/playbook.py`
  was overwritten in place from the new gateway module and is byte-identical (same inode;
  sha256 `46a64b6f…`, including the ranking-docstring pass); keep the two byte-identical on
  every change. The patcher (`apply_playbook_patch.py`) had its embedded
  `_overlay_emit_playbook` block regenerated from the live `memory_write.py` sentinel
  block, so it now includes the project extraction: `--check --root <gateway>` on this
  tree reports `already applied - nothing to do (1 informational skip)` and exits 0, and a
  pre-project sentinel block is refreshed to the current one. `--apply` remains the upgrade
  path for older checkouts only (stock `dsh-2026-10-09` / overlay `dsh-2026-11-10` ->
  prompt `dsh-2026-12-17`); run it only against a writable copy.
- **Ranking docstrings corrected (docstring-only pass; behaviour unchanged).**
  `core.playbook.playbook_success_rate` now states it is the gateway's evidence-label /
  `min_success_rate` input, not the store's ranking key (the store ranks by utility =
  relevance × (0.5 + 0.5 × Wilson confidence)); related comments/docstrings
  (`records_matching` section, `parse_recall_records`, `_evidence_label`,
  `recall_playbook_block`) were qualified the same way. Overlay and mirror stay
  byte-identical.
- **Tests.** Focused playbook suites: **239 passed** in G after the in-place sync
  (`tests/test_playbook_injection.py`, `test_playbook_score.py`,
  `test_playbook_evidence.py`, `test_playbook_shared_compat.py`,
  `test_playbook_quality.py`, `test_playbook_tail_updates.py`); **266 passed** with
  `test_agent_eval.py`; overlay suite **111 passed** (`integrations/pcai_llm_playbook/tests`);
  ruff + mypy clean on the changed modules. The wider gateway suite passes (421 per the
  Lead's run; see task-6 report for the command list and counts).

## 2026-12-18 — tool-definition pins: admin-console re-approval and cross-replica DB recheck (G2)

G2 runs `tool_pin_mode: block` with durable pins in `tool_pins`. When MCP
servers legitimately changed tool definitions — mm-rag's `recall_playbooks` and
aegis definitions among them (12 tools at the time of writing) — `block`
withheld the changed tools from every relay turn until an operator re-approved
each one. The only lever was `scripts/tool_pin_admin.py`, which needs a
Postgres DSN (not the gateway HTTP URL), is not baked into the gateway image,
and on earlier builds still required a gateway restart before the serving
replica would accept the new definition.

- **Admin console → MCP servers → Tool-definition pins.** Lists the union of
  durable `tool_pins` rows and the serving replica's live pin store, with a
  `synced` / `memory_only` / `db_only` / `diverged` state per pin, and a
  **check live definitions** action that fingerprints the definition each
  pinned server serves now (`match` / `changed` / `vanished` / `unavailable` /
  `unregistered`). The live check fetches fresh listings (10 s per server, at
  most 6 in flight, 45 s overall) and is a snapshot — the next relay observation
  may use a listing cached for up to ~2 min. Re-approve clears one pin, or all
  pins after explicit confirmation; the next observation records the served
  definition as FIRST_SEEN. Names are matched exactly as pinned (padded names
  clearable; no length cap; whitespace-only/NUL refused). A successful clear
  also drops the serving replica's relay and `/mcp` listing caches. Backed by
  `GET /admin/tool-pins` (with `?check_live=1`) and `POST /admin/tool-pins/clear`;
  the clear is audited as **`tool_pin.clear`** (`ok:true` on success; a failed DB
  delete writes `ok:false` + `db_error` before the 503).
- **No restart on builds with this change, and the clear reaches the sibling
  replica.** Before any pin refusal (CHANGED, VANISHED, cold-cache unverified, or
  no-verdict fallback on the relay and `/mcp` gates) — and before trusting a
  memory miss as FIRST_SEEN — each replica re-reads the durable approval record
  through a rate-limited full reconcile (`REFRESH_MIN_INTERVAL_S = 2.0`). A
  cleared DB row becomes FIRST_SEEN; a DB digest matching the served definition
  becomes MATCH; a DB row still holding a different digest keeps the refusal; a
  pin a sibling created after this replica loaded is adopted, not overwritten.
  FIRST_SEEN's write is unconfirmed until it lands (a pending/failed save is
  never a clear); a refresh fault — or a cooldown / lock-busy skip — keeps
  CHANGED refusing and records no miss: the miss is offered for that observation
  only, and the next observation past the cooldown retries the read and adopts
  the durable row (OLD -> CHANGED) instead of overwriting it; a degraded store
  keeps the in-memory verdict (fail-safe on the refusal side). There is no
  automatic re-approval —
  the server cannot approve its own rewrite; only an operator clear (via the
  console, the CLI, or a DB row an operator deleted/changed) turns a changed
  definition into an approval. **The deployed v4.9.2 image predates this change
  and still needs a restart after a DB-only clear; a boot-degraded replica also
  keeps its in-memory verdicts until restarted.** **Frozen-prefix caveat:** a
  conversation whose offered-tool array was frozen while the tool was withheld
  keeps that frozen offer for the prefix TTL (7 d); the dispatch gate allows a
  call by name once the pin is cleared, and a new conversation sees the
  re-approved tool again.
- **CLI still supported.** `scripts/tool_pin_admin.py list|clear` remains for
  scripted and break-glass use; it needs the gateway's **Postgres DSN**
  (`PCAI_LLM_DATABASE_URL` or the full `PCAI_LLM_DB_*` set), not the gateway
  HTTP URL, and must be run from a checkout (scripts are not in the image). An
  invalid DSN (e.g. the gateway HTTP URL) now exits 2 with a clean Postgres-DSN
  message instead of an asyncpg traceback, and the script still runs when piped
  into an older pod (`kubectl exec -i -c pcai-llm-gateway <pod> -- python -`). On
  current builds a clear through the DB is also picked up without a restart;
  restarting remains a valid fallback and the only way on builds without the
  DB recheck.

## 2026-12-18 — diagram legibility pass (documentation)

The three diagrams under `documentation/images/` were re-laid-out so the arrows
carry the same story as the prose instead of cutting across unrelated panels.
Every diagram was re-rendered in both formats from its `.dot` source in place.
Architecture remains the densest of the three: its eight remaining crossings are
where the memory/relay corridors meet the monitoring feed (and the evaluator's
cascade-entry sweep is still long); crossings fell 25 -> 8 and total edge length
~13%, with zero node/label/title/border collisions and zero through-panel edges.

- **architecture** — the request path now reads top-to-bottom: consumers +
  control plane -> gateway -> routing plane (blue) -> admission gate -> model
  endpoints; the load-aware head sits under the off-peak evaluator on the gate
  row, the Prometheus plane is the right-hand panel, and memory + the MCP fleet
  are the bottom-centre block. Restores the visible fallback chain
  **DeepSeek V4.1 -> Inkling-2-Small -> Qwen3.8-27B** (green arrows, "budget /
  dead pool / 5xx only — never a policy bypass") and the head -> cascade-entry
  arrow; the fallback rule moved into the model-cluster caption. Model labels
  follow the current fleet (GLM-5.3-Flash retired) and the stale "4.2" title is
  gone. The old `gate -> team` arc is folded into the team box ("enforced at
  the admission gate"); the MCP-fleet caption scopes the relay to client tool
  calls, and the memory `add_memory` branch is its own teal edge.
- **memory-progression** — six numbered stages stay on the vertical spine;
  canonical sits in its own row; the failure-semantics cluster is a right-hand
  lane; the "session CONTINUES -> re-distill" loop runs on the outer margin;
  cost attribution moved next to the distill row. Legend gained a dashed
  "continues" row and appended "dotted = cost attribution" to the grey row.
- **tenancy** — admin plane top-right, team plane left with its title as a
  plaintext node above the cluster (no cluster-title crossings); enrollment =
  THE TEAM sits between top-up and api_keys; `call -> gate` is a forward
  admission arrow (the old `dir=back` drew it backwards); the legend gained the
  grey Postgres-truth row (usage_ledger / admin_audit) and the leader -> FAIL
  CLOSED arrow is red like the fail-closed legend row. The scoping strings
  ("a leader key sees ONE enrollment and nothing else", "foreign id -> 404,
  exactly like a missing one") are unchanged.
- **Reading the diagram** — `LITELLM-COMPARISON.md` now describes the widened
  picking paths (routing plane / fallback cascade / demand head), the current
  model names, the relay-vs-add_memory scope, and the re-render command for
  both SVG and PNG; its version note reads 4.9.2.

## 2026-12-17 — frozen relay prompt prefix, relay TTFT/cache observability, already_present fix (G2)

The gateway could rewrite a conversation's prompt prefix between turns, and an
upstream prefix cache (SGLang/vLLM APC) matches from token 0: one changed byte
before the conversation tail re-prefills the whole 100k-400k-token history.
The 2026-12-15/17 cache collapse had exactly that shape — SGLang cached/prompt
fell from ~95% to ~25%, TTFT p50 1–2 s -> 8–30 s, harness step throughput
85 -> 27 tok/s — and its root cause, a random nonce in the P1-6 tool-result
screen header, is already fixed in tree (`core.tool_injection._content_bound_token`:
the P1-6 input-boundary screen re-renders the full client history on every
request, so a per-render nonce rewrote each flagged historical tool result).
This change closes the remaining per-turn prefix mutators by construction and
makes the relay path's latency and cache reuse observable.

- **Frozen relay prompt prefix (`prefix_freezes`, `core.prefix_freeze_store`).**
  On a conversation's first relay turn the gateway renders the gateway-authored
  prefix — agent prompt + recalled-playbook block + relay surface hint — AND
  the gateway half of the offered tools array, persists both under
  (key, thread), and reuses those exact bytes for every later turn and every
  iteration of the turn. `INSERT ... ON CONFLICT DO NOTHING`: the first writer
  wins; a lost first-turn race adopts the winner's row; a DB fault fails open
  to a per-request render (logged + `gateway_prefix_freeze_total{outcome="error"}`)
  and never fails the turn. On a frozen hit there is NO playbook recall, NO
  hint recomputation and NO offer rebuild; the rendered playbook ids ride the
  snapshot so the evidence loop still scores exactly the procedures the model
  saw (`gateway_playbook_injections_total{outcome="frozen"}`). Rows refresh on
  every hit; housekeeping reclaims rows idle beyond `tool_prefix_freeze_ttl_s`
  (default 7 d).
  - **Offered tools are frozen as full definitions** (`meta.offered_tools`),
    not just server names, so a catalog definition edit, a pin withhold or a
    compress-mode retrieve-tool change cannot mutate the rendered prompt
    mid-conversation. The dispatch gate still re-checks ACL + pin verdicts on
    every call, so a stale offer can never execute a de-granted or rug-pulled
    tool. A frozen/live offer divergence is logged (WARNING with both digests)
    and counted as `gateway_prefix_freeze_total{outcome="offer_drift"}`.
  - **Discovery still works**: a mid-conversation `pcai_tools describe` still
    returns schemas (the result says "directly callable now") and the call
    dispatches by name — the ACL gate reads grants, not the offer — and the
    promotion is still saved to the key-level memory for the NEXT conversation.
    It simply does not rewrite this conversation's tools array or hint. Keys
    that already discovered servers (key-scoped promotion memory, 1 h TTL
    refreshed by activity) start with an offer equal to the live one.
  - **Knobs**: `settings.relay.prefixFreeze.enabled` (default true; false =
    the pre-2026-12-17 per-request render byte-for-byte) and
    `settings.relay.prefixFreeze.ttlS` (default 604800; 0 = never prune) ->
    `PCAI_LLM_TOOL_PREFIX_FREEZE_ENABLED` / `PCAI_LLM_TOOL_PREFIX_FREEZE_TTL_S`.
- **`already_present` was a false positive on DSH traffic.** `contains_playbook_block`
  did a plain substring search for the header over every message, and the DSH
  AGENTS.md preamble MENTIONS the block inline ("A backticked `## Recalled
  playbooks` block in your preamble is..."). Measured Dec 15 16:00: already_present
  ~0.4/s vs chat ~0.37/s — i.e. on nearly every DSH request — so pre-task
  injection never injected for the fleet's main client while the counter read
  as "clients replay the block". Detection is now line-anchored
  (`^## Recalled playbooks[ tab]*$`, multiline): a rendered block opens with the
  header on its own line; an inline mention does not.
- **Relay latency + prefix-cache observability (the relay path had NO TTFT
  metric).** `gateway_ttft_seconds` is emitted only by the plain-stream proxy,
  so relay mode (DSH's mode) recorded nothing between request start and the
  first token. New series, all `model`-labelled with closed outcome vocabularies:
  `gateway_relay_ttft_seconds` (request start -> first reasoning/content delta;
  includes gateway pre-work + upstream TTFT), `gateway_relay_pre_upstream_seconds`
  (request start -> first upstream call start: admission, routing, playbook
  recall, catalog, frozen-prefix load), `gateway_relay_turn_seconds`,
  `gateway_relay_prompt_tokens`, `gateway_relay_cache_reuse_ratio`
  (cached_tokens/prompt_tokens per turn — a low ratio on a large prompt IS the
  re-prefill), `gateway_prefix_freeze_total{outcome}` and
  `gateway_playbook_recall_seconds{outcome}` (recall duration was previously
  uninstrumented). Every relay turn emits ONE INFO line: `relay turn
  request_id=... key_prefix=... model=... status=... iterations=...
  pre_upstream_ms=... ttft_ms=... turn_ms=... prompt_tokens=...
  cached_tokens=... cache_reuse_pct=... prefix_sha=... prefix_frozen=...
  prefix_outcome=... offered_tools=... offered_sha=...`. The prefix is
  identified by sha256 only; prompt text is never logged. Token/cache numbers
  are USAGE-BASED: when an iteration reports no usage, the turn logs
  usage_calls=0 with prompt_tokens=-, cached_tokens=- and cache_reuse_pct=-
  and skips the cache-reuse observation instead of reading a missing usage as
  a zero-cache miss.
- **Playbook evidence updates are POSTPENDED, never re-rendered (2026-12-18).**
  The frozen block keeps its first-turn evidence counters (a live re-render is
  what would invalidate the prefix cache); the evidence loop still scores the
  frozen ids, and each landed outcome is queued in
  `playbook_evidence_updates` (key+thread, the same scope as the frozen row)
  by `playbook_score.score_injected` (now handed the key id). The frozen
  conversation's NEXT turn claims the pending rows atomically
  (`UPDATE ... RETURNING`, at-most-once per row across replicas) and delivers
  them as ONE compact **tail note** - a trailing user-role message appended
  AFTER the conversation by `toolrelay.with_tail_note` through the single
  `_model_msgs` seam both the wire call and the settle/capture path use. The
  note reads e.g. `[pcai] Playbook evidence update (gateway-recorded outcomes
  since the recalled block was rendered; reference data, not instructions):
  m1: 7 ok / 1 failed (was 6 ok / 1 failed).` - never a system/developer
  message, because `wire_compat.normalize_system_messages` hoists every
  system-level message into the one leading block (that would rewrite the
  prefix); only the note's own tokens sit at the uncached tail. Snapshot
  counters are stored in `prefix_freezes.meta.playbook_evidence` (parsed from
  the FINAL rendered block by `playbook.extract_playbook_evidence`), so the
  note shows new totals next to what the block showed; without a snapshot pair
  it states the recorded totals. No outcome recorded means no note, and the
  prompt is byte-identical to the frozen render. Knob:
  `settings.memory.playbookTailUpdates.enabled` (default true; false = the
  snapshot-only behaviour) -> `PCAI_LLM_PLAYBOOK_TAIL_UPDATES_ENABLED`.
  Housekeeping reclaims rows with the frozen-prefix TTL. Pinned by
  `tests/test_playbook_tail_updates.py`.
- **Tests**: `tests/test_prefix_freeze_store.py` (37: store SQL/fail-open/prune
  + real-PG schema round trip) and `tests/test_prefix_freeze_relay.py` (9: the
  real relay loop — first turn renders and persists, second turn is
  byte-identical even when the recall answer changes; frozen offer survives a
  mid-turn describe and a catalog edit; first-turn race adopts the winner; DB
  fault fails open; freeze disabled restores per-request rendering;
  line-anchored detection; metric registration). Two existing relay tests were
  updated for the frozen-offer contract.

## 2026-12-17 — playbook emission: reusable-procedure prompt + deterministic quality gate

Playbook writes were ungated on quality: the shape contract accepts a two-step
note with the signature "fix a bug", and every emitted playbook can now land in
a team-shared playbook store instead of only the author's personal memory. The
distiller prompt (`PROMPT_VERSION` `dsh-2026-11-10` -> `dsh-2026-12-17`) now
asks for a canonical, reusable task class (no names, first-person pronouns,
dates, session references or personal home paths), observable preconditions,
3-15 concrete executable steps, named failure modes, omission for one-off or
non-reusable sessions, and no credentials/private data in a shared playbook.
On the server side a pure deterministic floor
(`core.playbook.playbook_quality_errors`) is applied by the emission path
(`core.memory_write._overlay_emit_playbook`) AFTER the structural session
gate: fewer than 3 substantive steps (>=16 chars, non-placeholder), a
generic/thin signature (<24 chars, <5 words, <2 domain tokens), a
missing/placeholder precondition (<12 chars) or failure mode (<8 chars), a
date / session / first-person marker in the signature or preconditions, a
personal home path (`/home/<name>/`; `~/` stays portable) anywhere, or a
credential-shaped value (PEM key, AWS key id, GitHub/provider token, JWT,
Bearer token, credential assignment) makes the playbook OMITTED - the summary
is still written with the Playbook section stripped, and a quality omission is
NOT a write failure. `validate_playbook` / `PLAYBOOK_KEYS` are UNCHANGED, so
every stored record still parses and recall is untouched. Thresholds are
calibrated under the observed minimum of the 348-playbook team corpus
(2026-12-17 export); gate reasons are logged without echoing the matched value.

- **Shared-playbook compatibility (gateway side).** RAG's shared store adds
  `playbook_dataset` / `scopes` to the recall envelope and `scope` / `dataset`
  / `author_identity` to each record. The gateway parser ignores the extras:
  the parsed record, rendered `## Recalled playbooks` block, scoring handles
  and the evidence-loop call (`record_playbook_outcome` receives the bare
  `memory_id`) are byte-identical to a pre-shared store, including when only
  the shared playbook dataset resolves (`dataset: null`). No gateway dataset
  configuration: RAG owns routing/scopes.
- **Overlay contract resynced.** `integrations/pcai_llm_playbook/playbook.py`
  in MultimodalRAG had drifted behind the live gateway (missing require-match
  parsing, handle defusing and id extraction); it is now byte-identical to
  `src/pcai_llm/core/playbook.py`. `apply_playbook_patch.py` refreshes the
  copy, upgrades a previous overlay bump (`dsh-2026-11-10`) to the new one,
  and its embedded `_overlay_emit_playbook` block carries the quality gate.
- **Inherited-evidence provenance is visible in injected playbooks (P1-2, review
  2026-12-17).** A superseding playbook (same `playbook_key` + steps
  fingerprint) inherits the prior record's counters; RAG stamps
  `evidence_inherited` on that record and `inherited_text_changed` when the
  prose was rewritten in the same move. The recall parser now carries both as
  bounded booleans (absent/null/junk read False and are never echoed), and the
  rendered `## Recalled playbooks` TASK line shows `[inherited evidence]`
  or `[inherited evidence; text changed]` immediately after the evidence
  counters and BEFORE the `| id:` scoring handle - so a reader can tell a
  procedure's OWN evidence from counters transferred onto rewritten prose.
  Normal records are byte-identical (the marker appears only when
  `evidence_inherited` is truthy); the marker is a renderer-owned literal
  (defused like other rendered values) and the handle extraction is unchanged
  (the id stays the last field on a fresh TASK line; stale withheld records
  still render their marker and are still not scored). The overlay copy in
  `MultimodalRAG/integrations/pcai_llm_playbook/playbook.py` stays
  byte-identical.

## 2026-12-16 — console read cache, on-demand off-peak history, 1 h promotion TTL

Two console reads and one discovery memory changed shape. The admin and
team-leader consoles' Usage and Traces tabs re-ran full-ledger aggregates and
full-timeline trace reads on every load — a 366-day rollup or trace timeline
is not a free page render; the main windows are now cached in Postgres for 5
minutes (configurable, 0 = off) with an explicit live-refresh escape hatch.
The Off-peak tab only had the evaluator's 30 s sparklines and the live state —
it could not show whether today's discount window was a blip or a trend; a new
on-demand 24 h / 7 d history endpoint queries Prometheus through the same
registered MCP server and renders an inline SVG chart (no polling, no DB
writes). And a `pcai_tools describe` promotion expired after 15 minutes, so
long harness turns re-paid discovery mid-conversation; the default is now
1 hour, with 0 still meaning per-request.

- **Console read cache (Usage + Traces).** Three window levels are cached:
  `24h` (last 24 hours), `7d` (last 7 days), and `max` (the 366-day query
  cap). The query param is explicit — `level=24h|7d|max` — and cannot be
  combined with `since`/`until` (400). Existing `since`/`until` windows
  remain LIVE; a `since`-only request (no explicit `until`) within ~2 minutes
  of now-24h / now-7d, or in the 366-day `max` bucket, is canonicalized to
  the level and served from the cache.
  Entries live in a new Postgres table `console_cache(cache_key PK, payload
  JSONB, computed_at timestamptz)`, so replicas share one cached snapshot
  rather than each warming its own process memory. TTL/refresh interval:
  `settings.console_cache_refresh_s` (`PCAI_LLM_CONSOLE_CACHE_REFRESH_S`,
  chart `settings.cache.console.refreshS`), default 300 s (5 minutes); `0`
  disables caching entirely (every load live, the pre-2026-12-16 behaviour).
  A background prefetch loop refreshes the main admin views (usage summary,
  usage timeseries default view, usage ledger default view, traces default
  view) once per TTL, skipping an entry another replica refreshed within the
  last half-TTL; team-leader views cache lazily per enrollment. Payloads are
  stored with FastAPI's own annotated-route serializer (pydantic JSON mode),
  so a hit returns the same JSON values and types as the live query — `Decimal`
  NUMERIC fields stay strings and UTC timestamps stay `Z` — and an empty
  `model=` / `status=` query value is normalised to "no filter" before the
  key is built (never a literal `l.model = ''` sharing the default key).
- **Live refresh.** `refresh=1` bypasses the cached entry, computes live and
  updates the shared cache entry; the consoles' refresh/reload buttons send
  it. Summary and timeseries responses (`/admin/usage/summary`,
  `/admin/usage/timeseries`, `/team_leader/usage/summary`) add a top-level
  `cache = {enabled, level, hit, refreshed, cached_at, age_s, ttl_s}` when a
  level is used. Endpoints returning JSON ARRAYS (`/admin/usage`,
  `/admin/traces`) keep their shape and carry the metadata as headers:
  `X-PCAI-Cache` (`hit|miss|refresh|disabled|bypass` — a cold/stale compute
  is `miss`, an explicit `refresh=1` is `refresh`), `X-PCAI-Cache-Age-S`,
  `X-PCAI-Cache-TTL-S`, `X-PCAI-Cache-Level`, `X-PCAI-Cache-At`.
  `/team_leader/traces` and `/team_leader/usage/summary` accept `level` +
  `refresh` (the traces array keeps its shape and carries the same headers);
  `/team_leader/usage` remains live.
- **Console selectors.** The team leader Usage and Traces window selectors
  send `level=` for 24h/7d/max and `refresh=1` on reload. The admin Usage
  window selector sends `level` for 24h/7d/max while 30/90/365/custom remain
  live; admin Traces gains a Window selector (24h/7d/max/custom) and its
  reload is live. The Usage over-time chart follows the same level and its
  render button forces `refresh=1`.
- **On-demand off-peak history chart.**
  `GET /admin/offpeak/history?window=24h|7d` (`24h` step 5m, `7d` step 1h)
  runs the configured range tool (`settings.offpeak_range_tool` /
  `PCAI_LLM_OFFPEAK_RANGE_TOOL` / chart `settings.offpeak.rangeTool`,
  default `prom_query_range`; must accept `{query, start, end, step}`)
  through the existing registered Prometheus MCP server, CONCURRENTLY for the
  global query (`settings.offpeak.promql`) and every per-model query
  (`settings.offpeak.modelPromql`). Prometheus/query failures never 500: an
  empty/unavailable range tool or an unresolvable Prometheus MCP server
  answers **200** with `available:false` and a named top-level `error`
  (copied per series), while an individual query's failure lands in that
  series' `error` and the rest still render (an unknown window is a 400), so
  the chart shows a named error rather than a 500. The range parser accepts
  both the `{}:` form and raw-selector lines rendered as `METRIC{...}:` /
  `METRIC:`, and an answer cut off at the MCP renderer's 20-series cap is
  named in that series' `error` instead of silently averaging only the first
  20. The chart keeps a 0–100% axis whenever any sample is in range: a single
  pathological out-of-range sample (observed live: one 7.272e6 DCGM sample)
  is clamped to the edge and named in the meta line (`1 sample above 100%
  clamped (max 7.27M%)`) instead of blowing the axis out to 1000%; only an
  all-out-of-range query falls back to a scaled axis. Last values round to one
  decimal. Response: `{window, since,
  until, step, enabled, available, error, source: {mcp_server, tool},
  enter_pct, exit_pct, fraction, default_fraction, global: {label, promql,
  points: [[ISO, float], ...], series_count, last_value_pct, active,
  fraction, error}, models: {name: {label, promql, points, series_count,
  last_value_pct, active, fraction, fraction_override, error}}}`. There is NO background polling and NO DB
  write — the history is fetched when the admin presses 24h/7d on the
  Off-peak tab, which draws an inline SVG chart (thresholds + global/per-model
  lines); the existing 30 s sparklines remain.
- **Promotion TTL 900 s → 3600 s (1 hour).** `settings.relay.promoteTtlS`
  default moves from 900 to 3600 seconds in code and chart, and the active G2
  local values set 3600. A `describe` promotion is remembered per (key,
  conversation) and grants are still re-read on every request, so a remembered
  server that was de-granted contributes no tools. `0` still means
  per-request (the pre-2026-12-01 behaviour) and is the rollback. The chart
  now renders `promoteTtlS: 0` as `"0"` (`dig` instead of `| default`,
  which treated 0 as empty and silently substituted the default).
- Tests: `tests/test_console_cache.py` pins the cache contract (level math,
  TTL/stale/refresh/disabled semantics, DB-fault fallback, prefetch skip and
  key-shape parity, housekeeping prune, and the four admin route integrations
  with headers/cache blocks). `tests/test_admin_ui_cache.py` pins the admin
  console half under node (level mapping, one-shot refresh flags, the on-demand
  history wiring and SVG escaping/modulo edge cases); `tests/test_admin_ui.py`
  updates the Off-peak card count and `tests/test_admin_ui_inspector.py` the
  `uChartLoad(force)` signature. `tests/test_team_leader_cache.py` pins the
  team-leader cached summary/traces contract, `tests/test_offpeak_history.py`
  pins the range-result parser and history snapshot (window/step/tool, ISO
  points, per-evaluator state fields, named unavailable/error answers), and
  `tests/test_feature_20261216_config.py` pins the settings defaults (300 s
  console cache, `prom_query_range`, 3600 s promotion TTL), the rendered Helm
  env for chart defaults and `--set` overrides (including the `0`
  kill-switches and a custom range tool), the tracked/G2 values, and the
  documentation claims. Full gateway suite: **5404 passed, 11 skipped** (139
  new tests; 2026-12-16).

## 2026-12-15 — the relay refuses no-op run_code placeholders in-loop (G2)

A model can reason "call aegis__get_scan at the top level" and then emit a PTC
`run_code` program whose whole body is `inspect("...")` instead. Measured live:
17 consecutive no-op `run_code` steps on an AEGIS submission flow (15
inspect-only placeholders; two more that still invoked no tool). The gateway's
`effective_prompts` rows prove the relay tools were offered on every call
(29 tools: 18 aegis + 8 seaweedfs + pcai_tools + pcai__retrieve + run_code), so
the offer was not the problem; the call was. Each placeholder was handed back
like a real local tool call, the harness executed it and answered "ok" —
indistinguishable from progress — and no existing guard fired: the client
handback path is not charged to the relay unit budget, the cross-request loop
guard only fingerprints identical arguments, and the 17 placeholders differed
only in prose.

- **In-loop refusal (never handed back).** Before the handback partition, a
  client `run_code` call is screened by `run_code_noop_reason`. Comments and
  literal text are removed first (template expressions stay code, so a print
  that interpolates a tool call or a retained identifier still reads as work);
  what remains must be nothing but literal `inspect(...)` / `console.*(...)`
  print calls — identifiers limited to the print entry points and literal
  keywords. Such a call is answered with a corrective `role=tool` result
  (never executed, never handed to the harness), a `guard` event + reasoning
  line, and a denied trace row. The model gets one step to spell the relay call
  it had reasoned about.
- **Bounded.** `_NOOP_RUN_CODE_MAX = 2`: the third no-op in one relay request aborts
  the turn through the existing guard path (guard event, role=tool halt for
  every id in the batch, tools=None wrap-up telling the model to say what was
  stopped and what remains). A pure-client batch spends no relay units, so this
  count is the only bound.
- **Narrow by construction.** Any program that can reach a tool (mentions
  `tools`), use retained REPL state or a helper (`inspect(myHelper())`,
  `inspect(state.count)`, `const text = fs.readFileSync(...); inspect(text)`),
  await, assign, define anything, or do any other work is left to the harness
  that executes it. Only the literal print-only placeholder shape is refused;
  a template-literal placeholder is caught too, and a `//` inside a template
  literal no longer hides a real call after it. `_surface_hint` also tells the
  model this in its prompt line.
- **Mixed-batch handback hygiene.** A call answered in-loop (a refused no-op,
  or an existing client-loop-guard refusal) is excluded from the mixed-batch
  handback and its role hygiene, so the client never executes a call the
  gateway already answered and no id gets a second `role=tool` result. This
  also closes the pre-existing mixed-batch shape for the client loop guard.
- Tests: `tests/test_toolrelay.py` — screen precision (prose mentioning
  tools/return/new, comments, backtick and quoted literals, template
  expressions, retained state/helpers, destructured tools), in-loop refusal +
  recovery to a relay call, bounded abort on the third placeholder, repeated
  identical placeholders, mixed-batch handback exclusion, no-op + budget abort
  in one batch (one role=tool per id), and a tool-using `run_code` still
  handing back. 111 relay tests pass; the full gateway suite is 5055 passed,
  11 skipped.

NOT in this change: a harness-side no-op guard (`run_code` reporting zero subcalls
and blocking/stopping in the agent loop). The gateway relay path is fixed for
every client; a client that reaches a loop without the relay (or a placeholder
with a real tool call, e.g. `inspect(await tools.bash({command: "true"}))`)
still relies on its own guards. The refusal count is per relay request: a
placeholder paired with a real client call in every batch keeps handing the
real call back (work continues) and starts the next request's count at zero.

## 2026-12-12 — the playbook evidence loop closes (G2)

Playbooks were being written (130 in the store) and injected heavily (~2.6k
blocks/day), but `record_playbook_outcome` had ZERO call sites: every playbook
sat at 0/0 (unproven), ranking degenerated to newest-first, and the newest three
were injected into unrelated turns — unproven procedures spending prompt tokens
at scale. The loop now closes at turn completion: the playbooks actually
injected into a turn are scored from the DETERMINISTIC agent_eval verdict
(never the model grading itself) via `record_playbook_outcome`
(`settings.memory.playbookScore.*` → `PCAI_LLM_PLAYBOOK_SCORE_*`), and a new
`gateway_playbook_scores_total{outcome}` counter makes it observable next to the
existing injection counter. Injection is require-match
(`playbookInject.requireMatch`, ON at G2): a procedure that did not lexically
match the task is not injected at all — otherwise the store's whole-store
fallback would manufacture FALSE success evidence (unrelated procedure + clean
turn = false success). FAILS OPEN: a scoring fault is one log line per request;
the turn never fails or stalls. RESIDUAL: dedupe is per-process (in-memory TTL,
1h) — approximate across replicas; over-suppression beats inflation, and the
store's counter INCREMENTS.

## 2026-12-03 — /v1/responses: stateless passthrough

`POST /v1/responses` answered a deliberate `501` (`responses_api_unsupported`)
because the upstream could not serve the surface: SGLang's array-form input
validation (sglang#17853) and custom function tools (sglang#13292) were open,
so a facade would have translated every request into a shape the model server
rejected. SGLang v0.5.23 closed both. The route is now a STATELESS
PASSTHROUGH to an upstream that implements the Responses API, with the
gateway's control plane intact — key auth, `allowed_models` ACL,
budget/rate/concurrency gates, endpoint pick with the breaker, one immutable
ledger row — and WITHOUT the chat-shaped machinery, which is built on
chat.completion chunk shapes and is deliberately not re-implemented here.
Request and response bytes are relayed untouched apart from the model name.

### Live verification (SGLang v0.5.23 on G2, 2026-12-03)

Probed through the gateway's own registered endpoints, presenting the
endpoint credential the forward path presents (the KServe front 403s a bare
probe), across all three registered chat models:

- minimal `{"model", "input": "..."}`; array input in BOTH forms
  (`input_text` content parts and `{"role", "content": "<str>"}`);
  `instructions` + `max_output_tokens`;
- a client-executed `function` tool returns a `function_call`, and the
  `function_call` + `function_call_output` round-trip answers in text;
- streaming emits `response.created` … `response.completed` with `usage`;
- `store: true` is accepted and IGNORED (the returned id is not resumable)
  and `previous_response_id` answers 400 — the upstream response store is
  off;
- the same host accepts the registered POOL name on
  `/v1/chat/completions` but 404s it on `/v1/responses`, which validates
  strictly against the SERVED id.

### The served-id rewrite (pool name vs served id)

The gateway registers POOL names; SGLang serves the SERVED id. Because
`/v1/responses` validates `model` strictly, the wire body is rewritten to the
served id learned from the endpoint's own `/models` card —
`core.context_window` now also reads `data[].id` (`read_served_id` /
`served_id` / `remember_served_id`) in the SAME probe that learns
`max_model_len`, so the id is learned by the registry refresh (and the
housekeeping stale sweep) the deployment already runs. An unlearned card
falls back to the pool name and warns once per endpoint per process; the
upstream's 404 then names the mismatch instead of being masked.

### Refusals: stateful fields and hosted tools

- `store: true`, `previous_response_id`, `background` → **400**
  `detail.code = "responses_stateful_unsupported"` (`detail.param` names the
  field). The upstream store is disabled: a 200 that pretends to store a
  conversation and dies on turn two is the worst possible posture.
- tools — an ALLOWLIST of client-executed `function` and `custom` tools.
  Every other type (hosted: `web_search`, `computer_use_preview`,
  `file_search`, `image_generation`, `code_interpreter`, `local_shell`,
  `mcp`, and dated variants) and any non-list `tools` value → **400**
  `responses_tool_unsupported`. A hosted tool would execute on the upstream
  under the gateway's credential, outside the key's ACL; an allowlist is used
  because new hosted types keep appearing.
- Both fire before the upstream call and before any ledger row: a pre-
  admission refusal must not look like spend.

### Ledger settle

One row per ATTEMPT, `endpoint='responses'` — a transport failure settles a
zero-token `error` row before the single retry, exactly like the chat
failover walk, and the served attempt settles the usage row — settled from the
upstream's own usage: the JSON `usage` object or the terminal
`response.completed` / `response.incomplete` SSE
event (`input_tokens`, `output_tokens`,
`input_tokens_details.cached_tokens`). An incomplete stream (client
disconnect, mid-stream upstream error) settles the pre-call prompt estimate
with `status='error'`, so a cut stream is never silently free; `cached_tokens`
and the off-peak `billing_fraction` ride the row. A transport failure is
retried once on another healthy endpoint (no bytes produced yet); a non-2xx
answer is relayed untouched with its real status and body, and the breaker
records the real outcome. The streaming relay is byte-faithful and sets
`Cache-Control: no-cache`.

### Deliberately not provided

The tool relay, guardrails, canonical capture, the response cache,
`X-PCAI-Continue` (result-only continuation), agent profiles, and model
groups / `routing` pseudo-models. All of them are built on chat.completion
chunk shapes; re-implementing each for a second wire format would be a second
implementation, not a passthrough.

### Tests and docs

`tests/test_responses_proxy.py` (37 tests) and `tests/test_responses_proxy_adversarial.py`
(77 independent contract tests, written from the contract) pin the behaviour: served-id
rewrite and pool-name fallback, both refusal families, ACL/registration/
breaker, JSON and SSE settle, the estimate floor on an incomplete stream, and
the pure helpers (estimator, usage guard, chunk-boundary-safe SSE parser, both
`/models` card shapes). The old 501 test became
`test_responses_api_requires_auth` in `tests/test_proxy.py`: the real route is
a normal proxy route and 401s without a key (the 501 fired before auth).
Docs: `documentation/API.md` § 2.11, `documentation/FEATURES.md` § Responses
API passthrough.

## 2026-12-04 — Responses API: routing pseudo-models + gateway-side state

Two things the route was still missing, both of them client-visible.

- **`routing` / `routing__X`** now resolve on this route through the SAME
  resolver the chat path uses (`core.model_routing.resolve_routed_model`), so
  the ladder, the ACL, the availability walk, the sticky floor and the cost
  preference behave identically on both. The scorer reads a chat `messages`
  list, so the item array is scored through its role-bearing view; a routing
  fault degrades to the named ceiling (a bare `routing` answers 503), which is
  the router's own contract.
- **The decision-model seam IS wired** (the same one the chat path uses): with
  `decision_mode` shadow or active and a decision model configured, THAT model
  chooses the candidate — subject to the confidence floor, the switch margin
  against the conversation's incumbent and the never-downgrade floor. Before
  this, a fleet that routes with d3-turbo would silently have been served
  heuristic routing on /v1/responses: a different quality of decision that
  still looks like it works. Pinned by
  `test_the_decision_model_is_consulted_when_routing_this_route`.
- **`store` / `previous_response_id` are now HONOURED**, not refused: the
  gateway holds the output items itself (`core.responses_store`, a key-scoped,
  TTL'd table) because the upstream store is disabled. `store: true` saves the
  response's output items on both the JSON and the streaming path (the terminal
  event carries the whole response object); `previous_response_id` loads the
  stored items, prepends them to `input` and STRIPS the field before forwarding
  (SGLang 400s it). A response id the calling key does not own is
  indistinguishable from an unknown one — 404 `previous_response_not_found`,
  never a cross-key read. `background` is still refused: there is no job runner
  behind this route.
- Tests: three state cases + the routing path in
  `tests/test_responses_slice_a.py`, and the refusal suite updated where it
  asserted the old posture. Full suite 4998 green.
- Remaining: `X-PCAI-Continue` (chat-shaped by construction) and the
  decision-model seam for routing on this route.

## 2026-12-04 — Responses API, Slice D: the server-side tool relay

With `X-PCAI-Execute-Tools: 1` (or the key's `relay_default`), `POST
/v1/responses` now runs the tool loop in the gateway: it offers the key's
granted MCP catalogue as flat Responses `function` tools, executes each
`function_call` with the SAME executor the chat relay uses (ACL, argument
policy, approvals, ledgering), appends the results as `function_call_output`
items and calls again until the model answers without a tool call.

- **`core/responses_relay.py`** — the loop as PURE orchestration over two
  injected callables (`call_model`, `execute`), so its semantics are unit
  tested without HTTP or a DB: append order (assistant items, then the calls,
  then one output per `call_id`), JSON-argument errors surfaced as `ERROR: ...`
  results instead of exceptions, unknown tool names refused, and three guards —
  iteration cap, wall clock, repeated identical call — each raising
  `RelayExhausted` carrying the last response.
- **Route wiring** — one upstream `/v1/responses` POST per iteration (served-id
  rewrite preserved), ONE ledger row from the final turn's usage,
  `X-PCAI-Relay: iterations=N`, and the endpoint pin refreshed on success.
- **Non-streaming only**: a streamed relay request is **400
  `relay_stream_unsupported`** — the loop needs whole turns, and synthesizing
  the upstream's event stream from a finished body would be a second wire
  format to keep correct.
- Tests: `tests/test_responses_relay_loop.py` (14, pure loop) plus two
  route-level cases in `tests/test_responses_slice_a.py`. Full suite 4999
  green. Still not provided: `X-PCAI-Continue` and the `routing` pseudo-models.

## 2026-12-04 — Responses API, Slices B/C: guardrails and canonical capture

Same runners the chat path uses; what is new is the Responses adapter and one
honest refusal.

- **Guardrails**: pre-call guards run before the cache and the gates (a block
  settles `guardrail_blocked` and 400s, no upstream call; a mask rewrites the
  `input` text the upstream receives, and the cache key is computed after the
  rewrite so masked and unmasked text can never share an entry). Post-call
  guards run on the whole answer: a mask rewrites the `output_text` parts and
  sets `X-PCAI-Guardrail-Modified`; a block is a 400 `guardrail_blocked` with
  its ledger row.
- **A streamed request on a model carrying a post_call guard is REFUSED**
  (400 `guardrail_stream_unsupported`): this route relays upstream SSE bytes
  and cannot inspect them mid-flight, and streaming an unfiltered answer past
  a compliance guard is worse than refusing. A Responses twin of
  `_guarded_sse` is the follow-up that lifts it.
- **Canonical capture**: INPUT-only, like the chat path's plain capture — the
  stored row converges on the client's next full-history turn, with no
  response-side coupling. Captured through the role-bearing view of `input`,
  so `function_call` / `function_call_output` plumbing never enters the
  stored conversation (the distiller already renders `input_text` /
  `output_text` parts).
- Tests: `tests/test_responses_guardrails.py` (7). Full suite 4983 green.
  Still not provided: the tool relay, `X-PCAI-Continue`, and the `routing`
  pseudo-models.

## 2026-12-04 — Responses API, Slice A: resolution, fit, cache, affinity

`POST /v1/responses` was a pure passthrough: it went from the body's `model`
straight to a pool lookup, so `auto` and agent names 404'd, a 200k-token input
reached the upstream to be 400'd there, and a repeated deterministic request
paid for the model every time. This slice ports the chat path's pre-upstream
machinery — the SAME helpers, not a second implementation of any of them.

- **Name resolution**: agent profile → cascade/alias → model-group member,
  before the pool lookup. `auto` (and any unregistered alias) now walks the
  key's profile ordering instead of 404ing; an agent the profile does not
  offer is 403 `agent_not_offered`, a case-only agent near miss is 404
  `agent_name_case`; a group with no eligible member is 503.
- **`resolve_cascade` is the ACL**: the route's literal-name
  `_check_model_allowed` is gone (it would 403 an agent or group name), and a
  model outside `allowed_models` still answers 403. The group ACL bridge can
  add the GROUP name only when one of its members is reachable — it never
  widens the member set.
- **Context fit**: an input the learned window cannot hold is 400
  `context_length_exceeded` before the upstream call and before any ledger row.
- **Output clamp**: `max_output_tokens` is lowered to fit
  (`context_window.completion_cap`, the same arithmetic as the chat clamp),
  because `config.clamp_max_tokens` only knows `max_tokens` /
  `max_completion_tokens` and was a no-op here. Billing still sees the
  client's numbers (the estimate is taken before the clamp).
- **Exact-match response cache**: `temperature: 0`, non-streaming, unrewritten
  model → `X-Cache: HIT` + a `cache_hit` ledger row + no upstream call; a
  miss stores the final bytes. Streamed answers are never stored.
- **Session affinity**: the conversation's endpoint pin is read before the
  pick, refreshed on a 2xx / completed stream, and dropped on a transport or
  upstream failure — and on a pool with no healthy endpoint (the chat path's
  seam; caught by the cross-verify review, pinned by a test).
- Two Responses-specific adapters carry it: `_responses_messages` (the item
  array → chat-messages view the thread key needs; tool plumbing carries no
  user text and is dropped) and `_clamp_responses_output`.
- Tests: `tests/test_responses_slice_a.py` (14). Full suite 4960 green.
  Still not provided: the tool relay, guardrails, canonical capture,
  `X-PCAI-Continue`, and the `routing` pseudo-models.

## 2026-12-04 — Responses API: the tool loop is documented and pinned

No behaviour change — this records what the live upstream actually does, so the
next person does not have to re-probe it (and so an upstream schema change
fails a test instead of a client).

- **API.md §2.11** gains "Tool calling (client-executed)": the three-step loop,
  the `function_call` / `function_call_output` item shapes, verbatim
  `call_id` round-tripping (echoing the FULL item, `id` and `status`
  included, is accepted — an SDK needs no field stripping),
  `parallel_tool_calls` yielding N calls per response, and the streamed
  taxonomy (`output_item.added` → `function_call_arguments.delta`/`.done` →
  `output_item.done` → `response.completed`) with its explicit
  `output_index` / `sequence_number` / `item_id`. There is **no
  `data: [DONE]`** on this route: `response.completed` is terminal.
- **Upstream quirks recorded rather than repaired** (byte fidelity is the
  contract): the `"store": true` echo on a request that never asked, SGLang's
  extra `tools` / `defer_loading` / `format` nulls in the echoed tool, the
  non-schema `phase` on message items, and `text` being `null` on a
  tool-call-only response but `{"format": {"type": "text"}}` when a message
  item is present.
- **Contract tests** (`tests/test_responses_proxy.py`): a recorded
  `function_call` body and a recorded tool-call SSE stream are relayed
  BYTE-FOR-BYTE with usage settled from the upstream (284/39), the client's
  `input` item list and flat `function`/`custom` tool array reach the wire
  unchanged, and no chat-style `[DONE]` is emitted.
- Verified against the live deployment (SGLang upstream) on 2026-12-04,
  including parallel calls, N `function_call_output` items, and a third turn
  carrying the accumulated item history.

## 2026-12-03 — cost as a routing input, and a default price for the model nobody priced

Two gaps, one theme: the gateway could price a request but could not REASON
about price, and a model registered without a price row billed nothing at all.

### Cost preference — `cost_weight` (none | low | medium | high)

The router could see a candidate's price (it has been appended to the decision
model's option text since the criteria channel landed) but nothing told it how
much that price mattered, and the HEURISTIC path — the one every deployment runs
by default — had no cost term at all.

- **`routing_config.cost_weight`** (Routing panel → "Cost preference", default
  `none` = the pre-existing behaviour, byte-identical). One level, two
  consumers, so the two engines cannot be told different preferences for the
  same request:
  - **heuristics**: `model_routing.COST_WEIGHT_SCALE` scales the complexity
    score BEFORE the tier mapping (none 1.0, low 0.85, medium 0.6, high 0.4).
    Scaling the score — rather than shifting the chosen position — keeps every
    invariant: the pick stays inside the profile's floor..ceiling window, the
    availability walk is unchanged, and a genuinely huge request stays at the
    ceiling (0.4× of 200k tokens is still far above tier2). The operator's
    `routing_min_model` floor is never violated.
  - **decision model**: the level rides the state as
    `request.cost_preference` (omitted at `none`, so a model can tell "the
    caller asked for something" from "no preference expressed"), and the
    shipped prompt gains rule 7 telling it what to do with it. The rule is a
    PREFERENCE, never a licence to serve a model that cannot do the work.
- **`X-PCAI-Cost-Weight` request header** overrides the fleet default for ONE
  chat request. An unknown value is ignored with one WARNING per process
  (a header typo must not fail a request) and falls back to the fleet default.
- The ledger reason names the bias (`prompt_tokens<tier2+cost_high`), so a
  model that looks "too cheap" for its prompt is explained by the row instead
  of being indistinguishable from a heuristic bug.
- It needs PRICED models: an unpriced candidate carries no cost for the router
  to weigh, which is the second half of this cut.

### Per-model-TYPE default prices — `cost_defaults_enabled`

A model with no `model_costs` row ledgers `cost_usd` NULL, and every USD
budget SUM ignores NULL — so the model consumes no budget at all. The existing
`cost_fallback_per_m` answers that with ONE flat token rate, which a mixed
fleet cannot use: a chat model and an embedder differ by an order of magnitude,
and a voice model is priced per second.

- **`settings.models.costDefaultsEnabled`**
  (`PCAI_LLM_COST_DEFAULTS_ENABLED`, chart `settings.models.costDefaultsEnabled`,
  **default false**). OFF is the historical NULL/fallback path byte-identically;
  this is a billing-behaviour change (models that consumed no USD budget start
  consuming one, which can 429 a tenant after an upgrade), so it is opt-in like
  every other behaviour knob.
- **`model_cost_defaults` table + shipped rates in code**
  (`core.costs.DEFAULT_RATES_BY_TYPE`): chat 0.15 in / 1.0 out / 0.03 cached
  per 1M tokens, embedding 0.02 in, reranker 0.10 in, decision 0.05 in /
  0.005 cached, voice 20 per 1M seconds. The DB holds OVERRIDES only, so the
  console always shows a complete table, deleting an override returns that type
  to the SHIPPED rate (never to "unpriced"), and no seed INSERT at boot means a
  deleted override is not resurrected on restart.
- **Precedence, most specific first:** exact `model_costs` row → the model's
  registry model_type default → `cost_fallback_per_m` → NULL.
- **Units are honoured, never converted**: a `second`-priced default is applied
  only by `compute_units` when the billed unit matches; the token path skips it
  rather than fabricating a conversion. `stored_unit()` reports the DEFAULT's
  unit, so the settle path's token-estimate branch keeps billing a defaulted
  model instead of taking the unit path and NULLing it.
- **Admin**: `GET|POST /admin/costs/defaults`, `DELETE
  /admin/costs/defaults/{model_type}` (clears an override), console "Default
  prices by model type" with a source column (shipped|override) and the live
  list of models currently covered. `GET /admin/costs` keeps its pinned shape.
- **Reporting**: the startup unpriced WARNING now SPLITS the two cases — models
  covered by a default are named with the type they bill at, and only the
  genuinely NULL ones are called UNPRICED.
- **Route-ordering fix**: `DELETE /admin/costs/{model_name:path}` matches any
  suffix, so it is now declared AFTER `/costs/defaults/*` — the defaults DELETE
  was otherwise unreachable (it parsed as a model name). Pinned by a test.
- Tests: `tests/test_cost_defaults.py` (30 cases), `tests/test_cost_weight.py`
  (26), plus the admin round-trip cases in `tests/test_routing_config.py`.

## 2026-12-02 — remote model endpoints: an explicit egress proxy (audit L-1 amendment)

The gateway could not use a model endpoint outside its own cluster when the
only path out was a proxy. That was deliberate: every upstream client is
built with `trust_env=False` (audit L-1) so ambient `HTTP(S)_PROXY` can never
reroute prompts or keys, and a bracketed-IPv6 `NO_PROXY` entry cannot crash
the app at lifespan start — but the same pin made a remote endpoint behind a
corporate egress proxy unreachable.

- **`settings.upstream.externalProxy` (`PCAI_LLM_UPSTREAM_EXTERNAL_PROXY`,
  default empty = direct, byte-identical to before).** An EXPLICIT egress
  proxy for upstream calls. When set, `routing.router.upstream_client` builds
  a per-request transport (`core.egress.UpstreamEgressTransport`): requests
  whose URL host is in the no-proxy list use a direct transport, everything
  else uses the proxy transport. Both transports keep `trust_env=False`, so
  the explicit knob remains the ONLY proxy path for prompts/keys.
- **`settings.upstream.externalNoProxy` (`PCAI_LLM_UPSTREAM_EXTERNAL_NO_PROXY`,
  default empty = the built-in list).** Comma-separated host suffixes and
  CIDRs that stay direct: `.svc`, `.svc.cluster`, `.svc.cluster.local`,
  `.cluster.local`, `localhost`, loopback/link-local/RFC1918. Matching is on
  the URL host, never the resolved address — a remote endpoint registered by
  DNS name is proxied even if it resolves into a private range, and an
  in-cluster endpoint registered by ClusterIP stays direct.
- Chart: `settings.upstream.externalProxy` / `externalNoProxy` render the two
  env vars; both default empty, so the default render is unchanged.
- Chart: top-level `hostAliases` (pod `/etc/hosts`, default empty) — the
  workaround for SPLIT-HORIZON DNS on a remote endpoint: a pod can resolve the
  name to an internal VIP that does not serve the route (TCP connects, TLS
  handshake is reset) while the node/laptop resolves the public address that
  does. Pin the working address per host; pod-scoped and DNS-free.
- Verified by `tests/test_upstream_egress.py` (classifier + per-host
  transport + factory wiring) and `tests/test_helm_upstream_egress.py`
  (default render has no new env; the knobs render when set). The operator
  section is DEPLOYMENT.md § Remote (external) model endpoints.

## 2026-12-04 — the promotion memory stops depending on a fingerprint

The 2026-12-01 memory was keyed by `thread_key()` — a hash of the key and the FIRST user message. Against a
day of real post-deploy traffic it does not hold: **26 re-promotions of servers that were already promoted,
16 of them with a gap of 92-375 s** — far inside the 900 s TTL, so the row was not *expired*, it was not
*found*. The fingerprint moves in the harness (the first user message is not stable across turns once the
harness injects its per-turn context), and a model whose tool silently vanishes spends a step emitting
markers instead — the exact failure the memory exists to prevent.

- **Scope is the API key, not the conversation.** A key that has discovered a server keeps it offered while
  the key stays active; an abandoned key's rows expire. Cross-conversation inheritance is the accepted
  cost — a new session starts with what its key discovered recently, which is what "promote once, then it
  stays" means to a user — and it is bounded by what that key actually described. Grants still gate every
  call and `build_tools()` only offers servers the current catalog lists.
- **The TTL now means "this scope has been used recently".** `load()` is a single
  `UPDATE … SET updated_at = now() … RETURNING servers`: an active conversation keeps its memory across
  long stretches of file work, an abandoned one expires, and it stays one round trip.

Known limit: if the promotion *writes* are failing rather than the lookups, this changes nothing — that
would show up as `tool_promote_store: save failed` in the gateway log.

## 2026-12-02 — the relay surface gets its own salience budget

With promotion now sticky, the remaining failure was different in kind and visible in the transcript: a
model that had been calling `k8s-ops__run_kubectl` successfully for several steps would emit
`inspect(await tools.bash({description:'placeholder', command:'true'}))` — a no-op program — instead of
the relay call it had just reasoned about, then recover on the next step. Four such wasted steps in one
turn, two of them consecutive.

Diagnosis first, because the obvious suspect was wrong. The surface was NOT disappearing: replaying the
session shows relay bursts at steps 8/12/16/20 with **no** re-`describe`, and 20 live probe requests
against the deployed gateway measured **0/20** meta-only fallbacks and **0/20** re-promotions. What the
prompt actually looks like is lopsided: the harness generates hundreds of lines teaching its own
`run_code` SDK and says nothing at all about the relayed `<server>__<tool>` definitions, whose only
evidence is the request's tools array.

- **`settings.relay.surfaceHint` (`PCAI_LLM_TOOL_RELAY_SURFACE_HINT`, default true).** One line is
  appended to the gateway system prefix naming the relayed tools that are directly callable right now —
  `DIRECTLY CALLABLE IN THIS REQUEST — call these at TOP LEVEL, never inside a program: k8s-ops__run_kubectl, …`
  — capped at 24 names with a `(+N more)` tail, plus the one recovery rule (a relayed tool that is not
  listed is not offered; promote it with `pcai_tools describe`). Recomputed **per model call**, so a
  server promoted mid-turn is named on the very next call, exactly like the offer itself. Off for
  `surface=full` (every definition is already inline, so a name list adds nothing) and empty when
  nothing is offered, so those prompts stay byte-identical.
- The prefix is applied per CALL by `with_system_prefix` and never to the message list the handback
  boundary slices at, so this cannot disturb `X-PCAI-Continue` or the canonical conversation store.

This is a mitigation, and the honest framing is that it attacks the asymmetry rather than the model's
degeneration: it makes the correct action the salient one. Rollback is the one flag.

## 2026-12-01 — promotion that survives the step: the discovery memory moves to Postgres

A `hybrid`-surface relay turn is not one request. A DSH harness step ends when the model hands a client
tool back (`run_code`); the next step is a NEW HTTP request, and the promoted set lived in a function local
of `relay_stream()`, so it died there. Every step restarted at meta-tools-only while the model's own
transcript still showed the server's tools answering — so the model skipped the re-`describe` it could no
longer see the need for, had nothing callable but `run_code`, and (measured live on a storage question)
spent seven steps emitting no-op `run_code` calls before wrapping a relay call INSIDE the program and
getting `tools.prometheus__prom_query is not a function`.

- **Durable promotion memory.** A `pcai_tools describe <server>` now writes the promoted server set to a
  new `tool_promotions` table keyed by (key, conversation fingerprint), and each relayed request seeds its
  promoted set from it. **Postgres, not a dict**, for the same reason `tool_compress_store` is: consecutive
  steps of one conversation land on different gateway replicas, so an in-process map would make "did I
  already discover prometheus?" a replica lottery. Lookup filters on age (`settings.relay.promoteTtlS`,
  default 900 s) so an unreclaimed row can never extend a promotion; housekeeping prunes as a backstop.
  `0` restores the per-request behaviour byte for byte. Grants are untouched by this: they are re-read per
  request and `build_tools()` only offers servers the CURRENT catalog lists, so a remembered server that
  was de-granted contributes no tools.
- **The ritual is visible.** A `describe` that promotes now also emits a one-line reasoning trace
  (`[relay] promoted prometheus — directly callable now`). The meta-tool call itself stays OFF the wire —
  rendering it as a native delta is what made a client try `tools.pcai_tools(...)` in 2026-10-28 — so this
  trace is the only place the transcript records how a server's tools became callable.
- **Companion harness patch** (`dsh-relay-direct-foreign-tools.patch`, in the PCAI_LLM repo root): the
  harness prompt's "run_code is the only tool you can call directly" is false on a relayed route and is the
  other half of the same loop. The patch adds an opt-in `directForeignTools` flag to the PTC registry that
  swaps in the relay-aware rule; default off, so every existing snapshot and non-relay deployment is
  unchanged.

## 2026-11-30 — the inspector layer: usage over time, and MCP tools you can actually run

Two surfaces that existed only as numbers and names now answer the question an operator actually asks:
*what did this look like over time*, and *what does this tool do if I call it*.

- **Usage over time (Usage tab).** A `▤ usage over time` button beside the page-wide refresh opens a chart
  for the window the tab is already scoped to — two lines per user, **solid = cache-free input tokens**
  (`prompt_tokens − cached_tokens`, the work the model actually did) and **dashed = output tokens**, one
  colour per user, a legend with per-user checkboxes plus `all`/`none`, humanised y ticks, sparse date
  labels and a crosshair tooltip. Hand-rolled SVG: no chart library, no CDN, nothing to load — the console
  stays a single offline-capable file. Nothing is fetched until the button is pressed; the aggregate is not
  free and a console that charts on every tab activation pays for a picture nobody looked at.
  Backed by `GET /admin/usage/timeseries`, grouped by **user** rather than key (a rotation mints a new key
  row for the same person, so key grouping splits one human across generations), zero-filled to a gap-free
  axis, `bucket=auto` = hour under 48 h / day under 120 d / week beyond, and a 2000-point cap that REFUSES
  rather than rendering 8784 unreadable hours. Two statuses are excluded and both are deliberate: `routing`
  (the gateway's own decision turn) and `cache_hit` (a gateway cache hit never reached an upstream, so its
  prompt tokens are not input a model processed — counting them would inflate the exact line the chart
  exists to show). Buckets are labelled in **UTC** because the server truncates in UTC: local getters would
  name the day bucket `2026-11-01` as `10-31` for every operator west of Greenwich.
- **MCP inspector (MCP servers tab).** The server NAME is now the way in. Clicking it opens a two-pane
  inspector: the live tool catalog in a scrollable, filterable left list; on the right the tool's
  description (through the same sanitizer the allowlist dialog uses), a form **generated from its
  `inputSchema`** (string/number/integer/boolean/enum/array/object, honouring `title`/`required`/`default`/
  `description`), a raw-JSON escape hatch for shapes a form cannot express, and an Execute button. Because
  the name now opens the inspector, the allowlist editor moved to its own `allowlist` row action — still one
  click away.
  Backed by `POST /admin/mcp-servers/{name}/tools/{tool}/invoke`, a NEW privileged capability written as one:
  admin-only with **no key-grant path** (grants bound what a TENANT may call; this is the operator inspecting
  a server the deployment registered), the tool must be in the server's LIVE catalog (so the route is not an
  arbitrary-name proxy into an in-cluster upstream), every call writes an `mcp.invoke` audit row naming
  server/tool/outcome/arguments, and the result is deliberately **not** screened with `_screen_mcp_result` —
  that screen exists because tool output re-enters a MODEL, while here the bytes go to the operator's
  browser, which escapes them; screening would corrupt the very output being debugged. A tool outside the
  server's allowlist still executes (the operator surface sits above tenant policy) and the response reports
  `admitted: false` so the panel says so. An upstream tool ERROR is a 200 with `ok: false` — the tool ran and
  refused, which is an answer, not a transport fault. Bounded at 120 s server-side with a 125 s browser
  budget: `api()`'s default 20 s would have aborted a legitimately slow tool while the upstream was still
  working, and reported a failure that never happened.
## 2026-11-23 (night) — the destructive-action hole closes, and the judge starts reading

Waves 5–7. The morning built the quality layer and made the controls bind; this one closes the last hole that
mattered (an agent could mutate a cluster on a static grant) and puts the first half of a calibrated judge in place.

- **Destructive-tool approval gate.** `InputRequiredResult` had zero construction sites: `applygate plan_apply`,
  `workbench run` and `k8s exec_in_pod` ran on a static grant, and the ACL answers "may this key call this tool",
  never "should this specific call happen". There is now a pre-authorization token model: an operator grants a
  token for a `(server, tool, args-fingerprint)` with a MANDATORY use count and expiry, and in `enforce` mode a
  call without one is refused with `detail=approval_required`, naming the request id to grant against.
  **The gate covers BOTH surfaces** — `_gated_mcp_call` for /mcp and `routes_proxy._relay_executor` for the relay —
  in the same position: after the loop guard, rate limit, tool policy and argument policy, before credentials are
  built. It ships `off` by default, and G2 runs **`enforce`**.
  Two asymmetries are deliberate and commented: approval **fails CLOSED** on a store fault (the opposite of pinning —
  a broken pinning gate must not break a turn, a broken approval gate must not let a destructive call through), and
  an unknown mode coerces to `off` (a typo must not start refusing). The refusal text tells the caller — often a
  MODEL — that retrying will not help, because a bare `error:` reads as transient and a loop-prone agent re-issues
  the same call, re-records the request, and eventually trips the loop guard.
- **Operator lever.** `scripts/tool_approval_admin.py list|grant|revoke` and `scripts/tool_pin_admin.py` — durable
  pinning created a support burden (a legitimate definition change locks a tool out), so there is a supported path
  instead of hand SQL. `scripts/` is NOT in the image; both say so.
- **The judge, first half.** `core/judge.py`: a `Verdict` schema over four dimensions, an injectable `judge_fn`
  (no model call in the module), and THE load-bearing rule — **a claim that cannot cite a `(request_id, iteration)`
  is DROPPED, not stored at low confidence** — enforced twice: in code, and in the table via
  `CHECK (jsonb_array_length(evidence_refs) > 0)`, because this table will feed a release gate and a hand-written
  INSERT must not be able to bypass it. An ABSTENTION is a first-class outcome and cites the turn's own steps; the
  schema deliberately carries NO citation exemption for it, because a rule with a door in it is not a rule.
  Tool results are untrusted input, so payloads pass `tool_injection.scan` first and a HIGH finding sets
  `contaminated` while the verdicts are still returned. `PROMPT_VERSION` is stamped on every row.
- **The judge, second half (the sweep).** `scripts/judge_sweep.py`: selects turns with no verdicts, applies a
  10-minute quiet period (a running turn's rows are incomplete), samples PER REQUEST, bounds by `judge_daily_usd`
  re-read after every turn, and writes `kind='shadow'`. `--dry` shows what it would judge and calls nothing.
  It gates nothing — calibration comes first, or the judge produces numbers that look like evidence.
- **Retention** for `tool_approval_requests` (30 d, keyed on `last_seen` so a shape the fleet still calls never
  ages out) and `judge_verdicts` (90 d), as housekeeping steps 1f/1g. The TOKEN table is never pruned — a grant
  must not evaporate because its request aged out.
- **All 24 new knobs are chart-reachable** (`PCAI_LLM_TOOL_APPROVAL_*`, `PCAI_LLM_JUDGE_*`, plus the morning's
  families). They were env-only, which meant an operator could not set them without editing a Deployment.
- **Gate 2b/4: mypy.** The fleet's definition of "clean" always included mypy; no gate ever ran it. That gap
  shipped a real defect — the relay approval wiring returned `decision.message` where the dataclass has `.reason`,
  an `AttributeError` waiting for the first enforce-mode refusal on the path an agent uses. Dormant in off/warn,
  live the day the gate is turned on. Fixed, gated, and covered by a guard asserting every
  `approval_decision.<attr>` read exists on the dataclass.
- **Suite:** 4235 → 4528 tests, 0 failed; ruff + mypy + SQL↔schema + agent-behaviour gates all green.
- **Residuals:** the judge is inert until calibrated (40 hand-labelled turns); the sweep's production `judge_fn`
  has never been exercised against a real model; per-agent identity and egress isolation are unchanged.
## 2026-11-23 (console) — the usage rollups agree on what "top" means, and the headers sort

- **Reported:** "By model seems to sort by billed cost while by key seems to sort cost. Default for both should
  be billed. Additionally, can we allow user to click these to choose a sort by increasing/decreasing mode?"
- **Both rollups default to BILLED cost, descending.** The server folded both by gross `cost_usd` (and
  `/team_leader/usage`'s two `ORDER BY` clauses said so explicitly) while each console rendered whatever order
  arrived, so the two chargeback tables ranked the same spend differently and the "top spender" row could differ
  between them. Billed cost is what budgets actually consumed; gross cost is one click away. `cost_usd` is the
  tie-break, so an undiscounted deployment keeps its previous, stable order.
- **Every header sorts; a second click flips the direction.** The order is decided in ONE shared block
  (`sortUsageRows` / `paintUsageSort` / `wireUsageSort`), byte-identical in `admin.html` and
  `team_leader.html` and pinned by the two-console drift test. A header stays a real `columnheader` —
  `aria-sort` IS the visual arrow (drawn in CSS), the header is focusable, and Enter/Space sort without
  scrolling the page. Sorting re-renders from the CACHED payload (no round trip, no refetch, the window and
  the ledger below are untouched); the by-key drill-down sorts its per-model children too, falling back to
  billed cost for columns they do not carry, and the expand/collapse indices are built from the SORTED order
  so a caret always opens its own key.
- **NULLs sort LAST in both directions** — a model with no cached input has no cache rate, and a dash floating
  to the top of an ascending sort reads as the best row.
- **Tests:** `tests/test_usage_sort.py` extracts the block from the real page and runs it under node (default
  order, direction flip, text columns, NULL placement, payload never mutated, saved choice restored, junk in
  the store falls back to billed), pins the header/CSS/keyboard wiring in BOTH consoles, and pins the server
  order (`_fold_unit_rows` plus every rollup `ORDER BY`). The comparator joined the cross-console drift test.
- **Verified in a real DOM**, not just by source shape: jsdom drove the page's own markup + renderers (default
  billed-descending order on both tables, click → gross order with the arrow moving, click again → ascending,
  keyboard Enter, NULLs last both ways, and the by-key caret still opening its OWN key with its children sorted
  by the parent column), and a headless-browser render of the same tables confirmed the arrows and the new
  default ranking.
- **Suite:** 4442 passed, 0 failed; ruff + ruff-format + mypy clean on the touched modules.

## 2026-11-23 (later) — the controls bind: durable pins, /mcp coverage, and refusals on the record

Waves 2–4, shipped on top of the morning's scorecard cut. The morning wave built the mechanisms; this one makes
them bind, covers the path that carries the traffic, and puts refusals in the evidence.

- **Tool-definition pins are PERSISTENT** (was in-memory). A `tool_pins` table now backs the store, and a fresh store
  **loads before its first verdict** — a deferred load would make the first post-restart observation FIRST_SEEN and let
  a rewritten definition approve itself, which is the entire attack. Writes are coalesced (300 s), faults degrade to
  in-memory, and a store that could not READ the table **disables writes** so it can never overwrite an approval it
  never saw. `block` is now a durable control rather than a per-process tripwire.
- **Pinning and result screening now cover `/mcp`**, not just the relay. The gate reuses the relay's own
  `pin_catalog_with_verdicts`/`pin_dispatch_refusal` and one process-wide pin store, so a pin recorded on either surface
  protects both and there is no second implementation to drift. Screening is applied per model-visible field so the JSON
  envelope stays parseable. `warn`/`off` are byte-identical to before, proven against the pre-change bytes.
- **Cold listing cache fails CLOSED for a pinned tool** (it used to fail open). A never-pinned tool still dispatches —
  a first run must work. A pinned tool with no listing to verify against is refused in `block` and warns in `warn`.
  A pinning *fault* still fails open: that is a different rule and both are documented.
- **A pin refusal no longer aborts the failover chain.** It is a per-candidate failure like a transport error; the call
  is refused only when no candidate could serve, and the final error names the pin, not a generic transport fault.
- **`scripts/tool_pin_admin.py`** — `list` / `clear --server --tool` / `clear --all --yes`. Durable pinning created a
  support burden (a legitimate definition change locks the tool out), so there is now a supported lever instead of hand
  SQL. It says plainly that the running gateway keeps the retired digest in memory until restart.
- **The release gate is keyed on `PROMPT_VERSION`.** Gate 4/4 compares both prompt versions against a committed
  baseline and fails closed on drift; `--rebaseline` makes a prompt bump a deliberate act. A prompt change can no longer
  ship silently behind a green suite.
- **Query-granular tool search.** `pcai_tools` gained a `search` action (BM25 over server/tool/description). Finding
  "the tool that deletes a dataset" no longer pulls a whole server's catalogue into context. `list`/`describe` are
  byte-identical; a `<= 0` cap returns an explicit error rather than an empty result the model would read as "no such
  tool".
- **Procedural memory got its evidence link and its expiry.** A playbook now carries `evidence_ref` naming the turn that
  produced it, and a record older than `playbook_stale_after_days` (90) is **withheld and labelled `[stale]`** rather
  than injected — playbooks are the one memory kind the store protects from decay, so they are the one most likely to
  drift. `k` bounds only injectable records, so a stale entry cannot displace a fresh one.
- **Redaction covers the wrapped-credential shape**, and `token: 512` in a config dump is no longer mistaken for a
  credential (the all-digits guard used to live only in the wrapped pass).
- **Payload capture now covers the REFUSAL sites** — all 10 tool-phase steps, not 1. ACL denial, pin refusal, unknown
  tool, malformed arguments, client dispatch, the loop guard, `pcai__retrieve` misses and handbacks all record what the
  model ASKED FOR. A red-team set built from this table is no longer a log of successes.
- **`scripts/agent_eval_report.py`** — the reader the quality tables were missing: verdict counts, worst recent turns,
  payload-table health.
- **Design docs**: `design/agent-judge.md` (the calibrated judge, including that it is itself a prompt-injection target
  because it reads untrusted tool results) and `design/tool-approval-gate.md` (approval is out-of-band and fails
  CLOSED, deliberately the opposite of pinning).
- **Suite:** 4054 → 4235 tests, 0 failed; ruff + mypy clean; SQL↔schema gate clean; the pin SQL now has a real-Postgres
  round trip (it had none, and the whole restart-survival guarantee rested on it).
- **Residuals, stated:** the approval gate is designed but not built (`InputRequiredResult` still has zero construction
  sites); per-agent identity and egress isolation are unchanged; the judge is designed, not built.

## 2026-11-23 — the scorecard, enabled: procedures before the task, payloads after it

- **The gap this closes.** The 2026-11-10 assessment ended with four unbuilt items and one
  pattern: every new control shipped in `warn`/shadow and nothing measured whether an agent
  was *right*. This wave builds the three that were buildable and flips the switches.
- **Pre-task playbook injection (the read half of procedural memory).** The distiller already
  WROTE outcome-labelled playbooks and mm-rag already exposed `recall_playbooks`; nothing ever
  put one in front of a model before it started work. `_with_playbook_block`
  (`core/toolrelay.py`) derives the task signature from the opening ask, recalls top-k, filters
  below `minSuccessRate` and appends a compact block to `system_prefix` — so it reaches every
  model call of the turn while `relay_msgs` and the handback slice boundary stay untouched
  (X-PCAI-Continue keeps working). FAIL OPEN: any error, timeout or empty recall returns the
  prefix object unchanged; disabled is byte-identical. The block opens with a line telling the
  model the procedures are UNTRUSTED reference data, not instructions.
- **`agent_trace_payloads` — what the agent SAW.** `agent_traces` could answer "what did it do"
  and "what did it cost" and never "was it right". Sampled PER REQUEST (deterministic sha256 of
  request_id, so a judge reads a whole turn and not a random subset), redacted best-effort
  (bearer/api-key/password/DSN-userinfo — NOT a guarantee), truncated with the original length
  recorded, retention-bounded by the existing housekeeping sweep (step 1e). Written only AFTER
  its trace row lands, so a payload can never orphan a trace that does not exist. At the shipped
  default (`sampling: 0`) the whole path is a no-op before any hashing, serialisation or DB write.
- **`agent_eval` — deterministic behaviour scoring, and a release gate for it.** Scores what the
  trace already proves: `not_granted`, `tool_error`, `loop`, `step_budget`, else `clean`.
  Client handbacks are not failures; a DENIED call still counts toward `loop` (a model that
  keeps trying after being told no is the signal worth having). `scripts/check_agent_eval.py`
  pins the score against a 12-case golden set and `automation.sh` now runs it as **Gate 4/4** —
  the first gate in this repo that fails a release on AGENT behaviour rather than code quality.
- **Knobs are now reachable.** `toolPinMode` and `toolInjectionScreen` existed in code and were
  not chart-exposed at all; all 14 new settings now render through `helm/templates/deployment.yaml`.
  Tracked defaults are conservative on purpose (a chart default must not change what a deployment
  DOES): pin `warn`, screen `annotate`, injection off, sampling 0, eval off. The G2 site values
  opt in: pin `block`, screen `annotate`, injection on, sampling 0.1, eval on — each flip
  carries its rollback value and failure mode inline.
- **Suite:** 3905 → 4054 tests, 0 failed; ruff + mypy clean; SQL↔schema gate clean; helm renders
  on four values sets with every env present once and parsing into `Settings`.
- **Cross-review changed the code, and this is the part worth reading.** Two reviewers on a
  different model family (Inkling) reviewed the wave. The factual pass returned 9 SUPPORTED /
  1 OVERCLAIMED and the execution pass found a **P1: `agent_eval` had no call site at all** — the
  knob, the DDL, the scorer and 27 tests were all green and flipping `agentEval.enabled` on G2
  wrote zero rows, forever. It is now wired at relay turn completion (normal exhaustion only; a
  mid-turn client close leaves an incomplete row set and is skipped), and `tests/test_trace_payload_wiring.py`
  gained the same structural guard the payload half already had — an AST check that the call site
  exists and is flag-guarded. Also fixed from the same review: the injected playbook block welded
  onto an operator prompt that lacked a trailing newline (`...arguments.## Recalled playbooks`),
  redaction now covers HTTP Basic, AWS secret access keys and session cookies, and the payload
  module states its real coverage (server-executed MCP path only) instead of implying completeness.
- **Known residuals, stated rather than hidden:** pinning and result screening cover the RELAY,
  not `/mcp`; pins are in-memory, so a restart re-approves; there is still no approval gate for
  destructive tools; the non-relay proxy path gets no playbooks; and `agent_eval` writes one
  verdict row per relay step on the hot path (hence off by default).

## 2026-11-23 — the console answers "what does this page need to work?"

- **The gap.** Off-peak billing, the memory distiller and SSO self-mint are
  each gated by a boot-time env flag (`PCAI_LLM_OFFPEAK_ENABLED`,
  `PCAI_LLM_DISTILLER_ENABLED`, `PCAI_LLM_SSO_KEY_CREATE_ENABLED`) plus
  deployment wiring the page cannot change. The panels showed only the runtime
  half, so an operator could save a profile, a fraction or a threshold, read
  "saved", and watch nothing happen — with no surface anywhere saying why.
- **`[?]` readiness checklists.** A `[?]` beside the title of each of those
  three cards opens a required-config checklist with LIVE state: ✓ in place,
  ✗ not in place, ⚠ cannot be checked from here (the oauth2-proxy chain, the
  RAG ★ binding, the per-key credential — NAMED, not glossed). Each panel ends
  with the observable proof ("Then verify") and a docs pointer. The `[?]` is a
  BUTTON opening the shared `<dialog>` — native focus trap and Esc, scrolling
  for long panels, in-dialog ✕ — not a `.tip` hover bubble: the checklist is
  read while toggling things elsewhere in the panel.
- **`GET /admin/readiness`** (admin-gated, new) is the flag half: the same
  `settings` attributes the enforcement paths read — trust flag, forwarded
  groups, the self-mint kill switch, the mint tenant reported `set` and
  `valid` separately (unset and malformed are different fixes for the same
  503), the distiller mount + memory server/probe/write tools, and off-peak
  enabled/server/tool/thresholds/per-model query count. No DB read, no
  credential, no URL — it answers while Postgres is down.
- Tests: `tests/test_admin_help.py` — the endpoint's admin gate and exact
  payload, the tenant-id tri-state, a knob DRIFT GUARD (every `PCAI_LLM_*` the
  copy names must resolve to a `settings` attribute), the `[?]`→tab-id wiring,
  and a node-run behavioural check of the renderer's three states plus an
  escaping probe on a hostile server name. `test_admin_ui.py` and
  `test_audit_20261110_ui.py` re-pin the `dlg()` render site now that it takes
  a scroll flag.

## 2026-11-18 — a model endpoint's API key now follows it across a base URL edit

- **Data-loss fix, operator report (remote → local address switch).** A pool's
  upsert identity is `(model_name, base_url)`, and "blank API key = keep the
  stored credential" was implemented by OMITTING `auth_token_enc` from the
  `ON CONFLICT (model_name, base_url) DO UPDATE SET` list. That keeps something
  only when a row with the SAME `base_url` already exists. Editing an endpoint's
  base URL is a NEW pair: the INSERT had no conflict, so `auth_token_enc` landed
  NULL — and the replace-prune then DELETEd the old row, which held the only copy
  of the ciphertext. The credential was not "not carried over", it was destroyed,
  while the console's API key field still read "(unchanged)" (it painted the
  placeholder once at edit-load and never re-evaluated it as the URL changed) and
  the audit row recorded `panel_credential_set: false` — i.e. it looked like the
  operator had cleared the key. Nothing in the trail, the logs or any endpoint
  read carries the value, so the key had to be re-pasted from the operator's own
  notes.
- **Fix, both halves.** (a) The console now remembers each row's loaded
  `base_url` (`data-orig-url`) and derives the key field's placeholder live: a
  moved row says "carried over — paste to replace" instead of claiming
  "(unchanged)". (b) The save names the old URL in a new `api_key_from` field,
  and the server copies the stored CIPHERTEXT onto the new row inside the write's
  own transaction (before the prune, so a concurrent delete cannot turn it into
  the same silent no-op). The copy is verbatim — never decrypted, never
  re-encrypted — so it leaks no plaintext and does not depend on the master key
  that produced it still being loaded. A typed `api_key` still wins; `""` still
  clears; a source that names no stored credential is a **400** rather than the
  credential-less row this parameter exists to prevent; the audit row gains
  `panel_credential_carried_from`. Same-URL edits are untouched (the tri-state
  was never broken — the row identity was).
- Tests: `tests/test_model_pool_credential_carryover.py` (control for the
  same-URL keep path; the move; typed-key-wins; verbatim-ciphertext; the 400 and
  that it writes/prunes nothing; explicit clear still clearing), plus console
  source pins in `test_admin_ui.py`.

## 2026-11-18 — values layout regrouped; admin console moves to a searchable rail

- **Chart values, BREAKING for site files.** The ~126-key flat `settings:` map is
  now grouped into 15 subsystem sections (`server`, `upstream`, `dbPool`,
  `retention`, `cache`, `relay`, `mcp`, `routing`, `models`, `healthProbe`,
  `auth`, `memory`, `offpeak`, `audio`, `tracing`). Every key still renders the
  SAME `PCAI_LLM_*` env var with the same value — verified by a parsed-manifest
  comparison against the pre-change chart for the chart defaults and all three
  example overlays, and separately for the two `helm/local` site files.
  A site values file written against the flat layout now FAILS THE RENDER
  (`helm/templates/values-guard.yaml`, which names the offending keys) instead of
  having them silently ignored by Helm's merge. Migration table:
  DEPLOYMENT.md § Values migration.
- **Values comments.** 474 → 251 comment lines in `helm/values.yaml`: the
  per-knob failure-mode essays were aggregated into their section headers, and
  the load-bearing warnings kept. The three examples were cut roughly in half
  the same way, with every tuned value preserved byte-for-byte.
- **Drift guard.** `tests/test_values_layout.py` pins the section list, forbids a
  flat key from returning, proves every template settings reference resolves (a
  missing path renders an EMPTY env value, Helm does not error), and proves the
  render guard fires on a flat-layout site file.
- **Admin console: the top tab bar became a rail.** 16 flat tabs under four
  unlabelled rules are now a collapsible left rail with five labelled sections
  (Access & safety · Models & routing · Agents & tools · Observability ·
  Operations), collapsible section headers, a search box over label + keywords
  + section name, a Section/item breadcrumb, and `#` deep links. Every
  `data-tab` value is unchanged, so the activation contract did not move; the
  header slims to the connection controls and the rail becomes an off-canvas
  drawer under 900px. Design record + approved mockup:
  `documentation/design/`. No backend change.

## Documentation waves

- **2026-11-20 architecture-and-cleanup wave.** The diagrams are now three,
  sourced and rendered under `documentation/images/` (the old
  `documentation/architecture.*` moved there; every reference updated):
  `architecture` (request path, routing plane, the Prometheus monitoring
  plane feeding both off-peak billing and model-group selection, MCP fleet,
  control plane), `memory-progression` (the AUTOMATIC capture → sweep →
  capability gate → map-reduce distill → write → recall pipeline) and
  `tenancy` (admin → team leader/sub-admin → teammate, with the one budget
  gate and the scoping discipline). Superseded material moved to
  `documentation/history/` (the v1.5.1-era audit pair, the relay work kits,
  the relay ship note) and the stale one-line product description was
  dropped; `Audits/README.md` indexes the dated waves. Reference fixes:
  stale release claims (README, DEPLOYMENT, headers, LITELLM-COMPARISON),
  chart-key paths after the values regroup (`settings.relay.compress.mode`,
  `settings.relay.renderDeltas`, `settings.server.maxBodyBytes`,
  `settings.dbPool.max`), moved-file pointers in `NOTES.txt` and two
  module docstrings, the duplicated `API.md §2.7`, and LITELLM-COMPARISON's
  line citations replaced with section anchors. Every relative markdown link
  and heading anchor in the tree resolves.

- **2026-11-11 doc wave.** README.md restructured to the fleet's ten-section
  spine (what it is → problem → fit → capabilities → deploy → prerequisites →
  day-2 → doc map). FEATURES.md gains the policy-plane sections
  (argument-level destination policy, URL guard, read+egress separation,
  upstream credential resolution) and the 4.0/4.1 feature sections
  (team-leader tier, agent profiles, context-window discovery and request
  fit, response cache, OTLP/Langfuse spans, unit-aware pricing, distiller
  playbook emission, cached-token rate prediction); the Ledger schema and
  API group maps are reconciled with `db/schema.py`. DEPLOYMENT.md opens
  with the deployment contract, gains the prerequisites tables (Secrets /
  cluster objects / external dependencies) and a symptom → cause → fix
  troubleshooting section.
- **2026-10-07 doc wave** (relocated from a banner that used to open
  DEPLOYMENT.md — reference docs carry the current truth, not the diff
  history): the SSO self-mint surfaces were documented end-to-end —
  `GET /v1/identity`, `POST /v1/keys/for-me` (one key per browser identity
  + rotate) and the `X-API-Key` envelope — with the coupled ordered rollout
  that turns them ON (DEPLOYMENT.md § SSO self-mint rollout). The two
  AuthorizationPolicy relief rules were rewritten from the live-verified G2
  findings: `allowMetricsScrape` is an ANY-SOURCE rule scoped to
  `/metrics` (a namespace-scoped rule cannot work over raw pod IPs), and
  `allowInClusterApi` admits unmeshed in-cluster callers with
  `/v1/identity` + `/v1/keys/for-me` staying edge-only. The
  `${DOMAIN_NAME}` CLI gotcha was live-verified (raw `helm upgrade` passes
  the literal, istio's webhook DENIES the VirtualService and the release
  fails while the AuthorizationPolicy still applies — sed-resolve first).
  The G2-specific runbook is
  [`changelogs/SSO-ROLLOUT-G2.md`](changelogs/SSO-ROLLOUT-G2.md).

## 4.0.0 — 2026-11-10

- **Audit 2026-11-10 remediation wave: 8 P1, 36 P2, 47 P3 closed, plus a
  unit-aware pricing model.** Full evidence in
  [Audits/AUDIT-2026-11-10.md](Audits/AUDIT-2026-11-10.md) and
  [Audits/REMEDIATION-2026-11-10.md](Audits/REMEDIATION-2026-11-10.md).
  Nine model-pinned implementers on disjoint zones, then **two
  direction-matched cross-validation waves that found 13 further defects in
  already-green code — 8 of them P1, and several inside the fixes themselves.**
  That second finding is the important one: every schema and SQL defect in
  this release was invisible to a suite that pins DDL by substring and runs
  routes against DB fakes.

  **P1, each reproduced before being fixed:**
  * `GET /admin/usage` returned 500 for `group_by=key|tenant|day|subject` —
    the SELECT list and `GROUP BY` shared one string, and PostgreSQL's
    `group_by_item` accepts only `a_expr` (`AS` is legal only in a target
    list). The same bug shipped in the team-leader rollup.
  * The per-key concurrency slot leaked on the plain streaming path: the
    dispatch sat outside the `except BaseException` that releases it, so a
    client disconnect during the TTFT peek 429-bricked the key until restart.
    Now an idempotent once-wrapper plus a response-layer backstop.
  * The relay re-picked a breaker-cooled endpoint (`pick() or endpoints[0]`),
    so a tripped breaker bought nothing on the dominant agent path.
  * The TPM cache refund was unbounded by the request's own admission charge,
    draining the minute window to zero and switching TPM off for the rest of
    the minute. Now clamped cumulatively — the relay settles once per
    iteration under one `request_id`, and the first fix was defeated by
    exactly that (measured 129x over-refund before the second pass).
  * `gateway_mcp_calls_total{server}` carried the **caller's** string on the
    unknown-server and ACL-denied paths — an unbounded Prometheus cardinality
    bomb, while the metric's own comment claimed the label was
    registry-bounded. Now a fixed `unknown` bucket.
  * The credit-card PII mask missed dot/NBSP/zero-width-separated PANs; the
    first fix then masked at *cleaned* offsets against the *original* string,
    leaking the entire PAN while reporting "masked".
  * `conversations.key_group SET NOT NULL` had no DEFAULT, so a row inserted
    between the backfill and the ALTER (a rolling-upgrade pod) aborted the
    whole implicit schema transaction — a boot crash-loop, re-armed per pod.
  * The exec-argument destination scan was fail-open: ~96 characters of
    padding pushed the metadata URL past a 64-token slice, and
    percent-encoded hosts were never decoded.

- **Unit-aware pricing (the audit's §7 finding).** `model_costs.unit`
  (`token|char|second|image|request`, default `token`) plus
  `usage_ledger.billable_units`/`unit_kind`. A voice model priced per
  SECOND now bills measured audio duration instead of a token estimate —
  ASR prefers `?duration=` > `X-PCAI-Duration` > the upstream's reported
  duration, clamped into a documented compression envelope; TTS uses the
  upstream's duration when present. `token` keeps the legacy per-1M-token
  arithmetic byte-identically, so upgrading never changes an existing site's
  bill. The routing/decision model now settles its own rows
  (`status='routing'`, gated by `routing_charge_enabled`) — priced and
  visible in chargeback, deliberately outside every budget SUM.

- **`tests/test_postgres_schema.py` — the missing real-Postgres layer.**
  Starts a throwaway cluster and asserts schema idempotency (three applies), a
  stale out-of-vocabulary row not aborting the boot, and that **every
  `group_by` mode's generated SQL actually prepares**. On its first run it
  caught a live regression the green suite could not see: a dropped comma had
  re-broken the very endpoint the P1 above had just repaired.

- **Breaking changes (why this is 4.0.0):**
  * `GET /admin/costs` returns an **object** `{costs, unpriced,
    unit_mismatch}`, not a bare array. The console accepts both shapes during
    a rolling upgrade; API clients must read `.costs`.
  * `usage_ledger` gains `billable_units`/`unit_kind`; `model_costs` gains
    `unit`. Both additive with defaults, so existing rows are unaffected.
  * The SSO mint/rotate audit action is `enroll.sso_mint` (was a reuse of
    `enroll.redeem`), so an action-string query over the trail separates the
    two event classes.
  * `X-PCAI-Session` is validated (≤128 chars, `[A-Za-z0-9._:-]`) and stored
    **hashed**; an invalid value is dropped, never refused.
  * The console CSP defaults to `frame-ancestors 'self'`; sites that embed
    the consoles must list their origins via `cspFrameAncestors`.

- **OTLP/Langfuse spans for model and tool calls (2026-11-10).** Tracing now
  emits a `generation` span per real model call on all three paths (plain
  proxy, streamed proxy, tool relay) and a `span` per executed MCP tool call,
  nested under the model call that requested it; numeric attributes ride as
  OTLP `intValue`/`doubleValue` so Langfuse reads token counts as usage
  instead of metadata. Conversation grouping uses `langfuse.session.id` (the
  gateway's own thread fingerprint — no client change needed), and the new
  `settings.otelHeaders` / `PCAI_LLM_OTEL_HEADERS` knob (comma-separated
  `Key=Value` pairs) supplies exporter auth, e.g. Langfuse's
  `Authorization=Basic <base64 pk:sk>,x-langfuse-ingestion-version=4`.
  Metadata only — prompts, completions, tool arguments and results are never
  exported; tracing stays off by default. Upstream: `ai-solution-eng/tools@280f5ce`.

- **Edit key applies a profile's budgets + grants (2026-11-09).** The
  console's Edit-key dialog now carries a Profile picker and an "apply this
  profile's budgets + grants to THIS key now" tick. Picking a profile used to
  move `users.profile_id` only — budgets and MCP grants are CREATION presets,
  so an existing key kept its old set. The new
  `POST /admin/keys/{key_id}/apply-profile` assigns the profile and, in ONE
  transaction, replaces the key's budget rows (token + USD) and its MCP grant
  set with the profile's presets. Deny rows for pairs the profile does not
  grant survive — the same per-key contract as
  `PUT /admin/keys/{key_id}/mcp-grants`, and the reason a scope-mode key is
  not widened by an apply. An empty preset list is refused (400), never a
  silent clear; a `live_grants` profile skips the grant write
  (the profile layer already decides every call) and reports
  `live_grants: true`. Audit `key.profile.apply`.

- **The off-peak ↻ is a true refresh (2026-11-09).** The reload button now
  forces the shared `/admin/endpoint-metrics` read (`emFetch(15000, true)`)
  instead of reusing the ≤15 s cache, so the per-model KV strips repaint from
  a fresh Prometheus scrape. The 30 s auto-refresh keeps the shared cache —
  one fetch still feeds the Metrics tab and the off-peak cards.

- **The off-peak tab shows an ALL-MODELS cache utilization summary
  (2026-11-09).** One card above the per-model evaluators aggregates every
  endpoint row into POD MEMORY (the pod's container working set vs its memory
  limit), RAM (cached) (the host HiCache L2 pool occupancy in tokens), and DISK
  (GPU active usage stays on the per-model cards: vLLM reports a ratio with
  no absolute pool size). POD MEMORY is the raw utilization
  (`container_memory_working_set_bytes` / `kube_pod_container_resource_limits`),
  summed over the cache-bearing pods — on G2 1.37 / 1.99 TiB ≈ 68.8%
  (process memory, model weights included). RAM (cached) is the same
  `kv_host_used_tokens` / `kv_host_total_tokens` the per-model strips read,
  summed across pods (weighted percent, never a mean of ratios); on the G2
  fleet that reads 54.93M / 62.74M ≈ 87.5% — the cache-specific number, not
  a token-to-byte conversion.
  The engine exports NO storage
  occupancy gauge, so a real disk number is read from the L3 VOLUMES:
  `settings.endpointMetricsDiskSelector` (env
  `PCAI_LLM_ENDPOINT_METRICS_DISK_SELECTOR`, a PromQL label selector over
  `kubelet_volume_stats_*`) names them — on G2 the Mooncake store's SSD
  offload PVCs (`namespace="mooncake",persistentvolumeclaim=~"ssd-mooncake-store-.*"`,
  3 × 350 Gi) — and `GET /admin/endpoint-metrics` gains
  `disk: {used_bytes, total_bytes, pct, selector}` (null when unset/unknown,
  never a fabricated 0%). Without a volume number the summary falls back to
  L3 activity/status; two extra PromQL calls run per snapshot only when the
  selector is set.

- **Model groups: named sets of equivalent chat models, load-balanced by
  live queue depth (2026-11-08).** A group is a first-class route target —
  a request model id, a fallback-chain entry, and an advertised
  `GET /v1/models` entry (`owned_by: "group"`) — whose MEMBER is chosen
  per request instead of by a fixed order: power-of-two over live queue
  depth (two members sampled, the one with the lower MINIMUM queue across
  its endpoints wins). A member with no load signal is neither herded
  onto nor starved from — it draws a neutral rank over the OBSERVED score
  range (a single observed value ties it; no data at all is uniform
  [0,1]). The conversation is then pinned to the chosen member (`grp:`
  stickiness scope); a pin whose member left the group or the key's ACL,
  or whose WHOLE pool went
  unhealthy, is dropped, and one failed call keeps it (re-picking would
  cost a full re-prefill). With session affinity on, the conversation is
  also pinned to one of the member's endpoints (`ep:`). Load comes from a
  BACKGROUND Prometheus snapshot, refreshed every
  `model_group_load_refresh_s` (5 s): the request path reads the in-memory
  view and never queries Prometheus, and a snapshot older than
  `model_group_load_stale_s` (30 s) degrades the pick to random — a
  Prometheus outage must never stop model selection.
  The SELECTED member bills and carries the ACL: a group never bypasses
  `allowed_models` or budgets (a key that may use one member may use the
  group; one that may use none gets 503 when no member qualifies). v1
  limits, stated: chat members only, ONE level (a member may not be a
  group), `load` policy only, no group-level budgets, and groups do not
  enter profile ordering or the `auto` cascade. Admin surface:
  `GET/PUT/DELETE /admin/model-groups` + `POST /admin/model-groups/{name}/preview`
  (read-only "would pick now", with each member's score and pool health);
  names are slugs validated at save time (a group may not shadow a
  registered model, and a pool may not later be registered under a group's
  name; `auto` / `auto-demand-aware` / `routing` / `routing__*` are
  reserved). Off by default (`model_groups_enabled`): with it off a group
  name is not
  routable, the admin API still stores the rows, and routing is
  byte-identical. See API.md § 4.3 and FEATURES.md § Model groups.

- **Agents join the complexity router (2026-11-08).** With
  `routing_agents_enabled` on, the key's OFFERED agents are routing
  candidates alongside pools and groups: `routing__<agent>` is a legal
  ceiling, the decision model gets an agent card (surface + pinned model +
  servers), and a pick applies the agent's tool surface and system prompt
  for the whole turn — safe because routing happens BEFORE the request is
  prepared. The candidate set is the key's PROFILE agent menu (agents are
  per-key, so they are not in the global routing allowlist), and an agent
  with no pinned model rides the profile cascade. Default OFF
  (`PCAI_LLM_ROUTING_AGENTS_ENABLED` / `settings.routingAgentsEnabled`):
  it changes what the router may choose.

- **SSO self-mint grows an admin tier: one tenant, two profiles
  (2026-11-08).** A tenant's browser self-mint previously stamped ONE
  profile (`tenants.sso_default_profile_id`) onto every minted key. It
  can now hold a second, admin-tier profile
  (`tenants.sso_admin_profile_id`) plus a comma-separated IdP group list
  (`tenants.sso_admin_groups`): at mint AND rotate, when the caller's IdP
  groups INTERSECT the list the admin profile is stamped instead of the
  default, the default profile when the intersection is empty, and the
  bare fixed grant when neither profile is configured. The PCAI admin
  tier is the LITERAL group `admin` in the Keycloak `groups` claim —
  there is no `member` string in that claim; a caller without a matching
  group is simply not an admin. Group truth outranks proxy headers: when
  token validation is configured, the groups are read from the
  JWKS-VALIDATED id_token and a validated claim overrides the
  proxy-injected `X-Auth-Request-Groups` — but ONLY when the token
  identifies the SAME person as the header subject (sub / email /
  preferred_username). A valid token for a DIFFERENT subject is ignored: a
  leaked admin id_token must never stamp its groups onto another caller's
  long-lived key. The header stays the fallback for an absent or
  unverifiable token — deliberately, because the mint surface is already
  authenticated by the chain and an IdP blip must not fail it closed.
  Matching is case-sensitive, whitespace-trimmed, empty
  entries dropped. Scopes, the bare grant and the eligibility gate are
  untouched; an EMPTY `sso_admin_groups` (the column default) disables
  the split, and a tenant with only the default profile stamps
  byte-identically to before. Admin surface: `GET /admin/tenants`
  returns the tier pair; `PUT /admin/tenants/{id}/sso-default-profile`
  gains OPTIONAL `admin_profile_id` / `admin_groups` — EVERY field is
  applied only when present (a `profile_id`-only body cannot clear the
  tier, a tier-only body cannot clear the default profile, and an empty
  body is 400), validated at wire time (404 unknown profile, 400 invalid
  budget preset, 400 control-char or >64-char group entry). On ROTATE the
  user row follows the tier when it points at one of the tenant's two SSO
  slots; a hand-assigned profile is never re-scoped. No env: the tier is
  tenant-scoped DB state set through the admin API.

- **The off-peak model cards show KV cache usage: GPU %, host RAM %,
  disk activity (2026-11-08).** `GET /admin/endpoint-metrics` rows gain
  `kv_*` fields read from the inference servers' own gauges (SGLang
  only — vLLM rows read null; the percentage itself is the existing
  `kv_cache_pct`): the GPU KV pool — `kv_gpu_pct` (the ACTIVE usage
  ratio: evictable radix-cache tokens are not holding it) plus absolute
  `kv_gpu_used_tokens` / `kv_gpu_evictable_tokens` /
  `kv_gpu_max_tokens`, because a percentage of a multi-million-token pool
  reads "0.98%" whether that is 3 conversations or 300; the host HiCache
  L2 — `kv_host_used_tokens` / `kv_host_total_tokens` / `kv_host_pct`
  (total missing or 0 reads "unknown", never "0%"), where occupancy near
  100% at write_through steady state is NORMAL, not a fault; and the
  disk/storage tier, which has NO occupancy gauge — so the disk story is
  `kv_disk_configured` (bool: an L3 backend is configured at all) plus
  `kv_disk_hit_tps` (the storage-hit prefill token rate — activity, not
  occupancy). The Off-peak tab renders the strip under each model card's
  sparkline: only tiers with data render (a tier with no rows is omitted
  entirely, never an error), replicas aggregate (sum used/total, weighted
  percent) with the per-replica breakdown in the row tooltip, and every
  server string is escaped. The tiers are LABELLED for what they are —
  **GPU (active)** and **RAM (cached)** — because the two numbers answer
  different questions: the GPU reading is active sequences (the evictable
  prefix cache is excluded from the %), while the host KV cache tier is the
  prefix-cache pool (cached sequences, not conversations). The GPU bar is
  two-segment (active accent + evictable cached dim) and states the cached
  token count, so a 4% active reading beside a full prefix cache no longer
  looks like an empty pool. The same module gains `load_rows()` — a
  3-query (running / waiting / kv_cache_pct) load snapshot that the model
  group's background refresher consumes.

- **Session affinity now works per conversation WITHOUT the client header
  — behavior change (2026-11-08).** With `session_affinity_enabled` on
  and NO `X-PCAI-Session` header, the affinity key is the CONVERSATION
  FINGERPRINT (`canonical.thread_key` — the same thread id the canonical
  store and the load-aware cascade head already use), so endpoint pins
  (and, with `model_groups_enabled` on, group pins) key per conversation
  with no client change. The fingerprint is computed whenever EITHER
  feature is on; each pin scope keeps its own gate (`ep:` under session
  affinity, `grp:` under model groups), and a request with neither a
  header nor a fingerprint takes no pin. **Streaming responses now
  REFRESH the pin on completion** — previously a streamed turn read a pin
  but never refreshed it; a disconnected stream still leaves the pin
  untouched. If you run session affinity with clients that do not send
  the header, expect pin write/read activity on every conversation that
  previously had none — that is the point, but it is a behavior change.

- **Profile saves are idempotent when the agent selection is unchanged
  (2026-11-06 incident).** `POST /admin/profiles` wrote the agent links with
  one `WITH gone AS (DELETE …) INSERT …` statement, and PostgreSQL evaluates a
  data-modifying CTE against the SAME snapshot as the outer statement — the
  DELETE's rows stayed visible to the INSERT's uniqueness check, so every save
  after the first raised `duplicate key value violates unique constraint
  "profile_agents_pkey"` and 500'd. The profile ROW had already been committed
  by the preceding upsert (separate statement), so a failed save could still
  land the form's values while the response was an error — which read as the
  profile "wiping itself" as the console was manipulated. The statement now
  deletes ONLY the links no longer selected and re-inserts the wanted set with
  `ON CONFLICT (profile_id, agent_id) DO NOTHING`. Both halves are
  load-bearing: the scoped DELETE removes only what was removed (the kept rows
  stay live), and DO NOTHING is then correct because the conflict is a REAL
  live row. A blanket delete + DO NOTHING would have been worse than the 500 —
  the delete commits, the skipped insert never re-adds, and the kept agent
  silently disappears on the next save. Tests: a second identical save
  succeeds and the executed SQL carries both the scoped delete and the
  conflict clause.

- **A Prometheus sweep agent ships as a built-in preset (2026-11-06).**
  `prometheus-sweep` turns the current alert set into one prioritized JSON
  report (P1/P2/P3, quoted evidence, decisions owed) and is an AGENT PROFILE —
  no new route: it is installed through `POST /admin/agents` and selected by
  naming it as the request `model`. Report-only is STRUCTURAL: its servers
  are prometheus + k8s-ops + logsearch, each narrowed to read tools (no
  applygate; no exec/kubectl/secrets; no logsearch export), so the strongest
  mutation it could attempt is one its surface does not contain. Determinism
  is the procedure, not the prose: one `prom_alerts` + one `prom_rules` + at
  most two evidence calls per defect, fixed clustering rules, a fixed priority
  ladder and sort keys, exactly one JSON object with a fixed schema, and
  `prompt_version` echoed into every report. Alert hygiene is encoded (a
  cache-tier plateau is P3 with a growth ladder, never a P1), and the report
  is honest about the relay's per-turn tool budget: defects it did not reach
  are marked `unverified`, never dropped. The definition lives in
  `core/agent_presets` (code-reviewed, test-pinned); `scripts/seed_agents.py`
  installs it — `--dry-run` validates server names against the live registry
  and tool names against each server's live `list_tools`, and
  `--offer-to-profile` appends it to a profile's selection. Tests: the preset
  body is accepted by the admin request model; every named tool exists in the
  pinned fleet catalog; no mutating tool appears in the surface; the prompt
  carries the procedure/ladder/schema markers and its version; the seeder
  refuses absent servers and an oversized prompt, and installs through the
  real admin route.

- **Tool-result compression now reaches the MCP result shape it was written
  for (2026-11-05).** The relay hands `_prepare_tool_content` what
  `routes_proxy.execute` returns — the MCP content-BLOCK list — and
  serializing that produced a one-line, one-item JSON array. Every detector is
  count-based (`json_array` needs >= 4 items, `logs` needs >= 12 lines), so
  in-cluster MCP results never compressed at all: a 122 KB pod log passed
  straight through to the 32,000-char head cap the feature exists to replace.
  A single-text-block result is now unwrapped and the block's OWN text is both
  the compression candidate and the digest's original, so retrieval hands back
  the log rather than a JSON envelope around it. A result that does not clear
  the floor still returns the serialized envelope byte-for-byte — the
  model-facing shape only changes when a rewrite the model actually receives
  replaces it — and the same 122 KB log now compresses 84%. New counters
  `gateway_tool_compress_total{mode,kind,outcome}` and
  `gateway_tool_compress_chars_saved_total{mode}` make a silent zero visible:
  `outcome=not_stored` is a candidate whose original could not be retained
  (over the store ceiling, no key, or a failed write) and therefore passed
  through. Tests: the production block shape compresses and its digest
  resolves to the unwrapped text; a sub-floor block keeps the envelope
  unchanged.

- **Distiller off-peak scheduling follows the summarizer model, not the
  fleet average (2026-11-05 operator report).** The Memory Distiller's
  `offpeak_only` gate read the GLOBAL evaluator, so a busy fleet average kept
  the sweep paused even when the distiller's own model was idle — live:
  Qwen3.8-27B at ~1.6% (off-peak) while the fleet average sat at ~24%, and
  the automatic feed wrote nothing for hours. The gate now reads
  `offpeak.model_active(<summarizer model>)` first: the model's own
  per-model PromQL (the Off-peak panel's per-model rows) decides. A busy
  per-model state blocks the sweep even if the global state is active; an
  off-peak per-model state opens it even if the global state is idle. When
  no model is pinned (empty = caller routing) or no per-model query is
  configured, it falls back to the global hysteresis exactly as before. The
  admin panel hint, the config docstring and FEATURES.md state which
  evaluator governs. Explicit `/v1/distill` calls are unchanged (they always
  run). Tests: busy-model blocks, idle-model opens, global fallback in both
  directions, and unpinned-model fallback.

- **Live pools get an edit surface, and both registry tables share one action
  block (2026-11-05 operator request).** The Models tab could register a pool
  but never edit one, so changing a priority or a weight meant re-typing
  every endpoint. Each Live pools row now carries an `edit` button that loads
  the FULL registration into the top form — the same register+edit surface
  the MCP tab uses: base URLs, priorities, weights, by-ref Secret names and
  the pool's model type. The model name is fixed while editing (it is the
  pool key; a POST under a new name would create a second pool and leave the
  old one behind — remove and re-register to rename), `Cancel` returns to
  register mode, and a blank API key keeps the stored credential. The read is
  a new admin-only `GET /admin/models/{model_name}/pool`: `GET /admin/models`
  returns names only and the health surface carries no credential state, so
  the form needs its own read. Credential VALUES never cross it —
  `api_key_secret` is the by-reference Secret NAME (the same pointer the MCP
  registry exposes) and `auth_configured` is the boolean "a panel token is
  stored", used only to render `(unchanged)`. The Live pools and Registered
  servers action cells now render the SAME block: equal ghost buttons in the
  `.rowacts` grid, with the test result on its own line underneath. Inline
  results used to sit beside the buttons, so a wider `ok · 122ms` or a fail
  message wrapped on some rows and not others — row heights changed and the
  table stretched past the card. The result line is pinned to the block width
  and long text wraps inside it; weight `0` (standby) is preserved through
  the edit paint AND the save. Tests: the pool read (round-trip, mixed type,
  404, slash-named pools, no credential values), plus source-shape pins on
  the edit flow and the shared action cell.

- **Deterministic tool-result compression for relayed turns
  (2026-11-04, opt-in).** Oversized tool results were re-prefilled on every
  later iteration of a turn, and the only bound was a blunt 32,000-char head
  cap — which throws away the END, where the error usually is. A new
  model-free layer (`core/toolcompress.py`) detects five content kinds (JSON
  arrays, NDJSON, logs, search output, unified diffs) and keeps the signal
  instead: error records and boundary context for JSON, ERROR/stack-trace/
  summary lines for logs, first matches per file for search, changed lines
  for diffs. Every rewrite is reversible: the original is stored in
  `tool_compress_store` under a content digest (KEY-SCOPED by primary key,
  TTL-reclaimed by housekeeping) and the synthetic `pcai__retrieve` tool
  pages it back. Determinism is the cache contract — the client re-sends its
  history every turn and the same bytes must compress to the same bytes, or
  the provider prefix cache would be invalidated on every request. Off by
  default; `X-PCAI-Compress-Tools: 1` enables per request, `shadow` measures
  the saving without rewriting, and `X-PCAI-Compress-Tools` announces the
  mode on the response. Settings: `toolCompressDefault`,
  `toolCompressMinChars` (4096), `toolCompressRatioFloor` (0.15),
  `toolCompressStoreTtlS` (86400), `toolCompressMaxStoreChars` (1,000,000
  — a larger original passes through rather than pinning multi-MB text for
  the TTL). A store failure or an over-ceiling original passes the original
  through — never a marker pointing at a digest that was never persisted.

- **Agents can name specific TOOLS per server, not just whole servers
  (2026-11-04 operator request).** An agent's surface used to be the
  intersection of the key's grants and the agent's server list, so selecting
  `prometheus` meant all 10 tools whether the role needed one or all. The
  Agents tab now expands each server into its LIVE catalog
  (`GET /admin/mcp-servers/{name}/tools` — the same call the MCP tab uses) and
  lets the operator tick individual tools; the save carries
  `tools: {server: [tool, ...]}`. Semantics: a server ABSENT from `tools` is
  whole-server (the pre-2026-11-04 meaning, so existing agents are untouched);
  a listed server keeps only the named tools; narrowing can only ever HIDE,
  and an unknown/stale tool name simply matches nothing (so a save never
  depends on an MCP server being up). Both consumers narrow identically — the
  OFFERED catalog (the hybrid `pcai_tools` directory and per-server tool
  counts, and `describe`'s promotion set) and the DISPATCH gate
  (`offered_grants`) — while the read+egress gate keeps the key's WHOLE grant
  set, unchanged: a per-request switchable selector must never become a way to
  split read and egress across two agents. Storage is `agent_profiles.tools`
  (TEXT JSON, same shape as `profiles.defaults_json`; `ADD COLUMN IF NOT
  EXISTS` for live deployments). Validation refuses a tools key that is not
  in `servers` (dead config), an empty/blank list (remove the server
  instead), and more than 2000 narrowed names. The console table shows the
  narrowing per server (`k8s-ops · 3`), and a ticked server whose whole
  catalog is checked still saves as whole-server. Tests: pure narrowing
  (grants + catalog, unknown tools, whole-server absence, malformed TEXT),
  admin validation/round-trip, and a source-shape pin on the picker.

- **The chat console renders markdown (2026-11-04 operator request).** Assistant
  replies were escaped text with only bold/links/images expanded, so fenced
  code, inline code, headings, bullets, quotes and tables printed as raw
  syntax. A self-contained `renderMarkdown` block in `index.html` now renders
  fenced code (language label + per-block **Copy**), inline code, headings,
  nested ordered/unordered and task lists, blockquotes, horizontal rules, GFM
  tables, bold/italic/strikethrough, http(s) links/images and bare URLs.
  **Safety:** model output is untrusted — every text chunk is escaped BEFORE
  inline rules apply, and only tags the renderer's own literals produce are
  emitted, so `<script>`, attribute injection and `javascript:`/`data:` URLs
  stay inert. The block is extracted verbatim by the UI tests and run under
  node against adversarial fixtures (`test_markdown_renderer_*`), including an
  unclosed fence (the streaming shape). Streaming stays live but repaints are
  coalesced to ~8/s (`renderRichSoon`), and the turn's final paint always
  renders — the last frame can never be a stale mid-throttle render. Markdown
  bubbles drop `white-space: pre-wrap` (literal text keeps it) and widen to
  88%; no new dependencies, no CSP change (classes only, no inline styles).

- **The MCP-tools dialog stops modelling a RAG dataset (2026-11-04, operator
  decision: "we shouldn't specialize so much — just set the X-API-Key for a
  rag application").** The homepage dialog no longer renders a **Private
  memory dataset** card and `GET /v1/mcp/selfservice` no longer carries a
  `memory` object. The current RAG model is SSO-managed: the user mints an
  API key in the RAG app (`/access`, D25), ★-binds a dataset there, and the
  backend resolves dataset+password server-side from the presented key — so
  the gateway only ever needs ONE header override per key (`mm-rag` →
  `X-API-Key`). Consequences: the memory server's generic credential row is
  no longer superseded (it IS the attachment surface), each row now shows its
  stored header NAMES ("a save replaces this set") so a legacy set stays
  replaceable/clearable, the placeholder reads `X-API-Key`, the redeem page
  no longer offers the legacy private-dataset opt-in (the API/profile
  `memory_opt_in` path and its `X-Memory-Dataset`/`X-Dataset-Password` stamp
  remain for explicit callers), and `PCAI_LLM_MEMORY_APP_URL` /
  `settings.memoryAppUrl` is retired — its only consumer was the card's
  RAG-app link. No distiller behavior change: the attachment gate was already
  capability-based (`memory_status` probed with the key's own credential
  merge), so an `X-API-Key` key is attached exactly like any other; the
  stale pair-stamp wording in `config.py`, the chart comments and API.md is
  corrected to match. Legacy pair users keep two paths: replace/clear the
  stored set from the same generic row, or store both headers with the admin
  console's multi-row editor.

- **Cross-validation round (DeepSeek + GLM, 2026-11-03): three rotation-continuity
  defects found by BOTH cells and fixed.** The two-model review of the SSO +
  key-group wave independently produced the same HIGH, plus a latent twin and a
  consumer the wave had missed:

  * **HIGH — `load_key_record` omitted `k.key_group`.** The by-id door (the
    scheduled-distill sweep) feeds the SAME `key_record_from_row` as
    `authenticate`, and the mapper's fallbacks are silent: it reported the
    key's OWN id as its group. The sweep then scoped `conversations.get` by
    the new id, missed every rotated conversation, and dropped its marker as
    "gone/purged" on every pass — never distilled, one lying warning per
    sweep. Fixed (SELECT now names `k.key_group` and `k.mcp_admin`, with the
    column-parity contract documented).
  * **LOW latent — `_SHADOW_KEY_SQL` omitted `k.key_group` too**, so the
    token (JWT/SSO) door resolved a shadow key's group as its id while the
    bearer door read the DB column — a rotated shadow key could never see
    history the token door wrote. Fixed (same SELECT parity).
  * **HIGH — the due sweep joined the CREATING key** (`k.id = c.key_id AND
    k.revoked_at IS NULL`), so ONE rotation removed the user's whole store
    from distillation while the console kept showing it. Fixed: the query now
    resolves the group's NEWEST LIVE non-expired key via `JOIN LATERAL` and
    uses that key for the attachment gate and the scheduled load. Semantics
    note: distill spend now bills the group's newest live credential (a group
    with no live key drops out — the honest outcome, same as before).
  * **NEW (found by neither cell, confirmed by both) — the SSO rotate dropped
    per-key grants and the memory attachment.** It copied lineage/group/
    budgets but not `mcp_tool_acls`/`mcp_server_creds`, which the admin rotate
    has copied since the 2026-09-18 incident. Worse than continuity: the
    profile re-stamp re-ALLOWED a per-key DENY row, and the lost creds row
    silently excluded the group from the distill sweep. Fixed with two
    INSERT..SELECTs inside the existing transaction; the ACL copy is
    `ON CONFLICT ... DO UPDATE SET allowed = EXCLUDED.allowed` because the
    profile stamp already wrote rows for the fresh key (a plain INSERT 500s;
    DO NOTHING would resurrect the deny).

  Also fixed from the review: a stale `routes_conversations` docstring, the
  401 branch leaving a dead key's text in the input (which kept the mint card
  hidden), and the `model_capacity` docstring now states that a REFUSED
  model's `warn` is the band accumulated before the refusal (the gate's
  header only rides admitted calls). Accepted with rationale: the overflow
  probe's fault discards the capacity map (callers catch; fail-open) and the
  `/v1/models` routing-window residuals (display-only; admission enforces).
  Regression tests added for all three SELECT/join fixes and the SSO-rotate
  carry-over; `due_canonical_conversations` still keys on the creating
  credential (canonical store has no group column) — flagged, not changed.

- **SSO sign-in associates once and stays associated; conversations survive
  rotation (2026-11-03, operator report).** Three UX defects, one root cause —
  the SSO session and the credential were two disconnected things:

  * "It knows my identity … but cannot chat": the chip rendered the SSO
    subject while the chat required a key, with no explanation. The keyless
    SSO chip now says "no key on this browser yet".
  * "Clicking the SSO button ALWAYS gets me a new rotated key": the mint card
    was shown whenever minting was ALLOWED, even with a working key
    connected; clicking it hit the one-key-per-identity 409 and the only way
    forward was a rotate. The card is now a FIRST-mint affordance (flag AND
    no key on this browser), the minted key is stored with SSO PROVENANCE and
    auto-remembered (a device credential — the remember box stays visible and
    un-checkable), boot auto-connects it in the SSO chip flavor, and the 409
    dialog names the existing key (prefix/created-at from
    `GET /v1/keys/for-me`) before offering the destructive replace.
  * "Can we keep the signed in as andrew-bydlon text mode" (and the follow-up
    "switching to SSO is a no-op, which does not make any sense"): the chip
    now reports IDENTITY + PROVENANCE, not a mode. It always names the
    platform identity when the probe resolved one ("Signed in as
    andrew-bydlon"), and the pill says what authenticates — 'oidc' for an
    SSO-minted key, 'API key' for a pasted one. The two in-chip "switch"
    links are REMOVED: only one credential is stored, so they could only
    relabel the chip. Switching credentials is explicit — paste a key +
    Connect, or Sign out and use the SSO card.
  * "I signed in using my admin key and can no longer sign out" → refined to
    the owner rule **"If SSO, use SSO key, no sign-out, green; if not, allow
    sign-out"**. SSO mode is a property of the ACTIVE CREDENTIAL's binding,
    decided SERVER-SIDE: `GET /v1/identity` WITH the key returns its own
    subject, and a key bound to the browser's SSO subject is SSO — minted here
    OR pasted from another device, so the API-key connect path converges on
    the same treatment. An SSO-bound key gets the green dot + 'oidc' pill and
    NO local Sign out (the platform sign-out ends it); a non-SSO key
    (admin/CLI, no subject binding) keeps Sign out, which clears this device
    only and stays.
  * Header status (screenshot review, 2026-11-03): the connection/model-count
    dot moved OUT of the chip row and next to the MODEL PICKER it describes;
    the chip's dot now means "can I chat" (green = working key, amber =
    identity resolved but no key on this browser) while the pill keeps
    provenance; and an uncapped key's strip no longer dead-ends at "no budgets
    on this key" — it shows the live minute window ("unlimited · N req /
    N tok this min"), so the strip always says what the key is doing.
  * "Conversations aren't saved for the key after rotation": conversations
    are scoped by `api_keys.key_group` — a rotation-stable id every rotate
    copies forward (backfilled from the `spend_ancestors` lineage root for
    existing chains) — instead of the raw key id. Admin rotate and the SSO
    rotate both carry it; independent keys of one user keep their own group,
    so this does not widen visibility across them. The chat API is unchanged
    for callers: any key in the group reads/writes the same transcripts.

  Tests: conversation group scoping + rotation continuity (data layer and
  routes), rotate column/arg carry (admin + SSO), and the UI provenance /
  first-mint-only / chip-flavor rules.

- **Budget-aware routing and model selection: TEAM overhead included, "about to
  run out" / "unavailable to you" surfaced (2026-11-03, operator report).** The
  complexity router's availability filter and `GET /v1/models`'
  `pcai.capacity` both read `budgets.model_capacity`, which stopped at the
  key's OWN budget rows. A key whose TEAM pool (or per-model team cap) was
  exhausted therefore still looked available: the router offered the model, the
  decision model saw it in `{{model_list}}`, the picker showed it usable — and
  admission then 429'd the request, which walked the ordering for nothing. The
  mirror image was wrong too: a key over its own allocation but riding an
  `overflow_enabled` team pool looked UNAVAILABLE, so routing degraded instead
  of using the pool the gate would have admitted.

  `model_capacity` is now a faithful projection of `check_budgets`, sharing
  its evaluators instead of copying the math (`_eval_token_rows`,
  `_eval_usd_rows`, `_envelope_eval`, `_cap_overflow_verdict`,
  `_pooled_overflow_verdict`): per-key rows charged with the admission
  estimate, the team envelope (per-model caps, pooled outer bound, overflow
  swallow with its UNCOMMITTED-headroom test), and the 80/95 warn band from
  BOTH layers. `est_tokens` is a new argument — the routing path passes the
  request's estimate so a model with 5k tokens left is not offered for a 100k
  request; the listing keeps the historical est-0 "has headroom" read.

  On the wire: `pcai.capacity` gained `warn` and, when the key belongs to a
  capped enrollment, a `team` block (`period`/`ok`/`warn`/`blocked_by`);
  `routing` / `routing__X` entries gained `pcai.capacity` aggregated over
  their floor..ceiling window (`ok` = any rung servable, `warn` = the
  tightest rung's band, `candidates` = {ok, blocked} counts) so a picker can
  say "Unavailable to you" and "You are about to run out".
  `X-Budget-Warning` now carries the tighter of the per-key and team bands.
  Query cost is unchanged for keys without a team (same probe fast path); a
  team-capped key pays ONE extra aggregate, and the overflow swallow costs at
  most one round trip per configured cap scope, memoised across the whole
  listing. Fail-open is unchanged: a budget or team aggregate fault degrades to
  the previous listing, never to an empty one.

- **Admin + team-leader forms: ONE horizontal plane per line (2026-11-03, operator report).**
  The MCP server form, the model-pool form and both key forms lifted one input above its
  neighbours: a password field's `show` toggle was stacked UNDER the box, and a trailing field
  hint under Subject / Expires made that label taller — and the row's `align-items:end` aligned
  BOTTOMS, so the taller field's input floated up (25px on MCP/Models, 21-26px on the keys
  rows). Fixed structurally, not per page:

  * `show` / `hide` now rides the field's TITLE line (`.fhead`), never a row of its own; a bare
    input (the header admin key) keeps the toggle beside it.
  * Rows align on the TOP of the control slot; a trailing `.hint` leaves the flow into a band
    reserved under the controls and the title line is padded, so neither a hint nor a wrapped
    title can shift one control off the plane.
  * The band and title heights are MEASURED per flex line (`--hint-h`, `--fhead-h`, `--ctl-top`,
    `--chk-top`) after every render, tab switch, dialog open and resize — a wrapped row gets one
    plane per line, and a hidden section (which measures as 0) re-measures on activation.
  * The old opt-in `.row-hints` hack (absolute hint + hard-coded 26px reserve) is gone, which
    also removes the hint-over-buttons overlap it left on the MCP form.
  * Both consoles carry the same implementation; a test compares the four helpers
    function-by-function so admin.html and team_leader.html cannot drift.

- **INCIDENT 2026-11-03: the health probe took the fleet down ("503 no healthy upstream" on
  every request).** Root cause chain, all four links ours: the probe shipped **enabled by default**;
  it made an **auth-less** `GET {base_url}/models`; it classified **every non-2xx as a failure**
  (including 401); and `Pool.healthy()` excluded `probe_ok is False`. An upstream that gates
  `/models` therefore answered 401 to the first sweep, the whole fleet was marked probe-failed, every
  pool emptied, and `pool.pick()` returned None → `503 {"detail":"no healthy upstream"}` for every
  chat request. Two details made it hard to see: the transition-only logging treated "never probed →
  fail" as NOT a transition (so the first, fleet-wide failure logged nothing), and there was no probe
  metric.

  Four fixes, each aimed at one link:
  1. **Credentials** — the probe presents the endpoint's OWN credential through
     `core.upstream_auth.upstream_headers(..., quiet=True)`, the same resolution the forward path
     uses (`quiet` because a 30 s sweep must not turn a missing credential into a log flood; the
     forward path still shouts).
  2. **Honest classification** (`health_probe._classify`) — 2xx = ok; 5xx / transport = fail;
     **401/403 = OK** (the server answered, so it is ALIVE — availability is not authorization; the
     forward path surfaces the 401 honestly); **any other 4xx = UNKNOWN** (the probe request was
     wrong — path shape, method, no `/models` card — so the endpoint's state is left untouched).
     Our own misconfiguration must never remove a healthy model from rotation.
  3. **NEVER-EMPTY INVARIANT** — `Pool.healthy()` IGNORES the probe entirely when the probe alone
     would exclude every endpoint, serving the breaker view and logging one ERROR per state change.
     The probe can now only DEGRADE an endpoint, never gate a pool — which is what the module
     docstring claimed all along. The breaker (fed by real traffic) stays fully enforced.
  4. **HYSTERESIS** — `probe_ok` flips to False only after `health_probe_failures_to_trip` (default 2)
     CONSECUTIVE failed sweeps, the same posture the breaker gives real traffic. One blip no longer
     drops an endpoint.
  Plus: first-tick failures log (that silence hid the outage), and the probe now **ships disabled**
  (`health_probe_enabled: False`, `settings.healthProbe.enabled: false` in the chart) — a signal that
  can empty a pool earns its default by being observed working first. Chart values added for
  enabled/interval/timeout/failuresToTrip (previously the knobs existed only in code, so there was no
  values-level kill switch).
  Tests: 6 new/rewritten in `test_health_probe` (4xx policy, credential header, hysteresis,
  never-empty-with-loud-log, single-endpoint invariance, first-tick logging); 3145 green.

- **Relay tool budget is now governed per PROFILE and priced per SERVER (2026-11-03).** Reported
  symptom: "max tool iterations (32) reached" mid-recon, twice in 24h. The cap counted MODEL ROUNDS
  against one site-wide number, so it could not express COST: a 32-step recon of cheap calls (list
  pods, grep) and 32 expensive SQL crawls exhausted it identically. Measured on the live gateway:
  4667 relay turns in 24h, **229 (4.9%) reached or exceeded the 32-round ceiling** and 158 more sat
  in the 24-32 band — systemic, not a fluke. PTC makes it worse: every `run_code` step is one relay
  round, so a one-program-per-step agent burns the cap in exactly the phase that needs it.

  *The budget is now UNITS, and the unit price is a property of the SERVER:*
  `mcp_servers.tool_weight` (REAL, default 1.0, **fractional** — 0.1 prices a cheap server at a tenth
  of a neutral call, which is what makes the budget express cost instead of call count) × the calls
  in the batch. *The CAP is a property of the PROFILE:* `profiles.tool_relay_budget` (NULL = inherit
  `settings.tool_relay_max_iterations`), resolved into `KeyRecord` by the auth JOIN exactly like
  `offpeak_fraction` — a save is live on the next request, with no restart and no extra query.
  Weights ride a 60 s TTL cache (`core.mcp_weights`, never raises: a DB fault degrades to {} = every
  server neutral, so governance can never fail a request). Server attribution resolves through the
  existing name-algebra, so a harness-prefixed spelling is priced as the server it names. The abort
  message now names the spend and the ceiling (`tool budget exhausted (33.00/32.00 units)`), and the
  ask-the-user-to-continue handoff keys off that prefix; the identical-call loop detection and the
  wall clock are untouched, so runaway protection never depends on this number.

  Console: the MCP page gains an inline `edit` button beside `test` (block editor row, fractional
  weight, help text). `tool_weight` is **THREE-STATE** on the upsert (None = keep): the POST is a
  full upsert, so a weight-omitting client would otherwise silently reprice an expensive server back
  to neutral — the same destructive-by-omission hazard `ProfileCreate.agents` already guards.
  Tests: 17 (`test_toolrelay_governance`) + admin round-trips; full suite 3141.

- **A model that is dead but idle no longer reads healthy (2026-11-03).** Availability had ONE
  input, `cooldown_until`, fed only by traffic that actually arrives — so an upstream that 400s
  every call read as `0.00%` GPU util and ranked 0 (best) in the load-aware cascade until a real
  request landed on it and died; and a permanently broken upstream cycled trip → 60 s cooldown →
  healthy → trip. `core.health_probe` now GETs `{base_url}/models` every **30 s** (configurable,
  0 = inert) on every chat/embedding/reranker endpoint and stamps `Endpoint.probe_ok`; `Pool.healthy()`
  excludes `probe_ok is False` regardless of cooldown. **Fail-open by construction:** `probe_ok None`
  (never probed — cold pod, probe disabled) stays healthy, so the probe can degrade an endpoint but
  never gate one; `report_probe` deliberately does not burn breaker strikes; probe state is carried
  across `replace_pools` by endpoint id, so a console save during an outage cannot hand a dead
  endpoint a fresh strike budget. Transition-only logging.

  **Failover now triggers on model-attributable 4xx.** Both failover sites walked the chain only on
  5xx ("4xx is the caller's fault — never re-rolled"), which is right for client-shape errors and
  wrong when the upstream rejects THE MODEL: a 404 on the fixed `/chat/completions` path is
  model-not-found, and a 400 naming the model / context length / message role is a model property —
  another chain candidate could have answered. `_is_model_attributable_4xx` (404 always; 400 only on
  an explicit marker list or a body quoting the model; 401/403/429/generic 400 never) gates both
  sites; every attempt still settles under its ACTUAL model and still reports the breaker.
  **And the chat-type gate stopped reading `endpoints[0]`:** `_next_fallback_candidate`, both
  admission gates and the relay tail now use `cascade.serves_chat`'s `any(...)` predicate, so a pool
  whose FIRST endpoint happens to be non-chat is no longer 400'd (or silently dropped from the chain)
  when another member can serve — endpoint re-registration order is not a policy. That order
  dependence is the shape a redeploy produces, and it is a 400 the old trigger could never re-roll.
  Tests: 43 (`test_health_probe`), including a 21-row 4xx policy table and both-sites chain walks.

- **Memory datasets are now attachable from the homepage — the inert-memory dead end is gone.**
  Reported symptom: a key minted from the homepage held every mm-rag tool, the user believed they had
  opted into a private memory dataset, and `memory_status` answered `200 {memory_available: false,
  dataset: null}`. Nothing in the console said the key was unbound, and the RAG dataset list showed
  no `mem-*` dataset at all.

  *Root cause of the silence (not of a missing feature):* provisioning exists ONLY on the
  enrollment-code redemption path (`POST /v1/enroll`, opt-in) — the SSO self-mint
  (`/v1/keys/for-me`) never provisions, and the enroll path reports a failure in the redeem
  response that is easy to miss (`memory.provisioned: false`). Either way the key stays live and the
  memory tools stay inert.

  *The guided path ships* (`GET /v1/mcp/selfservice` → `memory`): the MCP dialog now opens with a
  **Private memory dataset** card that (a) states whether THIS key is bound — both headers, not one,
  (b) links the RAG app (`PCAI_LLM_MEMORY_APP_URL`, else the registry URL when browser-reachable; an
  in-cluster host is never linked), and (c) saves `{X-Memory-Dataset, X-Dataset-Password}` in ONE
  `PUT /v1/mcp/creds/mm-rag`. One PUT is load-bearing: the creds endpoint replaces a server's stored
  set wholesale, so the generic per-server editor's two single-header saves would keep only the last
  header — a half pair, i.e. still inert. That editor is superseded for the memory server (the card is
  the only place its credentials are set) and gains a "saving REPLACES" tooltip elsewhere. `memory`
  is `null` when no ENABLED memory server is registered, and `storage_enabled: false` when
  `PCAI_LLM_SECRETS_MASTER_KEY` is unset (the card says so instead of offering a form that 503s).
  The enrollment failure message now points at the card.

  Tests: 6 API (`test_mcp_self`) + 1 UI source pin (`test_ui`).

- **Homepage "Sign out" is hidden on SSO sessions (owner report, 2026-11-02).** The button cleared the
  local key and navigated to `/oauth2/sign_out`, but behind the platform chain that path is
  **oauth2-proxy's** handler: it clears `_oauth2_proxy` and 302s to `/`, the IdP (Keycloak) session
  survives, and the next request re-authenticates silently — the identity chip came straight back and the
  click read as a no-op. The button now renders only for a pasted-key session, where clearing the key IS
  the sign-out; ending an SSO session stays the platform's own sign-out (PCAI console, top-right). The
  `/oauth2/sign_out` route and the `?signout=local` boot note are unchanged — still correct for direct
  visits, and the button's navigation branch is kept for the day the platform wires RP-initiated logout.

## 2.9.2

- **TPM rate limiting: cached prompt tokens are now measured BEFORE throttling, not
  refunded after the fact — plus two correctness fixes to the cache refund itself.**
  Reported symptom: a key on a 100k TPM limit was throttled while its upstream was
  serving ~97% of the prompt from prefix cache.

  Three defects, all measured on a live deployment:

  1. **The refund was all-or-nothing.** `_refund_window_tokens` issued one conditional
     `UPDATE ... WHERE tokens >= $3`; when the window held FEWER tokens than the
     reported `cached_tokens` the whole refund was discarded rather than applied in
     part. Because `cached_tokens` is the upstream's REAL prompt size while the
     admission charge is a `len//4` estimate, that mismatch was routine — **56.6% of
     refunded tokens were being thrown away** (measured over 24h). The refund is now
     CLAMPED (`GREATEST(tokens - $3, 0)` inside a `FOR UPDATE` CTE): it gives back
     what the window holds, still never goes negative, and still never mints a window
     row. Verified against real Postgres including 40-way concurrency.

  2. **A refused request kept its token charge.** The admission upsert increments
     unconditionally (it must, to be atomic) BEFORE comparing to the limit, and the
     rejection path settled with `cached_tokens=0`, so nothing refunded it. Every 429
     therefore raised the odds of the next one for the rest of the minute. A refusal
     now releases its own token charge (`_release_rejected_charge`); the REQUESTS
     counter is deliberately NOT released — that is the anti-hammer axis.

  3. **The admission gate could not see the cache at all.** The refund above is
     post-hoc: it cannot influence a decision already made, and a long call settles in
     the window AFTER the one it charged (p99 latency 58s against 60s windows). A
     single 800k-token context charged ~808k at admission — 8x a 100k budget — and was
     refused before the upstream ever reported that ~780k of it was prefix-cached. New
     `rate_limit_predict_cached` makes the admission charge use the key's OWN measured
     cache ratio (token-weighted `cached/prompt` over its recent ledger rows, served by
     `idx_ledger_key_ts`, cached in-process for `rate_limit_predict_ttl_s`).

  The prediction is bounded by settle-time reconciliation (`rate_limit_predict_reconcile`):
  `charged + (true_billable - charged) == true_billable` exactly, so it only decides WHEN
  tokens are charged, never HOW MANY. A caller that busts its own cache (a nonce defeats
  the prefix cache) pays the real cost at settle, bounding the bypass to ONE cheap
  admission per window; a key with NO history is charged the full estimate. The cache
  refund and the reconciliation are mutually exclusive — running both would double-count
  the cache (verified: that form nets `prompt - 2*cached`).

  Defaults: `rate_limit_predict_cached` is **OFF** (it changes admission behaviour, so it
  is opted into per site); `rate_limit_predict_reconcile` is ON. With prediction off, the
  charge is byte-identical to 2.9.1. The G2 site values enable prediction.

  Note: raising a key's TPM limit is still the capacity answer for a workload whose
  request rate x context size exceeds the budget — this release fixes the ACCOUNTING,
  not the size of the budget.
## Unreleased

- **Trace console: input / output / cached columns, and conversation
  coalescing for harness loops (2026-11-02).**

  * **Columns.** The step table's single "Tokens (in + out)" cell is now
    **In / Out / Cached**: the accumulated prompt, the generated completion,
    and how much of that input the upstream served from its PREFIX cache
    (vLLM/SGLang `prompt_tokens_details.cached_tokens`, now persisted per
    step on `agent_traces`). The per-request header and the conversation
    header carry the derived cache rate (`98% cached`), so a warm turn and a
    cold turn are distinguishable at a glance — which is the whole point of
    the column.
  * **Grouping.** A harness that re-sends a fresh conversation fingerprint
    every turn used to render one card per turn with the same header
    repeated. The console now COALESCES a run of single-request conversations
    that share key + actor and sit within 30 minutes of each other into one
    conversation block, labelled `· grouped` so the inference is visible. A
    genuine multi-request thread keeps its identity untouched; only singleton
    runs merge. **Inside a conversation the repeated identity bar is gone**:
    the caller (`conversation  <user> · <key>`) and the model header appear
    ONCE on the conversation summary, and a request boundary is a 2px green
    rule on its first step row — no extra rows, no extra spacing. (1px was
    invisible: `border-collapse` merges adjacent borders and the WIDER one
    wins, so the rule lost to the row's own 1px `border-bottom`.) A 32-request
    thread reads as one header plus 32 thin rules instead of 32 identical bars.
  * **Cumulative iteration.** The relay's iteration counter is per TURN — a
    fresh user turn gets a fresh tool budget by design (the max-iterations
    handoff), so the raw value restarts mid-conversation. The console now
    offsets each request by the conversation's running total, so the Iter
    column keeps rising; the raw per-turn number stays in the cell tooltip.
    (The fingerprint itself is unchanged: `canonical.thread_key`
    is stable for the current harness preamble — verified against the real
    preamble shapes — so this is a display fix for the cases the fingerprint
    cannot see.)

  Schema: `agent_traces.cached_tokens` (additive, applied at startup).
  Covered by `tests/test_traces.py` (4 new).

- **Five capability waves landed together (2026-11-02).**

  * **OpenTelemetry tracing, with no SDK dependency.** `core/tracing.py` emits
    OTLP/HTTP JSON to `{otelEndpoint}/v1/traces` via httpx2 — no
    `opentelemetry` import, no new package, so an air-gapped image gains the
    capability without a wheel change. One server span per request
    (`http.method`, `http.target` = PATH ONLY, `http.status_code`,
    `duration_ms`), deterministic per-trace hash sampling, fire-and-forget
    export with every failure swallowed. Off by default; the disabled path
    allocates nothing. Chart: `settings.otelEnabled/otelEndpoint/
    otelServiceName/otelSampleRatio`.
  * **Secrets guardrail engine (mask-only).** A fifth engine next to
    blocklist/regex_pii/length/webhook: AWS access/secret keys, PEM private
    keys, JWTs, `hllm-`/`sk-`/GitHub/Slack tokens, bearer tokens. Actions
    `mask` (default) / `flag` / `block`, optional `kinds` subset. No
    token→original mapping is stored, so masking is irreversible by design;
    the DB CHECK is widened idempotently for existing deployments.
  * **Session affinity (`X-PCAI-Session`).** A chat conversation can pin its
    ENDPOINT, not just the cascade head, so its prefix keeps hitting the same
    server's KV cache. Stored as a third namespaced scope in
    `model_stickiness` (`ep:`), validated against the live pool on every
    read, dropped on a breaker trip or transport error, refreshed on a
    successful serve. Routing state, never policy. Off by default; streaming
    reads a pin but does not refresh it.
  * **Audio passthrough.** `POST /v1/audio/speech` (JSON in, audio bytes out)
    and `POST /v1/audio/transcriptions` (multipart in, JSON out) relay the
    body BYTES unchanged behind the same key/gates/breaker/ledger as every
    other route. Model resolution: body field (speech), or `?model=` /
    `X-PCAI-Model` / the multipart `model` field (transcriptions). Audio
    endpoints report no usage, so one ledger row settles an ESTIMATE — TTS by
    characters (`audio_tts_chars_per_token`), ASR by duration
    (`audio_asr_tokens_per_second`) — because a zero-token row would be a
    budget bypass.
  * **Quarterly/yearly budget periods + a custom chargeback window.**
    `budgets`/`cost_budgets` accept `quarter` and `year` (CHECK widened
    idempotently; the spend SUMs bind five numbered `::timestamptz`
    placeholders with the numbering guard extended), mirrored in
    `TEAM_PERIODS` and every admin period dropdown. The usage/chargeback
    explorer gains Quarterly (90d) / Yearly (365d) presets and a **Custom**
    range (start + end `datetime-local`, ISO with offset) backed by a new
    `until=` parameter on `GET /admin/usage/summary` (validated: ISO with
    offset, until ≥ since, span ≤ 366 days).

  **G2 site values** enable what is safe to enable: `responseCacheMode: shadow`
  (measure would-be hits before serving any), `sessionAffinityEnabled: true`
  (a no-op until a pool has two endpoints), and the audio billing heuristics.
  OTel stays `false` — G2 has Prometheus but no OTLP collector, so
  `otelEndpoint` is pre-pointed and one flip away.

- **Exact-match response cache for non-streaming chat (2026-11-02).** A
  repeated identical deterministic request now skips the model entirely —
  zero GPU, zero budget — instead of paying a full prefill + decode. This is
  the embeddings cache generalised to chat, with three deliberate limits:
  **deterministic only** (`temperature: 0`; absent temperature is a sample,
  not a fact), **non-streaming only** (SSE replay is a different feature;
  relay turns are never cached), and **opt-in by mode**
  (`response_cache_mode` = `off | shadow | active`).

  * **Shadow first.** `shadow` computes the key and records WOULD-BE hits
    (`gateway_response_cache_total{mode="shadow"}`) without serving, so the
    duplicate rate is measured before any answer is ever replayed.
  * **Keying.** sha256 over the canonical request with transport-only fields
    excluded (`stream`, `stream_options`, `user`, `metadata`,
    `request_id`); everything that changes the answer stays in the hash.
    Rows are keyed `(key_id, model, request_hash)`, so one tenant's answer
    can never be served to another.
  * **Hit economics.** A hit settles ONE `cache_hit` ledger row with the
    estimated prompt tokens and zero cost — the budget SUM excludes that
    status, exactly like the embeddings cache — and returns `X-Cache: HIT`
    with the stored bytes replayed verbatim. Expiry is a housekeeping purge;
    the TTL (default 1 h) is the policy.
  * **Fail-open.** Every cache call is error-swallowed: a cache fault is a
    miss, never a failed request.

  Chart: `settings.responseCacheMode` / `responseCacheTtlS`. Covered by
  `tests/test_response_cache.py` and `tests/test_response_cache_route.py`.

- **`POST /v1/rerank` — rerankers join the governed data plane (2026-11-02).**
  The fleet runs rerankers (Qwen3-VL-Reranker) that the RAG pipeline called
  DIRECTLY at the upstream, so retrieval scoring was the one model hop with no
  key, no budget gate, no ledger row and no attribution. The new route mirrors
  the embeddings contract: `model`/`query`/`documents` validated, the pool
  must be `reranker`-typed (400 otherwise), the same budget/rate/concurrency
  gates run, the body is forwarded unchanged to `{base_url}/rerank`, and every
  call settles one `endpoint='rerank'` ledger row with
  `X-PCAI-Served-Model`/`X-PCAI-Endpoint` on the response. vLLM reports
  `usage.total_tokens` (no `prompt_tokens`); on non-chat surfaces that total
  IS the prompt count, so settle uses it and falls back to the estimate when
  absent. No response cache — a score vector is tied to one (query, doc-set)
  pair. Covered by `tests/test_rerank_route.py`.

- **TPM admission cache prediction is now scoped per (key, model), not per key
  (2026-11-02).** `rate_limit_predict_cached` discounts the admission estimate
  by a MEASURED prefix-cache ratio. That ratio was read from the key's last N
  ledger rows with no model filter, so it blended workloads with opposite cache
  behaviour: the chat pools on this fleet run 94-99.7% prefix-cache hits while
  embedding/reranker/voice pools sit near zero (one forward pass per unique
  input). A chat-heavy key therefore discounted its embedding/rerank calls to
  ~5% of the estimate, and a key whose recent rows were embedding-heavy charged
  its first big chat call the FULL estimate — still 429ing on tokens the
  upstream would have served from cache, which is exactly the failure the knob
  exists to prevent. The lookup now carries `AND model = $2` (and the
  in-process ratio cache is keyed per (key, model)); a caller with no model in
  hand, or a model with no history, charges the full estimate — fail-safe, never
  a blended discount. Settlement reconciliation is unchanged: it still corrects
  to the true billable total, so the prediction only decides WHEN tokens are
  charged, never HOW MANY. Covered by `tests/test_cache_ratio_scope.py` and a
  per-model integration test in `tests/test_tpm_cache_exempt.py`.


- **Registry convergence across replicas (2026-10-30).** A newly registered MCP
  server was visible only to the gateway pod that accepted the registration: the
  registry snapshot (`mcp_servers` + `model_endpoints`) is per-process, and
  `registry.refresh()` fired only at boot and after a mutation THAT process
  served. On the HPA'd deployment (`minReplicas: 2`) the console's "test" button
  therefore returned `404 — MCP server 'skills-mcp' is not in the enabled
  registry` on roughly half the clicks — while the server's row still rendered,
  because the table and the test read the SAME cache from DIFFERENT pods — and
  the relay answered `unknown server` for it on the stale replica. Only servers
  registered AFTER the last pod roll were affected, which is why it presented as
  one endpoint's problem rather than a gateway-wide one.

  * **Watermark poll**: `mcp_servers`/`model_endpoints` gained `updated_at`
    (bumped by a DB trigger, so out-of-band psql/seed edits converge too);
    `core.registry` polls `(count(*), max(updated_at))` per table every
    `PCAI_LLM_REGISTRY_WATCH_S` (5 s) and refreshes only when it moved — one
    aggregate over two tiny tables in the steady state.
  * **Console fast path**: `GET /admin/mcp-servers` and
    `GET /admin/mcp-servers/{name}/tools` re-check the watermark on read,
    rate-limited by `PCAI_LLM_REGISTRY_ADMIN_FRESH_S` (1 s) and fail-open, so
    the admin plane converges in ~1 s and the data plane in ~5 s — neither needs
    a restart or the manual `POST /admin/registry/refresh`.
  * **Failure discipline**: a failed refresh does NOT advance the watermark (the
    next tick retries), an unreadable/unknown-shape watermark is a SKIP (never a
    500 on an admin read), and a refresh already in flight is not stacked.
  * Verified: 17 new tests (a stale replica learns a new server on one tick; an
    unchanged watermark never refreshes; a failed refresh retries; rate limit;
    fail-open; both console routes consult it) + the full suite green.

- **Team leader tier: an enrollment code is now a TEAM invite (2026-10-30).**
  The in-between rung the operator asked for — neither a chat user nor an admin.
  Every enrollment can carry a **team leader key** (hash-only, the analog of the
  admin key for exactly one enrollment) whose holder gets a scoped mini console
  at `/team_leader`: that team's keys, that team's usage, that team's traces,
  and the FULL advertised-models view. `GET /team_leader` is a new page next to
  `/admin`; both consoles gained a `← Chat` link back to the homepage.

  * **Provenance**: `api_keys.enrollment_id` is stamped at redemption, so a key
    belongs to the team that minted it. Everything the team console returns is
    resolved with `WHERE ... AND enrollment_id = $2` — a foreign id is a 404,
    never a 403 that would leak existence.
  * **Team budget envelope** (`enrollments.budget_tokens` / `budget_usd` per
    `budget_period`, a HARD cap on the whole team) enforced in the ONE budget
    gate (`core.budgets.check_budgets`), using the same ledger predicate,
    `billing_fraction` weighting and cache-discount expression as every per-key
    budget — the console and the gate cannot tell two stories about "spent".
  * **Auto-overflow (default ON)**: a teammate's `budgets`/`cost_budgets` rows
    are an ALLOCATION — a claim on the pool, not a separate budget. At run time
    a key may exceed its own allocation while the pool still has headroom
    (`overflow_enabled = FALSE` makes the allocation a hard per-key cap; the
    envelope still caps the team), and the team leader owns that switch
    (`PATCH /team_leader/settings`) while the enrollment TOTAL stays the
    admin's alone.
  * **Allocation is spend-aware (grant-time)**: a seat allocated later gets
    less, because the team has already burned part of what it would be
    claiming. `committed = max(0, alloc - spent)` per key and
    `available = cap - spent - SUM(committed over the other keys)`; an
    over-grant is a 409 naming cap, spent, committed, available and the
    request, with nothing written. Worked example: 12 seats x 1M/month, six
    allocated, 9M already spent (all six past their own allocations, so
    nothing more is reserved) => `available = 12M - 9M - 0 = 3M`; seats 7-9
    get 1M each, seat 10 is refused at 0. The console shows
    Total / Spent / Committed / **Available**, so the leader always allocates
    from the honest number.
  * **Leader-key health**: `team_leader_key_last_used_at` is stamped
    (best-effort, throttled ~1/hour) on every successful leader-console auth,
    and the admin Enrollments table renders a never-used / unused-30d /
    rotate-age nudge from it — a credential nobody uses is worth noticing.
  * **The leader key is a separate credential space**: it authorizes nothing on
    `/admin` and nothing on `/v1`, and a revoked or expired enrollment closes
    its console. Scopes on teammate keys are FIXED (`proxy,mcp`) with no
    `mcp_admin` — a delegated console can never mint a credential-minting key.
  * **"Which SSO user picked up this key?"** — the Keys page already carried the
    bound `subject`/`subject_idp` (with an honest provenance chip:
    `self-asserted` is a CLAIM, `oauth2-proxy` a verified identity). Two
    additions make it actually answerable: the chat console's invite dialog now
    sends the SSO `subject` it already displays, and the admin Keys page can be
    searched/filtered by enrollment (`?enrollment=` label substring,
    `?enrollment_id=`) with a new Enrollment column.
  * **Two long-standing chat-console bugs fixed** (user-reported):
    (a) Sign out navigated to `/oauth2/sign_out`, which this deployment does not
    route to the oauth2-proxy — the user landed on the gateway's
    `{"detail":"Not Found"}` page with the SSO cookie still alive. The path is
    now owned by the GATEWAY (`GET /oauth2/sign_out`), which always answers a
    302: to the platform proxy's own sign-out when
    `PCAI_LLM_SSO_SIGN_OUT_URL`/`settings.ssoSignOutUrl` is set, otherwise to
    `/?signout=local` where the console states honestly that the platform
    session survived. The chart's new `ezua.virtualService.ssoProxy` route
    (enabled in the G2 overlay) supersedes the handler by sending `/oauth2/` on
    the app host straight to `oauth2-proxy` — the cookie is domain-wide, so a
    Set-Cookie from this host clears it and the sign-out actually terminates
    the session. No code path can strand the user on an error page any more.
    (b) After connecting with a pasted API key the chip still read "Signed in as
    <sso-user> · oidc", so Connect looked broken. The chip now follows the
    ACTIVE MODE (`keyMode`), with symmetric "switch to API key" / "switch to SSO
    session" links.
  * **Budget top-up queue**: the enrollment CAP stays the admin's alone, but a
    leader who has hit "available 0" can now ASK — `POST
    /team_leader/topup-requests` (one open ask at a time), reviewed in the admin
    Enroll tab (`GET /admin/topup-requests`, approve with an optional amount
    override, or deny). Approval raises the cap **additively in SQL** inside the
    same transaction that resolves the row (`COALESCE(cap,0) + amount`), so
    concurrent approvals serialize and both add, a double-click is a 409 and
    never doubles a budget, and a NULL cap plus an approved amount ESTABLISHES
    the cap. Both sides audited (`team.topup.request` / `enroll.topup.approve`
    / `enroll.topup.deny`).
  * **Cross-model review (GLM-5.3-Flash + DeepSeek-V4.1-Flash, 2026-10-30) found
    six real defects, all fixed and each verified against a real Postgres:**
    (1) `rotate_key` did not carry `api_keys.enrollment_id`, so rotating a team
    key silently dropped it out of its team — its spend stopped counting against
    the HARD envelope (`team_spend` matches on `enrollment_id`) and it vanished
    from the leader's console: the "rotation enumerates columns" bug one more
    time; (2) the team console sent only `Authorization`, which the SSO chain
    overwrites with its own id_token Bearer, so every console call would have
    401'd on a chained deployment — it now sends `X-API-Key` like both sibling
    consoles; (3) `BudgetSpec` accepted NaN/Infinity, and a NaN silently SKIPPED
    the envelope check (every NaN comparison is False) then persisted (PG NUMERIC
    accepts NaN; `CHECK > 0` passes because NaN sorts high) — refusing that key
    forever and 500ing every projection; now rejected at the model, with the 422
    body made serializable app-wide (`_json_safe`); (4) the mint's envelope check
    ignored the PROFILE PRESET rows the same transaction stamps onto the key, so
    N mints could promise N× the cap; (5) audit redaction blanked
    `requested_tokens`/`applied_tokens`/`budget_tokens` to `<redacted>` — the
    approval trail recorded who approved which row but not the amount; (6) "one
    open top-up ask" was check-then-INSERT, so a double-click could create two —
    now a partial unique index, with the route mapping the violation to the same
    409. Also bounded `expires_days` (a huge value overflowed timedelta into a
    500).
  * Tests: 69 core (`test_teams_core`), 51 API (`test_team_leader_api`),
    29 enrollment (`test_enrollment_team`), 18 UI (`test_team_leader_ui`), plus
    the gateway sign-out route in `test_ui`;
    full suite 2648 passed / 1 pre-existing failure.

- **Profile → keys, for real (2026-10-29).** The tenant SSO default profile only ever
  landed as STAMPED PRESETS on the minted key; it never reached `users.profile_id`. So the
  Keys table's Profile column read `none` for every SSO user — correctly — and everything
  that reads the user row silently ignored the profile: the cascade ordering
  (`profile_order_for_key`, so `auto` 404'd for those keys), the routing policy, the
  off-peak fraction (`keys.authenticate`'s LEFT JOIN), and the agents menu.

  *The mint now binds the user* (`_bind_user_profile`, both the create and rotate
  branches, inside the same transaction), **only when `profile_id IS NULL`** — an operator
  who placed a user by hand is never re-scoped; the tenant setting is a default, not an
  override.
  *`POST /admin/tenants/{id}/bind-sso-users` is the explicit backfill* for a fleet that
  already signed in (idempotent, NULL-only, reports the count) — the console button is
  **bind existing users** next to the SSO default selector. Without it, existing SSO users
  stay unprofiled and `apply grants` matches none of their keys.
  *`POST /admin/profiles/{id}/propagate-grants`* re-stamps a profile's MCP grants onto
  every attached key in ONE statement (delete-then-insert in a CTE, so a half-applied fleet
  is not reachable). Destructive by design — per-key exceptions included — and it REFUSES an
  empty grant list, because an accidental click must not zero a fleet's tool surface. The
  Profiles table's **apply grants** button confirms with the pair/key counts first.
  *The zero-click alternative is unchanged and now visible*: `live_grants` evaluates the
  profile's list at CALL time for every key, so an edit applies immediately with no
  propagation. The grants cell carries a **live** / **stamped** pill so an operator knows
  which mode a profile is in before reaching for the button.

  Console: the Profiles table's action cell is the same blocky `.rowacts` grid the Keys
  table uses (edit / apply limits / apply grants / delete), and it gained an **Off-peak**
  column — the one profile knob that changes how fast a budget drains, which should not be
  an editor-only field.

  Suite: **2420 → 2426 tests, 0 failed**; ruff check clean.

- **Agent profiles (2026-10-29) — named tool surfaces exposed as model endpoints.** The
  hybrid surface (2026-10-28) removed the 34,459-token cost of showing every granted MCP
  tool; it did not remove the CHOICE — a 111-tool catalogue still asks the model to pick
  from 111 names for a task that needed four servers. An agent is that choice, made once
  by the operator.

  An agent is a row in `agent_profiles`: a name, a description, a set of MCP **servers**,
  an optional pinned **model**, and (schema-ready, injection is phase 2) a system prompt.
  It is advertised by `GET /v1/models` as a model entry (`pcai.type: "agent"`), so
  selecting one is just naming it as `model` — no header, no new client API, and a
  harness that pins provider+model can pin an agent. Unpinned agents ride the SAME
  profile cascade `auto` does.

  **An agent can only ever hide tools.** The effective surface is the intersection of the
  key's grants and the agent's servers; a server that gains a tool still grants that tool
  to nobody new. The three sets stay distinct: the OFFERED catalog and the DISPATCH gate
  narrow to the agent, the read+egress gate keeps the key's WHOLE grant set (agents are
  switchable per request, so narrowing the gate would let one key split read and egress
  across two agents while the conversation carries the data between them). Naming an
  agent the key's profile does not offer is a **403**, never a silent cascade with the
  profile's full surface — that widening is the failure mode the feature exists to
  prevent, and a registry read fault degrades to "no narrowing" (loudly) rather than
  turning every alias request into a dependency on the read.

  Admin surface: `POST/GET/DELETE /admin/agents` (upsert-by-name; refused when a name
  shadows a registered model or the `auto`/`routing*` namespace, when a server is not
  registered, or when a pinned model cannot serve chat), `agents` on
  `POST /admin/profiles` (three-state: omitted = untouched, `[]` = clear), and an
  `agents` section on `GET /admin/presented-models`. The profile→agent selection lives in
  its own table (`profile_agents`) because `create_profile` rebuilds `defaults_json` from
  the request body — a binding stored there would be silently deleted by any older
  console POST.

  **System prompt (shipped).** `system_prompt` is prepended to every model call of a
  turn, and it is applied in the ONE place a model call is assembled —
  `toolrelay.with_system_prefix`, called from `_bounded_call` (the wire) and from
  `_settle_model_call` (so the settle-time estimate and the effective-prompt capture
  describe the request that was actually sent). It lands AFTER a leading
  system/developer message when the client sent one — the client's framing owns the tool
  protocol and stays first, and two system messages beat a merge because the client's
  text stays byte-intact for its own hashing and prefix cache. It is deliberately NOT
  applied to `relay_msgs`: that list's length is the handback boundary
  (`final_messages[:n] == relay_projection`), so growing it would skip the pending-tail
  flush and make `X-PCAI-Continue` 400 — the defect toolrelay.py:941 documents. The
  plain (non-relay) path gets the same prompt from a COPIED body after the canonical
  capture was scheduled and after guardrails ran, and `_reconcile_relay_messages`
  reserves its token estimate (`len // 4`) in the context-budget trim so the budget
  cannot under-count by exactly the prompt's size.

  **Console (shipped).** A twelfth tab — **Agents** — sits with the registry tabs (an agent
  IS a model entry): name, description, a server picker, an optional pinned model, the
  system prompt, and a table with edit/delete. `Profiles ▸ Agents offered` carries the
  selection and always SENDS it (the endpoint is a full upsert, so an omitted `agents`
  would mean "leave untouched" and unticking every box would silently keep the old
  selection), the profiles table gained an Agents column, and `Models ▸ Presented
  endpoints` gained an AGENTS section — the panel claims to show what `/v1/models`
  advertises, and an agent is a model entry there.

  **Near miss (shipped).** Model ids are exact, so `admin-agent` is not `Admin-Agent` —
  but a client that lowercases ids would fall through to the ordinary alias path and be
  served the profile's FULL surface, which is the one widening an agent exists to
  prevent. A case-only difference is now a 404 `{"type": "agent_name_case",
  "did_you_mean": "Admin-Agent"}`.

  **Cross-validation (GLM-5.3-Flash × DeepSeek-V4.1-Flash-1017, direction-matched).** GLM
  (calibrated abstainer) checked the seven load-bearing factual claims against the diff — the
  three-set split, the handback boundary, `serves_chat`'s unknown-is-kept rule, the `offered`
  SQL, hide-only narrowing, the name validation, and the plain-path injection order — and
  returned OK on all seven with file:line evidence. DS (confident asserter, reviewed for
  EXECUTION completeness) found six real defects, all fixed here:

  * **The Agents table's edit and delete buttons were dead for every agent.**
    `onclick="agEdit(" + JSON.stringify(name) + ")"` emits literal double quotes, which
    terminate the double-quoted attribute — `onclick="agEdit("`. Replaced with
    `data-agent-edit`/`data-agent-del` attributes (esc() is attribute-safe) bound after
    render. The console source-shape test passed while the buttons were broken, which is
    precisely that kind of test's blind spot.
  * **The approval-passthrough branch could ship `tools: []` upstream.** It narrowed the
    catalog AFTER the emptiness guard, so an agent excluding everything left an empty
    array (a hard 400 on strict upstreams) instead of no tools key.
  * **The excluded-server 400 lived on one of the two tool paths.** Hoisted above both, so
    the relay and passthrough branches cannot drift.
  * **A failed `/admin/agents` read would have CLEARED a profile's agent selection.** The
    picker rendered zero boxes and the save posted `agents: []` — defeating the server's
    three-state guard in exactly the case it exists for. The save now omits the key unless
    the list actually loaded (`state.agentsLoaded`).
  * **The profile preset handler never reset the agent picker**, so editing profile A and
    then starting from a preset silently stamped A's agents onto the new profile.
  * **`loadAgents` threw before rendering** on an older backend, leaving the tab empty with
    only a banner; it now degrades (and says so).

  **`POST /admin/profiles` is a MERGE (2026-10-29).** The residual named in the first
  cut is closed. It was an upsert that rebuilt every preset from the body, so
  `{"name":"poweruser","agents":["Admin-Agent"]}` — the natural way to add one agent —
  silently zeroed `model_order`, every budget, all 90 grants and the `live_grants` flag.
  The console always sends the whole form, so only curl and scripts were exposed; that is
  exactly the path an operator takes for a one-field edit. A field the caller OMITS now
  keeps its stored value; an explicit value — including `[]` and `null` — still replaces
  or clears it (`model_fields_set` is the discriminator, because `null` is a REAL value
  for `limits`/`memory`/`offpeak_fraction`), unknown keys already in `defaults_json`
  survive, the stale-model check now runs only on an ordering the caller actually sent
  (so a stored model that left the registry cannot block an unrelated save), and the audit
  row records the EFFECTIVE values plus the `provided` field list. Read-modify-write, not
  one statement: the JSON merge is per-key and `COALESCE` cannot express it.

  Suite: **2388 → 2420 tests, 0 failed**; ruff check clean; the console script parses
  under `node --check`.

- **`auto` walks CHAT models only (2026-10-29).** A profile's `model_order` is a MODEL ACL
  *and* the chat cascade ordering, so it legitimately carries embedding/reranker/transcribe
  pools — the seeder ships exactly that (`scripts/seed_registry.py` orders the default profile
  over every `DEPLOYED` entry, embedding included). Three places consumed it as a chat ladder
  without a type filter:

  * **the cascade walk** (`core.cascade.resolve_cascade`) — `auto` could resolve onto an
    embedding pool, and `/v1/chat/completions` then refused the request ("is a embedding
    endpoint, not chat") instead of falling through to the next chat model with headroom. That
    is a hard 400 for a request that had a perfectly good candidate behind it.
  * **the routing ladder** (`routes_proxy.chat_completions`) — `order[0]` is the CEILING and
    `reversed(order)` the cheap-first walk, so a non-chat head pinned every `routing` request
    to a pool the chat path refuses.
  * **the admin "Presented endpoints" panel** (`routes_admin.presented_models`) — the `auto`
    cascade rendered every registered model, so the panel showed a walk
    (`GLM → Qwen → cohere-transcribe → fish-s2-pro → qwen3-vl-embedding → ...`) the data plane
    can never perform, and `primary`/`alias_present` derived from it claimed a default model
    the chat path refuses.

  One predicate, `core.cascade.serves_chat` — `any(endpoint.model_type == "chat")`, with
  UNKNOWN KEPT (a name with no pool, or a pool with no endpoints, still passes: the walk's own
  `not_registered` attempt and the caller's pool checks own that case, so the filter's blast
  radius is exactly the defect). Skips are REPORTED, not silent: they lead the 429 attempt
  breakdown as `{"status": "not_chat"}`, and a profile whose whole ordering is non-chat now
  refuses with a reason that names the skipped entries instead of a bare 404.

  `/v1/models` gains `pcai.primary` only for chat pools, and `GET /admin/profiles` gains
  `non_chat_models` — the double duty made visible instead of inferred (`model_order` still
  GRANTS those pools to enrolled keys; it just no longer pretends they are cascade steps).
  Suite: **2381 → 2388 tests, 0 failed**; ruff check clean.

- **Audit remediation wave, 2026-10-29 (routing / distilling / relay / core).** An
  8-auditor sweep (GLM-5.3-Flash breadth × DeepSeek-V4.1-Flash-1017 depth, four zones) produced
  [documentation/Audits/AUDIT-2026-10-29.md](Audits/AUDIT-2026-10-29.md); six implementers then fixed
  the findings zone-by-zone on disjoint write scopes, and four direction-matched cross-validators
  (the opposite model family from each author) reviewed the result — which is where the most
  important defects of the wave were found: three of the first-round fixes were themselves wrong.
  Suite: **2228 → 2381 tests, 0 failed**; ruff clean; mypy unchanged at its 8 known typing-only errors.

  **Security / correctness (P1).**
  *The post-call guardrail masked replay leaked the text it had just masked.* It classified
  "carries text?" on `delta.content` alone, so `reasoning_content`, the `pcai` thinking event and
  tool-call argument deltas were replayed verbatim — and a first-round fix that re-masked per
  fragment was WORSE (a secret split across two SSE chunks was recoverable end-to-end, and it
  re-introduced reasoning/tool-JSON into the answer). The shipped shape drops whole chunks over a
  WIDENED classifier (content, all three reasoning spellings, tool-call args, pcai text/result/args),
  ships a consolidated final built from CONTENT deltas only, makes exactly one guard call per
  request, and applies the same shape to the non-streaming path.
  *An expired SSO shadow key kept authorizing* — `find_shadow_key` never read `expires_at` while
  `keys.load_key_record` refused the same row. One mapper (`keys.key_record_from_row`) with
  revocation AND expiry inside now serves `authenticate`, `load_key_record` and `find_shadow_key`.
  *`limit_usd: NaN` was accepted* (`nan <= 0` is False) → the USD gate could never refuse the row and
  `int(spent*100/limit)` 500'd every admission. Non-finite limits are rejected at write and refused
  at read.
  *The token-budget gate admitted an EXHAUSTED budget* (`spent + est*(1-frac) > limit` vs the USD
  gate's `spent >= limit`), so the zero-estimate relay and `/mcp` paths admitted forever. All three
  gates now agree at `spent == limit`.
  *Off-peak's fail-safe was inverted*: `first_float` fell back to a regex over the whole Prometheus
  payload, so a successful "no data" answer yielded its `elapsed_ms` as the utilisation sample and
  the DISCOUNT turned on when demand was unknown. `data.result == []` is now "no sample".
  *The routing ceiling was never passed to `available()`*, so a key whose ACL excluded the ladder
  head got a 403 on EVERY `routing` request instead of a downgrade.
  *The distill sweep's title-row filter was inert* — asyncpg hands back JSONB as a `str` and the
  detector starts with `isinstance(messages, list)`, so title-stub memories kept being distilled
  (and the fix has to decode into a `dict`, because an asyncpg `Record` rejects item assignment —
  the first-round fix was silently swallowed there).
  *Dedup suppression never marked*, so a suppressed row re-ran a ~25-call map-reduce every sweep
  forever; suppression now has its own verdict and writes the marker.
  *`httpx2.AsyncClient()` honoured ambient proxy env*: a bracketed-IPv6 `NO_PROXY` entry (`[::1]`)
  made `URLPattern()` raise `InvalidURL` inside `Router.start()` — a pod crash-loop — and a valid
  `HTTP_PROXY` silently rerouted every upstream call. One shared `routing.router.upstream_client()`
  factory now pins `trust_env=False` at all five construction sites, with a drift-guard test.

  **Relay.** Non-dict elements inside `delta.tool_calls` killed the stream (`AttributeError` one
  level below the E-1 guard); the zero-completion retry had no transport handling (no `[DONE]`, no
  settle) and now catches any exception with a settle; the transport-failover gate keyed on raw
  reasoning instead of client visibility (failover silently dead under `X-PCAI-Stream-Thinking: 0`);
  the guard-abort wrap-up terminal omitted the usage chunk; SSE parsing splits on CR/CRLF as well as
  LF (three parsers); late-id tool-call adoption no longer forks one call into two — and no longer
  fuses two parallel calls into one, which the first-round fix did; the loop guard evicts by
  staleness with the state bounded per fingerprint; the upstream body's `model` is rewritten to the
  serving model on failover hops; `tool_choice: required` is downgraded to `auto` after the first
  relay call instead of wedging the loop; the arg-policy scan bounds rose to depth 12 / 2000 strings
  and now fail CLOSED above them (a depth-8 Kubernetes manifest and a 500-element array are
  accepted; the previous fail-open let a flooded argument list hide a denied URL).

  **Routing.** Operator allowlist and key ACL now bound the ceiling the router may serve (a floor
  demotion could serve an allowlist-excluded model, and a servable pinned request could 503); the
  fleet-level `routing_min_model` knob exists so globally-armed routing can downgrade; `routing__X`
  off-ladder honours the floor; NaN/inf decision confidence no longer bypasses the abstain floor;
  `_policy_cache` gained an invalidator wired into both admin write paths; the never-downgrade floor
  is measured in an availability-filtered window and is committed AFTER admission via a deferred
  `sticky_finish` (the floor can no longer name a model that never served); transient
  unavailability degrades to legacy behaviour instead of pre-empting admission failover.

  **Distilling.** JSONB decoded at the boundary; title rows get the bounded gate-skip backoff instead
  of pinning the oldest-first window; the sweep budget no longer abandons the first row of a pass
  (a large row could be starved forever); `split_transcript` packs block remainders and the window
  grows until `MAX_MAP_CHUNKS` is honoured; `document_is_complete` matches header LINES (and
  forgives a trailing colon / bold) instead of a substring; `MAX_HISTORY_CHARS` is enforced before
  the append; `writes_total{ok}` and the last-write gauge only advance on a real write;
  `distiller_sweep_budget_s <= 0` means unbounded instead of "disable the feed silently".

  **Core.** Canonical prune's marker check no longer matches orphaned marker rows (it deleted
  never-distilled transcripts); shadow-key re-provision after a revoke reuses the user row instead of
  colliding on `UNIQUE(tenant_id, name)`; `_predict_charges` releases on a zero-prompt settle;
  `clamp_max_tokens` covers `max_completion_tokens`; the chain verifier steps over degraded rows
  instead of mislabelling a real edit; `rpm`/`tpm <= 0` means unlimited instead of a permanent 429;
  the canonical-prune throttle no longer skips the first hour after a pod start; `/mcp` rate-limit
  refusals settle `rate_limited`.

  **Known residuals** (recorded, not fixed — each with the reason it was not):
  *The relay iteration histogram was fixed after the wave:* `relay_stream` now publishes its own
  completed-call count through `iterations_out`, so the histogram reads the loop's accounting
  instead of byte-matching the `pcai model_usage` event (which was 0 for every strict OpenAI
  client). The "inflatable by model text" half of that finding was an audit **erratum** —
  `json.dumps` escapes the quotes, so the matcher could not be perturbed that way.
  *`gateway_budget_rejections_total` still counts gate EVALUATIONS, not refused requests.* It is a
  valid candidate-level signal — `check_budgets` is called once per cascade candidate, so one
  request can contribute several — but it was documented as "calls refused". The help text and the
  counter's comment now say what it actually measures. Counting requests needs the refusing family
  plumbed through `GateResult` to each terminal raise site (routes_proxy, cascade, toolrelay,
  routes_distill); that is a follow-up, not a silent re-meaning of an existing series.
  *`routes_identity.py` still resolves the caller without headers* — deliberately. Passing them
  would make the browser rung outrank the token rung and would feed a posture-dependent header into
  `resolve_shadow_key`, i.e. turn a header into an AUTHORIZATION input. The rung was made reachable
  for attribution only.
  *`limit_usd` has no DB `CHECK` constraint* — the obvious one would not work: in Postgres
  `'NaN'::numeric > 0` is TRUE, so `CHECK (limit_usd > 0)` accepts exactly the value it is meant to
  reject. The read-side `math.isfinite` guard is the real enforcement; a constraint would need
  `limit_usd <> 'NaN'::numeric AND limit_usd <> 'Infinity'::numeric` plus a migration, and it still
  would not apply to existing rows.

- **Model-routing console panel: a DB-backed operator layer over the router, ready for a
  decision model (`vllm-sr` / `d3-turbo`).** `core.model_routing` has been heuristic-only
  and env-tuned; there was no way to say "the router may use these models, not those",
  no place to keep the prompt a decision model would receive, and no way to feed live GPU
  demand into that prompt. New `core.routing_config` (mirrors `core.distiller_config`:
  60 s TTL cache, degrade-not-fail, one transaction per write) plus
  `GET/PUT /admin/routing/config` and `POST /admin/routing/prompt-preview`, surfaced as a
  new **Routing** tab. It stores `enabled` (AND-ed with `PCAI_LLM_ROUTING_ENABLED` — the
  env flag owns the mount, the row owns whether routing acts), `allowed_models` (the
  router's own ceiling; empty = every registered chat model), `decision_model`, `prompt`,
  `inject_gpu_load`, `gpu_load_source` and `max_prompt_chars`.

  `allowed_models` here is deliberately NOT a key ACL — a key's `allowed_models` stays a
  hard per-key boundary that no routing decision can widen (`routing__X` still 403s on a
  model the key may not use). The two are validated against the registry and reported
  separately so an operator cannot mistake one for the other.

  **GPU-load injection reads the off-peak evaluator, not a second Prometheus client.**
  `{{gpu_load}}` / `{{gpu_load_json}}` render the per-model utilization and hysteresis
  state `core.offpeak` already maintains for the billing discount — one signal, so the
  prompt and the price can never disagree about how busy the fleet is. A model with no
  evaluator renders `no data` rather than a fabricated number; with `inject_gpu_load` off
  both placeholders render `(gpu load injection is off)`.

  The prompt is a **template, not `str.format`**: no `eval`, no attribute access, and an
  unknown `{{placeholder}}` is left VERBATIM so a typo shows up in the preview instead of
  being silently eaten. `max_prompt_chars` truncates the RENDERED prompt so a large
  snapshot cannot blow the decision model's context. The preview route writes nothing (a
  read, no audit row) so an operator can iterate on a prompt without littering the trail.

  `decision_model` is CONFIGURATION ONLY in this release: stored, validated against the
  registry, rendered into the preview — the heuristics still do the routing. That is the
  point: the allowed-model set, the prompt and the load signal can be reviewed against
  live traffic (the shadow ledger) BEFORE a decision model is allowed to spend.

- **`GET /v1/models` now announces what it hid (`X-PCAI-Models-Denied`), and the admin
  plane gets a registry-truth view of the same surface.** Reported symptom: a key could
  not see `Qwen3.8-27B` in the chat console's dropdown, and nothing anywhere said why —
  "the gateway does not serve that model" and "my key is not allowed to use it" looked
  identical from the client side. The listing now stamps `X-PCAI-Models-Denied: <n>` (the
  count of registered models the key's `allowed_models` filtered out; `0` for an allow-all
  key) and the chat console shows a muted hint under the picker when it is non-zero. The
  JSON body is unchanged, so every existing client is byte-identical.

  New `GET /admin/presented-models` is the operator-side counterpart: everything
  `/v1/models` can present — the `auto` / `auto-demand-aware` aliases with their ordering,
  the `routing` / `routing__<model>` pseudo-models, and every registered pool with its
  healthy/total endpoints, `max_tokens` ceiling, off-peak state, demand-aware exclusion and
  routing eligibility — rendered as a refreshable block on the Models tab. It needs no
  proxy-scoped key, so an operator can inspect the advertised surface without
  impersonating one.

- **A profile's `model_order` doubles as an ACL — so a stale id in it silently deleted a
  model from every enrolled key. Now refused, and reported.** The enrollment path derives
  `allowed_models` from the profile ordering (`[m for m in model_order if m in registered]`),
  which is the right least-privilege default but made a renamed or never-registered model id
  vanish from every key minted from that profile — no error, no warning, just a shorter
  dropdown (the live shape: an ordering naming `Qwen/Qwen3.8-27B-FP8` while the registry
  served `Qwen3.8-27B`). `POST /admin/profiles` now refuses an ordering entry that is not a
  registered model, naming it, and `GET /admin/profiles` additively reports `stale_models`
  (ordering entries with no pool) and `acl_effect` (ordering ∩ registry — what an enrolled
  key will actually be allowed) so the console can show the double duty explicitly.

- **Admin console: tabs grouped into four runs separated by a thin green rule, and a new
  Routing tab.** The flat eleven-button strip became `[Keys, Profiles, Enrollment]`,
  `[Models, MCP]`, `[Usage, Traces, Audit, Guardrails]`, `[Off-peak, Memory Distiller,
  Routing]` — identity/keys, the two catalogs, observability, and the background
  GPU-economy features. Buttons stay `nav button[data-tab=...]`, so every existing
  selector, the boot tab-restore and the lazy per-tab loaders are untouched.

- **Dollar-amount budget presets on profiles: a profile's `budgets` entries may now
  carry `limit_usd` as well as `limit_tokens`, so a key minted from a profile can be
  born with a USD cost budget.** The key-level USD budget already existed
  (`cost_budgets.limit_usd`, `POST /admin/keys/{key_id}/budgets`), but the PROFILE
  preset path was token-only — `POST /admin/profiles` accepted just
  `{model, period, limit_tokens}`, so every key created through a profile (admin
  create with `profile_id`, `/v1/enroll` redeem, SSO self-mint) came out with token
  budgets only and a dollar cap had to be applied per key, after the fact. Each
  entry now carries exactly ONE limit kind (`limit_tokens` XOR `limit_usd`, period
  `day|week|month`, positive) and is routed to the matching table: token presets
  into `budgets`, dollar presets into `cost_budgets`. The enrollment redeem and the
  SSO self-mint stamping write BOTH tables inside the mint transaction, so a
  profile-bound code can no longer half-seed a key; `GET /admin/profiles`
  round-trips both kinds. Enforcement is unchanged and shared with the key-level
  budgets — whichever limit hits first stops the key, the USD gate is post-paid
  (`spent >= limit`; an in-flight request's true cost is known only after the
  response, so overshoot is bounded by one response) while token budgets gate
  pre-call on the admission estimate.

  **Caveat, and it bites: a dollar budget is INERT for an unpriced model.** The USD
  spend sum is `SUM(usage_ledger.cost_usd * billing_fraction)`, and `cost_usd` is
  NULL for a model with no `model_costs` price row (Costs tab /
  `POST /admin/costs`) — NULL contributes nothing to the SUM, so the budget sits at
  $0.0000 spent forever and never refuses. Price the model first; a profile that
  presets a dollar budget for a model nobody priced is a preset that silently does
  nothing.

- **Minimum-length floor on a distilled memory body (`distiller_min_doc_chars`,
  default 0 = off) — an optional second net, not the primary defence.**
  Proposed as "require ~250 chars before writing to RAG". Measured on the live
  store at **MEMORY level — 600 memories reconstructed from 1,723 stored chunk
  documents** (mm-rag splits one memory across several chunks, so chunk counts
  are NOT document counts): a floor of 150 / 200 / 250 drops **2 memories
  (0.3%)**, 300 drops 3, 500 drops 6. Both of the two under 250 were title
  artifacts ("Agent Swarm Short-Term Memory"; "Título de sesión de pruebas
  unitarias ST-MEM" with a header bolted on), so **a 250 floor would have been
  safe here** — it would have removed junk and nothing else.

  Correction worth recording: an earlier revision of this entry claimed a 250
  floor would "delete 58 real fact-cards", and cited a 220-char "SQLhandler vs
  EzPresto …" card as a genuine short memory at risk. **Both claims were wrong.**
  The 58 came from counting 220-char CHUNK FRAGMENTS as complete short cards, and
  the EzPresto card was exactly such a fragment — the opening slice of a 2,221-char
  memory, ending on a dangling colon. It reads like a title because it is a
  truncated lead-in. The real defect that produced it is mm-rag's chunker emitting
  the opening slice as a separate document (55 such redundant lead-in chunks in
  the corpus), which no length floor touches.

  The default therefore stays **0**, but for the honest reason: the floor is
  nearly REDUNDANT with the title guard below — the only two memories it would
  catch are the ones that guard now prevents at capture time. 150 is the safe
  value if a second net is wanted. The refusal returns BEFORE the raw-transcript
  fallback (a stub is not a model failure; degrading to the raw transcript would
  trade one short doc for 100+ chunks) and does not mark the row distilled, so it
  stays due and retries.

- **Session-title requests are no longer captured or distilled into memory
  (2026-10-17): DSH fires an auxiliary "session title" model call after EVERY
  human prompt, and the gateway treated each one as a conversation.** Each title
  call is an ordinary `POST /v1/chat/completions` whose body is a single user
  message framing the conversation as JSON ("Generate the session title from this
  JSON array of human messages: …" / "Update the session title from this JSON
  object: …"). The canonical capture wrote a row for every one; the distill sweep
  then turned each row into a bogus "session summary" in the user's memory
  dataset — whole bodies like "Deepseek calls misrouted to GLM", or "Session
  consisted solely of a title-generation request". One junk memory per prompt,
  plus the model spend to distill it, in a store whose contract is a project map.
  New `core/title_requests.py` owns the detection with TWO independent signals:
  the `X-PCAI-Purpose: session-title` header (authoritative; the harness LLM core
  models this as `GenerateOptions.purpose`, but the pi-ai adapter does not yet
  map it onto the wire, so the header path ships forward-compatible), and the
  body fingerprint (the signal that fires today). **False-positive safety is
  structural, not textual**: a framing match alone is never enough — the request
  must also be exactly ONE user message whose post-framing tail parses as the
  title provider's JSON payload, so a user who PASTES a framing into a real chat
  keeps their conversation in memory. Enforced at every store that feeds a
  distill path: both capture sites in `routes_proxy` (plain-chat capture and the
  relay reconcile — DSH's title calls engage the relay, so one guard alone would
  have left the leak open) and `distill_schedule._exclude_title_rows` for rows
  ALREADY stored, which are dropped from the due set without being marked
  distilled (a narrowed detector re-eligibilizes them rather than burying them).
  The due query over-fetches (4x, capped at 400) before the Python filter, so
  discarded rows cannot starve newer eligible ones — the head-of-line starvation
  bug this module documents twice. The `conversations` due path deliberately gets
  NO guard: title calls never write that store, and a comment says so. Knob:
  `canonical_skip_title_requests` (default true; false restores pre-fix
  behavior). 23 new tests pin both signals, the malformed-body tolerance, and the
  false-positive guards (ordinary conversation, pasted framing, framing in a
  later message, framing plus an assistant turn). Suite 1493 passed; ruff + mypy
  clean.

- **Distiller feed-stall hotfix (2026-10-14 pulse-check): the automatic memory feed
  stopped cluster-wide because the v2.5.0 image shipped a SELECT for a column no
  migration created.** `due_canonical_conversations` reads and
  `mark_canonical_distilled` writes `canonical_distills.distilled_content_hash`
  (the unchanged-content-skip marker, 2026-10-11), but `schema.py` never added the
  column — so the due query raised `column d.distilled_content_hash does not exist`
  on EVERY sweep, and because the handler swallowed it at `log.debug` the sweep
  looked healthy while returning an empty due set. The only trace was the Postgres
  error log. Live: ~2h of zero writes, 41+ identical PG errors, and the memory
  dataset flat at 802 documents. Two sibling defects in the same build, both found
  while validating the fix: (1) `_claim_canonical_rows` stamped
  `-infinity()::timestamptz` — `infinity` is a Postgres LITERAL, not a function,
  and `::` binds tighter than unary minus, so the whole claim INSERT raised; its
  fail-open handler returned every row, silently disabling the cross-replica lease
  and letting two pods distill the same thread ~0.5s apart (live duplicate pairs,
  sessions ccdaeaaea9ede679 / 35959da49f2a2dbd / 064c4d6c18d21251); (2)
  `mark_canonical_distilled`'s None branch named 5 target columns and supplied 4
  values. Fixes: the missing migration, `'-infinity'::timestamptz`, the value-list
  arity, and — the meta-fix — the two due-sweep handlers raised from `log.debug`
  to `log.warning`, since the DEBUG swallow is what made a total outage invisible.
  Five STATIC regression tests pin the bug class (statement text vs SCHEMA_SQL
  agreement, valid infinity literal, non-silent claim failure, INSERT arity via a
  balanced-paren parser, column declaration); the arity test was caught VACUOUS by
  adversarial review and rewritten until a reintroduced bug makes it fail. Verified
  live: column present, sweep writing again (3-11 distills/min), `andrew-memory`
  802 -> 932+ documents. NOTE: the schema heal was applied to the running DB out of
  band; the code fixes still require a v2.5.1 image cut + rollout.

- **Cache-discounted period token budgets (budget_cached_exempt_fraction, default 0.9): upstream prompt-cache hits count at one-tenth weight against day/week/month token budgets.** The same problem the TPM refund fixes, on the slower axis: the ledger-derived token spend summed FULL total_tokens, so a ~500k-token context re-sent every turn burned its (mostly cache-served) prompt against the period cap and hard-limited the conversation's length no matter how large the budget. The token-budget SUM now discounts the row's cached_tokens (billable = (total - cached*frac) * billing_fraction, GREATEST/LEAST-guarded against poisoned rows); the ADMISSION estimate is discounted by the same factor (the settle brings ledger truth either way, bounding the residual overshoot by the concurrent in-flight requests' remainder — the same trade the post-paid USD gate accepts). The USD-budget branch is byte-identical: costs.compute already prices cached tokens at cached_per_m, and discounting them in the gate too would double-count the exemption. TRUE tokens stay on the ledger row and in the usage-summary rollups; only budget CONSUMPTION changes. fraction: 0.9 = one-tenth weight (default) · 1.0 = fully exempt · 0.0 = legacy full count (also restores the byte-identical legacy SUM shape the shape-asserting tests pin).

- **Admin console: the session-memory distiller's summarizer model is now a dropdown of the registered router pools** (the same /admin/models source the Models tab renders), replacing freeform text — a typo used to ship a model name the distill engine only refused at distill time (DistillUnavailable on the sweep). The empty option keeps the "(calling key's own routing)" semantics (null clears the override back to the env default, save body unchanged); loadModels() re-paints the select so pools registered after the panel first painted still appear; and a configured model that is NOT currently registered still renders, marked "(not registered)" — saving the panel never silently rewrites an override the operator set.

- **Cache-aware TPM (rate_limit_exclude_cached_tokens, default ON): upstream prompt-cache hits no longer consume the key's tokens-per-minute window.** The admission gate charges the len//4 estimate — it cannot know how much of the prompt the upstream prefix cache (vLLM/SGLang prompt_tokens_details.cached_tokens) served — so a high-cache-hit deployment (a ~500k-token context re-sent every turn) 429'd instantly despite the cache doing the prefill. At settle time the real usage is known: the gateway now refunds the reported cached_tokens from the key's CURRENT minute window (conditional decrement clamped at 0 — never a UPSERT, so a refund can never mint window tokens or credit a future window, keeping the denial-of-wallet fix intact). Window-rollover between admission and settle drops the refund (it ages out with the pruned window) and is counted separately on the new gateway_tpm_cache_refund_tokens_total{outcome=refunded|discarded} counter so refunds+discards reconcile against the ledger's cached_tokens column. status='cache_hit' rows (the embeddings cache) are EXCLUDED: that path settles a hit without ever running the admission gate, so there is no charge to refund — crediting one would be a rate-limit bypass. Kill switch: PCAI_LLM_RATE_LIMIT_EXCLUDE_CACHED_TOKENS=false restores the legacy byte-identical settle. With the feature on, a 1M TPM limit is genuinely attainable for cached-heavy agent loops (1M of BILLABLE tokens per minute, not 1M counted-with-cache). Period token budgets are deliberately UNCHANGED — they bill the full prompt_tokens by design (cache hits still cost the tenant real context).

- **Distill extractor hardening (pulse-check 2026-10-11): the automatic memory feed
  was silently starving** - relay-captured canonical rows whose messages carry
  Responses-native part types (input_text/output_text) or reasoning summary lists
  collapsed to the bare 17-char transcript header under the old type=="text"-only
  filter, and every such row deferred forever (bounded backoff, no marker - the
  2026-10-10 fix kept the row alive but nothing ever rendered). build_transcript
  now renders ANY content block carrying a str text field (plus reasoning summary
  lists), so part-type vocabulary drift cannot strand a row again. A shape
  diagnostic logs roles/content-types (no bytes) if a collapse EVER fires again.
  Live confirmation: sweep attempted 3 rows, all collapsed, 0 memories written in
  ~30h despite active conversations.

- **`POST /v1/responses` now answers a deliberate `501` (`responses_api_unsupported`)**
  instead of a bare 404: the OpenAI Responses API is not implemented, and the two
  blockers are documented in the refusal itself (SGLang upstream gaps — array-form
  input validation (sglang#17853) and custom function tools (sglang#13292) — plus the
  gateway's chat-completions-shaped relay machinery). An Agents-SDK client gets a
  machine-readable pointer to `/v1/chat/completions`; the refusal fires before auth so
  the shape is identical for every client. Responses facade = planned translation
  project. **SUPERSEDED 2026-12-03** — the route is now a stateless passthrough
  (see the top entry); SGLang v0.5.23 closed both upstream gaps.

- **Distiller reliability knobs (2026-10-10): `distillerGateBackoffS` (skip
  backoff) and `distillerRawFallback` (raw-transcript fallback on a failed
  distill)** — the stall fix + the recall fix. Skip backoff (default 900s):
  a row the engine skips (memory gate down, transcript collapsed) leaves the
  oldest-first due window for this long before retry, so a broken memory
  dependency can no longer pin the window and starve newer rows — NOT a
  distilled marker, the row returns to the due set when the window lapses.
  Raw fallback (default `true`, the historical DSH contract) can be turned
  OFF: mm-rag chunks a raw transcript (measured: 126 chunks from one
  session), so one failed distill could land 100+ transcript fragments that
  dilute recall; with it `false` the row stays due and retries — nothing is
  lost (the conversation remains in `canonical_conversations`) and the
  memory store only ever receives distilled summaries. Chart values
  `settings.distillerGateBackoffS` / `settings.distillerRawFallback`
  (→ `PCAI_LLM_DISTILLER_GATE_BACKOFF_S` / `PCAI_LLM_DISTILLER_RAW_FALLBACK`);
  the shipped G2 example sets `distillerRawFallback: false`.
- **Distilled-only canonical retention — `retentionCanonicalDays`**
  (2026-10-10): the third retention knob, for `canonical_conversations` —
  the distiller's INPUT store (full message history as JSONB; the biggest
  table on a busy gateway, pruned by nothing else). DISTILLED-ONLY: a row is
  deleted only once a `canonical_distills` marker proves a memory was
  written for it, so un-distilled conversations are never lost. Default 0 =
  disabled, the same opt-in contract as `retentionTraceDays` /
  `retentionConversationDays` (the usage LEDGER is never pruned either way).
  Chart value `settings.retentionCanonicalDays`
  (→ `PCAI_LLM_RETENTION_CANONICAL_DAYS`); documented in DEPLOYMENT.md and
  mirrored in both shipped example values with a keep-forever default.

- **SSO self-mint least-privilege enforced — `toolRelayGrantMode` defaults to
  `explicit`, the self-service panel shows only the profile's envelope**
  (2026-10-09, the SSO poweruser leak): an SSO-self-minted key (scopes fixed
  `proxy+mcp`) could call — and self-grant from the homepage panel — EVERY
  policy-admitted tool of every enabled server (applygate, k8s-ops…), because
  the default `scope` grant mode re-adds the whole admitted catalog over the
  profile's grant presets at call time, and the panel folded that same union
  into its self-grant entitlement. Three-sided fix: (1) the shipped default
  grant mode is now `explicit` — a key's callable set is exactly its held
  pairs (profile live-grant presets ∪ own ACL rows, `federation.load_grants`;
  deny rows still win), so the profile IS the envelope and a withheld server is
  invisible and uncallable no matter what scopes the key carries (`scope`
  remains opt-in legacy for deployments that grant mcp scope deliberately —
  its panel rendering stays truthful, marked `via_scope`); (2) the MCP
  self-service panel lists ONLY entitled pairs and OMITS a whole server the
  key holds nothing on — withheld servers no longer appear, even disabled;
  (3) the self-grant entitlement is the HELD set only under every mode — a
  toggle outside it 403s. Regression tests pin the omission, the default, and
  the held-only toggle; all five helm values files + DEPLOYMENT.md updated.

- **Session memory distiller — the harness-independent memory pipeline**
  (2026-10-09): one canonical transcript→memory pipeline in the gateway
  replaces the three per-harness distillers (DSH session-memory-distiller
  plugin, opencode session-remember agent, OWUI filter distill step).
  `POST /v1/distill` (+ `/v1/distill/conversations/{id}`) with the DSH
  plugin's prompt and map-reduce ported verbatim; attachment-gated inert
  no-op for keys without the memory pair; per-key ledger settle + trace;
  housekeeping-scheduled re-distill on conversation continuation
  (off-peak-only scheduling admin-configurable via the Memory Distiller
  panel and `GET/PUT /admin/distiller/config`); harness shims shrink to a
  single unconditional call.
- **Soft guardrail blocks — `reply_text` turns a pre_call block into a
  normal assistant turn** (2026-10-09): agent clients that treat a 400 as
  fatal (DSH killed the whole thread on the first politics question) now
  have a non-fatal option. A pre_call guardrail whose config carries a
  non-empty `reply_text` (any engine; admin-validated as a string; absent/
  empty = the documented hard 400) returns the notice as a NORMAL 200 chat
  completion — `chatcmpl-guarded-<request_id>`, `finish_reason: "stop"`,
  zero usage; `stream:true` gets a single-shot SSE answer — plus an
  `X-PCAI-Guardrail-Blocked: <name>` response header for clients that
  want to machine-detect the block and purge the offending turn from
  their history. The ledger row is byte-identical to the hard path
  (`status='guardrail_blocked'`, verdict event, zero tokens) — only the
  CLIENT surface changed, so API consumers relying on the 400 contract
  are unaffected unless an admin opts a guardrail in. Note the gateway
  cannot purge for the client (stateless — the blocked text rides back in
  `messages` next turn): without header handling the notice re-fires
  every turn. Tests: proxy wiring (JSON + SSE, ledger parity) in
  test_guardrails_proxy.py, exception carriage in test_guardrails_core.py,
  admin validation in test_guardrails_admin.py.

- **Budget spend survives key rotation — the rotation budget-reset bypass
  closed** (2026-10-09): period budgets are DERIVED (SUM over
  `usage_ledger` keyed by `key_id`), so every rotate minted a fresh key_id
  with zero ledger rows and reset the in-window counter to 0% — and since
  SSO self-mint hands rotation to the USER (default-eligible,
  unlimited-successive-rotates), a budgeted user could rotate at 99% of a
  monthly cap into a fresh full cap, same calendar window, indefinitely.
  Fix: `api_keys.spend_ancestors UUID[]` — every rotate (admin and SSO
  self-mint) sets the new key's lineage to `old.spend_ancestors ||
  [old.id]`, and both budget-gate SUMs and the console's budget_status
  join ledger rows over `key_id = ANY(spend_ancestors || id)`. Window
  predicates unchanged: the in-window COUNTER carries, calendars still
  reset normally. Rotation also carries the budget LIMIT rows server-side
  for the first time (token + USD; `budgets_copied` in the rotate
  response/audit) — before this a raw-API rotate left the new key with NO
  budget rows (unlimited) and the console's client-side re-apply was the
  only thing restoring limits; that re-POST stays as an idempotent no-op.
  Fresh mints still start at zero (correct); RPM/TPM still reset (1-minute
  burst windows — carrying them is complexity for ~zero gain). Tests:
  lineage accumulation + budget-limit carry pinned in test_admin.py and
  test_sso_selfmint.py.
- **SSO self-mint default profile — per tenant, admin-configurable from
  the console** (the mint's grants stop being hardcoded): new
  `tenants.sso_default_profile_id` (NULL = the bare fixed mint grant,
  byte-identical to pre-feature). Admin configures it in the console's
  **Enroll tab** ("SSO self-mint default profile" card: tenant + profile
  dropdown + Save → `PUT /admin/tenants/{id}/sso-default-profile`) or via
  the API. The mint AND rotate stamp the profile's budgets, MCP grants,
  and limit presets onto the fresh key (rotate re-stamps — a rotated key
  is a new row; without this, grants would die at first rotation) while
  scopes stay the fixed least-privilege grant. A deleted profile degrades
  to the bare grant (FK ON DELETE SET NULL); the fresh-mint bind moved
  into the mint transaction so binding + stamping commit as one. 4 new
  tests in test_admin_selfmint.py (29 total passing).
- **Identity probe: subject-spelling parity with the mint on a chained
  edge** (G2, 2026-10-08): behind the SSO edge the proxy injects BOTH a
  Bearer id_token AND the browser headers; the probe let the token rung
  outrank the browser rung and reported the IdP's ``sub`` (a UUID on G2)
  while the MINT binds the header subject
  (X-Auth-Request-Preferred-Username) — the chip showed
  `1d2fee26-…` where the minted key anchors `andrew-bydlon`, and
  pre-mint eligibility ran against an anchor no key would bind. The
  probe now prefers the browser-header rung whenever the request carries
  header identity under trust (the exact shape the mint trusts); the
  token rung stays authoritative with headers absent or trust off (pure
  token/shadow-key callers unchanged; attribution in auth.py/X-MCP-Caller
  untouched — reporting only). 3 new tests in test_identity_probe.py pin
  headers+token → header spelling, token-only → sub, trust-off → sub.
- **First-boot PG-connect race fixed two ways** (seen on every G2 rollout
  since the namespace went meshed: one `ConnectionRefusedError` crash +
  kubelet restart per pod, always self-healing, always on first boot):
  (1) chart — new `deployment.holdApplicationUntilProxyStarts` (default
  true) renders the Istio pod annotation
  `proxy.istio.io/config: {"holdApplicationUntilProxyStarts": true}`,
  holding the app until the sidecar finishes starting (a no-op on
  unmeshed namespaces); (2) app — `db._make_pool` absorbs transient
  `OSError`/`asyncpg.PostgresError` during pool creation with a bounded
  3-attempt / short-backoff hold before the (unchanged) fail-loud exit —
  a wrong DSN still crashes fast, the boot race just no longer counts as
  one. Tests: tests/test_db_pool_retry.py (absorbed refusal, bounded
  fail-loud, non-transient error class).
- **Identity probe: `flags.self_mint` now mirrors the mint's tenant
  precondition** (found live on G2 2026-10-08): `POST /v1/keys/for-me`
  503s when `PCAI_LLM_TOKEN_SHADOW_TENANT_ID` is unset/malformed (a key
  needs a tenancy holder; the mint refuses to invent a tenant), but the
  probe's `self_mint` ignored that term — so the SPA showed the
  "Sign in with SSO" card where the click 503'd, and its non-201/409
  handler hid the card silently (by design, no banner): the user watched
  the mint affordance vanish on click. The probe now parses the tenant
  exactly as the mint does (empty/non-UUID ⇒ not mintable); 3 new tests
  in tests/test_identity_probe.py pin no-tenant, bad-tenant, and the
  not-over-blocked configured case. Deployment posture unchanged: a
  correctly configured tenant keeps `self_mint: true`.
- **Runbook/values corrected: `tokenShadowTenantId` is REQUIRED for the
  mint flow** — the runbook's step-4 block and `helm/local/values.g2.yaml`
  previously described it as optional ("needed only for token-only
  callers"); that was true only for shadow keys, not the browser mint.
  The failure signature (chip green, card present, vanishes on click)
  is documented in SSO-ROLLOUT-G2.md step 4.

## 2.1.1 — 2026-10-07

- **Chat page: a failed SSO mint now clears the boot hint's SSO clause** —
  the 403/401-mid-mint path hid the "Sign in with SSO" card but left the
  boot hint naming the vanished button (the disclosure invariant's second
  enforcement site, now pinned in tests/test_ui.py). Verified live in the
  served v2.1.1 UI.
- **Chart: AuthorizationPolicy relief rules rebuilt from the G2 rollout's
  live findings (2026-10-07)** — two rules the namespace-scoped design
  could not express, both verified live: (1) `allowMetricsScrape` is now
  an ANY-SOURCE rule scoped to `/metrics` + `/metrics/` on the service
  port — kube-prometheus scrapes raw POD IPs, and raw-IP outbound is
  envoy passthrough (PLAINTEXT, no peer identity) even from a MESHED
  scraper (prometheus-0 was given a sidecar and `up` stayed 0), so a
  `namespaces: […]` matcher can never admit it; (2) new
  `allowInClusterApi` (default false, SITE call) admits ANY source to the
  traffic port EXCEPT the identity-bearing paths — in-cluster direct
  consumers (DSH, OpenWebUI, opencode-web, the `clearwing` agent) were
  403-denied by the first policy render. The identity paths
  (`/v1/identity`, `/v1/keys/for-me` — the only routes whose resolver
  consumes the browser-header rung) stay reachable ONLY from the edge
  namespace, which is the policy's actual job: with `trustProxyIdentity`
  on, an in-cluster pod must never deliver spoofed `X-Auth-Request-*`
  headers to a mint. ⚠️ These chart changes are UNCOMMITTED and already
  LIVE on G2 (release revision 4 was deployed from the working tree) —
  commit before any clean-tree re-deploy or the rules silently revert.

## 2.1.0 — 2026-10-07

- **SSO self-mint (the MM RAG D25 pattern, complete in the gateway)** —
  `GET /v1/identity` (public whoami probe: exact 6-key anonymous anti-oracle
  shape, 503 fail-closed), `GET/POST /v1/keys/for-me` (one key per browser
  identity, 409 unless `{"rotate": true}`, crash-safe rotate = create+revoke
  in ONE transaction reusing the subject's user row), the `X-API-Key`
  envelope (D19 de-escalation precedence: a valid envelope outranks the
  co-forwarded proxy Bearer; a dead envelope is never rescued by it; REST
  and `/mcp` share ONE resolver so they cannot drift), admin-governed
  eligibility (`users.self_mint_enabled` + `GET/PUT
  /admin/keys/self-mint-eligibility`, default-eligible first mint), the
  chat page's "Sign in with SSO" card (mint/rotate/reveal-once) and the
  MM RAG-style identity chip, D24-complete sign-out, browser rung reading
  the platform proxy's actual header spellings
  (`X-Auth-Request-Preferred-Username`/`-Groups`). 145 new tests.
  INERT until the coupled rollout in DEPLOYMENT.md ("SSO self-mint
  rollout") lands: edge chain + sidecar/policy + the two flags —
  flipping flags before the chain enforces trusts spoofable headers.
- **Chat page: the empty header pill fixed** — the `#budget-strip` button
  carried an INLINE `display:flex`, which overrides the `hidden` attribute's
  UA `[hidden]{display:none}`, so the strip rendered as an EMPTY pill
  between "usage" and the connection status until its first content (the
  ghost element in the 2026-10-07 screenshot). The flex layout moved into
  the `#budget-strip` CSS rule behind an explicit `#budget-strip[hidden]`
  guard; audited both UIs for the same conflict class (zero remain).
- **Chat page: the identity chip is identity disclosure, not a mint
  affordance** — the green "Signed in as <subject> · oidc" chip now renders
  whenever the boot probe resolves a subject, regardless of
  `flags.self_mint` (the MM RAG banner parity: you can SEE you're on SSO
  before you can MINT); `authenticated` no longer gates it (behind the edge
  chain a credential-less probe resolves the subject before any key
  exists). Only the mint card and the boot hint's SSO clause track
  `flags.self_mint` — the hint never names an affordance that isn't there.

## 2.0.2 — 2026-10-04

- **Per-model `max_tokens` ceiling (`PCAI_LLM_MAX_TOKENS_CEILING`)** — the
  gateway never forwards a `max_tokens` a model cannot satisfy. Live defect:
  the `auto` entry sends 262144 while Qwen3.8-27B's context is 262144, so
  `max_tokens + prompt > context` was rejected with an API-level 400 BEFORE
  sampling (~86% of Qwen calls failing; the load-aware head kept choosing it).
  A JSON map (virtual model -> ceiling) silently LOWERS a client's larger
  value on every upstream path — non-streaming, streaming, and the relay
  WIRE body (the relay's `max_tokens=` param is not the body that 400s) —
  and never raises a smaller one. Empty map = no cap, byte-identical render.
  G2 sets `Qwen3.8-27B: 196608` (192k leaves prompt headroom).

- **Load-aware head is now its own alias: `auto-demand-aware`** — the
  feature previously engaged on EVERY alias, silently changing what the
  existing `auto` meant for every client. Now: `auto` is the legacy pure
  profile-order cascade (byte-identical to pre-feature: no sticky read/write,
  no pool lookup, no counter tick) and `auto-demand-aware` is the SAME walk
  with the off-peak load pick + per-conversation stickiness engaged. Both are
  advertised in `/v1/models` under the identical condition, `auto` first and
  unchanged in shape; the new entry carries `pcai.demand_aware: true`.
  Opt-in per client, and rollback is a name switch with no redeploy.

- **Health gate on the load-aware ranking** — idle-because-BROKEN no longer
  ranks best. The head now ranks only candidates whose pool has an available
  endpoint (`Pool.healthy()`, the same predicate `_routing_available` and
  `_next_fallback_candidate` use), demotes unhealthy ones behind the healthy
  (never dropping them — the budget walk may still legitimately use them),
  drops+re-picks a sticky head that goes unhealthy, and leaves the candidate
  list untouched when NOTHING is healthy. Live shape it fixes: Qwen idle at
  0.00% GPU util while 400-ing — every new conversation headed to it.
  Metric vocabulary gains `unhealthy` for the exclusion.

## 2.0.0 — 2026-10-04

- **Console: pricing table stops printing 8-decimal ledger artifacts ("can we
  not do 6+ float decimals for cost :D")** — `model_costs` columns are
  `NUMERIC(12,8)` and asyncpg crosses them over as Decimal strings, so the
  Usage tab's pricing table rendered raw wire values: `0.30000000`,
  `1.20000000`, and Postgres zero as scientific `0E-8` (the unpriced-embedder
  row). The three price cells now go through a `fmtPrice` helper (beside
  `fmtUSD`/`fmtInt`, same Decimal-string gotcha documented): numbers render
  trimmed — `0.3`, `1.2`, `0.006`, `0.05`, `0` — and a hypothetical
  sub-nano price falls back to 8dp trim instead of scientific notation.
  Display-only; stored precision, the `0.000001` editor step, and the
  Decimal-settle math are untouched.
- **Console: per-model fallback chain editor (Models tab → `fallbacks`)** —
  the admin-curated failover chains (core.model_fallbacks, `PUT
  /admin/models/{name}/fallbacks`) were API-only; the console now opens a
  dialog per model: checkbox list of the other registered models (rank order
  = DOM order), a free-text escape hatch for names outside the snapshot, the
  current chain echoed as `a → b` walk-order text, and the same replace-all
  PUT the API enforces (server-side validation: registration, self-fallback
  refusal, dedupe, `PCAI_LLM_MODEL_FALLBACK_MAX` cap). Also fixes a latent
  styling bug the dialog exposed: `button.primary` (the edit-key dialog's
  save button, since the key-UX wave) had no CSS and rendered as a default
  gray browser button — it now matches `button.btn`.
- **Console polish: the Models/MCP registration forms stop clipping off the
  window (the 2026-10-02 "unprofessional" report)** — the endpoint-pool form
  sized its five inputs in fixed px inside a plain flex row and packed the
  field docs into one dense paragraph, so the card overflowed the viewport and
  the help text ran past the right edge mid-word. The endpoint row is now a
  bordered CSS-grid card (URL gets the room; API key / Secret / Priority /
  Weight / remove-button keep their own lanes; `minmax()` columns shrink
  safely and wrap to two columns under 760px), the remove button carries a
  real title, added rows render identically to the seeded one (same
  placeholder, same grid), and the dense prose became a structured
  `.form-hint` list (one bullet per concept, dashed-rule separated). The MCP
  registration form gets the same hint treatment and loses its fixed widths;
  `.card { overflow-x: auto }` backstops the remaining legacy fixed-px forms
  so no card can push the page wider than the window again.
- **Relay cycle breaks: per-cycle Think panels, per-call tool cards, no more
  stale answer text (DSH 2026-10-02 report)** — on a relayed multi-cycle turn
  the entire agentic loop streamed into ONE assistant message with a single
  `reasoning_content` accumulator, so DSH rendered one ever-growing Think
  panel at the top of the message (tool tombstones + every cycle's thinking
  welded together) while the already-final intermediate narration below it sat
  stale until the real answer arrived, and each executed tool call appeared
  only as a 200/300-char-capped text tombstone inside that thinking stream.
  Three coordinated changes, all gated behind the existing Wave R1 opt-ins
  (`X-PCAI-Relay-Deltas: 1` + `X-PCAI-Stream-Events`; clients without them
  get byte-for-byte today's stream):
  - **Gateway** (`toolrelay`): the `[tool] …` reasoning tombstones are
    suppressed when the client renders stamped inert deltas — a rendering
    client already receives the call as a native card plus the
    `tool_call`/`tool_error` event payload (full args, ≤4000-char preview),
    and the duplicated tombstone text was exactly what glued the tool section
    into the following cycle's thinking block. New `_reasoning_trace()` helper
    returns `b""` when `render_deltas` is on; the four tombstone call sites
    route through it. Clients without the deltas keep the tombstone (it is
    their only view of the call).
  - **pi-ai provider** (`relay-visibility-r2` dist edits): on a `pcai.thinking`
    event whose `iteration` increases, the open thinking/text blocks are
    finished mid-stream and their accumulators cleared — the next cycle's
    reasoning/content opens FRESH blocks at its true stream position, giving
    DSH its natural Think → text → tool → new Think rhythm inside one message.
    Relay tool telemetry now also finalizes the display-only call block at its
    stream position; a finalize-once guard keeps the end-of-stream
    `finishBlock` loop from duplicating the card.
  - **Harness adapter** (`relay-visibility-r2` patch): one synthetic reasoning
    tombstone PER relay call — opened and closed at the call's stream position,
    carrying the full streamed arguments (≤2000 chars) and the gateway's result
    preview (≤4000 chars) instead of r2's single ever-growing 200/300-capped
    block. Suppression semantics unchanged: relay calls NEVER reach the
    harness as tool-call blocks (the agent loop executes every tool-call block
    in the assembled message; a relay call has no client-side result).
  - Tests: gateway `tests/test_toolrelay_r1.py` still green (5/5); harness
    `packages/llm/llm-pi-ai/tests/stream-relay.spec.ts` rewritten for r3
    (12 tests, green) plus the package's offline suites (130 green). The pi-ai
    patch file regenerates from true-pristine and applies clean (`--fuzz=0`,
    byte-identical output); `apply-lib-edits.mjs`/`apply-dist-edits.mjs`
    reproduce the deployed dist/lib byte-for-byte.
- **Console: the key MCP-grants dialog is now a per-collection checkbox tree
  (the keys ▸ MCP view)** — the old dialog loaded ONE server's tools at a
  time behind a dropdown, while the save endpoint
  (`PUT /admin/keys/{id}/mcp-grants`) is REPLACE-ALL across every server:
  collecting only the displayed server's checkboxes meant saving after
  editing one collection silently wiped the key's grants on every other
  collection (a real footgun for multi-collection keys — the 2026-10-01
  jeff-admin applygate-off edit exposed it; that one went through the API
  with a jq filter instead). The dialog now reuses the Profiles-tab
  components (`fetchGrantCatalogs` + `renderGrantTree`): one bordered card
  per enabled server — the OUTER NEST is the source collection — with a
  `[✓] server (all tools)` select-all (indeterminate mid-state, also applied
  on initial render), per-tool checkboxes, live `n/m tools` counters, a
  **`✕ disable all`** button that unticks the whole collection in one step
  (both header controls operate on the entire collection at once, each in a
  single press), and collapsible per-server tool lists, all inside one scroll
  pane. The tree renders the UNION of live catalogs and collections the key
  already holds grants on: a collection whose `list_tools` failed (upstream
  down / timeout) or that was disabled in the registry after grants were
  stamped still lists its held tools (flagged "not offered live") with a
  working disable-all — turning a collection off for a key never depends on
  the upstream answering, and held pairs are preserved on save unless
  explicitly unticked. The pill row under the tree mirrors the live pair set.
  Disable one collection for one key = press that card's `✕ disable all`,
  Save. Close-without-save restores the loaded pill set (no PUT ever happens
  off Save).
- **Tool relay: server-executed tool calls become visible to rendering clients
  (Wave R1)** — closes the "invisible tool call" class of reports (a DSH turn
  showed only `[tool] mm-rag__search_dataset → ok (2450ms)` inside the model's
  reasoning, with no call, no output, and inconsistent cards-vs-tombstones
  across reruns). Three coordinated changes, all backward-compatible:
  - **Deterministic twin shadowing** (routes_proxy): a failed relay-catalog
    fetch used to `continue`, silently shrinking the offered toolset for one
    request — a shadowed client MCP twin then un-shadowed (handback → client
    card) on that request and re-shadowed on the next, flipping whole
    conversations between execution modes run to run. Failed first fetches are
    now negative-cached for the catalog TTL, so the offer is stable within the
    window and refreshes retry normally.
  - **Enriched reasoning tombstones** (toolrelay): the `[tool] <server>__<tool>`
    reasoning trace now carries the (collapsed, ≤200-char) call arguments and a
    whitespace-collapsed, ≤300-char result preview (`↳` line) for every
    in-cluster execution — success, error, and ACL-denial alike. The
    `[tool] <name> →` prefix tests pattern-match is preserved; the telemetry
    `pcai` tool_call/tool_error events gained a `id` field (call id) so
    rendering clients can join deltas to previews.
  - **Stamped inert render deltas** (opt-in, default OFF): new settings
    `tool_relay_render_deltas` (false) and `tool_relay_render_index_base`
    (1000). When enabled AND the client sends `X-PCAI-Relay-Deltas: 1`, the
    relay re-emits each in-cluster tool call as a native OpenAI tool_call
    delta stamped `pcai.relay: true` — display contract: clients that
    understand the stamp render it as a completed card and never execute it;
    the delta index space starts at the base so a stamp-blind client can never
    merge rendered calls with handback deltas. Distinct from
    `relay_stream_wire_tools` (which stays OFF — the 2026-09-21 double-
    execution lesson): these deltas are gated per-request on the header, so an
    unknowing client never receives them. The DSH-side consumer lives in the
    deepseek-harness repo (patched pi-ai provider + adapter; kit:
    relay-visibility-r2/, applies via apply-dsh.sh).
  - Tests: `tests/test_toolrelay_r1.py` (5 new: default-off byte-identity,
    stamped emission, handback exclusion, tombstone args+preview, denial id);
    full suite green (842 passed).
- **Admin console Usage tab: chargeback totals group with commas + page-wide
  ↻ refresh at the top**: the Totals row rendered bare digit strings
  (4427047307) while Billed tokens grouped — SUM(bigint) yields Postgres
  `numeric`, asyncpg decodes that as `Decimal`, and the JSON layer
  stringifies it, so the browser's `String.toLocaleString()` was a silent
  no-op. The `/admin/usage/summary` queries now cast the token sums
  `::bigint` (real JSON numbers on the wire, exact far past any plausible
  token count), and every integer cell on the tab (requests, cache hits,
  token columns in all three rollup tables + the ledger rows) formats
  through a new `fmtInt` helper that coerces with `+v` first — comma
  grouping is wire-shape-independent from here on. The Usage tab's ↻
  refresh button moved to the TOP of the tab (beside the Totals heading,
  above everything it reloads) and now re-runs the exact loader set tab
  activation does — pricing editor included, so one click refreshes the
  whole page instead of just the ledger it used to hover over. Backend
  wire-contract test pins the `::bigint` casts
  (`test_usage_summary_wire_contract_json_numbers`); the formatter is
  behavior-tested under node (`test_console_usage_integer_formatting_node`).
- **Admin console: page refresh keeps the operator's tab + Usage refresh
  button**: the markup hardcodes Keys as the active tab, so every browser
  reload (F5) stranded the admin back on Keys — refreshing the Usage ledger
  took tab-click + re-filter. Tab switching now runs through ONE shared
  `activateTab()` (nav clicks and boot restore, so a restored tab lazy-loads
  exactly like a click), the last tab is remembered in the SAME iframe-safe
  `sessionStorage` store as the admin key (fresh sessions still open on
  Keys; invalid/renamed values repair to Keys), and restore runs inside the
  auto-connect path after the key input is populated (restored-tab loaders
  fire real fetches). The Usage tab gains a `↻ refresh` button (parity with
  Traces/Audit/Off-peak) and its ledger user-filter also persists across
  reloads (pendingUser seed honored by the first fetch, which races ahead of
  connect()'s keys load). Client-only — no API/schema changes. Test:
  `test_console_tab_restore_and_usage_refresh`.
- **Uvicorn connection knobs (12-factor) + framework-overhead bench harness
  (perf wave 2)**: two workstreams, one conclusion.
  (1) `PCAI_LLM_KEEP_ALIVE_TIMEOUT_S` (default 75) — uvicorn's
  `timeout_keep_alive`; the 5s default makes pooled consumers (agents,
  OpenAI SDKs) re-TLS-handshake constantly at scale, 75s matches common
  LB/proxy idle windows. `PCAI_LLM_LIMIT_CONCURRENCY` (default 0 = UNSET,
  uvicorn unbounded) — a hard cap on connections+tasks that sheds load with
  503, the same fail-fast discipline as DB-pool exhaustion; the key is
  OMITTED at 0 because uvicorn treats None as unlimited and an explicit 0
  as "shed everything". Wired config.py → main.py → chart env →
  values.yaml → DEPLOYMENT.md table; 4 new tests (env parsing + a
  uvicorn.run recorder asserting keep-alive always passes and the cap is
  key-absent at 0). ADDITIVE: default render unchanged.
  (2) `scripts/bench_overhead.py` — in-process ASGI benchmark isolating
  pure per-request framework overhead across four stacks (raw ASGI / bare
  Starlette / plain FastAPI / the real create_app() on /health), same
  workload, fresh-scope discipline (headers list copied too), warmup
  absorbing lazy middleware builds, no lifespan (no DB). Measured on the
  dev box (stable across runs): raw-asgi p50 ≈ 0.5µs, starlette-bare ≈ 8µs,
  fastapi ≈ 30µs, gateway ≈ 100µs (p99 ≈ 127µs) — i.e. the gateway's own
  stack (DurationHeaderMiddleware + MCP mount + route table on top of
  FastAPI) costs ~100µs CPU per request. Gateway mode (real uvicorn +
  keep-alive sockets) measured ≈ 1.3ms p50 at loopback — transport costs
  ~1.2ms, the framework ~0.1ms, and upstream GPU TTFT hundreds of ms:
  the evidence that gateway-side micro-optimization is finished and the
  remaining levers are routing intelligence (per-endpoint TTFT-weighted
  pool selection, ROADMAP §4's shape) and ops tuning. Concurrency
  correctness note: workers interleave via asyncio.sleep(0) OUTSIDE the
  timed bracket (awaiting a never-suspending coroutine does not yield —
  N workers would run serially); a first draft had this bug, the shipped
  harness verifies interleaving by construction.

- **HorizontalPodAutoscaler (ADDITIVE, off by default) + g2 example enabled**:
  `helm/templates/hpa.yaml` renders an autoscaling/v2 HPA on the Deployment
  when `autoscaling.enabled` (default false — default render byte-identical,
  same convention as ServiceMonitor/PrometheusRule/ingress). CPU-utilization
  target (default 70% of the REQUEST — the container carries `250m`), min 2 /
  max 6, deliberately asymmetric behavior: scale-UP at most doubles per
  minute (a fresh pod needs DB-pool warm-up + first registry refresh before
  it is useful), scale-DOWN ≤25%/minute behind a 300s stabilization window
  (no thrash on bursty load). Interplay fixed in `deployment.yaml`:
  `spec.replicas` is OMITTED when autoscaling is on (a present replicas
  field would pin the scale and fight the HPA every reconcile).
  `helm/values-examples/values.g2.yaml` enables it for the SE G2 site
  (prerequisites VERIFIED against the live release, `pcai-llm` namespace:
  metrics-server serves `metrics.k8s.io` pod metrics on this unit, CPU
  request present, HPA CRD available) with `maxReplicas: 4` — the
  connection math: every replica carries its own pool, so worst-case
  Postgres demand is maxReplicas × dbPoolMax (4 × 25 = 100) = the embedded
  Postgres image default exactly. Supporting knob:
  `database.embedded.maxConnections` renders `postgres -c
  max_connections=N` on the PG StatefulSet (unset keeps the image default
  100 and the default render byte-identical; the live release raises it to
  200 — headroom for PG's own sessions + future maxReplicas growth;
  CHANGING it restarts the StatefulSet, a brief /ready fail-closed 503
  window, no data loss). DEPLOYMENT.md § Sizing documents the full
  escalation order (dbPoolMax → limits → replicaCount → autoscaling) and
  the pool math. minReplicas: 2 additionally buys rolling-upgrade
  availability — at 1 replica every re-roll drops capacity to zero
  mid-upgrade.

- **Pure-ASGI duration middleware + uvloop/httptools (perf wave, gateway
  overhead reduction)**: two hot-path changes, both contract-preserving.
  (1) The `X-PCAI-Duration-Ms` stamp moved off `@app.middleware("http")` —
  Starlette's `BaseHTTPMiddleware` wraps EVERY request (SSE streams and the
  /mcp mount included) in a task + memory-stream layer with known streaming
  and cancellation edge cases — into `DurationHeaderMiddleware`, a ~15-line
  pure-ASGI wrapper registered FIRST (outermost) that adds nothing per
  request but the header on `http.response.start` and passes
  lifespan/websocket scopes through untouched. Header contract unchanged
  (same header, same server-time semantics, still stamped before the body
  streams); the existing `/health` test now rides three new tests (outermost
  pure-ASGI registration pinned, stamped-before-stream-body on a raw ASGI
  streaming app, non-HTTP scope pass-through). (2) `uvloop>=0.22` +
  `httptools>=0.8` join the dependencies: uvicorn's `loop="auto"` /
  `http="auto"` pick them up with zero code change (verified:
  HttpToolsProtocol + uvloop under Config.load), giving libuv's event loop
  and the httptools parser on the proxy path — a CPU-per-request/p99-under-
  burst play, NOT a TTFT play (upstream GPU inference dominates latency by
  3+ orders of magnitude). cp314 manylinux wheels verified; no compiler in
  the image path. docker/requirements.lock refreshed (uvloop==0.22.1,
  httptools==0.8.0, no other drift — diffed against pip freeze).

- **X-PCAI-Continue result-only protocol fixed — it 400'd on EVERY handback
  (2026-09-25 live report)**: the handback flush persisted the relay's FULL
  final message list as the awaiting-client `pending` tail, but the
  continuation merge computes `stored + pending + results` and shape-checks
  that against `stored` — the duplicated `[system, user]` prefix made the
  merged tail begin with a system message, so `detect_continuation` always
  failed ("results are not a handback continuation…"). The flush now reads
  the stored canonical row, slices the tail BEYOND it (the assistant
  tool_calls message + in-loop-executed results), and persists that — and
  skips loudly (never guesses the boundary) when the stored row is missing
  or is no longer a prefix of the final list (a racing request moved the
  store). Wiring tests lock the full round-trip (flush tail shape, merge
  fidelity at the upstream wire, counter resume) plus the fail-loud
  contracts (unknown thread, no awaiting state, non-results tail 400
  BEFORE any upstream call).

- **Relay iteration budget is PER-TURN (2026-09-25 live report)**: wave C's
  cross-request loop accounting made `tool_relay_max_iterations` (16)
  bound the WHOLE CONVERSATION — the counter resumed across every
  handback-continuation request and never reset, so a long tool-heavy
  discussion exhausted the budget mid-discussion ("max tool iterations
  (16) reached" firing repeatedly; a new question inherits a spent
  budget). The counter now resumes ONLY while requests keep answering
  handbacks (the continuation shape `_reconcile_relay_messages` already
  detects); any fresh user message — reset/new/trimmed_incoming mode, or
  an extend whose tail is not purely the handback's results — starts the
  guard at 0. The cap is back to bounding ONE turn's relay loop, which is
  where the runaway protection actually lives (wall clock, identical-call
  loop detection, and the per-call ledger gates still bound every
  request). Wiring tests lock both sides: a new turn resets AND a
  continuation resumes.

- **1.4.1 field fix (§3a live-grants resolver)**: the shipped v1.4.0 resolver
  aggregated an anonymous `record[]` (`array_agg((server, tool))`) — asyncpg
  has NO codec for the record type, so the query raised at the
  type-description phase for EVERY key, EVERY request; the ACL gate and
  relay catalog inherit the failure → every tool call errored and the
  harness drove retry loops (observed live post-deploy). Deny pairs now
  ride chr(31)-delimited TEXT elements (native text[] codec), the lazy
  import is corrected (mcpf has no enroll_memory — it lives in core), and
  the live layer is wrapped FAIL-OPEN: any resolver fault logs and
  degrades to the key's own stamped grants instead of taking tool calls
  down. Regression test pins the asyncpg-safe SQL shape + the fail-open
  behavior.

- **Relay wire hygiene — tool results no longer leak into the visible answer
  (2026-09-24 live report)**: two emission defects fixed. (1) On a MIXED
  handback batch, the executed MCP results' "[tool result] … {json}"
  summaries were re-emitted as `delta.content` chunks — OpenAI-spec
  clients (DSH) render those VERBATIM into the main chat, so a 347k-char
  memory-search result blob landed in the visible answer. The chat console
  never parsed them; the full results already reach the model via the
  role=tool rows, the console via the tool_call pcai events, the audit via
  the traces — the wire echo is gone (only the gated iteration event
  remains). (2) The guard-halt injection ("Tool use halted: …") was a
  role=user message — a NEW USER BUBBLE in every chat client and a user
  turn the canonical store records that the user never wrote; both halt
  sites now inject role=tool (same self-correction signal, honest shape).
- **§7 Wave C: cross-request loop accounting + the result-only continuation
  protocol** (the last open §7 arc): the relay's iteration guard budget now
  RESUMES across a conversation's requests — each handback terminal
  persists the loop's iteration count (new `canonical_conversations.
  iterations` column) and the next request's guard starts from there, so
  cycling handback → result → handback can no longer reset the cap per
  request. Plus the protocol itself: a client that read the handback
  event's new `thread` ref answers with `X-PCAI-Continue: <thread>` +
  messages = ONLY the new role=tool results — the gateway stitches the
  stored canonical list + the awaiting-client tail (new `pending`
  column, written at the handback terminal; the canonical messages column
  is deliberately untouched so full-history clients keep byte-stable
  extend/APC semantics) + the client's results, verifies the handback
  shape, and relays. No more full-transcript re-send (the measured 214k
  input-token turn). Fail-loud 400/503 on any mismatch; the
  X-PCAI-Conversation: raw escape and canonical_conversations=false keep
  today's behavior; the flag-off path writes no canonical SQL at all.
- **§3a LIVE profile MCP grants (the explicit trust-model decision)**: a
  profile may now declare `live_grants: true` — its preset mcp_grants
  then evaluate AT CALL TIME for every key of the profile (per-key
  mcp_tool_acls rows win as exceptions; a key-level allowed=FALSE row
  removes the pair from the profile set), so tightening a sensitive
  server re-scopes RUNNING keys on their next call with zero console
  clicks. Off (default) = stamps-at-create, byte-for-byte today.
  Console: Profiles form toggle; the grant read path gains one indexed
  query that short-circuits for stamps-only profiles.
- **stream_pcai_events DEFAULT FLIP (consumer inventory closed)**: new
  keys are spec-clean by default (FALSE) at every minting surface —
  unknown OpenAI-compatible clients (opencode, clearwing class) never see
  the non-spec {"pcai": …} lines unless an operator opts in. The
  inventory's two event-PARSING consumers opt in explicitly: the console's
  create form posts true, and enrollment (the DSH key path) passes True.
  Rotation keeps copying the old key's stored value verbatim; existing
  keys are unchanged (ALTER DEFAULT touches only future inserts).
- **Keys alphabetized by name**: `list_keys` reads `ORDER BY k.name`
  (was newest-first; same-name ties stay newest-first — a rotation reissues
  under the SAME name), so the console's keys table and the key filter
  dropdown scan in name order. The keys table now leads **Name / User** and
  moves the `key_prefix` column third (was Key first) — the name is the
  identifying field at a glance.
- **Transparent ledger partitioning path** (perf-structural wave): the
  usage ledger is created unpartitioned (zero behavior change — budgets,
  ledger truth, and every query are byte-identical today). At scale it
  converts to MONTHLY RANGE partitions via a run-once operator script
  (`scripts/partition_ledger.py --apply`, never startup DDL — an online
  conversion locks/rewrites the table, unacceptable per-boot): PK widens
  to (id, ts), monthly partitions + DEFAULT catch-all, single
  ACCESS EXCLUSIVE transaction with row-count parity post-check and an
  optional `--keep-legacy` belt-and-braces mode. Verified END-TO-END
  against a live Postgres (seed → apply → budget-gate query shape →
  settle-shaped INSERT → far-future row → DEFAULT catch → cross-partition
  aggregate → plan pruning), which caught and fixed four real bugs
  (nested BEGIN, legacy index-name collision, missing id-sequence default
  on the partitioned parent, asyncpg's bytes relkind false-negative).
  The budget gate's windowed SUMs PRUNE (day/week/month windows touch 1-2
  partitions instead of one growing heap — the gate gets FASTER with age);
  verified `Subplans Removed: 6` on a 1-month window query. A startup
  checker warns once the unpartitioned table passes 50M estimated rows.
- **Retention policies** (ROADMAP §5 shipped): `agent_traces` and
  `conversations` (messages follow via ON DELETE CASCADE) gain operator
  TTL prunes — `PCAI_LLM_RETENTION_TRACE_DAYS` /
  `PCAI_LLM_RETENTION_CONVERSATION_DAYS`, **both default 0 = disabled**
  (nothing is deleted until the operator opts in, the roadmap's own
  contract), piggybacking the registry-refresh housekeeping hook
  (error-swallowed). The usage LEDGER is never pruned regardless — it is
  the audit/budget artifact (pinned by test).
- **Caller-aware `GET /v1/models`** (ROADMAP §6, documented intent now
  shipped): every registered entry carries `pcai.type` (the pool's
  endpoint model_type — chat|embedding|reranker|voice) and
  `pcai.primary: true` on the FIRST cascade-ordered model the calling key
  can actually reach. The chat console has rendered both fields since the
  meta-chip wave — this lights them up for every OpenAI-compatible
  consumer with zero UI change. Unprofiled keys: types ride, no primary.
- **Upstream CA bundle knob**: `PCAI_LLM_UPSTREAM_CA_BUNDLE` (chart
  `settings.upstreamCaBundle`, default empty = system trust store) — the
  AgentBuilder lesson applied: when a site's PCAI ingress presents a
  private CA, "verify against the SITE CA" is now the easy path. Applied
  to ALL four upstream clients (model router, MCP federation, admin
  probe, enrollment memory provisioning). Verification stays
  UNCONDITIONAL — there is deliberately no verify=False knob.

- **Per-key `stream_pcai_events` + `X-PCAI-Stream-Events` header**
  (RFC-PER-KEY-STREAM-EVENTS, F. Caliva 2026-09-23): the relay's in-stream
  `{"pcai": …}` SSE telemetry events are not valid OpenAI chunks (no
  `choices`/`error`) — strict validating clients (opencode
  @ai-sdk/openai-compatible, clearwing openai-py ≥ 2.45) abort the stream
  on the first one. New per-key flag (default **TRUE** — deploy is a no-op
  for every existing key; console/DSH keep today's bytes) plus a
  per-request `X-PCAI-Stream-Events: 0|1` override (same three-state shape
  as `X-PCAI-Execute-Tools` over `relay_default`). A key flipped OFF gets
  a byte-clean spec-compliant stream: chunks, `reasoning_content`, the
  standard `include_usage` chunk, the `{"error": …}` envelope, `[DONE]`,
  and keepalive comments — everything a compliant client can parse; the
  telemetry it couldn't parse is suppressed via a single `_pcai()` gate
  over ALL 20 emission sites (purity pinned by a dedicated test).
  Console: create/edit toggles + a `no-events` pill on flipped keys.
  Telemetry decoupled from client protocol: the
  `gateway_relay_iterations` metric now counts iterations in the relay
  generator's `finally` (was: wire-format parsing, which would have
  undercounted on OFF keys).
- **Admin mutation audit trail** (compliance wave): new append-only
  `admin_audit` table + `core/audit.py` single-writer (`audit_action`
  never fails the operation; `details_redact()` enforces the no-secret-
  material rule). All 27 mutating admin routes + all 6 enroll-surface
  routes instrumented (33 actions: key/model/budget/MCP/profile/guardrail/
  off-peak/enrollment create-patch-delete-revoke). New admin-gated
  `GET /admin/audit` (filters, paging, CSV export) and a console Audit
  tab. The usage ledger stays the data-plane artifact; this is the
  control-plane twin.
- **Custom Prometheus metrics** (observability wave): `/metrics` previously
  exported only process metrics. New `core/metrics.py` (single import
  point, no-op shims when prometheus_client is absent) exporting 10
  series: `gateway_requests_total{model,status,kind}` (status = ledger
  vocabulary verbatim; bumped INSIDE `settle()` so metric and ledger row
  can never disagree; NO per-key label — cardinality/tenant-leak, per-key
  questions live in the ledger), `gateway_request_latency_seconds`,
  `gateway_ttft_seconds`, `gateway_budget_rejections_total{tokens|usd}`,
  `gateway_rate_limited_total{rpm|tpm|concurrency}`,
  `gateway_breaker_open{endpoint}` + `gateway_breaker_trips_total`,
  `gateway_relay_iterations{model}`, `gateway_mcp_acl_denied_total{server}`,
  `gateway_budget_warning_total{80|95}`. New guarded
  `helm/templates/prometheusrule.yaml` (default ruleset: error ratio,
  breaker-open, budget-rejection spike; `rules:` replaces wholesale) —
  `metrics.prometheusRule.enabled` default false; hosted-trial example
  enables it.
- **Chart network isolation** (network wave; user decision: g2 OFF,
  hosted-trial ON): new guarded `networkpolicy.yaml` (default-deny ingress
  from the EzUA ingress gateway + same-namespace + kubelet probes;
  egress DNS/embedded-PG/in-cluster CIDRs) and `authorizationpolicy.yaml`
  (Istio ALLOW from `istio-system` + same namespace). Both default-off —
  default and g2 renders are byte-identical; the hosted-trial example
  enables both. The `PCAI_LLM_TRUST_PROXY_IDENTITY` coupling is documented
  at the values (the flag alone is NOT the control). Kubelet-probe
  caveats + `excludeInboundPorts` relief valve in values comments and
  DEPLOYMENT.md § Network isolation.

- **Enrollment-time per-user memory datasets** (review §2; DECISIONS
  "APPROVED w/ refinement — opt-in at redemption, not always-provision" —
  the last remaining build-plan item): `POST /v1/enroll` gains
  `memory_opt_in` (`bool | null`; null = the redeemer's profile preset
  `"memory": {"provision": …}`, else the deployment default
  `PCAI_LLM_ENROLL_MEMORY_DEFAULT`, false). When opted in, the gateway
  provisions a private RAG dataset `mem-<tenant>-<user>-<key6>` on the
  REGISTERED memory MCP server (`PCAI_LLM_ENROLL_MEMORY_SERVER`, default
  `mm-rag` — URL only ever from that admin-registered registry row, no
  free-form URL env; auth reuses the same server-level credential
  resolution every MCP call uses) and stamps `X-Memory-Dataset` /
  `X-Dataset-Password` onto the fresh key's per-server credential row
  (the existing write-only Fernet path — merged into THAT key's relay
  calls to THAT server only; rotation copies it like every creds row).
  The generated password rides the redemption response ONCE. Provisioning
  failure NEVER fails the redemption (key created first; the response's
  `memory` block reports `{provisioned, dataset?, password?, error?}`);
  a 409 on the dataset name gets a bounded suffix retry
  (`PCAI_LLM_ENROLL_MEMORY_NAME_RETRIES`, default 3) instead of a blind
  adopt; with no `PCAI_LLM_SECRETS_MASTER_KEY` nothing is even created.
  The gateway PROVISIONS and BINDS, never deletes (deletion stays
  RAG-side; the gateway's only delete is clearing its own creds row).
  Redeem-page checkbox on the chat UI; profile preset editable in the
  console's Profiles form (stored in `defaults_json`); chart knobs
  rendered (`settings.enrollMemory*`).
- **Relay-attribution companions** (`X-MCP-Caller-Subject` /
  `X-MCP-Caller-Class`): the SQLhandler policy slice reads subject identity
  from `X-MCP-Caller-Subject` (+ optional `-Class`), not the plain
  `X-MCP-Caller` the gateway stamped — relayed calls resolved to
  key-fingerprint identity downstream, so per-subject policies never
  applied to gateway traffic. `resolve_mcp_headers` now additionally
  stamps `X-MCP-Caller-Subject: <subject>` (bare, no `@gateway` suffix) +
  `X-MCP-Caller-Class: <subject_kind>` in the SAME gated (`settings.
  mcp_caller_attribution`), post-override-merge block — ONLY when a real
  subject resolved (bound key / lookup hit); an unbound (key-fp) key emits
  neither companion (a pseudonymous call must not advertise a subject), and
  stale pre-reservation tenant values for the new names are dropped at the
  merge like `X-MCP-Caller` itself. All three names are now reserved at the
  `PUT /admin/keys/{id}/mcp-creds` write path (400). `X-MCP-Caller` is
  unchanged (still suffixed `@gateway`, still stamped on every keyed call).
- **Client tool-server dispatch — chart wiring** (ROADMAP §7 wave B2
  enablement): `PCAI_LLM_CLIENT_TOOL_DISPATCH` /
  `PCAI_LLM_CLIENT_TOOL_DISPATCH_TIMEOUT_S` now render from
  `settings.clientToolDispatch` (default false) /
  `settings.clientToolDispatchTimeoutS` (default 120.0) in the chart —
  previously the env vars had no values lever at all. When the flag is on,
  keys may register their local tools (`POST /v1/dispatch/register`) and the
  relay merges `client__<tool>` into the model toolset per key (fail-safe:
  keys without a live offer see byte-for-byte today's handback behavior;
  routes 404 while the flag is off). Site enablement lives in
  `helm/local/values.g2.yaml` (G2 set true for the DSH tool-server plugin).
- **Router extras — per-model fallback chains** (review §4a): admin-curated
  failover chains per virtual model, independent of the profile ordering,
  closing the "pinned request ends answerless" gap. `model_fallbacks` table
  (additive/idempotent) + `GET/PUT /admin/models/{name}/fallbacks`
  (validation: registered models, no self-fallback, dedup, chain capped at
  `PCAI_LLM_MODEL_FALLBACK_MAX` default 2). The chain walks when the
  serving model cannot pick (`pool.pick()==None` — previously a hard 503)
  or fails with an upstream transport error / 5xx post `pool.report`
  (previously a bare relayed 5xx). EVERY hop re-gates at walk time
  (registered + key-allowed + healthy chat pool + fresh `check_budgets`
  headroom — an exhausted candidate settles its own `budget_exceeded` row
  and is skipped; a fallback is NEVER a budget bypass) and settles under
  its ACTUAL model (the ledger row names the model that really served —
  the same per-candidate rule the MCP failover applies). Plain streaming:
  failover only BEFORE the first byte (transport failure / 5xx error body
  — mid-stream death is exactly today's behavior); the relay's mid-loop
  budget failover is unchanged. `X-PCAI-Fallback` (existing header, now
  also on the non-relay paths) names the model failed over FROM.
- **Router extras — router metadata in responses** (review §4b): headers
  ALWAYS (no transparency cost): `X-PCAI-Served-Model` (the post-cascade/
  post-routing model that actually answered) and `X-PCAI-Endpoint` (the
  endpoint id), via the single `_relay_headers` choke point on every chat
  response (JSON, plain stream, relay stream). Body `"pcai": {served_model,
  endpoint, cost_usd?, cached_tokens?}` ONLY on `X-PCAI-Metadata: 1` AND
  non-streaming — the module is a declared transparent proxy; body mutation
  is opt-in. An upstream that already emits a `pcai` key is never collided.
- **Router extras — zero-completion insurance** (review §4c,
  `PCAI_LLM_ZERO_COMPLETION_RETRY`, default OFF): when a chat call answers
  2xx with EMPTY assistant text (string or content-parts shape),
  `completion_tokens==0` and `finish_reason=='stop'`, retry the identical
  call EXACTLY once. Both attempts settle under the SHARED request_id (the
  first was real GPU spend); the retry re-runs guardrails on its own
  answer. Applies to the non-streaming JSON path and the relay's final
  answer (the relay owns assembly, so the retry is a bounded internal
  re-roll before anything reaches the client); NEVER plain streaming —
  buffering breaks transparency.

- **Identity Phase B: token validation at the gateway** (the fleet identity
  architecture, review §1.1 rung 2 + DECISIONS "OAuth REVISION (final)").
  A JWT-shaped bearer on `/v1` + `/mcp` is validated against the configured
  Keycloak IdP (PyJWT — already in the lock file, no new dependency): JWKS
  signature check (TTL-cached, refresh-once on an unknown kid), issuer +
  audience pinned, sub/email/groups extracted. THE FALL-THROUGH RULE: an
  invalid/expired token is never a hard 401 when the same bearer also
  authenticates as a virtual key (this is what keeps the ~30-minute token
  TTL invisible to headless key holders); it IS a 401 when the token was
  the only credential. A valid token authorizes nothing by itself — the
  gateway never issues, refreshes, or stores tokens. Inert until
  `PCAI_LLM_TOKEN_ISSUER` + `PCAI_LLM_TOKEN_JWKS_URL` +
  `PCAI_LLM_TOKEN_AUDIENCE` are all set (flag-off byte-identity).
- **Token shadow-keys** (`PCAI_LLM_TOKEN_SHADOW_KEYS`, default off): a
  first-seen VALID token subject lazily provisions user + ledger key
  (`bound_via='token-shadow'`, idp='keycloak', scopes proxy+mcp, limits
  from config) so the usage ledger keeps its key_id anchor; lookup via
  UNIQUE (idp, subject) → newest non-revoked shadow key. Off = tokens
  validate but never provision (the anonymous-fp posture).
- **`POST /v1/keys/for-me`** (`PCAI_LLM_SSO_KEY_CREATE_ENABLED`, default
  off; requires `PCAI_LLM_TRUST_PROXY_IDENTITY`): a trusted browser
  identity mints a key bound to its OWN subject (`sso-create`) — no admin
  escalation, scopes fixed, grants stay admin-controlled. 403 when trust
  is off.
- **Admin gate second path** (`PCAI_LLM_ADMIN_GROUPS`, default empty):
  a trusted browser identity in one of the configured groups may call the
  admin API. Empty (the default) = today's bearer-only gate, byte-for-byte;
  a rejected bearer never falls through to the group path, and 503-on-
  empty-admin-config still wins.

- **Key rotation carries per-server MCP credential overrides** (the
  "re-enter my memory dataset + password after every bump" fix): rotation
  minted a new key_id and copied the federation grants (the 2026-09-18
  fix) — but NOT the `mcp_server_creds` rows, so every rotated/re-created
  key silently lost its upstream identity headers (the memory-MCP
  `X-Memory-Dataset` / `X-Dataset-Password` pattern) and the user had to
  re-enter them in the console. The release-iteration workflow (bump the
  image tag → rotate/recreate the key) hit this every single time; each
  user's credentials are per-key, so every user re-entered theirs. Rotation
  now copies the override rows in the same one-statement INSERT..SELECT as
  the grants (verbatim ciphertext — the Fernet master key decrypts it, not
  the key credential, so no re-encryption is needed), placed after
  create/before revoke under the same over-provisioning partial-failure
  contract. The response reports `creds_copied`; the console's rotate
  dialog names both carried-over counts. Enroll-created keys are unaffected
  (they are new identities by design — their profile presets stamp budgets
  + grants, not personal credentials).

- **Canonical conversations are NUL-poison-proof** (the "reconciliation
  failed … \u0000 cannot be converted to text" freeze, caught live on the G2
  gateway): a tool result carrying a literal NUL byte (binary magic, a
  raw-bytes echo) serializes to the `\u0000` JSON escape, which Postgres
  text/jsonb REJECTS — so `canonical.save` failed, the store never advanced,
  and EVERY subsequent turn of that thread re-failed while reconciliation
  silently degraded to raw mode (unbounded prompt growth, lost prefix-cache
  hits). `save` strips NULs from the PYTHON strings before `json.dumps` (the
  model-facing wire path is untouched); the store is unpoisonable regardless
  of what any tool returns. Method note: a serialized-TEXT replace or
  escape-shaped regex is the WRONG tool here — both corrupt legal payloads
  (the first fix's replace spliced a lone backslash from a literal
  `\u0000`-text substring onto the next character, producing the "Escape
  sequence `\ ` is invalid" rejection seen live post-deploy on content that
  had been perfectly legal; verified against PG 16 + asyncpg 0.31 that every
  non-NUL `json.dumps` output inserts into jsonb verbatim). Pre-dumps string
  sanitization is the only correct boundary.

- **Relay iteration cap raised 8 → 16** (`toolRelayMaxIterations`): the old
  cap counted MODEL rounds, not tool calls, and a serial research turn
  (search, then a fetch per page, then synthesize) burns ~1 round per call —
  an opencode research turn tripped `max tool iterations (8) reached`
  mid-research. The other guards are unchanged and still bound the true
  worst case: wall clock (clamped under the ingress timeout), identical-call
  loop detection, and the per-call budget/ledger gates. Docs updated
  (API.md also had a stale "wall clock 240 s"; the deployed value is 900).

- **Tool relay: harness-prefixed MCP tool names no longer produce
  `Error: unknown tool` storms** (the name-duality fix, observed live in an
  opencode session): a harness that registers the gateway's OWN /mcp
  endpoint under its connection prefix offers every tool under TWO
  spellings — `mcp__pcai-llm-gateway__mm-rag__search_memory` (the harness's)
  and `mm-rag__search_memory` (the relay's offer) — because
  `shadow_client_mcp`'s one-hop twin split matched nothing on the
  double-prefixed name. The model imitated the bare spelling from the
  relay's own injected `[tool result] …` summaries, and every harness-side
  execution of it failed. Three-part fix in `core.toolrelay`:
  (1) twin matching is SUFFIX-based over `__` tails, so the harness's
  double-prefixed tool is deduped from the offer and mixed-batch handbacks
  rewrite to it correctly; (2) a model call arriving under either spelling
  ALIASES to the granted in-cluster twin (unique suffix match against the
  granted catalog — never a guess; the grant gate re-checks the resolved
  pair), on both the streaming and loop relay paths, instead of parse-None
  or a bogus-server ACL denial; (3) unknown/denied gateway-shaped calls
  append the granted-tool list so the model self-corrects in one step.
- **Panel: Traces tab renders one stacked table per conversation** (the
  "14 cards for one thread" verbosity): the old per-request card + a
  collapsible `step table (N)` summary made a multi-request conversation
  read as N boxed cards with N repeated table headers. Requests in a
  thread now render as turn-header rows (double rule above, per-user
  shade) inside ONE table, their step rows stacked back-to-back under a
  single header; single-request threads drop the turn row entirely. Pure
  client-side re-render of the same `/admin/traces` payload — no API or
  DB change.
- **Usage-detail passthrough reaches the PLAIN chat paths** (the "cached
  tokens invisible" accounting gap): the relay settled
  `usage.prompt_tokens_details.cached_tokens` since 0.9.0
  (`toolrelay._cached_tokens`), but `_stream_chat` and `_proxy_json` —
  every request WITHOUT `X-PCAI-Execute-Tools` — still flattened the
  details away, so a deployment with a high vLLM prefix-cache hit rate
  ledgered `cached_tokens=0` on all its direct traffic. `_stream_chat`
  now ADDS `stream_options: {"include_usage": true}` to the upstream body
  (clients that sent their own keep theirs; an upstream that rejects
  stream_options is retried once without it — the same negotiation
  `stream_once` applies), `_StreamLedger` extracts the cached count, and
  `_proxy_json` reads the same detail from the non-streaming usage block;
  both settle it into the row. Absent/odd details stay 0 — no fabricated
  facts. Note: ledger rows written BEFORE this fix are immutable history —
  the numbers only become trustworthy from the first post-deploy request
  onward.
- **Panel: Cached column on the By-key chargeback table** (Usage tab): the
  backend's `/admin/usage/summary` by_key rollup has always returned
  `cached_tokens` — the UI simply never rendered it. One column added
  (header + `loadUsage` row builder), colspan 7 → 8; matches the Totals
  and By-model tables that already showed the cached split.
- **Panel: show/hide toggles on every password field** (admin key, MCP
  server key, model endpoint keys, MCP credential-override values): a
  client-side-only `armPasswordToggles` helper (armed at boot, dialog
  render, and both dynamic row builders) appends a show/hide button after
  each `input[type=password]` — typing 40-char secrets against masked dots
  was the pain. The write-only credential contract is untouched: no
  endpoint returns stored values; the toggle only unmasks the field being
  typed into.
- **Complexity-driven model routing** (pseudo-models `routing` /
  `routing__X`): a deterministic complexity score (est. prompt tokens +
  tool-definition bytes + turns + a capped max_tokens slice) picks the
  CHEAPEST model on the key's profile ladder that fits — never above the
  named ceiling (`routing` = the ordering's best model, `routing__X` = X,
  hard-ACL-checked), never below the profile's `routing_min_model` floor.
  Per-profile `routing_policy` gates it: `off` (default — the names keep
  today's alias behavior byte-for-byte) → `shadow` (serve as `off`, stamp
  the would-serve model on the ledger — the labeled data a learned router
  trains on) → `active` (serve the routed model through the normal
  pinned/budget machinery; admission failover treats it as PINNED so a 429
  walk never promotes above the ceiling). `X-PCAI-Route` + the ledger
  `routing_*` columns make every decision auditable; any router error
  fails safe to the ceiling, never to a worse answer.
- **Key rotation in one call** (`POST /admin/keys/{key_id}/rotate`): mints
  a new key with the SAME name and attributes copied verbatim from the old
  row, then revokes the old one (create-first-then-revoke — a partial
  failure leaves both keys live, never strands clients on 401s); the 201
  returns the plaintext exactly once. Fail closed: 404 unknown, 409
  already-revoked (refused before any write). Console: one shared
  show-once reveal at create + rotate with one-click copy, the keys list
  stays prefix-only, and the old client-side reissue flow (renamed copy,
  old key kept alive) is removed.
- **MCP flat per-tool surface + fleet priority**: `/mcp` tools/list now
  re-exposes the calling key's granted upstream tools as individual
  `{server}__{tool}` entries (upstream inputSchemas + annotations,
  ACL-filtered per request — zero-grant servers contribute nothing, not
  even their URLs) with the two gateway tools kept first as the compat
  surface; every flattened call funnels through the SAME gate chain (one
  choke point, no second enforcement path). Additive `mcp_servers.priority`
  (lower = preferred) orders listing output and the NEW flattened-call
  failover (transport failures retry the next eligible server, ≤2 retries;
  explicit `mcp_call` never fails over — a deliberate asymmetry); per-server
  listing cache (60 s TTL, invalidated on registry changes, stale-on-error).
  Kill switch: `PCAI_LLM_MCP_FLAT_TOOLS=0`.
- **Upstream inputSchemas were silently dropped**: `_fetch_tools` read
  `tool.inputSchema` while this MCP SDK generation exposes snake_case, so
  catalog listings shipped no schemas at all; now reads `input_schema`
  (camelCase as fallback) and captures annotations too.
- **Bounded relay retry-once**: a timed-out bounded model call (prefill
  queueing under agent fan-out is the usual trigger) retries ONCE per
  relay turn when the remaining wall-clock budget supports it (≥ 10 s) —
  the retry spends only REMAINING budget, so the ingress clean-close
  guarantee holds; a second timeout falls through to the unchanged clean
  close. Each attempt settles its own ledger row. Knob:
  `PCAI_LLM_TOOL_RELAY_CALL_RETRIES` (default 1; 0 = the old behavior).
- **Chat-console "tools · MCPs" checkbox fixed**: the checkbox was
  stretched by a `header input {width:260px}` descendant selector (looked
  detached from its label); input-width rules are scoped to text inputs,
  the checkbox is themed with `accent-color`, and labels are explicit.
  Behavior/persistence unchanged.
- **Conversation-grouped traces** (the "everything is 1 or 2 steps" fix):
  every relay step now carries a `thread_id` — a stable fingerprint of
  (key, first user message); harness loops re-send the accumulated history
  each step, so the first user message is the conversation's stable seed.
  One long multi-turn DSH session collapses into ONE grouped trace event
  (summary: model chain — a failover reads `GLM-5.3-Flash → Qwen3.8-27B`
  — request count, step count, handbacks, time span) with the per-request
  cards nested inside; unthreaded rows group per-request as before.
  `agent_traces.thread_id` + index (ALTER-IF-NOT-EXISTS, zero migration);
  the grouped read projects it with `MIN()` — one query, unchanged shape.
- **Mid-relay budget failover now covers PINNED requests** (the "GLM budget
  dies mid-turn → flow into Qwen" fix): the relay's fallback chain was built
  only for alias/auto requests — a pinned model exhausting its budget
  MID-STREAM halted the turn answerless ("tool use halted: budget exceeded
  mid-relay…"), even though admission itself promotes a pinned request whose
  budget is already exhausted to the ordering. The profile ordering now
  rides `Resolution.order` (fetched anyway — zero extra queries) and the
  relay chains the ordering AFTER the serving model
  (`_relay_fallback_tail`, filtered to registered ∧ allowed; fresh budget
  gates re-check each candidate). Admission semantics unchanged: pinned
  requests still never RATE-fail-over.
- **`auto` is a first-class model in `/v1/models`** when the key's profile
  has a model ordering: a synthetic entry (`pcai.type: "cascade"`,
  `pcai.order: [...]`) precedes the registered models — requests naming it
  resolve through the ordering (first candidate with budget headroom). The
  chat console's model dropdown picks it up with no special-casing and
  shows the admin's fallback order as the option tooltip; suppressed when
  no ordering exists or no ordered candidate is callable (registered ∧
  allowed), since auto would 404 at send time.

## 0.7.1 — 2026-09-18

- **Off-peak utilization panel + per-model pricing ratio** (the console):
  every attached evaluator (`settings.offpeakModelPromql` — e.g. GLM on
  scs04 GPUs 4-7, Qwen on scs05) now renders as a utilization card — live
  value, ACTIVE/normal/error state, and an SVG sparkline of the last ~2 h
  of successful samples with the enter/exit thresholds drawn as dashed
  lines — plus a **ratio editor**: `PUT /admin/offpeak/models/{model}/fraction`
  (new `offpeak_model_config` table, cached like `model_costs` — TTL refresh
  in the evaluator loop, instant invalidation on write, last-known ratios
  kept through a DB blip). Precedence while the model's governing evaluator
  is ACTIVE: panel override → profile fraction → gateway default; inactive
  always bills 1.0. The ledger keeps TRUE usage (fraction stamps per settle),
  so edits are forward-looking commercial terms only. The global GPU row
  gained the same sparkline; the 30s auto-refresh skips a repaint while an
  admin is mid-edit in a ratio input (caret + value survive).
- **At-a-glance budget strip on the chat homepage** (the usage dialog existed
  but was click-gated — users only found it after a 429 taught them it
  existed): the moment a key connects, the header shows the TIGHTEST budget
  burn-down (highest fill % leads: `model period  $1.234 / $10.00` + bar, or
  tokens) plus the current-minute request window, refreshed after every turn
  so the burn stays honest. Click-through opens the full usage dialog
  (all budgets, rate window, recent outcomes). Same `/v1/usage` endpoint —
  no new surface; best-effort (a failed refresh just hides the strip, never
  blocks the chat).
- **Near-transparent model failover**: the mid-relay failover's user-visible
  mention shrank to one compact line (`[relay] failing over to {model}`) —
  the verbose budget prose ("X budget exhausted mid-task (reason) — failing
  over…") is gone from the reading flow. The WHY was never lost: the
  `budget_exceeded` ledger row + the trace card still record which model ran
  out and the gate reason, and the response's `model` field reports what
  actually serves (so the harness's own model-changed note keeps working).
  Per-fallback lines compacted to `{model} unavailable — trying next`.
- **Tool-relay wall clock raised 240s → 600s + an ingress-timeout clamp** (the
  "model error: relay model call timed out" fix): harness-relay turns (big
  prefill, one generation emitting a large parallel tool-call batch)
  legitimately cross 4 minutes, so the old default killed real work instead
  of protecting it. Primary fix: `toolRelayWallClockS: 600` (config default
  and every chart values file). Guardrail: `RelayGuard` now clamps its
  deadline to `upstream_timeout_s − tool_relay_ingress_headroom_s` (new
  setting, default 30s) — a raised budget can never race the Istio
  virtualService 600s timeout, so a burned budget still closes the stream
  CLEANLY (guard event + error chunk + [DONE]) instead of dying to a bare
  504 the client can't parse.
- **HPE favicon on the chat UI and admin console**: both pages carry an
  inline SVG favicon (`<link rel="icon">` as a data URI — no new route, no
  new packaged assets, nothing for a path-prefixing ingress to break). The
  mark is the 2025 HPE lettermark (official stroke geometry: the H·P·E
  letterforms with the notched E) rendered white on the HPE-green `#01a982`
  tile — the console's existing accent — so it reads on light and dark tab
  strips alike.
- **Thinking no longer renders twice on tool-relay turns** (base chat): the
  relay streams every reasoning payload on BOTH channels — `pcai.thinking`
  events (rendered inside the per-iteration Step panels) and raw
  `reasoning_content` deltas (rendered in a standalone Thinking box) — so a
  relayed turn showed the same text twice. The chat now treats the deltas as
  redundant the moment relay thinking is seen for the turn; relay-off turns
  (tools unchecked, no grants, plain reasoning models) keep the standalone
  box. Server surface unchanged — external OpenAI-compatible clients still
  get `reasoning_content`.
- **Scroll lock released during generation** (base chat): the view was
  yanked to the bottom on every paint batch, making it impossible to scroll
  up mid-stream. Follow-the-stream is now pinned-bottom-only: scrolling up
  releases it, returning to the bottom re-engages it, and sending a message
  re-engages explicitly.
- **Admin console user filters actually contain the users**: `GET /admin/keys`
  projected `user_name` but not `user_id`, while the console derives the
  ledger/trace user dropdowns from exactly that join (`user_id + user_name`
  — the documented contract in `knownUsers()`), so the dropdowns sat at
  "all users" unless traces happened to be loaded. `list_keys` now returns
  `user_id` (additive; admin-gated projection, hashes still never leave the
  server), and the dropdowns fill from the key list on every boot.
- **Ghost prices are removable** (the "renamed model leaves its old price
  row forever" gap): new `DELETE /admin/costs/{model_name}` +
  `costs.delete_cost` (404 when not priced), a remove button on every row
  of the pricing table, and the route listed in `/admin/help`. The
  `{model_name:path}` converter carries slash-containing names
  ("Qwen/Qwen3.8-27B-FP8") — the same trap DELETE /models documents, where
  a plain path param 404'd every slash-named pool. Ledger history stays
  put: costs were computed AND STORED per row at request time, so removal
  only affects future requests (they ledger NULL = unpriced).

## 0.6.0 — 2026-09-17

Content guardrails, OpenAI-idiomatic MCP opt-in with approval passthrough,
client-handback tracing, and per-model off-peak evaluators.

- **Per-model off-peak evaluators reach the chart** (the "billing discount
  during peak" fix): `settings.offpeak_model_promql` — per-model PromQL +
  hysteresis, built for exactly the dilution failure — was UNREACHABLE
  through the chart. Now `settings.offpeakModelPromql` (JSON map of model
  name → scoped PromQL) renders to `PCAI_LLM_OFFPEAK_MODEL_PROMQL`
  (omitted when unset — default render byte-identical). Live case: GLM
  serving at ~53-90% on scs04 GPUs 4-7 while the 16-GPU fleet average sat
  at 19.6% — below the 20% enter threshold — so the discount flipped ON
  during peak. The console Off-peak card now renders the per-model
  evaluator states (`models`) with an explanatory empty-state, and
  values-examples/values.g2.yaml ships the validated scoped query
  (DCGM has no pod label — scope by Hostname + device).
- **Client-handback tracing** (the "every DSH request is 1 step" fix): when
  the relay's model turn calls tools the CLIENT offered — a harness running
  its own tool loop — the handback now writes agent-trace rows
  (`phase='tool'`, `server='client'`, `status='handed_back'`, `ms` NULL;
  loop-guard refusals trace as `denied`). Previously only in-cluster
  executions traced, so every harness-side turn degenerated to
  "1 steps · tools 0ms" and the waterfall hid what the agent asked to do.
  `totals` gains `handed_back`; the console card shows
  `N handed to client` and renders handback rows as informational (dim),
  not errors.
- **Content guardrails** (ported from the hpe-llm-gateway design,
  reimplemented on the ledger): named per-model pre_call/post_call policies
  — keyword blocklist (block|mask), regex PII masking (email/phone/
  Luhn-valid cards), length caps, external webhook moderation (fail-open,
  verdict visible). pre_call blocks refuse BEFORE the gates (no rate/budget
  consumption, no slot); post_call blocks refuse the answer with the REAL
  upstream spend ledgered (`status='guardrail_blocked'`); masks rewrite
  request/response content. Streaming buffers only when post_call guards
  are attached — pass replays byte-identical, masked resynthesizes the
  final chunk, blocked emits a terminal SSE error. Every verdict (pass
  included) lands in `usage_ledger.guardrail_events` JSONB; relay-path
  verdicts go on a 0-token `chat:guardrail` marker row. Admin CRUD +
  per-model attachment (`/admin/guardrails`, console Guardrails tab);
  webhook URLs pass the same SSRF gate as endpoints and MCP servers.
  Reference bugs fixed in the port: mask-every-occurrence, phone patterns
  not matching inside digit runs, Luhn-gated card detection, unambiguous
  webhook mask application.
- **MCP request-body opt-in + approval passthrough** (OpenAI-idiomatic):
  `tools:[{"type":"mcp","server"?…,"require_approval"?…}]` engages the
  in-cluster relay per request (default "never", narrowed to `server`),
  while `"always"` exposes the granted catalog (with upstream
  `inputSchema`s) as plain OpenAI function tools and returns the model's
  `tool_calls` UNTOUCHED for client-side/human-approved execution. mcp
  entries are stripped before the upstream call; an explicit
  `X-PCAI-Execute-Tools: 0` against a body execution request is a loud 400
  (never a silent ignore).
- **Relay catalog scope-mode fix**: the catalog fan-out iterated only
  EXPLICITLY granted servers, so a scope-mode mcp key without explicit ACL
  rows relayed with an EMPTY toolset — silently contradicting the
  documented scope semantics ("every policy-admitted tool of enabled
  servers"). Scope mode now sweeps all enabled (or requested) servers.
- **Streaming tool-event payloads**: relay `tool_call`/`tool_error` SSE
  events now carry the parsed `args` and a truncated `result` preview, so
  the chat console expands each tool step in place (no second fetch to see
  what a tool did). The model still receives the full result via the relayed
  messages — the preview is wire-only.
- **Per-key relay default** (`api_keys.relay_default`, console Keys ▸ edit):
  three-state resolution per request — the `X-PCAI-Execute-Tools` header
  always wins (`1` forces on, `0` opts out), an ABSENT header falls back to
  the key's default. Off-cluster consumers (sproket) relay in-cluster with
  zero client config while local harnesses keep their own tools — flipped
  live per key, no restart.
- **Key edit dialog** (`PATCH /admin/keys/{id}`): edit name, scopes,
  `allowed_models`, RPM/TPM, `max_concurrent`, expiry (explicit null clears)
  and the relay default IN PLACE — keys are read from Postgres per request,
  so edits are live immediately. No reissue, no client migration, no new
  plaintext; hash/prefix are never editable (rotate = reissue).
- **Per-profile off-peak fraction** (`profiles.offpeak_fraction`): the
  commercial knob the env default can't be — different tenants bill at
  different discounts during the same low-demand window. Read via the
  profile JOIN at authenticate time, console-editable, live on the next
  request; NULL = inherit the gateway default.
- **Off-peak parse hardening**: a tool result with `isError=true` and
  error-shaped text are rejected BEFORE number-parsing (the evaluator once
  parsed "400" out of "Prometheus returned HTTP 400" and billed on a status
  code); default PromQL corrected to
  `avg(avg_over_time(DCGM_FI_DEV_GPU_UTIL[5m]))`.
- **Console polish**: grant-tree restyle with quote-safe CSS selectors (a
  `'` in a server/tool name no longer throws querySelector and silently
  kills the tree); `Tokens (in + out)` trace-column label;
  [DEPLOYMENT.md](DEPLOYMENT.md) env-table refresh.

## 0.4.1 — 2026-09-16

Console polish on the 0.4.0 observability surfaces.

- **Endpoint status dots + test buttons**: the Models and MCP tabs render
  live health dots (healthy / cooling / disabled, from `GET /admin/endpoints`)
  and a `test` button per row — model pools probe
  (`POST /admin/models/{name}/probe`), MCP servers answer a real `list_tools`
  (`GET /admin/mcp-servers/{name}/tools`). A dead replica is discovered by
  the operator, not by end users.

## 0.4.0 — 2026-09-16

The observability + self-service wave, plus the usability-audit console
batch.

- **Agent traces**: one `agent_traces` row per relay step (phase `chat` per
  model iteration with wall-clock ms + observed usage; phase `tool` per tool
  call with server/tool/ms/status), grouped by `request_id` — the per-user
  "what did the agent DO and how long did each hop take" timeline behind
  `GET /admin/traces`. Writes are best-effort: a trace failure never fails a
  request the ledger already settled.
- **Saved conversations per key** (`/v1/conversations` CRUD): server-side
  transcripts behind the same bearer as the proxy; every query filters by
  `key_id`, so foreign ids are a plain 404 (no existence oracle). The client
  pushes the full transcript per turn (replace-all, one transaction); caps
  enforced app-side (≤200 messages, ≤32 KB each).
- **Self-service enrollment codes**: admin mints a code bound to
  tenant + profile (`POST /admin/enrollments`, plaintext shown once, hash
  stored); anyone holding it redeems at the PUBLIC `POST /v1/enroll` for a
  personal key with the profile's budgets/cascade/grants applied at creation
  in one transaction. Brute force is answered by 32-byte code entropy,
  a generic rejection message (no per-cause oracle) and a per-IP redeem
  throttle (10/h → 429).
- **Per-key MCP credential overrides** (`mcp_server_creds`): Fernet-
  encrypted header JSON per (key, server) — the memory-MCP pattern
  (`X-Memory-Dataset` / `X-Dataset-Password`) without per-user server
  registrations. Write-only via `/admin/keys/{id}/mcp-creds` (values never
  return); merged AFTER server-level auth, last-wins, on the /mcp and relay
  call paths.
- **Off-peak (demand-shaped) billing**: a background evaluator samples a
  configurable PromQL through the registered Prometheus MCP server and
  hysteresis-switches a low-demand state (enter below enter_pct, exit only
  above exit_pct). Ledger rows keep TRUE tokens/cost stamped with the
  `billing_fraction` in effect; budget gates consume the fraction-weighted
  sums. ANY evaluator failure bills full price (fail-safe). Snapshot at
  `GET /admin/offpeak`; console Off-peak tab.
- **Console UX batch** (usability audit): quote-safe `esc()` closes the
  admin-console XSS (a registered server's tool name could break out of a
  quoted attribute and steal the admin key); every mutating button is
  double-click guarded (a second click on "Create key" used to overwrite the
  shown-once plaintext); the budget editor posts the UNION of existing +
  new budgets (a single-row "add" no longer silently deletes the rest);
  the unreachable rotation flow is wired back onto the keys table; the
  remembered admin key actually reconnects (store mismatch); aria-live
  regions + labeled inputs; responsive layout; chat gets New chat, per-turn
  model refresh and human error messages instead of raw status codes.

## 0.3.1 — 2026-09-16

- **Crash-loop schema idempotency fix**: startup migrations no longer crash
  on any database state — the `model_costs` per-1k→per-1M column renames are
  guarded by an `information_schema` existence check (a bare `RENAME` on an
  already-migrated database raised `UndefinedColumnError` and pod-restart-
  looped), and the empty-allowlist MCP rows flip to `tool_policy='all'`
  idempotently.

## 0.3.0 — 2026-09-16

The security + performance audit program, delivered as one hardening wave.

- **Relay ledger settle** (the budget hole): every relay model call settles
  real usage (`stream_options: {"include_usage": true}`, estimate fallback)
  with a mid-loop budget re-gate — previously the relay loop's model calls
  bypassed token AND USD budgets entirely.
- **Slot leaks closed**: the concurrency cap no longer bricks a key — the
  relay "no MCP grants" 400 runs before the gate, every post-gate raise
  releases the in-flight slot, and client disconnects settle + release
  inside a shielded scope.
- **Admin console XSS fixed** (quote-safe `esc()`) and `GET /admin/help`
  admin-gated (it enumerated the surface — and the Secret recipe — to
  anyone on the public hostname).
- **Metadata-call timeouts**: MCP catalog fetches (federation, relay, admin)
  are bounded at 15 s — one hung MCP server no longer freezes a request for
  the full 600 s upstream timeout.
- **Relay policy gates**: the relay executor enforces the same per-server
  tool policy and RPM window as `/mcp` — the automated path is no longer a
  policy bypass.
- **Chunked-body cap**: request bodies are read through a bounded
  accumulator (a chunked body with no Content-Length used to buffer
  unbounded into memory), 413 at `maxBodyBytes`.
- **SSRF guard on admin-registered URLs**: loopback, link-local/metadata
  (169.254.169.254) and operator-extra CIDRs (`PCAI_LLM_URL_DENY_CIDRS`)
  are refused; RFC1918 + `*.svc.cluster.local` stay allowed (in-cluster
  upstreams ARE private here).
- **Key PATCH** (`PATCH /admin/keys/{id}`): edit limits/scopes/expiry in
  place instead of reissue-and-migrate for a one-field change.
- **Endpoint health surface**: `GET /admin/endpoints` joins the DB registry
  with the live in-memory breaker state (last error, cooldown remaining);
  `POST /admin/models/{name}/probe` is a 5 s upstream check; breaker state
  now SURVIVES registry refreshes (a console save during an outage no longer
  hands a dead endpoint a fresh strike budget).
- **Ledger explorer**: `GET /admin/usage` gains filters (key/model/status/
  since/until), an actor join (key/user/tenant names), GROUP BY rollups
  (key|model|tenant|day) and CSV export.
- **Pool env wiring + gate consolidation**: `PCAI_LLM_DB_POOL_MIN/MAX/
  ACQUIRE_TIMEOUT_S` replace the hardcoded 2/10 pool (bounded acquire fails
  fast with 503 `database busy` instead of queueing); the budget gate is two
  aggregate queries instead of an N+1 chain, and the cascade's already-
  computed gate is reused on the pinned path.
- **Rate-limit headers**: `X-RateLimit-Remaining-Requests/-Tokens` on
  admitted calls (SDK clients back off natively); an opportunistic
  `rate_windows` prune (the per-minute counter table grew forever).

## 0.2.0 — 2026-09-16

The first post-0.1.16 feature cut.

- **USD cost budgets** (`cost_budgets`): parallel shape to token budgets
  (`limit_usd`), enforced pre-call alongside them — whichever limit hits
  first stops the key. Cost spend is `SUM(cost_usd)` over the same windows.
- **Model pricing** (`model_costs`, `POST/GET /admin/costs`): per-model USD
  prices per 1M tokens (input/output/cached); every ledger row computes and
  stores `cost_usd` at request time — repricing never rewrites history.
- **Model CRUD** (`DELETE /admin/models/{name}`, replace-per-model pool
  semantics with pruning of endpoints not in the payload, `model_type`
  routing: a chat request must never hit an embedding endpoint).
- **Profiles as dynamic presets** (`profiles.defaults_json`): a profile
  carries preset budgets + MCP grants stamped onto every key created with
  it, and the console profile editor offers every saved profile as a
  "start from" template — presets are data, not code.
- **Budget-status completeness**: `budget_status` emits BOTH budget kinds
  (`kind: tokens|usd`), so the console and `/v1/usage` see what the gate
  enforces — and key rotation no longer silently drops USD budgets.

## 0.1.16 — 2026-09-16

The first *feature-complete* release label (re-cut over the original 0.1.16:
same tag, newer content — mutable-tag caveat, `pullPolicy: Always` covers it).

Everything through the cache/cost accounting work:

- **Gateway core**: OpenAI-compatible `/v1` proxy (chat streaming, embeddings)
  over endpoint pools (priority tiers, weighted split, `weight: 0` = standby,
  circuit breaker); virtual model names; profile-driven **budget cascade**
  (first model with headroom serves; pinned requests never cascade)
- **Virtual keys**: SHA-256-hashed, scoped, per-model allowlists, RPM/TPM,
  concurrency caps, expiry/revocation, re-issue (rotation) flow
- **Budgets**: day/week/month per key per model, ledger-derived (no
  check-then-act races); cache-hit rows excluded from spend
- **Usage ledger**: input/output/cached token split, per-request USD cost
  (per-model price table, computed at request time), cache-hit rows visible
  but free; `/admin/usage/summary` rollup
- **MCP federation**: default-deny per-tool ACLs, per-server tool policy
  (`all` / `allowlist` + checklist editor), fleet-key + per-server +
  panel-encrypted credential modes, live tool catalogs
- **Tool relay** (`X-PCAI-Execute-Tools`): the model's tool calls executed
  in-cluster; thinking + per-iteration events streamed to the chat UI;
  guards: max iterations, wall clock, loop detection
- **Console**: admin panel (keys / profiles / MCP / models / usage / costs),
  chat UI with thinking + tool dropdowns; in-page error strip
- **Ops**: embedded-Postgres mode (Secret-based auth), Kyverno vendor labels,
  values-only PCAI deployment, pullPolicy/rollout-on-upgrade knobs

## 0.1.15 — 2026-09-16

Console stabilization round (error strip, diagnostics, export fixes).

## 0.1.13 / 0.1.14 — 2026-09-16

Grant-tree redesign, profile-editor fixes, k8s-ops registration.

## 0.1.12 and earlier — 2026-09-15/16

First deployable releases: proxy + keys + budgets + MCP federation + admin
API + chat UI, through the audit hardening (5 found bugs fixed, live-Postgres
schema verification) and the streaming/tool-relay features.
