# REMEDIATION 2026-12-15 — AUDIT-2026-12-15 remediation wave

| | |
|---|---|
| **Date** | 2026-12-15 |
| **Audit** | [AUDIT-2026-12-15.md](AUDIT-2026-12-15.md) — 9 P1, ~55 P2, ~45 P3, ~44 feature notes |
| **Tree** | branch main, HEAD a38abbf; working tree dirty (user's uncommitted 4.7.4 work preserved; additive edits only, no commits) |
| **Method** | 4 zone-partitioned implementers (Deepseek-V4.1-Flash-1017 x2, Qwen4-35B-A3B, Inkling-2-Small) on disjoint file scopes → Lead integration + verification → 2 read-only cross-validators |
| **Baseline** | 5055 passed, 11 skipped in 48.20s |
| **Final** | 5265 passed, 11 skipped in 50.00s (Lead re-run after cross-validation follow-ups; see Verification) |
| **Lint** | ruff check: all checks passed on every touched Python file; ruff format: 18/20 touched files clean (toolrelay.py + playbook.py keep pre-existing user-uncommitted format hunks — not reformatted) |
| **Chart** | helm lint: 0 failed; helm template renders clean for default, hosted-trial, hosted-trial-sso-prometheus, g2 examples |

---

## P1 findings — all 9 FIXED

| # | Finding | Fix |
|---|---|---|
| P1-1 | /v1/responses relay had no per-call key-ACL check | '_relay_executor.execute' now checks '(server, tool) not in grants' before registry/approval/MCP, records 'denied' with the chat relay's refusal text + granted list (routes_proxy.py:2857). Every loop sharing the executor inherits it; chat's earlier check means no double row. |
| P1-2 | /v1/responses relay under-billed | '_responses_relay_turn' accumulates usage from EVERY call_model response; settles once on success (:7589, :7617); settles accumulated usage (incl. exc.response if not already counted) on RelayExhausted (:7632); settles completed iterations on mid-loop non-2xx/transport failure before re-raising (:7653). |
| P1-3 | /v1/responses relay bypassed post-call guardrails | guardrail_post passed into '_responses_relay_turn'; '_responses_post_guard(final, ...)' runs before settle/return (:7673); blocks settle real accumulated usage as guardrail_blocked with events; masks rewrite the answer + X-PCAI-Guardrail-Modified. |
| P1-4 | /v1/responses relay bypassed tool-pin defence | 'toolrelay.pin_catalog_with_verdicts(catalog, offered_grants)' before building offered tools (:7550); pin_verdicts passed unconditionally to '_relay_executor' (:7580); executor runs 'pin_dispatch_refusal' before registry/approval/MCP and records denied (:2870). Chat relay unchanged (pin_verdicts=None default). |
| P1-5 | /v1/responses dropped agent narrowing + system prompt | agent passed to '_responses_relay_turn'; narrow_grants/narrow_catalog applied before pinning/offer/executor (:7539); agent prompt merged into instructions after capture, before dispatch, for both relay and plain paths (:8790), client framing first. |
| P1-6 | Client/handback tool results re-entered model unscreened | New screening helpers (toolrelay.py:464-530); screen at input boundary (:2335-2336); relay-injected results not re-screened; block substitutes the withhold placeholder, annotate prepends provenance headers, warn logs+passes, off inert; clean text/list shape untouched. |
| P1-7 | Multi-block MCP results bypassed unwrapped injection scan | '_raw_tool_strings' + '_compressible_text' unwrap ALL text blocks and concatenate string values (toolrelay.py:266-331); '_prepare_tool_content' always passes the unwrapped body (:443). |
| P1-8 | strip_harness_context quadratic regex DoS | Replaced '_BLOCK_TAG_RE.sub' with a linear scanner (decision_routing.py:290-345, call :364); same semantics for normal inputs; timing regression test. |
| P1-9 | _admission_charges unbounded + O(N) scan per insert | TTL shortened to 1800s, hard cap 8192, O(1)-amortized insertion-order front eviction; cumulative-refund records still survive settle (budgets.py:1293, :1318). |

---

## P2 findings — fixed in this wave

### /v1/responses + proxy (routes_proxy.py, routes_dispatch.py)
- **RESP-6** canonical capture moved AFTER '_run_gates', skipped for relay, through shared '_capture_tasks' set + '_CAPTURE_TASKS_MAX=64' + done-callback discard (:8764).
- **RESP-7** guardrail block in '_forward_responses_json' settles real usage ('_responses_usage(payload)') instead of 0/0 (:7882, :7892).
- **RESP-8** cache-hit branch re-parses cached JSON and runs the current '_responses_post_guard' (blocks settle guardrail_blocked, masks replay masked bytes + header) (:8681).
- **RESP-9** relay turns with store:true persist final output items via responses_store.save before return (:7743).
- **RESP-10** responses pseudo-model routing now mirrors chat inputs: operator allowlist (routable_models), route_default_model promotion of auto, offered agents as extra_candidates/registered targets, budgets.model_capacity feeding '_routing_available', '_context_gated', chat-only profile-order filter, deferred sticky commit (:8234); ledger_stamp added to responses settles and X-PCAI-Route via '_responses_out_headers' (:7771).
- **RESP-11** new '_is_breaker_failure' (:1089): only transport/5xx/408/429/model-attributable 4xx feed pool.report; error rows still settle. Applied to responses JSON/stream/relay turns, chat '_proxy_json', chat '_stream_chat'. 404 /responses self-heal preserved.
- **RESP-13** /v1/dispatch/result bounded reader (routes_dispatch.py:86, cap MAX_RESULT_BYTES + 64 KiB): declared oversize 413 before reading, chunked read stops at cap, error shapes preserved; second full .encode() removed (:244).
- **BUD-10** concurrency refusal releases the admission TPM charge via new '_minute_window_start' + 'release_admission_charge' (budgets.py:192, :1439; call routes_proxy.py:1293); request counter still charged (anti-hammer axis).
- **BUD-2** '_budget_rows_exist' merged into ONE 'SELECT EXISTS(...) OR EXISTS(...)' fetchval (budgets.py:239), same $1/$2 placeholder semantics.

### Relay / injection / guardrails (toolrelay.py, guardrails.py, routes_mcp.py, decision_routing.py)
- **RELAY-4** after json.loads, non-dict tool-call arguments rejected with the role=tool ERROR shape (toolrelay.py:4359-4370); no AttributeError, no dispatch/approval/arg-policy; audited (:4416-4417).
- **RELAY-5** call-time SSRF re-check in '_webhook_verdict' (DNS resolution offloaded via to_thread; denied literals/DNS answers and resolver saturation => block/fail-closed; ordinary transport failure keeps fail-open) plus WEBHOOK_KEY_ENV_PREFIX = "PCAI_LLM_GUARDRAIL_KEY__" and webhook_key_env_allowed() gating api_key_env; follow_redirects=False (guardrails.py:860-877, :940-1004).
- **RELAY-6** retry block wrapped in shielded finally; timed-out zero-completion retry settles its estimate row; guard wrap-up call shielded (toolrelay.py:3507-3608, :4146-4162).
- **RELAY-7** loop-guarded client calls added to charge_calls so the relay budget fires (:3818, :3882, :4007).
- **RELAY-8** '_record_tool_refusal' helper (:3084-3124) emits settle + bounded metric + mcp_call_audit for unknown tool, invalid args, retrieve miss, ACL denial, pin refusal (denied, detail tool_pin); call sites :4348-4350, :4417, :4487, :4582, :4639.
- **MCP-2** /mcp validation refusals settle error + bounded metric + chained audit (detail="invalid_call") before raising ToolError (routes_mcp.py:1594-1619).

### Money / core
- **CORE-2** 'token_validation_configured()' requires issuer AND jwks_url AND audience; partial config leaves the rung inert; 'groups_from_validated_token' no longer re-checks the gate separately (identity.py:322-340, :593-599).
- **CORE-4** verifier now recomputes details_sha256. **Lead integration**: digest is a JSONB fixed point — details_canonical_json/details_digest use sorted-key, compact JSON with a 'v2:' prefix (chain_audit.py:82-115); writer uses the same helpers (audit.py); verifier flags details-mismatch for v2 rows and counts pre-v2 legacy rows as details_unverified instead of false tamper (chain_audit.py:620-650).
- **CORE-5** playbook handles anchored to renderer-owned TASK lines; memory-id charset gate; untrusted text defuses the literal '| id:' marker with a zero-width space (playbook.py:1060-1065, :1120-1135, :1140-1160, :1195-1215).
- **CORE-6** routing_config '_GEN' generation counter: '_config()' captures generation before fetch, publishes only if unchanged; 'invalidate()' bumps (routing_config.py:57-62, :350-353, :370-377, :388-400).
- **CORE-7** bare-routing ceiling derived from the expanded/allowlisted window; nothing ticked surviving => fail closed (model_routing.py:974-1000).
- **CORE-10** distill leases sized to row allowance + margin ('lease_seconds()', 'LEASE_UNBOUNDED_S=7200'), heartbeat renewal at TTL/2, turn-time re-claim per row, and mark_stale no longer deletes a row with a live lease (distill_schedule.py:85-113, :125-150, :660-712, :740-760, :805-820).
- **CORE-11** bold section headers (## **What we did**) normalized before prefix tests (distiller.py:141-170).
- **CORE-12** redactor tolerates backslash-escaped JSON KV pairs, adds scheme-agnostic Authorization rule and AWS SigV4 Credential/Signature parts (headers + presigned URLs) (trace_payloads.py:103-181). Cross-validation follow-up: KV value charset excludes backslash so redact() stays idempotent on escaped shapes (Lead fix + test).
- **CORE-14** '_section_headers' tracks triple-backtick / tilde fence state (distiller.py:106-135).
- **CORE-15** single '_append_block' enforces MAX_HISTORY_CHARS + updates total for both dict and str message shapes (distiller.py:290-320, :355-365, :400-410).
- **BUD-12** idx_conversations_updated added (schema.py:736-744).

### Helm / Docker (helm/, documentation/DEPLOYMENT.md)
- **HELM-6** values-guard render FAIL when excludeInboundPorts contains service.targetPort.
- **HELM-12** values-guard render FAIL when settings.server.port != service.targetPort.
- **HELM-5** new distinct NOTES warning 'IDENTITY HEADERS UNHEDGED' for trustProxyIdentity=true + policy disabled; principals-empty warning kept with corrected text.
- **HELM-7** NOTES warning when metrics.enabled & policy enabled & !allowMetricsScrape.
- **HELM-9** embedded mode: render FAIL when maxReplicas x dbPool.max exceeds embedded budget; external/unknown: loud 'POSTGRES CONNECTIONS AT RISK' NOTES warning. Behaviour change: embedded + autoscaling on chart defaults now fails render until maxConnections is raised (or autoscaling tuned); G2 4x25=100 vs 200 fits.
- **HELM-8** default terminationGracePeriodSeconds 120 -> 960 (matches VS 960s), comments + DEPLOYMENT.md updated.
- **HELM-14** NOTES warning when playbookScore.enabled & !playbookInject.requireMatch.
- **HELM-13** DEPLOYMENT.md Dockerfile base corrected to python3.14-trixie-slim@sha256:... + build-time >=3.14.10 floor.
- **chart features** extraEnv: [] escape hatch appended last; metrics.prometheusRule.labels: {} declared; PDB minAvailable hasKey (explicit 0 honored) + single-replica guard includes autoscaling.minReplicas.

### Admin / team-leader / enrollment (routes_admin.py, routes_team_leader.py, routes_enroll.py)
- **ADMIN-1** winning credential resolved once in 'require_admin', stashed on request.state.admin_actor; '_actor_source_of'/'_actor_subject_of' + top-up resolved_by consume it; X-API-Key envelope => admin-key + stable_actor_label(envelope); browser/proxy semantics unchanged.
- **ADMIN-2** webhook registration validates api_key_env against guardrails.webhook_key_env_allowed (tolerant fallback to PCAI_LLM_GUARDRAIL_KEY__ prefix check); 400 on bad names.
- **ADMIN-4** POST /admin/profiles validates agents BEFORE the profiles upsert (no partial write / stale cache on failure).
- **ADMIN-5** replace_team_budgets takes the enrollment row lock (SELECT ... FOR UPDATE) inside the transaction before '_check_envelope'.
- **ADMIN-8** model.upsert audit derives credential state from DB read-back: tri-state kept/set/cleared; panel_credential_set false on explicit clear; panel_credential_cleared added.
- **ADMIN-10** '_admin_key_hashes'/'_admin_group_set' memoized via lru_cache keyed on the raw settings value.
- **ADMIN-13** /admin/usage and /team_leader/usage apply '_bounded_window' (30-day default, 366-day cap, naive => 400) including group_by paths.
- **ADMIN-15** audit rows added for model.probe, model.detect, registry.refresh.
- **CORE-3** /admin/audit/chain severity roll-up is a rank dict; unknown anchor statuses rank most-severe and never 500.
- **CORE-9** delete_profile refuses (409, names count) when enrollments reference the profile — even with ?force=true; invalidates teams + routing policy cache on success.
- **ENR-1** '_create_enroll_user' uses INSERT ... ON CONFLICT (tenant_id, name) DO NOTHING RETURNING per attempt so the suffix retry works inside the redeem transaction (defensive old except retained for out-of-scope test fakes).
- **ENR-2** explicit-mode empty registered set + empty profile fallback => 409, rolls back, code not consumed; never mints allow-all.

### UI / docs
- **UI-1** paintUnitMismatches renders /admin/costs unit_mismatch beside the unpriced warning (both call sites).
- **UI-2** admin Usage tab gets the ledger CSV export (u-csv anchor + dataset.qs + fetch/blob handler; /admin/usage?...&format=csv).
- **UI-4** admin.html:2276 tooltip quotes escaped (&quot;).
- **UI-5** mgEdit/mgDelete pass group name via data-name + dataset (no inline JS arg).
- **UI-6 (partial)** the cited inline-onclick id sinks were deferred (server UUID/int ids only; convention-only); mgEdit/mgDelete fixed.
- **UI-9** loadUsage() calls on window/custom-range handlers now .catch(e => banner(...)).
- **UI-10** README.md and ROADMAP.md now state 4.7.4 (matching pyproject/Chart.yaml; Chart.yaml not touched — packaging user-owned).
- **UI-12** raw latency/token cells use fmtInt/esc(String(...)) (admin.html, team_leader.html).
- **UI-13** AUDIT_ACTIONS extended with team/tenant/defaults/propagate + mcp.invoke/agent.* + model.probe/model.detect/registry.refresh + model_group.create/update/delete (cross-validation follow-up).

---

## Deliberately deferred (report-only this wave)

- **P2s not implemented:** RESP-12 (TPM estimate ignores tools/image parts), RESP-14 (chat never-started stream finalizer), RESP-15 (responses SSE >1 MiB terminal event), RELAY-3 (unscreened preview/reasoning/effective-prompt copies), RELAY-9 (serial tool-call dispatch), RELAY-10 (repeated serialization), RELAY-11 (serial webhook guards), BUD-4 (team-envelope fail-open on DB fault — design call), BUD-5 (cross-replica price cache), BUD-6 (fresh MCP session per monitoring query), BUD-7 (relay canonical save no-op guard), BUD-8 (schema replay per boot), BUD-9 (serial sticky reads + group-pin write), ADMIN-3 (by-ref secret name binding), ADMIN-9 (key-list pagination), CORE-8 (dup RESP-10), CORE-13 (anchor post-anchor tail), ENR-3/4/5, HELM-1/2/3/4/10/11/15, UI-3/7/8/11/14.
- **P3s:** all report-only unless folded into a fix above.
- **Mirror follow-up (CORE-7):** routes_proxy.py:8689-8695 (/v1/models bare-listing ceiling) still has the old order[0] derivation; its empty-ceiling shape already fails closed, but the window derivation should be mirrored.
- **Approval args fingerprint:** approval.args_fingerprint still maps None and {} identically; relay now rejects non-object args before approval, but direct callers could still collide — add isinstance(args, dict) at approval/routes_mcp callers.
- **RESP-11 residual:** breaker classification untouched in '_proxy_audio_raw' and the decision-model caller.
- **RESP-10 residual:** direct-model responses still skip resolve_routed_model, so no reason=direct header on direct requests.
- **CORE-10 residual (cross-validation):** if a conversation SHRINKS while a lease is live, mark_stale is skipped and the holder stamps the pre-shrink msg_count (routes_distill.py:964) -> conversation can never re-enter the due set. Marking state (not DELETE) under a live lease would close it.
- **CORE-14 cosmetic:** fence close length not tracked (a 3-char close closes a 5-char open); over-permissive only for >=4-char opening fences.
- **CORE-15 cosmetic:** truncation marker (~22 chars) can marginally exceed cap when room is 0.
- **CORE-9 residual:** count-check + DELETE not atomic; a concurrently created enrollment could still reference the deleted profile.
- **ADMIN-5 residual:** admin-side budget writes that do not take the enrollment lock can still race the team envelope; the spend gate still enforces the cap at request time.
- **Missing regression tests (cross-validation):** HELM-6/HELM-12 render-fail paths and UI-1/UI-2/UI-9/UI-13 console changes have no pinning tests; UI-13 AST check only covers the server vocabulary.
- **Injection-screen coverage (cross-validation):** plain-chat role=tool messages and client-supplied Responses function_call_output items are still NOT screened (only relay-injected results, the relay handback input boundary, and Responses relay tool results are covered).
- **CORE-4 legacy digests:** pre-v2 bare-hex digests are counted details_unverified and treated clean; an attacker who can recompute the chain tail and rewrite unanchored rows could downgrade a v2 digest to bare hex to bypass the new check. Re-anchoring/retirement of legacy rows is a follow-up.
- **RELAY-5 DNS TOCTOU:** the call-time check resolves and validates the host, then the POST resolves it again (not IP-pinned); ordinary resolution failure still proceeds to the POST (documented fail-open) — narrower than pre-fix but not a full closure.
- **RESP-10 context gate:** the routing context gate's chat-shaped body omits instructions, function_call_output items and Responses image parts, so it can under-estimate (the real fit check still 400s instead of routing around).
- **RESP-11 residual:** breaker classification untouched in _proxy_audio_raw and the decision-model caller.
- **MCP-2 residual:** validation now runs before the rate gate, so each malformed call writes a ledger + chained audit row without consuming RPM (bounded but amplify-able); consider rate-gating or counting invalid calls.
- **CORE-7 test depth:** the allowlist narrowing is unit-tested (helper + resolver tests); no end-to-end route test exercises the degraded cascade path (cross-validator probe was manual).
- **CORE-2 residual:** no boot warning on partial token config (rung is inert/fail-safe, but an operator who forgets issuer silently loses token auth).
- **Legacy audit details:** pre-v2 rows are reported as details_unverified (not tamper); no backfill migration.
- **Formatter drift:** toolrelay.py, playbook.py carry pre-existing user-uncommitted format hunks; left untouched.

---

## Cross-validation

Two read-only cross-validators (Deepseek-V4.1-Flash-1017 on the security-critical fixes; Qwen4-35B-A3B on core/ops/UI/helm) independently re-ran the suite (matching the Lead's count), probed redaction/helm/routing/guard paths by execution, and audited every changed existing test. They verified all 9 P1 fixes and all P2 fixes as closing their cited findings; no fix was refuted; every existing-test update was judged legitimate (several strengthened).

**Follow-ups they found, actioned on the spot (all with tests):**
- CORE-4: asyncpg returns JSONB as a RAW STRING (no codec), so the verifier must parse before canonicalising — fixed in details_digest; string-shaped fake rows added to the audit tests.
- CORE-7: the resolver sentinel alone was not fail-closed at the route — both chat and responses cascade sites now narrow the degraded alias walk to the routing allowlist (intersected with the key ACL), fail closed (503) when empty, and treat all-stale allowlists as absent (helper + tests).
- P1-2: relay now bills the prompt ESTIMATE when the upstream omits usage; a usage-less post-guard block settles the estimate; post-guard runs in fail-open try/except so a guard fault cannot skip the settle; the no-grants/no-catalog 400 preflights BEFORE admission and reuses the catalog (no TPM charge, no concurrency slot, no ledger row).
- P1-7: single-text-block payloads with extra string fields (annotations/metadata) are now unwrapped-and-screened; the Responses relay screens MCP tool results through the same _screen_tool_text modes.
- P1-6: incoming content-part lists screen the RAW concatenation as well as the blank-line join, closing the split-label bypass.
- P1-8: harness tag scan bounded to a 256 KiB head (tail kept verbatim), removing the multi-MB event-loop stall.
- P1-9: evicted LIVE admission records move to a bounded zero-allowance tombstone table so their later settle refunds 0 (no legacy unclamped-refund hole); the legacy no-record contract for never-admitted requests is unchanged.
- BUD-10: release_admission_charge uses the charge actually recorded for the request (request_id) instead of recomputing prediction.
- P1-1/RELAY-8: executor refusal record bounds ledger endpoint and metric label (registry-bounded; unknown label for ungranted names), adds detail="tool_pin" / "unknown_server", and records the granted-pair-vanished-server refusal; toolrelay refusal settle endpoint also bounded.
- RESP-11: _is_model_attributable_4xx strips a JSON "model": "<name>" payload echo before attribution, so a shape-error echo cannot poison the breaker.
- CORE-12 idempotence on escaped JSON shapes (KV value charset excludes backslash + test); UI-13 model_group actions added.

**Residuals left for the next wave (see list below):** plain-chat role=tool and client-supplied Responses function_call_output items are still unscreened (only relay-injected results + relay input boundary are covered); CORE-4 legacy non-v2 digests can be downgraded by an attacker who can recompute the chain tail; RELAY-5 check/connect DNS TOCTOU (not IP-pinned); RESP-10 routing context gate under-counts instructions/function_call_output/images; RESP-11 audio/decision-model callers still report every non-2xx; MCP-2 invalid calls now write ledger/audit before the RPM gate (write amplification); no end-to-end route test for the CORE-7 cascade path.

---

## Verification evidence

- Baseline full suite: 5055 passed, 11 skipped in 48.20s.
- Final full suite: 5265 passed, 11 skipped in 50.00s (Lead run after cross-validation follow-ups; includes 42 ops + 50 core + 73 relay + 44 responses = 209 new tests plus updated existing tests).
- New regression test files (209 tests): tests/test_audit_2026_12_15_responses.py (44), tests/test_audit_2026_12_15_relay.py (73), tests/test_audit_2026_12_15_core.py (50), tests/test_audit_2026_12_15_ops.py (42).
- ruff check on all touched Python files: All checks passed. ruff format --check: 18/20 clean; the two exceptions are pre-existing user hunks (toolrelay.py, playbook.py).
- helm lint helm: 1 chart linted, 0 failed. helm template clean for default, hosted-trial, hosted-trial-sso-prometheus, g2 (read-only; helm/local not read).
- Deliberate existing-test updates: tests/test_budget_gate_cache.py, tests/test_budgets.py, tests/test_teams_core.py (BUD-2 merged probe fakes/expectations); tests/test_responses_slice_a.py (fake executor accepts pin_verdicts=None); tests/test_guardrails_core.py (env names moved to the PCAI_LLM_GUARDRAIL_KEY__ prefix; non-prefixed negative case added); tests/test_sticky_routing.py (CORE-7: ticked window entry serves, unticked head never); tests/test_chain_audit.py (v2 digest assertion); tests/test_admin_selfmint.py (parse JSON details instead of asserting spaced formatting); tests/test_admin_ui.py (CORE-9 fake enrollment count; UI-5 data-name assertions); tests/test_helm_sso_render.py (HELM-9 embedded fail contract; port fixtures).
