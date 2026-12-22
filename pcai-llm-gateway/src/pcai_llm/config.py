"""Runtime configuration.

12-factor: every knob is an env var (the Helm chart renders them from
values). Secrets are NEVER config values — the chart references
operator-created Secrets by name (the applygate lesson: an envsubst apply
once emptied a live key Secret).
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PCAI_LLM_", env_file=None)

    # --- server ---
    host: str = "0.0.0.0"
    port: int = 9200
    log_level: str = "INFO"
    # Uvicorn's timeout_keep_alive: idle keep-alive connections close after
    # this many seconds. The 5s default makes high-fanout consumers (agents,
    # OpenAI SDKs with connection pools) re-TLS-handshake constantly at
    # scale; 75s matches common LB/proxy idle timeouts.
    keep_alive_timeout_s: int = 75
    # Uvicorn limit_concurrency: hard cap on concurrent connections+tasks
    # before uvicorn sheds load with 503. Unbounded by default (uvicorn
    # default None), a burst grows task count (and memory) until the box
    # dies; a bounded cap fails FAST instead, matching the PoolUnavailable
    # 503 discipline. 0 = disabled (no cap).
    limit_concurrency: int = 0

    # --- database: TWO equivalent modes (exactly one must be complete) ---
    # (a) full URL (external-Postgres deployments, Secret by reference):
    database_url: str = ""
    # (b) discrete fields — lets the CHART inject the password via
    # secretKeyRef (a Secret cannot feed part of a URL string). Used by
    # embedded-Postgres mode; db.connect() fails loud unless exactly one
    # complete mode is present.
    db_host: str = ""
    db_port: int = 5432
    db_user: str = ""
    db_password: str = ""
    db_name: str = ""

    # --- database pool sizing (perf audit: hardcoded min=2/max=10 starved
    # the 14-27-round-trip hot path on a single worker) ---
    db_pool_min: int = 5
    db_pool_max: int = 25
    # Bounded wait for HOT-PATH connection acquisition (fetch/execute): a
    # request that cannot get a connection inside this window fails fast
    # with 503 instead of queueing forever behind a saturated pool.
    db_acquire_timeout_s: float = 2.0

    # --- proxy behavior ---
    # Timeout for a single upstream model call (chat/embeddings).
    upstream_timeout_s: float = 600.0
    # Upstream HTTP connection-pool ceiling for the ONE shared httpx client
    # (chat + embeddings + MCP relay all ride it). Without an explicit limit
    # httpx defaults to max_connections=100 / max_keepalive_connections=20 —
    # and every in-flight SSE stream holds a connection for its WHOLE
    # completion, so concurrent streams beyond the cap queue invisibly
    # (no upstream metric shows it; it surfaces only as gateway-side TTFT).
    # Size against the largest upstream max-running-requests you expect to
    # fan into, not "unlimited". 0 keeps the httpx defaults (pre-2.2.2
    # byte-identical behavior).
    upstream_pool_max_connections: int = 0
    # Keepalive pool 20 -> 64 (2026-12-20) so a 64-stream wave reuses warm
    # upstream connections instead of re-handshaking ~12 per pod; bounded by
    # upstream_pool_max_connections (100 by default). Pure perf.
    upstream_pool_max_keepalive: int = 64
    upstream_pool_keepalive_expiry_s: float = 75.0
    # Per-endpoint circuit breaker: after N consecutive failures an endpoint
    # cools down for this long before being retried.
    endpoint_failure_threshold: int = 5
    endpoint_cooldown_s: float = 60.0
    # --- active health probe (GOAL A) -------------------------------------
    # Availability today is PASSIVE only: Pool.healthy() is the breaker-not-
    # cooling, fed exclusively by traffic that happens to arrive — an idle-
    # but-broken model (upstream 400s every call) reads healthy forever and
    # keeps ranking as free/idle. core.health_probe GETs {base_url}/models on
    # every endpoint of every chat|embedding|reranker pool and reports probe_
    # ok into the pool: a probe_ok=False endpoint is EXCLUDED from
    # Pool.healthy(), while probe_ok None (never probed) stays HEALTHY —
    # fail-open, a cold pod must not be treated as broken.
    # DEFAULT OFF (2026-11-03 INCIDENT). Shipped on, and it took the fleet
    # down: the first sweep marked every endpoint probe-failed and every chat
    # request answered "503 no healthy upstream". Two causes are fixed (the
    # probe now sends the endpoint's OWN credentials, and Pool.healthy() has a
    # never-empty fail-open), but a signal that can empty a pool earns its
    # default by being observed working first. Flip to true per site after
    # checking GET /admin/endpoints shows the fleet probed OK.
    health_probe_enabled: bool = False
    # Probe cadence, seconds. 0 disables (inert no-op). WHY 30: the probe is
    # OFF the request path (N upstream GETs per 30 s, not per request), so a
    # broken endpoint drops out of rotation within one or two scrape cycles
    # at negligible upstream load — 30 s is ~2x a typical 15 s scrape
    # interval, which endpoint_cooldown_s (seconds) also assumes.
    health_probe_interval_s: float = 30.0
    # Per-endpoint probe timeout. 5 s: long enough for a cold but alive
    # upstream's /models to answer, short enough that a dead one is marked
    # within the interval instead of stalling the whole sweep.
    health_probe_timeout_s: float = 5.0
    # CONSECUTIVE failed sweeps before an endpoint is marked probe_ok=False.
    # 2, not 1: the same hysteresis the breaker gives real traffic. One blip
    # (a slow scrape, a 5xx during a rollout) must not drop an endpoint out of
    # rotation, and a single bad sweep is the cheapest possible false positive.
    health_probe_failures_to_trip: int = 2
    # CA bundle for the UPSTREAM httpx client (model endpoints + MCP servers).
    # Empty (default) = httpx's default trust store (system CAs). Set it to a
    # mounted CA-bundle path when a site's PCAI ingress presents a PRIVATE CA:
    # httpx then verifies against it like any other CA. The AgentBuilder
    # lesson: when verification is awkward, the easy wrong path is
    # verify=False (TLS verification off for remote endpoints — bearer
    # tokens exposed to MITM); make "verify against the SITE CA" the easy
    # RIGHT path instead. There is deliberately NO verify=False knob.
    upstream_ca_bundle: str = ""
    # --- remote (external) endpoints: explicit egress proxy ----------------
    # EXPLICIT egress proxy for upstream targets that are NOT in-cluster
    # (another PCAI box's serving route, a public model API). Empty (default)
    # = direct egress, byte-identical to the pre-2026-12 behavior. This is
    # NOT HTTP_PROXY: every upstream client is built with trust_env=False
    # (audit L-1), so ambient proxy env never applies — THIS is the supported
    # way to reach a remote endpoint from a pod whose only path out is a
    # proxy. user:pass@ in the URL is supported.
    upstream_external_proxy: str = ""
    # Comma-separated host suffixes and CIDRs that stay DIRECT when the
    # external proxy is set. Empty = the built-in list in core.egress
    # (cluster suffixes + loopback/link-local/RFC1918). Matching is on the
    # URL HOST, not the resolved address: a remote endpoint registered by
    # DNS name is proxied even if it resolves into a private range, and an
    # in-cluster endpoint registered by ClusterIP stays direct.
    upstream_external_no_proxy: str = ""
    # Max request body size for proxied calls (bytes).
    max_body_bytes: int = 32 * 1024 * 1024

    # --- key auth ---
    # Fail closed when the key ledger is unavailable: requests are refused,
    # never silently allowed.
    admin_api_keys: str = ""  # comma-separated; empty disables the admin API

    # Master key for Fernet-at-rest credentials (per-endpoint API keys stored
    # encrypted in Postgres via the admin panel). From a K8s Secret by ref.
    # Empty = credential storage disabled (by-ref Secret names still work).
    secrets_master_key: str = ""

    # --- TPM cache-exempt (rate_limit_exclude_cached_tokens) ---
    # The ADMISSION estimate (_estimate_tokens) charges the key's TPM minute
    # window for the FULL prompt (len//4) plus a completion expectation — it
    # has no knowledge of upstream prompt caching, so a high-cache-hit
    # deployment (a ~500k-token context re-sent every turn) 429'd instantly
    # despite the upstream serving most of those tokens from prefix cache.
    # At settle time the gateway now refunds the upstream-reported
    # prompt-cache hits (prompt_tokens_details.cached_tokens) from the key's
    # CURRENT minute window, clamped at 0 (a refund can never mint tokens
    # the window never recorded). Embedding cache_hit rows never ran a gate,
    # so they are excluded — refunding them would credit tokens that were
    # never charged.
    rate_limit_exclude_cached_tokens: bool = True

    # --- TPM admission cache prediction (rate_limit_predict_cached) ---
    # The refund above is POST-HOC: it cannot influence the admission
    # decision that already happened, and a long call settles in the window
    # AFTER the one it charged. Measured consequence on the live gateway: a
    # single 800k-token context charges ~808k at admission (8x a 100k TPM
    # budget) and is refused BEFORE the upstream ever reports that 780k of it
    # was prefix-cached. The refund then lands minutes late, in a rolled-over
    # window, and is discarded.
    #
    # This knob makes the admission charge use the key's OWN MEASURED cache
    # ratio (token-weighted cached/prompt over its recent ledger rows,
    # CACHED in-process) instead of the blind full estimate. A key with no
    # history is charged the FULL estimate, so a new key cannot exploit it;
    # and because the ratio is measured from what the upstream actually
    # reported, a caller cannot inflate it except by genuinely being
    # cache-served.
    #
    # Reconciliation (rate_limit_predict_reconcile) settles the difference
    # against the TRUE usage, so a caller who busts its own cache (a nonce in
    # the prompt) is charged the real billable tokens at settle - the debt
    # lands in the window and bounds the bypass to ONE cheap admission per
    # window rather than a sustained multiplier.
    rate_limit_predict_cached: bool = False
    # Settle the predicted-vs-actual difference (only meaningful with the
    # prediction on). When off, the charge is purely predictive and a
    # cache-busting caller keeps the discount - do not disable this without
    # a reason.
    rate_limit_predict_reconcile: bool = True
    # How many recent ledger rows the measured ratio looks at, and how long
    # the in-process cache holds it. Bounded so the admission path never
    # grows an unbounded query; idx_ledger_key_ts serves it.
    rate_limit_predict_rows: int = 50
    rate_limit_predict_ttl_s: int = 60

    # --- exact-match response cache (chat, non-streaming) ------------------
    # off    = no lookup, no store (byte-identical legacy path)
    # shadow = compute the key and RECORD would-be hits; nothing is served.
    #          This is how the duplicate rate is measured before any answer
    #          is ever replayed (gateway_response_cache_total{mode="shadow"}).
    # active = serve a stored answer on a hit, store on a miss.
    # Only DETERMINISTIC requests are eligible (temperature == 0, not
    # streamed, not relayed); see core.response_cache.eligible.
    response_cache_mode: str = "off"
    # How long a stored answer stays servable. Keep it short: a cached answer
    # is a stale answer by definition, and agent traffic re-sends the same
    # prefix with NEW content, which the request hash already distinguishes.
    response_cache_ttl_s: int = 3600
    # Do not store answers above this size (a 200k-token JSON blob is not
    # worth a row, and replaying it would distort latency expectations).
    response_cache_max_bytes: int = 256 * 1024

    # --- admin console read cache (Usage + Traces tabs) --------------------
    # The console's Usage and Traces tabs run full-ledger aggregates and
    # full-timeline trace reads; the heavy "main levels" (last 24 hours, last
    # 7 days, max = 366 days) are cached in Postgres and refreshed in the
    # background every N seconds. A manual refresh bypasses the cache, reads
    # live and updates the cached entry. 0 disables caching entirely (every
    # load is live, the pre-2026-12-16 behaviour).
    console_cache_refresh_s: int = 300

    # --- OpenTelemetry tracing (optional dependency) -----------------------
    # Off by default: the SDK is an optional import (like prometheus_client),
    # so a deployment with no collector pays nothing. OTLP/HTTP (4318) is the
    # default exporter - fewer moving parts than gRPC and it survives a
    # corporate proxy better. The span tree: ONE server span per HTTP request
    # from the ASGI middleware, plus a generation span per model call on the
    # proxy and tool-relay paths and a tool span per MCP call nested under the
    # model call that requested it. Inbound traceparent propagation does not
    # exist, so those child spans do not nest under the request span (audit
    # P3, 2026-11-10: the earlier wording here promised a tree that was never
    # built; the child spans landed with the Langfuse/OTLP work later that
    # day — propagation remains the follow-up, do not rely on it).
    otel_enabled: bool = False
    otel_endpoint: str = "http://otel-collector:4318"
    otel_service_name: str = "pcai-llm-gateway"
    otel_sample_ratio: float = 1.0
    # Extra headers on every OTLP export, in the OpenTelemetry convention: a
    # comma-separated list of Key=Value pairs (the same shape as
    # OTEL_EXPORTER_OTLP_HEADERS). Backends that authenticate the exporter need
    # this — Langfuse expects
    #   Authorization=Basic <base64 pk:sk>,x-langfuse-ingestion-version=4
    # Empty (the default) sends content-type only.
    otel_headers: str = ""

    # --- CSP frame-ancestors allow-list (admin/leader consoles) -----------
    # The consoles' CSP used to allow frame-ancestors 'self' https: — ANY
    # https origin could frame them, a clickjacking surface on destructive
    # admin actions (audit P3, 2026-11-10). Default empty = 'self' only.
    # Sites that genuinely embed the console in another origin's iframe list
    # those EXACT origins here, comma-separated (e.g.
    # "https://portal.example.com,https://ops.example.net"). Each entry is
    # validated (scheme://host[:port][/path] shape, no quotes/semicolons)
    # before it reaches the header; anything else is dropped.
    csp_frame_ancestors: str = ""

    # --- session affinity (provider + key pin) -----------------------------
    # A conversation may pin the ENDPOINT (not just the cascade head) so its
    # prefix keeps hitting the same server's KV cache. Routing STATE, never
    # policy: a pin that no longer qualifies is discarded on read.
    session_affinity_enabled: bool = False
    session_affinity_ttl_s: int = 3600

    # --- short-TTL in-process caches (pure perf, 2026-12-20) ----------------
    # Successful bearer-key authentication: saves the per-request api_keys JOIN
    # that runs BEFORE the handler (it is in client TTFT, not in
    # gateway_ttft_seconds). Revocation / expiry / scope changes converge within
    # this TTL; admin key writes invalidate the local cache. Expiry is re-checked
    # on every hit, so an expired key is never served past expires_at.
    # 0 = cache disabled (one SELECT per request, pre-2026-12-20 behavior).
    auth_cache_ttl_s: float = 2.0
    # A key's profile model_order (cascade.profile_order_for_key): removes one
    # SELECT per relay/alias request; plain pinned requests already skip it.
    # Admin profile/key writes invalidate locally; other pods converge within
    # the TTL. 0 = cache disabled.
    profile_order_cache_ttl_s: float = 30.0

    # --- model groups (load-balanced sets of equivalent models) ------------
    # A named group is a route target whose MEMBER is chosen by live load
    # (power-of-two over queue depth, then KV%), then the conversation is
    # pinned to that member (grp: scope) and to one of its endpoints (ep:
    # scope). Off = groups are inert: a group name is not registered, the
    # admin API still stores them, and routing is byte-identical.
    model_groups_enabled: bool = False
    # How often the background load snapshot refreshes from Prometheus.
    # NEVER queried on the request path: the pick reads the in-memory view.
    model_group_load_refresh_s: float = 5.0
    # A snapshot older than this is treated as "no data" -> weighted random
    # fallback (a Prometheus outage must never stop model selection).
    model_group_load_stale_s: float = 30.0

    # --- audio passthrough billing heuristics ------------------------------
    # TTS/ASR report no token usage, but a route that settles zero tokens is a
    # budget bypass. Bill an ESTIMATE instead: TTS by characters (4 chars ~
    # 1 token, the same heuristic the text path uses), ASR by audio duration
    # (~3 tokens/second ~ 180/minute, roughly 150 spoken words).
    audio_tts_chars_per_token: int = 4
    audio_asr_tokens_per_second: float = 3.0
    # The ASR byte proxy's divisor: BODY BYTES per SECOND of audio. The default
    # assumes RAW 16 kHz 16-bit mono PCM (~2 bytes x 16000 samples = 32 kB/s).
    # A COMPRESSED upload (mp3/opus/m4a ≈ 4-16 kB/s) is 2-8x SHORTER in bytes
    # for the same speech, so the byte proxy then UNDER-bills 2-8x — the client
    # should send a real duration instead (?duration= or X-PCAI-Duration, P10);
    # this knob exists for deployments whose fleet format differs from the
    # raw-PCM assumption.
    audio_asr_bytes_per_second: float = 32000.0

    # --- routing (decision-model) self-billing (P10) ------------------------
    # The decision model's own call is real GPU spend the gateway used to make
    # invisibly (no settle, no ledger row). Default ON: each decision call
    # settles a status='routing' row under the CALLING key with the upstream's
    # reported usage (token estimate, tagged 'token_estimate', when none).
    # 'routing' is deliberately NOT in budgets._COSTED_STATUSES: the row is
    # priced and visible for chargeback, but it does not consume the user's
    # token/completion budget — the relay's estimate was already charged for
    # the turn that asked for the routing decision.
    routing_charge_enabled: bool = True

    # --- period-budget cached exemption (budget_cached_exempt_fraction) ---
    # The SAME problem the TPM refund fixes, on the slower axis: period token
    # budgets summed FULL prompt_tokens, so a ~500k-token context re-sent
    # every turn burned its (mostly cache-served) prompt against the
    # day/week/month cap and hard-limited the conversation's length no
    # matter how large the budget. The ledger-derived token spend now
    # DISCOUNTS the upstream-reported cached tokens:
    #   billable = total_tokens - cached_tokens * exempt_fraction
    #   1.0 = fully exempt (cached tokens count 0) · 0.9 = 1/10 weight ·
    #   0.0 = legacy (full count). The ADMISSION estimate is discounted by
    #   the same factor (assume the request may be as cache-served as its
    #   history): the settle brings the ledger truth either way, so the
    #   residual budget overshoot is bounded by the CONCURRENT in-flight
    #   requests' undiscounted remainder — the same trade the post-paid USD
    #   gate already accepts. TRUE tokens stay on the ledger row for audit
    #   and the usage-summary rollups; only the budget CONSUMPTION changes.
    budget_cached_exempt_fraction: float = 0.9

    # --- unpriced-model cost fallback (cost_fallback_per_m) ---------------
    # A model with NO model_costs row ledgers cost NULL, and every USD
    # budget gate's SUM ignores NULL — so a tenant with only a USD budget
    # can burn unbounded GPU time on any newly registered model (audit
    # 2026-11-10 feature theme). This knob bills such models a FLAT fallback
    # rate (USD per 1M tokens, the industry convention) so the USD gate
    # cannot be silently inert; core.costs.compute() applies it only when no
    # priced row exists, and the boot-time WARNING (app lifespan ->
    # costs.warn_unpriced) names every model it covers. 0.0 = off — the
    # historical NULL/unpriced behaviour.
    cost_fallback_per_m: float = 0.0

    # --- per-model-TYPE default rates (cost_defaults_enabled) --------------
    # The other half of the same gap: cost_fallback_per_m is ONE flat rate for
    # every unpriced model, while a fleet mixes chat, embedding, reranker and
    # voice pools whose honest rates differ by an order of magnitude. With this
    # ON, a model with no model_costs row bills at its registry model_type's
    # default rate (core.costs.DEFAULT_RATES_BY_TYPE, overridable per type in
    # the console via model_cost_defaults), which prices the token tiers
    # separately instead of blending them.
    #
    # OFF by default ON PURPOSE: it is a BILLING behaviour change - models that
    # consumed no USD budget start consuming one, which can 429 a tenant after
    # an upgrade - so it is opt-in like every other behaviour-changing knob.
    # Off = the historical unpriced/fallback path, byte-identically. Resolution
    # order when on: exact model_costs row, then the type default, then
    # cost_fallback_per_m, then NULL.
    cost_defaults_enabled: bool = False

    # --- tool-use relay (server-side model<->MCP loop) ---
    # Client opts in with header X-PCAI-Execute-Tools. The loop runs
    # in-cluster; guards below are the AgentBuilder lessons ported.
    tool_relay_enabled: bool = True
    # --- tool surface (2026-10-28) -------------------------------------
    # How the granted MCP catalogue is offered to the model.
    #   "full"   -> every tool definition inline. Measured cost: 34,459
    #               prompt tokens for a 111-tool / 10-server catalogue
    #               (75,698 chars of description prose alone). That is a
    #               floor on every relayed request and it overflowed a 262k
    #               model window on a 236k conversation (upstream 400).
    #   "hybrid" -> ONE `pcai_tools` discovery tool inline; a server's real
    #               definitions are added only after the model asks to see
    #               them (promotion), so a turn pays discovery once and then
    #               has real tools for the iterations that need them.
    # Default "full": the surface is what the model can SEE, and a model that
    # cannot see a tool will not call it. Flip per site, after watching a
    # turn actually discover and use a server, not on faith.
    tool_relay_surface: str = "full"
    # --- promotion stickiness (2026-12-01) -------------------------------
    # In "hybrid" the model must call pcai_tools describe <server> before that
    # server's real tools are offered. That promotion used to live for ONE
    # HTTP request, i.e. one client step: the next step restarted at
    # meta-tools-only, while the model's own history still showed the server's
    # tools working. A model that skips the re-describe then has nothing to
    # call but the client's own tool (measured live: a harness turn emitted
    # no-op run_code calls for 7 steps, then wrapped a relay call inside the
    # program and got "tools.prometheus__prom_query is not a function").
    # Now the promoted set is remembered per (key, conversation) for this
    # many seconds, so discovery is paid once per conversation instead of
    # once per step. 3600 s (one hour, 2026-12-16) keeps long harness/DSH
    # sessions from re-paying discovery across a multi-step turn. 0.0 = the
    # old per-request behaviour, byte for byte. Grants are still re-checked on
    # every request (load_grants is uncached), so a remembered server that was
    # de-granted simply contributes no tools.
    tool_promote_ttl_s: float = 3600.0
    # --- frozen prompt prefix (2026-12-17) -------------------------------
    # INVARIANT: the gateway-authored prompt prefix for a relay conversation
    # is FROZEN on its first turn and reused byte-for-byte on every later
    # turn. The prefix is everything the gateway puts in front of the
    # conversation: the agent profile prompt, the recalled-playbook block
    # and the relay-surface hint (plus the offered gateway tool set, which
    # the chat template renders into the prompt). It is persisted per
    # (key, thread) in prefix_freezes; the first turn's render wins and a
    # frozen scope is never re-rendered. WHY: an upstream prefix cache
    # (SGLang/vLLM APC) matches from token 0, so ANY byte drift inside the
    # prefix re-prefills the whole 100k-400k-token conversation on every
    # turn. The 2026-12-15/17 cache collapse was one such drift (a random
    # nonce in the tool-result screen header, fixed in core.tool_injection);
    # the playbook block's evidence counters/order and the hint's offered
    # tool set are the OTHER per-turn mutators, and freezing removes them by
    # construction. Promotions discovered mid-conversation still dispatch
    # (the ACL gate reads grants, not the offer) and are remembered for the
    # NEXT conversation; they simply do not rewrite this conversation's
    # prompt. False restores the pre-change per-request rendering exactly.
    tool_prefix_freeze_enabled: bool = True
    # Frozen rows are refreshed on every hit; housekeeping reclaims rows idle
    # longer than this (7 days). 0 = never prune.
    tool_prefix_freeze_ttl_s: float = 604800.0
    # --- relay-surface hint (2026-12-02) ---------------------------------
    # In "hybrid" the harness prompt devotes hundreds of lines to teaching its
    # own `run_code` program entry (a generated SDK section) and says NOTHING
    # about the relayed <server>__<tool> definitions, which are merely present
    # in the request's tools array. Measured live 2026-12-02: a model that had
    # just called k8s-ops tools successfully for several steps emitted
    # `inspect(await tools.bash({description:'placeholder', command:'true'}))`
    # — a no-op program — instead of the relay call it had just reasoned about,
    # then recovered on the next step. The relay surface has no salience budget
    # of its own, so this appends ONE compact line naming what is directly
    # callable right now (recomputed per model call, so a mid-turn promotion is
    # reflected immediately). Purely additive prompt text; False restores the
    # pre-change prompt byte-for-byte.
    tool_relay_surface_hint: bool = True
    # 16 MODEL rounds (not tool calls — a round may batch several parallel
    # calls): a serial research turn (search, then a fetch per page, then
    # synthesize) burns ~1 round per call and exhausted 8 mid-research. The
    # real runaway protection is unchanged: wall clock, identical-call loop
    # detection, and the per-call budget/ledger gates.
    tool_relay_max_iterations: int = 16
    # 600s: the harness-relay turn shape (big prefill + one generation emitting
    # a large parallel tool-call batch) legitimately crosses 4 minutes; the old
    # 240s default killed real work ("model error: relay model call timed out"
    # surfaced to the client instead of an answer). Ceiling is enforced in
    # relay_stream: the guard clamps to the Istio ingress timeout MINUS
    # headroom, so a raised value can never race the VS 600s 504.
    tool_relay_wall_clock_s: float = 600.0
    # Headroom kept below the ingress timeout when clamping the wall clock:
    # the relay must always be able to close ITS stream cleanly (guard event +
    # error chunk + [DONE]) before Istio shoots the connection down with a
    # bare 504 the client can't parse.
    tool_relay_ingress_headroom_s: float = 30.0
    # TOTAL extra attempts per relay TURN (not per call) for a bounded model
    # call that expired on timeout. 0 = today's behavior byte-for-byte. The
    # retry budget comes OUT OF the remaining wall clock (never extends it),
    # so the ingress clean-close guarantee still holds. Only the TIMEOUT
    # failure class retries — a call that returned an answer (even an error
    # answer) is real work, never re-rolled; duplicate GPU spend on
    # generations that actually completed server-side is why this is bounded
    # to one.
    tool_relay_call_retries: int = 1

    # --- tool-result compression (X-PCAI-Compress-Tools, 2026-11-04) -----
    # Deterministic, model-free SELECTION over oversized tool results: keep
    # the signal (error records, boundary context, changed lines, relevant
    # matches), drop the redundancy, and store the original for on-demand
    # retrieval via the synthetic pcai__retrieve tool. NOT a summarizer —
    # generation belongs in a subagent, not the request path (design review:
    # "the gateway compresses structure; agents summarize meaning").
    #
    # Default OFF. The header is the per-request switch and outranks this
    # value; "shadow" computes and reports the saving without rewriting, so
    # a site can measure the ratio on real traffic before enabling.
    tool_compress_default: str = "off"
    # Below this size the marker costs more attention than the omission
    # saves. 4096 matches the relay's existing result-cap intuition.
    tool_compress_min_chars: int = 4096
    # Minimum FINAL saving (marker included) to justify a rewrite. A 5%
    # saving is not worth the retrieval risk or the model's attention.
    tool_compress_ratio_floor: float = 0.15
    # Retrieval window for stored originals; 0 disables reclamation.
    tool_compress_store_ttl_s: int = 86_400
    # Largest original worth retaining. A result above this passes through
    # uncompressed rather than pinning multi-MB text for the full TTL: the
    # feature's win is on the 10-500 KB payloads that dominate tool output,
    # and an unbounded store is a memory/disk liability, not a feature.
    tool_compress_max_store_chars: int = 1_000_000

    # --- tool-definition pinning (rug-pull defence, 2026-11-10) ----------
    # An MCP server may rewrite a tool's description or inputSchema AFTER the
    # operator approved the grant: the ACL still admits the NAME, so the model
    # is offered a definition nobody reviewed (and a rewritten description is
    # an instruction channel into its context). The gateway fingerprints every
    # definition it offers and remembers it; a later mismatch is a rug-pull
    # (core.tool_pin, observed in toolrelay.pin_catalog).
    #   "off"   -> inert.
    #   "warn"  -> log the old -> new digest and keep offering the tool.
    #   "block" -> drop the changed tool from the OFFERED surface AND refuse
    #              the call at dispatch. Both halves are needed: the offer alone
    #              is bypassable by history replay, where the model names a tool
    #              it saw in an earlier turn. The GRANT is untouched in either
    #              case: a definition change is not an ACL change.
    # Unknown values fall back to "warn" — a typo must neither silently
    # disable the defence nor block every tool.
    tool_pin_mode: str = "warn"
    # How long a recorded fingerprint stays trusted (seconds). 0 = never
    # expires (the default: an approval is an approval). > 0 re-records each
    # pin once it is that old, so a definition change older than the TTL is
    # re-approved silently — use it only where definitions are expected to
    # churn, and watch the WARNING line.
    tool_pin_ttl_s: float = 0.0

    # --- tool-result injection screening (2026-11-10) ---------------------
    # Guardrails cover user text pre-call and assistant text post-call; MCP
    # tool RESULTS were the one unguarded channel back into the model. The
    # gateway sees every result before it re-enters the conversation, so it
    # screens there (core.tool_injection): instruction-override phrases,
    # role/control-token spoofs, exfiltration shapes, encoded-payload smells.
    #   "off"      -> inert.
    #   "warn"     -> log the findings, pass the result through untouched.
    #   "annotate" -> prepend a one-line provenance header naming the server,
    #                 the tool and the finding count; the content is kept.
    #   "block"    -> replace the body with a short refusal naming the
    #                 server/tool and the reason. The tool call keeps a valid,
    #                 non-empty result either way.
    # Unknown values fall back to "warn".
    tool_injection_screen: str = "warn"

    # --- procedural memory: pre-task playbook injection (2026-11-23) -------
    # The distiller already writes outcome-labelled playbooks (core.playbook,
    # PROMPT_VERSION "dsh-2026-12-17") and mm-rag exposes recall_playbooks, but
    # nothing PUT one in front of a model before it started work: an agent had
    # to choose to call the tool. This is the missing read half of the loop —
    # retrieve top-k procedures for the task signature and prepend them to the
    # system preamble.
    #
    # Default OFF, because injection spends prompt tokens on EVERY request and a
    # stale procedure is worse than no procedure. Enable per site once the
    # playbook store actually holds entries for the traffic being served.
    playbook_inject_enabled: bool = False
    # Top-k procedures injected. 3 matches recall_playbooks' own default; more
    # than that turns the preamble into a procedures manual the model skims.
    playbook_inject_k: int = 3
    # Hard cap on the injected block. The playbook payload is bounded by
    # construction (steps/failure_modes are lists), but a pathological memory
    # must never be able to grow the preamble without limit.
    playbook_inject_max_chars: int = 2_000
    # Recall is a network hop (mm-rag). FAIL OPEN: past this budget the turn
    # proceeds without procedures — a slow memory store must never delay an
    # answer. 0 disables the timeout (not recommended).
    playbook_inject_timeout_ms: int = 800
    # Only inject procedures whose smoothed success rate clears this bar. 0.0 =
    # no filter (inject whatever ranks); the store's ranking already prefers
    # winners, this is the operator's floor.
    playbook_inject_min_success_rate: float = 0.0
    # The mm-rag MCP tool that serves recall. Kept a setting (not a constant) for
    # parity with the distiller's own memory tool names: a fleet that renames the
    # store-side tool must not need a code change to keep injection working.
    playbook_inject_recall_tool: str = "recall_playbooks"
    # A procedure older than this many days is NOT injected (0 = never expire).
    # Playbooks are the one memory kind the store PROTECTS from decay, so they are
    # also the record most likely to be stale: a procedure that worked in August may
    # describe a world that no longer exists, and injection makes it authoritative by
    # placing it in the system preamble. 90 days is a floor on trust, not a rotation
    # schedule. The block says [stale] rather than hiding the record, so an operator
    # can see what is being withheld and why.
    playbook_stale_after_days: int = 90

    # --- procedural memory: the EVIDENCE loop (2026-12-12) ----------------
    # Distillation WRITES outcome-labelled playbooks and the relay READS them
    # back into the preamble, but nothing ever wrote the counters:
    # record_playbook_outcome had zero call sites, every playbook stayed 0/0
    # (unproven), and ranking degenerated to newest-first. This block lets the
    # gateway SCORE the playbooks it actually injected, from the DETERMINISTIC
    # agent_eval verdict (never the model grading itself).
    #
    # Default OFF, and the tracked chart keeps it off: a tracked default must not
    # change what a deployment does. FAIL OPEN: any scoring fault is one log line
    # and the turn proceeds - a slow or broken memory store must never delay or
    # fail an answer. ROLLBACK: enabled false.
    playbook_score_enabled: bool = False
    # The mm-rag MCP tool that records one outcome. Kept a setting for the same
    # reason as playbook_inject_recall_tool: a fleet that renames the store-side
    # tool must not need a code change to keep the loop closed.
    playbook_score_tool: str = "record_playbook_outcome"
    # Per-write MCP budget. Turn completion is still on the response path, so a
    # hung memory server must be abandoned, not awaited; past this the score is
    # skipped (fail open). 0 = the binder default (30s), never unbounded.
    playbook_score_timeout_ms: int = 3_000
    # Cap on ids scored per turn. The rendered block can carry more (k=3 by
    # default, so this is belt-and-braces); 0 disables scoring entirely, which
    # is the documented rollback for a site that wants the call site inert.
    playbook_score_max_ids: int = 3
    # Require TOOL evidence before a clean turn counts as SUCCESS (2026-12-18):
    # agent_eval's clean verdict comes from the request's own trace rows, and in
    # DSH the request that ENDS a turn is often a final-answer-only call with
    # zero executed tool calls (client tools are handed_back and end earlier
    # requests). Scoring that clean as success inflated the counters (7 d live:
    # 2395 success / 226 fail). True = a clean verdict scores success only when
    # its detail JSON reports tool_calls >= 1; a tool-call-free clean turn is no
    # usable signal and is skipped. Fail verdicts are unchanged.
    # ROLLBACK: false restores the pre-2026-12-18 clean -> success rule exactly.
    playbook_score_require_tool_evidence: bool = True
    # In-PROCESS dedupe window (seconds), keyed by (thread id, memory id). The
    # store counter INCREMENTS, so a handback continuation replaying the same
    # prefix would double-score the same procedure; this suppresses the repeat.
    # APPROXIMATE ACROSS REPLICAS: N pods can score one id up to N times inside
    # the window. Deliberately biased toward over-suppression (a lost tick) over
    # inflation (a corrupted ranking signal). 0 disables dedupe - single-replica
    # only. ROLLBACK: raise it (less data loss) or 0 (no suppression).
    playbook_score_dedupe_ttl_s: int = 3_600
    # --- playbook evidence TAIL updates for frozen prefixes (2026-12-18) ---
    # The frozen relay prefix keeps the recalled block at its first-turn
    # evidence counters; re-rendering the block to show new counters would
    # invalidate the upstream prefix cache. Instead the evidence loop queues
    # each recorded outcome (playbook_evidence_updates, key+thread) and the
    # conversation's NEXT turn delivers them as a compact TAIL note - a
    # trailing user-role message AFTER the conversation, never in the prefix.
    # True = queue on recorded outcomes + claim/deliver on the next turn;
    # false = the pre-2026-12-18 snapshot-only behaviour (the block keeps its
    # first-turn counters and the store still updates for future recalls).
    playbook_tail_updates_enabled: bool = True
    # Refuse to inject a record the store did not match (2026-12-12; the store's
    # decision is authoritative since 2026-12-18). WHY: when nothing matches,
    # mm-rag recall_playbooks deliberately falls back to the WHOLE store - right
    # for an agent that asked, wrong for a preamble, and with scoring ON it is
    # worse than wrong: an unrelated procedure riding a clean turn would be
    # recorded as a FALSE SUCCESS. Since 2026-12-18 the store returns a
    # per-record "matched" flag (IDF-weighted content-token coverage + semantic
    # score) and the gateway trusts it; only when the store omits "matched" does
    # the gateway fall back to an APPROXIMATION of the store's lexical lane
    # (STOPWORDS; unweighted coverage >= 0.34 or >=2 shared content tokens - the
    # store has no >=2 clause and IDF-weights its coverage), which still refuses
    # stopword-only overlaps. Scoring therefore EXPECTS this ON; enabling score
    # without it manufactures evidence. Default false = byte-identical
    # pre-2026-12-12 behaviour. ROLLBACK: false. FAILURE: a useful but
    # off-signature procedure is no longer injected - injection goes quieter,
    # never wrong.
    playbook_inject_require_match: bool = False

    # --- agent trace payloads (2026-11-23) --------------------------------
    # agent_traces records WHAT the agent did and WHAT IT COST, never WHAT IT
    # SAW: no arguments, no results, no outcome. Without payloads there is no
    # replay, no judge, no red-team set and no training data — the quality layer
    # and the traces-to-training loop are both blocked on this table.
    #
    # Default 0.0 = OFF. These are the most sensitive rows the gateway would
    # store (tool arguments and results, i.e. whatever the fleet touched), so a
    # site opts in deliberately. Sampled per request: 1.0 captures everything,
    # 0.1 captures one request in ten.
    trace_payload_sampling: float = 0.0
    # Retention in days, enforced by the housekeeping sweep. 0 = keep until
    # manually pruned (NOT recommended — highest-sensitivity table in the
    # schema). 7 days matches effective_prompts' window.
    trace_payload_retention_days: int = 7
    # Per-payload character cap before storage. Truncation is recorded on the
    # row (original length) so a judge can tell a short result from a cut one.
    trace_payload_max_chars: int = 2_000
    # Redact before storage: bearer tokens, api keys, passwords and DSN userinfo
    # become a typed marker. Best-effort pattern matching — it reduces blast
    # radius, it is not a guarantee. Leave ON.
    trace_payload_redact: bool = True

    # --- agent-behaviour evaluation (2026-11-23) --------------------------
    # Deterministic, model-free scoring of what the trace already proves: did the
    # tool call succeed, was it a granted tool, did the turn loop on an identical
    # call, did it blow the step budget. This is the first half of the quality
    # layer (a calibrated judge is the second) and it needs no payloads.
    #
    # Default OFF: the scorer writes a verdict row per relay step, a new write on
    # the hot path. Enable, then read agent_eval_* before wiring a gate that can
    # fail a build.
    agent_eval_enabled: bool = False
    # A relay turn exceeding this many model rounds is flagged step_budget.
    # Kept separate from tool_relay_max_iterations so the gate's threshold can be
    # tuned without changing what the relay allows.
    agent_eval_max_steps: int = 40
    # N identical (server, tool) calls in one turn = loop. Grouped on the pair, not
    # on the arguments (the scorer does not read payloads), and client handbacks are
    # excluded — a DSH handback is normal client work, not a loop. 0 or negative
    # DISABLES the rule, the fleet convention for thresholds, rather than flagging
    # every turn.
    # DELIBERATE: a DENIED call still counts toward the loop. A model that repeats a
    # tool the grant gate refused is both not_granted AND looping, and that second
    # signal is the one that says "it kept trying after being told no" — the whole
    # point of watching an autonomous agent. It is not folded into tool_error.
    agent_eval_loop_threshold: int = 3

    # --- calibrated behaviour judge (2026-11-23) --------------------------
    # The deterministic scorer (core/agent_eval) answers "did the tool calls work".
    # It cannot answer "was the answer RIGHT, and was the path defensible". This is
    # the judge for that. Design: documentation/design/agent-judge.md.
    #
    # Default OFF, and it stays off until it has been CALIBRATED: a judge that is
    # wrong produces a number that looks like evidence, and if a release gate reads
    # it, it launders a bad change into a green build. Phase order in the design.
    judge_enabled: bool = False
    # The model the judge calls. Empty = the gateway's default route. Use the
    # CHEAPEST self-hosted model that clears the agreement floor, not the biggest:
    # verification against evidence rewards instruction-following over raw capability.
    judge_model: str = ""
    # Hard spend ceiling per day, in USD. 0.0 = no spend permitted, which makes the
    # sweep inert even if judge_enabled is true — the budget is the real switch.
    judge_daily_usd: float = 0.0
    # Turns scored per sweep run. A 10% sample over a week beats 100% for two days
    # followed by silence when the budget runs out.
    judge_max_turns_per_run: int = 25
    # Fraction of eligible turns judged. Sampling is per REQUEST (same rule as trace
    # payloads) so a judged turn is judged whole.
    judge_sample_rate: float = 0.1
    # Verdicts below this confidence are stored but not counted toward a gate.
    judge_min_confidence: float = 0.0
    # Retention for judge_verdicts. Longer than the payload window on purpose: the
    # verdicts are the QUALITY RECORD (the trend an operator reads), while the
    # payloads under them are the raw evidence and are the expensive part. 0 = keep.
    # A verdict whose evidence has expired is still a datapoint; it just cannot be
    # re-adjudicated, which is why prompt_version is stamped on every row.
    judge_verdict_retention_days: int = 90

    # --- destructive-tool approval gate (2026-11-23) ----------------------
    # The gateway has NEVER constructed an InputRequiredResult: applygate plan_apply,
    # workbench run and k8s exec_in_pod execute on a static grant, and the ACL answers
    # "may this key call this tool", never "should this SPECIFIC call happen". This is
    # the gate for that. Design: documentation/design/tool-approval-gate.md.
    #
    #   "off"     -> inert (today's behaviour, byte-identical).
    #   "warn"    -> record that a call WOULD have needed approval; change nothing.
    #                Phase 1 of the rollout: two weeks of this tells you which tools
    #                actually need a token and how often.
    #   "enforce" -> a matching pre-authorization token is REQUIRED; without one the
    #                call is refused with detail=approval_required.
    # Unknown values fall back to "off" — this gate fails CLOSED only when enforcing,
    # and a typo must not silently start refusing destructive calls fleet-wide.
    tool_approval_mode: str = "off"
    # Comma-separated server.tool globs that REQUIRE a token in enforce mode. Defaults
    # to the destructive set; everything else is unaffected, so enabling this cannot
    # break the fleet's read paths.
    # MUST match the REAL registered names — a glob that matches nothing fails open
    # silently, which is how the first cut of this list shipped a hole:
    #   * workbench's exec tool is `run_command`, not `run` — `workbench.run` matched
    #     NOTHING and the workbench exec ran ungated (caught live, 2026-11-23);
    #   * the kubernetes server is named `k8s-ops`, not `k8s` — same failure.
    # `run*` is deliberate: any future run-shaped workbench tool is destructive too.
    # tests/test_tool_approval.py::test_default_globs_match_real_tool_names pins this.
    tool_approval_required: str = "applygate.*apply*,workbench.run*,k8s-ops.exec_in_pod"
    # A token's lifetime and use count are MANDATORY (an approval that never expires
    # is a grant wearing a disguise). Operators set these per token; these are the
    # ceilings a token may not exceed.
    tool_approval_token_ttl_s: int = 900
    tool_approval_token_max_uses: int = 1
    # Retention for tool_approval_requests (the observe-mode record of calls that
    # WOULD have needed a token). In warn mode this accumulates one row per distinct
    # (key, server, tool, args-fingerprint) for every destructive call, forever. 30
    # days is long enough to see a weekly pattern and short enough not to become a
    # second trace table. 0 = keep. NOTE: the TOKEN table (tool_approvals) is never
    # pruned by this — a grant must not evaporate because its request aged out.
    tool_approval_retention_days: int = 30

    # --- query-granular tool search (2026-11-23) --------------------------
    # pcai_tools grew a `search` action: BM25 over the in-memory catalogue, so
    # "the tool that deletes a dataset" costs a handful of candidates instead of
    # a whole server's catalogue. Purely local ranking — no new dependency, no
    # network, no change to list/describe. 0 disables the action (it answers with
    # an explicit error rather than silently returning nothing).
    tool_search_max_results: int = 10

    # --- reasoning continuity (2026-10-26) -------------------------------
    # Whether the model is shown its OWN prior reasoning: in-loop (the
    # assistant rows a relay turn builds between tool calls) and inbound (the
    # reasoning a client replays in its history).
    #
    # WHY THIS EXISTS: with both paths off, a 32-iteration relay turn hands the
    # model up to 31 consecutive examples of itself emitting tool calls with no
    # thinking in front of them — an in-context demonstration to skip reasoning.
    # Measured over 140 real sessions: 86.1% of relayed tool-call steps carried
    # no reasoning, vs 46.1% going direct to the same model. The model was being
    # TAUGHT to stop thinking by its own replayed history.
    #
    # WHY IT IS SAFE NOW (the 2026-09-18 storm): that incident was UNBOUNDED
    # growth — a client re-appended each streamed reasoning block per cycle and
    # one stored event reached 6,630 copies of a single line (~401 KB). The old
    # answer was to strip reasoning entirely. The bound is the real fix: every
    # re-fed block is capped at reasoning_history_max_chars, so the worst case
    # over a 32-iteration turn is 32 x cap (~63 KB at the 2000-char default)
    # instead of unbounded. Verified against the served endpoint: GLM accepts
    # its own reasoning back in every shape, including alongside tool_calls.
    #
    # 0 disables re-feeding entirely (the pre-2026-10-26 behaviour, kept as the
    # escape hatch). Raise the cap only with the token budget in mind — this is
    # input that rides EVERY subsequent iteration of the turn.
    reasoning_history_enabled: bool = True
    reasoning_history_max_chars: int = 2000
    # 'explicit' (default, 2026-10-09 operator decision): a key sees ONLY its
    # held (server, tool) pairs — the profile's live-grant presets ∪ its own
    # ACL rows (federation.load_grants), deny rows still winning. The profile
    # IS the envelope: a server the profile withholds (applygate, k8s-ops…)
    # is invisible and uncallable no matter what scopes the key carries.
    # 'scope' (the pre-2026-10-09 default, now opt-in legacy): an mcp-SCOPED
    # key gets all policy-admitted tools of every enabled server — "registered
    # servers attach to the model". INCOMPATIBLE with profile least-privilege
    # when self-mint stamps the mcp scope on every key (the SSO poweruser
    # leak, 2026-10-09): only for deployments that grant mcp scope deliberately.
    tool_relay_grant_mode: str = "explicit"
    # Self-service MCP surface (homepage "MCP tools" dialog): a keyed user
    # manages THEIR OWN key's per-server credential overrides (mcp_server_creds
    # — same Fernet write-only discipline as the admin path) and toggles tool
    # grants WITHIN their entitlement (held pairs; under legacy scope mode
    # also the scope-admitted pairs). A self-grant outside that set is 403 —
    # self-service redistributes the admin's envelope, never expands it.
    # VISIBILITY (2026-10-09): the panel lists only entitled tools, and omits
    # a whole server the key holds nothing on — withheld servers are not
    # shown disabled, they do not appear. False hides the /v1/mcp/selfservice
    # routes entirely (admin paths unchanged).
    mcp_self_service: bool = True
    # Cloud shadowing: a client MCP tool (mcp__<server>__<tool>) whose TOOL
    # name matches exactly one granted gateway tool is dropped from the
    # OFFER — the model calls the in-cluster twin and the relay executes it
    # without the client's VPN hop. Handback remains the safety net for
    # calls made under the client's original name. Kill switch for a
    # semantic-mismatch surprise (same tool name, different behavior).
    tool_relay_shadow_mcp: bool = True

    # Stamped inert tool-call deltas (Wave R1): mid-loop, the relay re-emits
    # each in-cluster tool call as a NATIVE OpenAI tool_call delta stamped
    # with `pcai.relay: true`, so render-capable clients (DSH) can show real
    # cards for server-executed calls. NOT relay_stream_wire_tools: these
    # deltas carry the stamp, and only clients that understand the stamp
    # (suppress execution, render display-only) opt in by sending
    # X-PCAI-Relay-Deltas: 1; every other client gets today's bytes. The
    # tool_call index space starts at tool_relay_render_index_base so a
    # rendered delta can never merge with a handback's enumeration (which
    # starts at 0).
    tool_relay_render_deltas: bool = False
    tool_relay_render_index_base: int = 1000

    # --- server-owned conversations (ROADMAP §7, phase 1: reconciliation) ---
    # Master switch for canonical conversation reconciliation on the relay
    # path: each relayed turn is fingerprinted against the stored canonical
    # message list (core.canonical) and the extend/reset verdict is persisted
    # so the gateway becomes the conversation's owner WITHOUT client changes.
    # False = fully inert: no DB read, no write, raw incoming messages —
    # byte-for-byte today's behavior (the fail-safe position).
    canonical_conversations: bool = True
    # Hard per-request context budget, in ESTIMATED tokens (same len//4
    # heuristic as the gates), for the message list a RELAYED call sends
    # upstream. 0 = no trimming (default — phase 1 ships the mechanism off).
    # When > 0 and the reconciled list estimates over budget, the OLDEST
    # messages are dropped (system preamble + newest turn always kept) until
    # it fits — the "don't send too much" invariant enforced at the choke
    # point, instead of whatever the client chose to resend. Trimming is a
    # per-call projection: the stored canonical conversation is never
    # truncated by it.
    conversation_context_budget_tokens: int = 0

    # --- effective-prompt capture (ROADMAP §7 phase 2 wave C: transparency) ---
    # Andrew's transparency requirement: with the inbound reasoning strip
    # (0.8.1) and canonical reconciliation + optional trim-to-budget (0.8.2)
    # in place, "the conversation the user reads is not the conversation the
    # model received" — debugging a bad answer means reconstructing what the
    # model ACTUALLY saw per call. Wave C records that effective prompt per
    # model call (stripped, reconciled, post-trim — the exact message list at
    # the upstream choke point) and exposes it to admins for review.
    # FAIL-SAFE by construction: capture is strictly observational — ANY
    # fault (DB down, a bug here) logs a warning and the relay turn proceeds
    # untouched; with the feature off (or faulted away), nothing exists and
    # nothing is affected. Default ON because a transparency feature that is
    # off by default answers no debugging questions. NOTE (audit P2-4): this
    # is INDEPENDENT of the retention_* knobs (those are bounded by default
    # since 2026-12-21) — an operator reading the retention knobs must not
    # conclude nothing is retained; this capture writes up to a 64 KB
    # preview per REAL model call and prunes at effective_prompt_retain_s
    # (7 days). Helm values expose both knobs.
    effective_prompt_capture: bool = True
    # Per-message preview cap (chars): the canonical-JSON serialization of one
    # message is hard-truncated here with an explicit marker. Bounded by
    # design — a capture row must never rival the prompt itself in size
    # (debugging aid, not a second transcript store).
    effective_prompt_message_cap: int = 2000
    # Rolling tail window: only the LAST N messages are captured per call; a
    # _meta marker counts what was omitted. 40 covers the working set of a
    # real agent loop (recent turns + newest tool results) while bounding a
    # 100-message harness replay to a readable row.
    effective_prompt_tail_messages: int = 40
    # Whole-payload cap (chars) on the assembled messages JSON — the final
    # bound that makes worst-case row size a constant, not a function of
    # conversation length.
    effective_prompt_total_cap: int = 65536
    # Retention (seconds) for captured rows; 0 = keep forever. Opportunistic
    # prune piggybacks the capture write at most once/60s process-wide —
    # 7 days of debugging evidence, not an unbounded table on the PVC/WAL.
    effective_prompt_retain_s: float = 7 * 24 * 3600.0

    # --- client tool-server dispatch (ROADMAP §7 phase 2 wave B) ---
    # The client-tool-server spike surface: a key may REGISTER its local
    # tools (POST /v1/dispatch/register) and answer relay dispatches via a
    # long-poll (GET /v1/dispatch/poll + POST /v1/dispatch/result), so the
    # model calls the client's bash/edit like any in-cluster tool and the
    # result returns INTO the running relay loop. Default OFF (fail-safe):
    # the router stays inert in production until wave B2 flips it after
    # human review of the design doc — no route is mounted and no relay
    # path consults the offer registry while this is false.
    client_tool_dispatch: bool = False
    # Bounded wait for one client tool dispatch (seconds): a client that is
    # offline/busy produces a tool ERROR after this long, never a hang.
    # Per-tool timeout_s values from the offer are clamped to [1, this].
    client_tool_dispatch_timeout_s: float = 120.0

    # --- MCP federation flat surface ---
    # tools/list re-exposes the calling key's granted upstream tools as
    # individual MCP tools named '<server>__<tool>' (each with the upstream
    # inputSchema/annotations). The per-key ACL filter and the single gate
    # chain are unchanged — flat calls funnel through the same path as
    # mcp_call. False = kill switch: tools/list reverts to exactly the two
    # gateway tools (mcp_catalog/mcp_call) and flattened names resolve to
    # unknown-tool errors, i.e. the pre-flat surface bit-for-bit.
    mcp_flat_tools: bool = True
    # TTL (seconds) for the per-server upstream listing cache — raw,
    # KEY-INDEPENDENT tool listings shared by tools/list and mcp_catalog;
    # per-key ACL filtering always happens after the cached fetch. The cache
    # is invalidated on every admin MCP-registry mutation. Cold start: the
    # first listing after boot still pays the upstream fan-out (bounded at
    # the 15 s metadata timeout per server) — accepted.
    mcp_catalog_cache_s: float = 60.0
    # --- cross-replica registry convergence (2026-10-30) ---
    # The registry snapshot (mcp_servers + model_endpoints) is PROCESS-LOCAL
    # and used to reload only at boot and after a mutation THIS process served.
    # On an HPA'd deployment (minReplicas 2) a server registered on one replica
    # was therefore invisible to its sibling until that pod restarted: the
    # console's "test" button 404'd "not in the enabled registry" on roughly
    # half the clicks, and the relay answered "unknown server" for it. The
    # watcher polls a DB watermark (row counts + max(updated_at), one aggregate
    # over two tiny tables) on this cadence and refreshes only when it moved.
    # 0 = disabled — correct ONLY for a single-replica deployment, and it
    # re-introduces the stale-sibling bug the moment the HPA adds a pod.
    registry_watch_s: float = 5.0
    # The admin console's registry reads (server list + the "test" button) also
    # re-check the watermark ON DEMAND, at most once per this interval — that
    # is what bounds the CONSOLE's staleness to ~1 s instead of the watcher
    # cadence. 0 = disabled (console reads then rely on the watcher alone).
    registry_admin_fresh_s: float = 1.0
    # Flattened-call failover: retries AFTER the primary server on
    # transport-level failure (unreachable/timeout/protocol error — never on
    # upstream tool-error results, which are real answers). Explicit
    # mcp_call(server, tool) targets never fail over: the caller named the
    # server. Candidates must be granted + policy-admitted + present in the
    # cached listing.
    mcp_failover_attempts: int = 2
    # Stringy-arguments tolerance for the federated MCP surfaces (flat
    # '<server>__<tool>' AND explicit mcp_call): some client harnesses wrap
    # upstream tool arguments one level too deep — the observed live shape
    # (2026-09-21, DSH four-part calls) is {'arguments': '<json-string>'},
    # which fleet pydantic models reject as missing-field (or worse, silently
    # ignore on defaulted params). When set, exactly ONE level of that shape
    # is unwrapped: str payload JSON-decoded; dict payload used as-is. All
    # other shapes pass through untouched — a LEGITIMATE argument named
    # 'arguments' (MCP-compliant, upstream-owned) is never rewritten; a
    # wrapped-but-not-JSON string raises the upstream's own missing-field
    # error so misshapen calls stay visible instead of being masked.
    mcp_unwrap_arguments: bool = True

    # --- MCP argument-level policy stage (hardening P0-1) -----------------
    # The gateway's ACLs are PAIR-granular ("may this key use
    # searxng.fetch_content?") while the exfiltration class this closes is
    # ARGUMENT-granular: a model hands a URL to a PERMITTED tool and the
    # gateway's own pod makes the request. This stage walks every string
    # argument (bounded: depth 6, 200 strings, 8 KiB scanned each) and applies
    # the fleet's ONE SSRF deny-list (core/url_guard) to DESTINATION-shaped
    # strings. It runs on BOTH model-driven paths: /mcp (_gated_mcp_call) and
    # the relay (_relay_executor).
    #
    # enforce (default) | warn | off. Enforce is the default because the
    # deny-list is a DESTINATION deny-list — it does not stop a legitimate
    # public web fetch. An unrecognised value FAILS CLOSED to enforce (a typo
    # must never silently disable the stage).
    mcp_arg_policy: str = "enforce"
    # Per-tool escape hatch: comma-separated 'server.tool' globs (e.g.
    # "searxng.*,workbench.*"). Empty = no exemptions. No fleet tool is known
    # to legitimately take an internal URL today.
    mcp_arg_policy_exempt: str = ""
    # Egress-class servers (comma-separated name globs): only for these are
    # in-cluster names denied and DNS resolved. Empty = the federation table's
    # egress class (searxng). Every OTHER fleet server legitimately talks to
    # *.svc.cluster.local, so this must stay narrow.
    mcp_arg_egress_servers: str = ""
    # Deny in-cluster hostnames (.svc, .svc.cluster.local, .cluster.local, ...)
    # on egress-class servers: a model has no business fetching the cluster
    # control plane through a web fetcher.
    mcp_arg_deny_cluster_hosts: bool = True
    # Resolve egress-class HOSTNAMES at argument time (2 s bound) and deny a
    # name that maps into a denied range. A resolution FAILURE is not evidence
    # of danger and allows the call (the documented url_guard residual).
    mcp_arg_policy_resolve: bool = True
    # Payload-shape telemetry (hardening P2-3): observe base64-blob /
    # long-query / long-path argument shapes on the metric, NEVER refuse.
    # A false refusal would break legitimate large payloads; the payload axis
    # needs an egress proxy, not a heuristic.
    mcp_arg_telemetry: bool = True

    # --- embedding cache ---
    # Dedupes identical (model, input) embedding calls — the RAG-app
    # optimization: cached hits cost zero upstream GPU work and zero budget.
    embedding_cache_enabled: bool = True
    # Inputs larger than this (bytes) are never cached — giant payloads
    # buy nothing and bloat the table.
    embedding_cache_max_input_bytes: int = 64 * 1024
    # Retention for stored vectors, in seconds. Bounded by default
    # (2026-12-21, audit P1-5/P2-21: 604800 s = 7 days) — the audit found
    # embedding_cache as the one cache table with no TTL and no housekeeping
    # prune. 0 = keep forever (the operator's explicit opt-out, same
    # semantics as the retention_* knobs). The cache is semantically
    # immortal — the same (model, input) always yields the same vector — so
    # the TTL is pure storage reclamation on RAG-heavy fleets, not a
    # freshness policy; housekeeping prunes by created_at, and a row that
    # outlives its TTL is still correct to serve.
    embedding_cache_ttl_s: int = 604800

    # --- retention (ROADMAP §5: operational tables are NOT the ledger) ---
    # The usage ledger is the audit artifact and is NEVER pruned (the budget
    # engine sums it; deleting rows would silently raise every key's
    # headroom). The OPERATIONAL tables are different: agent_traces grows one
    # row per relay step and conversations/conversation_messages hold full
    # transcripts per key — on embedded-Postgres units that insert volume is
    # also WAL volume, so the PVC feels it first. Prunes are BOUNDED BY
    # DEFAULT since 2026-12-21 (audit P1-5/P2-21): the conservative windows
    # below are the fleet default, chosen slightly more conservative than
    # G2's live retention, so a site that never touches the knobs still
    # converges instead of growing forever. 0 = keep forever (the operator's
    # explicit opt-out). Prunes run on the housekeeping loop's own 60 s sweep
    # (started at boot; every step error-swallowed separately), batched; the
    # canonical prunes are additionally throttled hourly and advisory-locked.
    # The ledger and the hash-chained audit trails (admin_audit,
    # mcp_call_audit, anchored at GET /admin/audit/chain) are never pruned by
    # these knobs. responses_store is a 1-day TTL store with its OWN reaper
    # (housekeeping step 1b-2), not a knob here.
    retention_trace_days: int = 30
    retention_conversation_days: int = 90
    # canonical_conversations (the distiller's INPUT store): full message
    # history as JSONB, and the biggest table on a busy gateway -- nothing
    # else prunes it, so without this it grows without bound. DISTILLED-ONLY
    # by design: a row is deletable only once a marker proves a memory was
    # written for it (see _prune_canonical_store). Rows awaiting distill are
    # never deleted BY THIS KNOB; the separate undistilled age-out below
    # (default 14d) is the deliberate exception. Bounded by default since
    # 2026-12-21 (30 days); 0 = keep forever (the operator's opt-out).
    retention_canonical_days: int = 30
    # Age-out for canonical rows that were NEVER marked distilled (attachment-
    # gate skips, extraction-shape gaps, abandoned sessions). DISTINCT from the
    # distilled-only knob above: this one can discard input no memory was
    # written for — owner-approved 2026-12-20 as the bound on the biggest
    # table. Bounded by default since 2026-12-21 (14 days, raised from 7 —
    # G2 runs 7; never-distilled rows get two weeks); 0 = keep forever.
    # Distilled rows are pruned by retention_canonical_days only; the two
    # prunes are independent. This is the ONE prune that can discard
    # un-distilled input.
    retention_canonical_undistilled_days: int = 14
    # agent_eval_verdicts (one row per relay turn, JSON evidence): bounded by
    # default since 2026-12-21 (30 days); 0 = keep forever (opt-out).
    retention_agent_eval_days: int = 30
    # NOTE: admin_audit and mcp_call_audit are hash-chained (anchor-verified at
    # GET /admin/audit/chain); an age prune would break verification, so neither
    # is pruned here. A future anchor-preserving prune is required before they
    # can be bounded (both are small: admin actions / MCP calls).
    # model_stickiness (load-aware cascade): one row per (key, conversation
    # thread) recording the head model the conversation started on. Ships ON
    # (default 14) — sticky rows are pure routing state (a row whose model
    # left the profile ordering or the key's ACL is dropped on sight), so
    # the table must not grow forever on a deployment that never opts in.
    # 0 = keep forever (the operator's explicit choice, same semantics as
    # the knobs above). Unchanged 2026-12-21.
    retention_stickiness_days: int = 14

    # --- off-peak (demand-shaped) billing ---
    # When enabled, a background evaluator periodically samples an
    # admin-configurable PromQL through the REGISTERED prometheus MCP server
    # (in-cluster) and hysteresis-switches a low-demand state (enter below
    # enter_pct, exit above exit_pct, unchanged in the band between). Every
    # settle stamps the ledger row with the CURRENT billing_fraction; budget
    # gates then consume tokens*fraction / cost*fraction while the ledger
    # keeps TRUE usage for audit. Disabled, or ANY evaluator failure ->
    # fraction 1.0 (fail-safe: never discount by accident).
    offpeak_enabled: bool = False
    offpeak_check_s: float = 30
    offpeak_promql: str = "avg(avg_over_time(DCGM_FI_DEV_GPU_UTIL[5m]))"
    offpeak_enter_pct: float = 20
    offpeak_exit_pct: float = 35
    offpeak_fraction: float = 0.5
    # The named ENABLED registry server the evaluator calls (resolved from
    # the same mcp_servers snapshot the federation layer uses).
    offpeak_mcp_server: str = "prometheus"
    offpeak_tool: str = "prom_query"
    # The RANGE-query MCP tool the console's on-demand 24h/7d utilization chart
    # calls (GET /admin/offpeak/history); must accept {query, start, end, step}.
    # The evaluator's instant-query path above never reads this; a deployment
    # whose server has no range tool simply sees a named error on the chart.
    offpeak_range_tool: str = "prom_query_range"
    # Per-model off-peak queries: model name -> PromQL returning a 0-100 load
    # percentage for THE RESOURCES THAT MODEL SERVES ON. A model with an entry
    # bills by its OWN hysteresis state; models without one fall back to the
    # global offpeak_promql. JSON object in the env (pydantic parses it), e.g.:
    # PCAI_LLM_OFFPEAK_MODEL_PROMQL='{"GLM-5.3-Flash": "100 * avg(avg_over_time(sglang:token_usage{pod=~\"glm-53-flash-predictor.*\"}[5m]))"}'
    # WHY: the global GPU query averages EVERY GPU in the cluster — training
    # jobs and idle nodes dilute a busy model's utilization to the point the
    # discount flips while its GPUs are pegged (live: GLM's 4 GPUs at ~90%,
    # global average ~22%, enter threshold 20%).
    offpeak_model_promql: dict[str, str] = Field(default_factory=dict)

    # Optional disk-occupancy source for the KV cache's L3 tier. The inference
    # engine exports NO storage-occupancy gauge (activity counters only), so
    # the admin console's all-models cache summary reads the VOLUME metrics
    # instead: a PromQL label selector over kubelet_volume_stats_* naming the
    # volumes backing the L3 store (e.g. the Mooncake SSD offload PVCs:
    # 'namespace="mooncake",persistentvolumeclaim=~"ssd-mooncake-store-.*"').
    # Empty = no disk occupancy section (the summary still shows L3
    # activity/status). Two extra PromQL calls per snapshot ONLY when set; a
    # failed/empty query reads "unknown", never 0%.
    endpoint_metrics_disk_selector: str = ""

    # --- load-aware cascade head (auto entry, off-peak-driven) ---
    # The `auto` cascade entry picks its HEAD model by live off-peak state
    # at conversation START and the choice is STICKY for the conversation
    # ("if it went to GLM, stay with GLM"). OFF by fleet default: while
    # false, resolve_cascade behaves byte-for-byte as before (no stickiness
    # read/write, no off-peak read, profile-order head) — the critical
    # backwards-compat gate. The pick reads the SAME per-model hysteresis
    # state offpeak.effective_for bills by (billing itself is untouched);
    # with no per-model eval configured the feature is inert (every
    # candidate ranks equally -> profile order). Any fault in the
    # stickiness store or the signal degrades to the profile-order head —
    # a routing nicety must never break admission.
    load_aware_cascade: bool = False

    # Demand-aware head EXCLUSION list (operator decision, 2026-10): model
    # names the load-aware head must never pick as a conversation-start
    # head. The legacy `auto` walk and the failover tail keep the FULL
    # profile order — an excluded model is still reachable as a pinned
    # request and as a cascade fall-through when every higher candidate is
    # budget-exhausted; it just never WINS the demand-aware head pick
    # (stickiness included: a stored sticky head on the exclusion list is
    # dropped and re-picked). The G2 use case: Qwen3.8-27B stays on the
    # ladder as the budget-overflow rung, but new conversations should
    # always head to GLM/Deepseek. Names must match registered model names
    # EXACTLY (same convention as offpeakModelPromql keys). A list naming
    # every candidate degrades gracefully: _reorder_head finds no eligible
    # candidate and returns the list unchanged (the plain profile order),
    # so the feature self-disables rather than bricking admission.
    demand_aware_excluded_models: list[str] = Field(default_factory=list, max_length=100)

    # --- per-model max_tokens ceiling (the "never forward a cap the model
    # cannot satisfy" guard) ---
    # A MODEL-LEVEL cap: virtual model name -> the largest max_tokens that
    # model's upstream can satisfy. An entry caps max_tokens on EVERY
    # upstream call serving that virtual model — every endpoint, every
    # path (non-streaming, streaming, tool relay), every failover hop
    # (the clamp follows the model ACTUALLY serving the attempt, not the
    # one requested). Models with no entry are untouched. JSON object in
    # the env (pydantic parses it), e.g.:
    # PCAI_LLM_MAX_TOKENS_CEILING='{"Qwen3.8-27B": 32768}'
    # WHY: clients ship a fixed max_tokens (the operator's `auto` entry
    # sends 262144) and the gateway forwarded it VERBATIM; an upstream
    # whose context is 262144 then rejects any request where
    # max_tokens + prompt > context with an HTTP 400 at the API layer —
    # ~86% of Qwen's calls failed in 6h while GLM (1M ctx) and Deepseek
    # were unaffected. The ceiling is applied SILENTLY: the client's
    # larger value is REDUCED, never raised (a small client value stays
    # small — this is a cap, not a floor), so a request that would have
    # 400'd is served with a shorter completion allowance instead.
    # FAIL-SAFE: a 0 or negative entry is IGNORED (no cap) rather than
    # clamping every request to zero output — a malformed value must
    # never mute a model.
    max_tokens_ceiling: dict[str, int] = Field(default_factory=dict)

    # Native wire visibility for the tool relay: re-emit the model's
    # tool_call deltas as native OpenAI chunks DURING the loop (no
    # finish_reason — that stays at the turn's true end). WHY THE DEFAULT IS
    # NOW OFF: the deltas were designed as INFORMATIONAL ("the relay owns
    # execution regardless"), but the DSH harness's OpenAI stream client
    # EXECUTES any tool_call delta it sees — for in-cluster (pure-cloud)
    # batches that meant double execution: the relay runs the tool in-
    # cluster, DSH re-runs the same call against /mcp, and for flat names
    # DSH holds no registration it fails with "unknown tool" and feeds that
    # phantom error back to the model (observed live 2026-09-21, trace
    # 948c1228: relay executed all five calls ok while the harness errored
    # every one). In-cluster visibility survives as the relay's reasoning-
    # text trace ("[tool] server__tool → ok (ms)") and the pcai tool_call
    # SSE events. Handback deltas (client-offered tools) are emitted
    # unconditionally and are NOT affected by this flag. Set true only for
    # clients that genuinely render deltas without executing them.
    relay_stream_wire_tools: bool = False

    # --- content guardrails ---
    # Default timeout for a guardrail 'webhook' engine POST (per-guardrail
    # config timeout_s overrides it). The call itself fails OPEN on timeout
    # (pass-with-event) — a slow moderator degrades the audit trail, it
    # must never stall the relay.
    guardrail_webhook_timeout_s: float = 10.0

    # --- complexity-driven model routing (pseudo-models routing/routing__X) ---
    # Master switch (core.model_routing). Per-profile policy ('off'/'shadow'/
    # 'active' in profiles.routing_policy) still gates who participates; this
    # kill-switch flips the whole feature off fleet-wide without touching any
    # profile — an opted-in profile then behaves exactly like 'off' (and its
    # X-PCAI-Route header reads "off" so the state is visible). Fail-safe:
    # any router error serves the profile ceiling, never fails the request.
    routing_enabled: bool = True
    # Conversation stickiness (never-downgrade): a routed conversation holds a
    # capability FLOOR and may escalate above it but never fall below it, so a
    # thread that opened with a trivial turn cannot pin later hard work to the
    # cheap model. Default OFF — it changes which model serves, so it is opt-in.
    # The DB routing config (sticky_routing) is the operator override; this env
    # is the deployment default and the kill switch.
    sticky_routing: bool = False
    # Idle reset for that floor, in seconds. A conversation untouched for this
    # long forgets its floor and re-decides fresh; without it a long thread
    # climbs monotonically to the ceiling. 0 = never reset.
    sticky_routing_idle_reset_s: int = 1800
    # Promote the legacy `auto` alias into routing. Default OFF: `auto` keeps
    # its documented meaning (the profile-order budget cascade), so arming
    # routing never silently changes what an existing client's request does.
    # The explicit routing / routing__X names always route regardless.
    route_default_model: bool = False
    # AGENTS AS ROUTING CANDIDATES (2026-11-08). An agent is a hard model — a
    # tool surface + a pinned model (or the profile cascade) — so the router
    # may select one when this is ON: the key's OFFERED agents join the
    # candidate window, and a pick applies the agent's tool surface + system
    # prompt for the whole turn (safe because routing happens BEFORE the
    # request is prepared). Default OFF — it changes what the router can
    # choose; flip it per site.
    routing_agents_enabled: bool = False
    # Complexity cut points, in estimated tokens, on the request score that
    # maps to a position on the profile's cheap-first ladder: score < tier1
    # serves the cheapest ladder model (>= routing_min_model floor), score
    # < tier2 the middle segment, score >= tier2 the ceiling itself. Defaults
    # sized so a short chat turn (~a few hundred words incl. system prompt)
    # stays on the cheapest tier while a RAG/agent context with tooling
    # lands mid-ladder or above; tune per fleet from the shadow-ledger data.
    routing_tier1_tokens: int = 1500
    routing_tier2_tokens: int = 6000
    # REMOVED 2026-10-26: routing_tool_bytes_per_token. Tool definitions are
    # no longer scored at all (see complexity_score's tool_tokens=0 note): an
    # agent harness ships the same catalog every turn, so the byte term was a
    # constant that inflated every request toward the ceiling without
    # separating easy from hard. The knob outlived its consumer and an
    # operator tuning it saw no effect -- removed rather than left as a decoy.
    # Score adder per message beyond the first. chars/4 already counts the
    # accumulated transcript, but conversation STATE (earlier turns, tool
    # results, corrections) demands a stronger model even when the latest
    # turn is short — the adder is the heuristic for that gap.
    routing_turn_adder_tokens: int = 100

    # --- router extras (review §4a/4b/4c; ledger authoritative throughout) ---
    # Per-model fallback chains (model_fallbacks table, admin-managed via
    # GET/PUT /admin/models/{name}/fallbacks): the maximum fallback MODELS
    # tried after the primary when it cannot serve (pool.pick()==None) or
    # fails with an upstream 5xx / transport error after its breaker report.
    # Each candidate is re-gated (registered, key-allowed, healthy chat pool,
    # check_budgets headroom) at walk time — a fallback is never a budget
    # bypass. 0 = configured chains are never walked (kill switch).
    model_fallback_max: int = 2
    # TTL (seconds) for the in-process `chain_for` cache in
    # core.model_fallbacks: the per-model fallback chain is admin-curated
    # state read once per request on the hot path, so a short TTL removes
    # the per-request SELECT while keeping admin edits convergent. Kept
    # SHORT because the cache is PER-PROCESS (2 gateway pods): the admin PUT
    # invalidates only the pod that handled it — the other pod converges
    # within this TTL. 0 disables the cache (DB read every request).
    model_fallback_cache_ttl_s: float = 30.0
    # TTFT failover budget (the "200-then-queue-stall" defect, 2026-10-04):
    # after a 2xx, _stream_chat waits up to this many seconds for the
    # upstream's first SSE DATA line before declaring the attempt stalled
    # and walking the fallback chain (keepalive COMMENT lines don't count —
    # they are exactly what a queued SGLang emits while stalled). 0 disables
    # the gate entirely (byte-identical legacy path: commit to the 2xx
    # whatever its latency). Default 45s: long enough for a cold but healthy
    # endpoint's first token, far short of the 600s upstream timeout a
    # wedged-but-alive upstream used to hold.
    failover_ttft_s: float = 45.0
    # Zero-completion insurance: when a chat call answers 2xx with EMPTY
    # content, zero completion tokens and finish_reason=stop, retry the
    # identical call EXACTLY once (both attempts settle — the first was real
    # GPU spend; shared request_id correlates the pair). Applies to the
    # non-streaming JSON path and the relay's final answer; NEVER to plain
    # streaming (buffering breaks transparency). DEFAULT OFF (fail-safe):
    # flip after observing the empty-completion rate in the ledger.
    zero_completion_retry: bool = False

    # --- SSRF guard (admin-registered upstream URLs) ---
    # Hard-denied ALWAYS: non-http(s) schemes, loopback (127.0.0.0/8, ::1)
    # and link-local/metadata ranges (169.254.0.0/16 incl. 169.254.169.254,
    # fe80::/10) — a leaked admin key must not become a metadata-service
    # one-liner. RFC1918 and *.svc.cluster.local stay ALLOWED by default:
    # in-cluster model/MCP upstreams ARE private addresses here.
    # Extra denies for stricter sites: CIDR strings, JSON array env
    # (e.g. PCAI_LLM_URL_DENY_CIDRS='["10.0.0.0/8"]').
    url_deny_cidrs: list[str] = []

    # --- identity (Phase A of the fleet identity architecture) ---
    # Trust the oauth2-proxy identity headers (X-Auth-Request-User / X-Email /
    # X-Auth-Request-Groups) on the browser rung of the identity resolver
    # (core/identity.py). DEFAULT OFF: the headers are client-spoofable at
    # the pod — the flag is safe ONLY where an enforcing proxy overwrites
    # them on every request AND an Istio AuthorizationPolicy (pcai-helm-lib
    # _authorizationpolicy.tpl, off by default) keeps unauthenticated
    # callers from bypassing the proxy. The flag alone is NOT the control;
    # flipping it without proxy + AuthorizationPolicy lets any caller assert
    # any identity. Mirrors RAG_TRUST_PROXY_IDENTITY (the fleet convention).
    trust_proxy_identity: bool = False
    # Consult X-Forwarded-Groups for browser-rung groups — ONLY for chains
    # whose proxy INJECTS that header and overwrites it on every request.
    # The platform oauth2-proxy does NOT set it (DEPLOYMENT.md "Platform
    # oauth2-proxy facts"), so on PCAI an arriving X-Forwarded-Groups is
    # client-supplied by definition; default false = fail closed to the
    # proxy-injected X-Auth-Request-Groups spelling (audit r5 #4 + the xv
    # cross-validation follow-up, 2026-10-30: without this gate a groupless
    # proxy identity could self-grant adminGroups via the forwarded header).
    trust_forwarded_groups: bool = False
    # Absolute URL of the platform oauth2-proxy's sign-out endpoint, e.g.
    # https://oauth2-proxy.<domain>/oauth2/sign_out. Empty (default) = the
    # gateway's /oauth2/sign_out route answers `/?signout=local` (a local-only
    # sign-out, stated honestly in the UI) instead of the old behaviour, which
    # was to let the path fall through to a JSON 404 while the SSO cookie
    # survived — the "sign out does nothing" report.
    #
    # WHY config and not a hardcoded same-origin path: the proxy's host and
    # mount point are PLATFORM decisions. In the G2 deployment the proxy serves
    # only /oauth2/callback on its own host and nothing on the app's host, so
    # there is no same-origin URL that ends the session; elsewhere (the
    # MM RAG posture) the proxy IS mounted at /oauth2 on the app host. One
    # env var covers both without a code change, and the chart's
    # ezua.virtualService.ssoProxy route can make the same-origin form true
    # by routing /oauth2/ to the proxy service.
    sso_sign_out_url: str = ""
    # Stamp X-MCP-Caller: <subject or key-fp> on every upstream fleet MCP
    # call (resolve_mcp_headers — the single choke point both the /mcp call
    # path and the relay executor use). ATTRIBUTION-NEVER-AUTHORIZATION:
    # the header is non-secret, non-authorizing metadata; upstreams may
    # record it in their audit chain and must never authorize off it. The
    # name is RESERVED: tenants cannot supply it via mcp_server_creds (400
    # at write) and the gateway's stamp overwrites any stale value (the
    # last-wins merge order would otherwise let a tenant override spoof
    # identity — the verified vector this closes).
    mcp_caller_attribution: bool = True

    # Read+egress separation (P0-3, 2026-10-26 hardening): the one control
    # against a key holding BOTH a read-class grant (k8s-ops, logsearch,
    # mm-rag, sqlhandler read tools, prometheus, seaborn) AND an egress-class
    # grant (searxng) — the combination that reads data and then sends it,
    # i.e. the exfiltration channel of the plan's attack. The pure predicate
    # is mcpf.federation.read_egress_violation over the server classes in
    # MCP_SERVER_CLASSES (one constant).
    #   enforce — a granted read+egress pair combination REFUSES the call
    #             (ledger status 'policy_blocked', metric reason 'read+egress')
    #   warn    — DEFAULT: metric + one WARNING log line naming the key id and
    #             the offending (read, egress) pair; the call proceeds.
    #             Deliberate default: the live session key holds 111/111
    #             tools, so flipping to enforce without operator review of
    #             existing grants would take the fleet's own agent offline
    #             mid-flight. Review the warn log / gateway_mcp_policy_block
    #             series, split keys with preset stamps, THEN flip here.
    #   off     — the check is skipped entirely.
    # An unrecognized value resolves to warn (fail-safe, and a typo'd env
    # var must not take the gateway down at boot).
    mcp_separate_read_egress: str = "warn"

    # --- identity Phase B (token validation — review §1.1 rung 2) ---
    # Validates Keycloak-issued JWTs on the Authorization: Bearer header via
    # the IdP's JWKS endpoint. ALL THREE must be set for a token to be
    # examined; with any of them empty (the default) the token rung is
    # INERT and every request resolves exactly as today (Phase B flag-off
    # byte-identity). The gateway is NEVER a token issuer and NEVER
    # refreshes or stores tokens — validation only (DECISIONS "OAuth
    # REVISION (final)": OAuth terminates at the gateway).
    token_issuer: str = ""
    token_jwks_url: str = ""
    token_audience: str = ""
    # TTL (seconds) for the cached JWKS signing keys (Keycloak rotates
    # keys); an UNKNOWN key id (kid) triggers an immediate refresh-once
    # before the token is rejected.
    token_jwks_cache_s: float = 300.0
    # Clock-leeway (seconds) granted JWT exp/nbf checks (small; never a
    # refresh path — an expired token that fails here falls through the
    # ladder, it does not get renewed).
    token_leeway_s: float = 5.0
    # Token shadow-keys: first VALID token sighting for an unknown subject
    # lazily provisions user+key (bound_via='token-shadow', scopes
    # ['proxy','mcp'], config-sourced limits) so the ledger keeps its
    # key_id anchor. DEFAULT OFF (fail-safe): off = tokens validate but
    # never provision — the pre-Phase-B anonymous-fp posture.
    token_shadow_keys: bool = False
    # Shadow-key provisioning targets: the tenant users are created under
    # and the key's name prefix. tenant_id empty = shadow-keys disabled
    # even with the flag on (a shadow key must live in SOME tenant).
    token_shadow_tenant_id: str = ""
    token_shadow_key_name: str = "token-shadow"
    # Shadow-key defaults (config-sourced; the console can tighten them
    # per key afterwards, exactly like enrollment-created keys).
    token_shadow_rate_limit_rpm: int = 60
    token_shadow_rate_limit_tpm: int = 100_000
    # /v1/keys/for-me: browser-header identity (ladder rung 1, requires
    # PCAI_LLM_TRUST_PROXY_IDENTITY) may mint a key bound to its OWN
    # subject. Grants stay admin-controlled; no admin escalation. The
    # endpoint is the surface — this flag gates it (403 when off).
    sso_key_create_enabled: bool = False
    # Admin gate second path (review §1.5): browser-header identity in
    # ANY of these groups (comma-separated, case-sensitive match against
    # X-Forwarded-Groups) authenticates the admin API when
    # PCAI_LLM_TRUST_PROXY_IDENTITY=true. DEFAULT EMPTY = the group path
    # is off; direct callers keep the bearer-key path unchanged.
    admin_groups: str = ""

    # --- enrollment-time per-user memory datasets (review §2; DECISIONS
    # "APPROVED w/ refinement — opt-in at redemption, not always-provision") ---
    # Deployment default for the redeem request's `memory_opt_in` field: a
    # redeem request that does not pass the field (None) falls back to this.
    # DEFAULT FALSE (fail-safe: no gateway-side provisioning unless the
    # deployment opts in) — the user's decision was "prompt them for memory"
    # with per-deployment defaults living in configuration.
    enroll_memory_default: bool = False
    # Registry name of the RAG MCP server the memory datasets are provisioned
    # on (the same name the fleet bundle registers, `mm-rag`). The dataset
    # create call resolves THIS row from the mcp_servers registry snapshot —
    # never a free-form URL (SSRF posture: the URL is admin-registered and
    # _check_url-validated at registration; enrollment never takes one).
    enroll_memory_server: str = "mm-rag"
    # Bounded 409-retry: when RAG reports the name taken (a re-redeem or a
    # rare collision), the name is suffixed -2/-3/-4 up to this many EXTRA
    # attempts before provisioning is abandoned (reported, never fatal).
    enroll_memory_name_retries: int = 3
    # --- session distiller (the harness-independent memory pipeline) ---
    # Master switch for the /v1/distill surface. False leaves the router
    # UNMOUNTED (the routes_mcp_self pattern: an off surface 404s like a
    # route that never existed). Even when on, the surface is INERT for a
    # key the backend reports as unattached: the memory server must be an
    # enabled registry row, and the backend's own capability probe
    # (distiller_memory_probe_tool) must answer memory_available + writable
    # for THAT key's credential merge (routes_distill.memory_attached). The
    # gateway does not know the backend's dataset model - a key whose memory
    # is a single header override (mm-rag: X-API-Key over an SSO-managed
    # dataset) is attached exactly like any other.
    distiller_enabled: bool = False
    # Which registered MCP server is THE memory server for the distiller, and
    # which tool writes memories on it (mm-rag: add_memory). Deployment
    # topology, not runtime policy — the admin panel tunes model/scheduling,
    # not which server holds memories.
    distiller_memory_server: str = "mm-rag"
    distiller_memory_tool: str = "add_memory"
    # The cheap capability probe the distiller calls (with the KEY'S OWN
    # credentials) before spending model tokens: answers available/writable/
    # unlocked for the CALLING identity. mm-rag exposes memory_status; a
    # backend without it degrades to tools/list presence checking.
    distiller_memory_probe_tool: str = "memory_status"
    # Fleet-designated summarizer model for distillation. Empty = the
    # calling key's OWN routing (resolve_cascade on auto): tenant-visible
    # cost, profile ordering, tenant budgets. Set a model name to pin a
    # cheap uniform summarizer instead - still settled against the calling
    # key (the distill is real spend, the ledger must see it).
    distiller_model: str = ""
    # Distill output cap (the DSH plugin default maxDistillTokens).
    # 4096 (raised from the plugin's 2048, 2026-10-23): the summary contract
    # targets 300-1200 words of path/command-dense markdown, which alone can
    # pass 2048 tokens -- at 2048 the cap cut two live summaries mid-document
    # (finish_reason="length" with content present) that then shipped whole.
    # The cap only binds when hit, so raising it costs nothing on calls that
    # finish early.
    distiller_max_tokens: int = 4096
    # Reject a distill whose reply hit the max_tokens cap MID-DOCUMENT
    # (2026-10-23, the truncated-write defect): finish_reason="length" with
    # NON-empty content used to pass as a successful distill and was written
    # whole. true (default) raises core.distiller.DistillTruncatedError
    # instead: map-stage parts keep their partial notes (intermediate
    # compression), the FINAL call fails, and the row stays due (with
    # distiller_raw_fallback=false) so a bigger budget or the next sweep
    # produces a complete summary -- no truncated document ever ships. The
    # retry is backoff-gated like every model failure; the log names this
    # knob. false = the pre-fix write-anyway behavior (truncation is silent
    # there -- not recommended).
    distiller_reject_truncated: bool = True
    # Near-duplicate suppression at the memory write (2026-10-23). The dup
    # clusters in the live store are CROSS-SESSION: the same session story
    # re-distilled from parallel DSH threads (sqlhandler deployment distilled
    # 4x from 4 different session ids; hugepages runbook 3x; pricing PDF 3x)
    # -- mm-rag folds only at cosine >= 0.995, far below independent LLM
    # paraphrases. Before writing a project-summary, search the dataset with
    # the document's own text; a highly similar existing document from a
    # DIFFERENT session suppresses the write (the cluster killer); a similar
    # document from the SAME session allows it (the designed re-distill
    # update for continued conversations). Best-effort: probe failures write
    # through.
    distiller_dedup_superseded: bool = True
    # The MCP tool the dedup probe calls (the memory server's search).
    distiller_memory_search_tool: str = "search_memory"
    # Token-containment threshold for "near-duplicate": |hit ∩ new| /
    # min(|hit|, |new|) over lowercase word tokens of the body text.
    # CALIBRATED 2026-10-23 on the live store: sqlhandler near-dup siblings
    # score 0.796-0.828, unrelated topic-siblings 0.222-0.391 -- 0.70 sits
    # in the wide gap between the two populations.
    distiller_dedup_containment: float = 0.70
    # Raw-transcript fallback on a FAILED distill (2026-10-10).
    #
    # true (the historical DSH contract): when a model call fails AFTER the
    # gates passed, write the raw transcript as kind=session_history instead of
    # losing the session. The cost is that the memory store stops being a clean
    # project map: mm-rag CHUNKS the raw transcript, so ONE failed distill can
    # land ~100+ documents of transcript fragments that then dilute recall
    # (measured: 126 such chunks from a single session).
    #
    # false (recommended where the conversation is already retained): log the
    # reason and leave the row DUE, so the next sweep retries it. Nothing is
    # lost because canonical_conversations still holds the conversation -- the
    # memory store simply never receives anything but distilled summaries.
    #
    # Note this only governs the "model was reachable but failed/returned no
    # text" case (DistillModelFailure). A missing model route or memory server
    # (DistillUnavailable) never wrote a fallback and still retries cleanly.
    distiller_raw_fallback: bool = True
    # Per-call upstream deadline for one distill LLM call. The map-reduce
    # chunker bounds the NUMBER of calls; this bounds EACH call - well under
    # the 600s model timeout because a distill is background-quality
    # enrichment, not an interactive turn.
    distiller_llm_timeout_s: float = 120.0
    # Suppress the summarizer model's THINKING TRACE on distill calls
    # (2026-10-20, the "upstream produced no text" defect).
    #
    # A reasoning model (Qwen3.x served by SGLang with --reasoning-parser
    # qwen3, GLM, DeepSeek-R1-class) emits its chain of thought into
    # reasoning_content and the ANSWER into content. The distill call reads
    # content only, so when the thinking trace consumes the whole max_tokens
    # budget the reply arrives 200 OK with content="" - every distill fails
    # while the upstream looks healthy. Measured on the fleet Qwen3.8-27B:
    # 69% of distill calls failed this way at max_tokens=2048.
    #
    # true (default) sends chat_template_kwargs {"enable_thinking": false} -
    # the Qwen3/SGLang switch that skips the trace entirely. Endpoints that
    # do not know the field ignore it (it is a chat-template kwarg, not a
    # sampling parameter), so this is safe on non-reasoning models.
    distiller_disable_thinking: bool = True
    # Wall-clock budget for ONE scheduled distill sweep (all rows). Out of
    # budget, remaining due rows defer to the next housekeeping pass — the
    # sweep shares its task with the retention prunes and must never monopolize
    # the loop (cross-review finding).
    distiller_sweep_budget_s: float = 120.0
    # Attachment-gate / extraction-skip backoff (2026-10-09 stall fix): a row
    # the engine skips (memory gate down, transcript collapsed) leaves the
    # oldest-first due window for this long before it is retried, so a broken
    # dependency can no longer pin the window and starve newer rows. The skip
    # is NOT a distilled marker — the row returns to the due set when the
    # window lapses, so a recovered gate still drains the backlog.
    distiller_gate_backoff_s: float = 900.0
    # Title-request exclusion (2026-10-17). Harnesses fire an auxiliary
    # "session title" model call (DSH: after EVERY human prompt). Those calls
    # are real requests and are served/billed normally, but they are not
    # conversations: capturing them makes the distiller write one bogus
    # "session summary" per prompt, whose entire content is a title string.
    # true (default) = never capture them and never select an already-stored
    # one for distill (core.title_requests owns the detection and its
    # false-positive safety rules). false = the pre-fix behavior, kept as an
    # escape hatch in case a deployment relies on title rows for diagnostics.
    canonical_skip_title_requests: bool = True
    # Minimum characters a DISTILLED memory body must carry before it is
    # written to the memory dataset. 0 (default) = no floor.
    #
    # MEASURED 2026-10-17 on the live store, at MEMORY level (600 memories
    # reconstructed from 1,723 stored chunks — mm-rag splits one memory across
    # several chunk documents, so CHUNK counts are not document counts and
    # analysing them as such inflates every short-document figure):
    #
    #     floor  150 / 200 / 250  -> drops 2 memories (0.3%)
    #     floor  300              -> drops 3
    #     floor  500              -> drops 6
    #
    # Both of the two memories under 250 were title artifacts ("Agent Swarm
    # Short-Term Memory", "Título de sesión de pruebas unitarias ST-MEM" with a
    # memory header bolted on). So a 250 floor is NOT dangerous here — an
    # earlier revision of this comment claimed it would delete "58 real
    # fact-cards", which was wrong: that number came from counting 220-char
    # CHUNK FRAGMENTS (the opening slice of a multi-chunk memory) as if each
    # were a complete short card.
    #
    # The default stays 0 anyway, for a different and honest reason: the floor
    # is nearly REDUNDANT with the title guard above. The only two memories it
    # would catch are exactly the ones canonical_skip_title_requests now
    # prevents at capture time. Keep it as an optional second net (150 is the
    # safe value), not as the primary defence. Tune only with a measurement.
    distiller_min_doc_chars: int = 0
    # --- observability ---
    metrics_enabled: bool = True
    # Whether /metrics is publicly mounted. /metrics is served only when
    # metrics_enabled AND metrics_public (default False) — the chart sets
    # PCAI_LLM_METRICS_PUBLIC=true when metrics.enabled, so scrapes keep
    # working; without it, /metrics is not mounted at all.
    metrics_public: bool = False


# The two client-visible completion-cap spellings an OpenAI-compatible body
# can carry. Both must be clamped (audit F5, 2026-10-29): max_completion_tokens
# is the modern field and bypassed the per-model ceiling entirely.
_MAX_TOKEN_CAP_KEYS = ("max_tokens", "max_completion_tokens")


def clamp_max_tokens(
    body: dict,
    model: str,
    ceilings: dict[str, int],
    *,
    context_limit: int | None = None,
) -> dict:
    """Lower `body["max_tokens"]` / `body["max_completion_tokens"]` so the
    attempt can actually be ADMITTED; never raise either.

    THE single clamp used by every upstream-forwarding site (routes_proxy's
    non-streaming, streaming and relay paths, plus toolrelay's per-iteration
    body) — one implementation so the sites cannot drift.

    THE RULE IS AN INEQUALITY, NOT A CONSTANT (2026-10-29). An upstream admits
    a request only when `prompt_tokens + max_tokens <= max_model_len`. The
    ceiling map encoded the SECOND term and silently froze the first at
    whatever prompt size the operator imagined: G2's `Qwen3.8-27B: 196608`
    against a 262144 window assumes a prompt <= 65536, while a DSH agent turn
    is 81515-92912 prompt tokens (its MCP tool catalog is the bulk), so every
    Qwen-served turn computed 196608 + ~85000 and was rejected with a 400
    BEFORE sampling. Given `context_limit` — learned from the upstream's own
    /v1/models card by core.context_window — the cap becomes
    `window - estimated prompt - margin`, and the same request asks for ~160k
    instead of dying.

    `context_limit` is OPTIONAL and fail-open: None (window not learned yet,
    the normal case on a fresh pod) reproduces the ceiling-only behaviour
    byte-for-byte. The operator ceiling survives as a COST policy; when both
    apply the TIGHTER one wins, and a clamp never raises what was asked for.

    Contract (hot path — this runs on EVERY proxied request):
      * returns a NEW dict when a clamp is needed; the caller's `body` is
        NEVER mutated (the ledger settle and the admission estimate read it
        afterwards, and must keep seeing the CLIENT's numbers);
      * returns the SAME object, zero-copy, whenever nothing needs to change:
          - `model` has no ceiling entry (the common case: opt-in feature);
          - NEITHER cap key is present (nothing to clamp);
          - the entry is 0/negative (ignored, fail-safe) or not a real int
            (a malformed map value must not mute the model);
          - a cap value is not an int (bool excluded — `True` is not a
            token count) or not positive: the estimator already guards
            non-numeric values, and clamping them here could only make
            things worse;
          - the value is already <= the ceiling (a cap never RAISES a small
            client value, and equal is a no-op);
      * everything else in the body is byte-identical — only the cap key(s)
        that actually needed lowering are replaced.

    BOTH SPELLINGS (audit F5, 2026-10-29): `max_completion_tokens` is the
    modern OpenAI cap field and every current client library emits it, so a
    clamp that only knew `max_tokens` was trivially bypassed — the 400 it
    exists to prevent came back with the ceiling configured and the client
    sending 999999 under the new name. Both keys are clamped; a body carrying
    both gets both lowered (the upstream honours the field it knows).
    """
    # Lazy import: core.context_window is import-light by design, but going
    # through `pcai_llm.core` at module scope would execute the package
    # __init__ (which pulls budgets -> config) and cycle back into this
    # module mid-definition. One sys.modules lookup per call is the price.
    from .core.context_window import completion_cap, estimate_context_tokens

    ceiling = (ceilings or {}).get(model)
    # bool is an int subclass: True would read as ceiling 1 and clamp every
    # request to one token — reject it with the other malformed entries.
    if not isinstance(ceiling, int) or isinstance(ceiling, bool) or ceiling <= 0:
        ceiling = None
    if ceiling is None and context_limit is None:
        return body
    # Solved per REQUEST, not per model: the same virtual model needs a
    # different cap for a 700-token prompt and an 85000-token one.
    estimate = estimate_context_tokens(body) if context_limit is not None else 0
    out = body
    for key in _MAX_TOKEN_CAP_KEYS:
        value = body.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            continue
        cap = completion_cap(
            context_limit=context_limit,
            est_prompt=estimate,
            requested=value,
            ceiling=ceiling,
        )
        # None = no opinion (window unknown, or the PROMPT alone overflows and
        # no completion cap can rescue it — the candidate gate owns that case).
        if cap is None or cap >= value:
            continue
        if out is body:  # first clamp: copy once, never mutate the caller's dict
            out = dict(body)
        out[key] = cap
    return out


# database_url is sourced from env at runtime (pydantic-settings), which
# the constructor stub cannot see — hence the narrow ignore below.
settings = Settings()  # type: ignore[call-arg]
