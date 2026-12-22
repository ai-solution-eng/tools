# Features — pcai-llm-gateway

One gateway, three surfaces (`/v1` OpenAI-compatible proxy, `/mcp` federated
MCP, `/admin` control plane) and one Postgres control plane behind them.
Endpoint-by-endpoint request/response shapes live in
[`API.md`](API.md); this document describes how each mechanism actually
behaves and why.

## Budget semantics

Budgets are **ledger-derived**: a budget row says (key, model, period,
limit); the spent amount is a SUM over `usage_ledger` in the window. There
is no "remaining" column — no read-modify-write, no check-then-act race.

- **Two kinds**: token budgets (`budgets.limit_tokens`) and USD cost budgets
  (`cost_budgets.limit_usd`), both (key, model-or-`'*'`, period ∈
  `day|week|month|quarter|year`, UNIQUE per triple). A key may carry several; every
  matching budget must have headroom or the call is refused — whichever
  limit hits first stops the key. USD budgets are gate-checked post-paid
  (`spent >= limit`): an in-flight request's true cost is known only after
  the response, so overshoot is bounded by one response.
- **Off-peak-aware sums**: budget spend is FRACTION-WEIGHTED
  (`SUM(col * billing_fraction)`) — a row settled inside a low-demand
  off-peak window consumes only its fraction of budget, while the ledger
  keeps TRUE tokens/cost for audit (see [Off-peak billing](#off-peak-billing)).
  With the feature off every row carries fraction 1.0 and the math is the
  plain SUM.
- **Settle-after**: the gate runs **before** the upstream call (with a
  len//4 token estimate) and the **real** usage is settled into the ledger
  after the call — `ok`/`error` both consume, `budget_exceeded`/
  `rate_limited`/`cache_hit` rows do not (cache hits are free). Streaming
  settles in the generator's `finally` (the only hook that fires on both
  the happy path and client disconnects, shielded against cancellation so
  aborted streams still count).
- **Overshoot trade-off**: concurrent requests may overshoot a limit by
  their own in-flight usage — the correct trade, since strictness would
  mean serializing every call on a lock.
- **Visibility**: `X-Budget-Warning: <80|95>% of a period budget consumed`
  on responses (including the relay stream) when a matching budget crosses
  80%/95% — pure visibility, never a refusal. The band is the TIGHTER of the
  key's own allocation and the enrollment's TEAM envelope: a team pool at 95%
  is "about to run out" even when the key's own allocation has room.
- **`GET /v1/models` capacity projection**: every registered entry carries
  `pcai.capacity = {ok, remaining_tokens, blocked_by, warn}` for the CALLING
  key. `ok` means "the ADMISSION GATE would admit this", not merely "spent <
  limit": the per-key verdict (charged with the admission estimate) and the
  team envelope (per-model caps, pooled outer bound, overflow swallow) are the
  SAME evaluators `check_budgets` runs, so visibility cannot drift from
  enforcement. Routing pseudo-model entries carry the WINDOWED form —
  `{ok, warn, candidates: {ok, blocked}, blocked_by?}` over their
  floor..ceiling ladder — so a picker can render "Unavailable to you" and "You
  are about to run out" without guessing. Fail-open: a budget-table fault
  degrades to `ok: true` / `warn: 0` (the previous listing), never to an
  empty one.
- **Cached-token budget discount** (`settings.cache.metering.budgetExemptFraction`,
  default **0.9**): prompt-cache hits are discounted against day/week/month
  TOKEN budgets (0.9 = one-tenth weight, 1.0 = fully exempt, 0.0 = legacy
  full count). USD cost budgets are unaffected — the cache is already priced
  at `cached_per_m`, so discounting there too would double-count the same
  saving.

## Unit-aware pricing (billable units)

A token estimate is the wrong unit for some models — a voice model bills
audio SECONDS, and pricing it per token meant pricing a guess. `model_costs.unit`
(`token | char | second | image | request`, default `token`) names what a
model actually sells; `usage_ledger.billable_units` / `unit_kind` record what
a request was billed IN.

- **`token` keeps the legacy arithmetic byte-identically** (per-1M-token
  input/output/cached prices) — upgrading never changes an existing site's
  bill.
- **Voice duration**: ASR prefers `?duration=` on the request, then the
  `X-PCAI-Duration` header, then the upstream's reported duration, clamped
  into a documented compression envelope (a client could under-report
  otherwise); TTS uses the upstream's duration when present. The fallback
  heuristics (`settings.audio.ttsCharsPerToken` 4, `settings.audio.asrTokensPerSecond` 3.0) price
  models still on `token`.
- **Routing settles its own rows**: the routing/decision model's pick
  (`status='routing'`, gated by `routing_charge_enabled`) is priced and
  visible in chargeback, and deliberately OUTSIDE every budget SUM — the
  router's cost of choosing is fleet overhead, not a tenant's spend.

## Default prices for un-priced models (opt-in)

A model with no `model_costs` row ledgers `cost_usd` NULL, and every USD budget
SUM ignores NULL — so a model nobody priced consumes no budget at all. That is
the gap `cost_fallback_per_m` half-closes with ONE flat token rate, which a mixed
fleet cannot use: a chat model and an embedder differ by an order of magnitude,
and a voice model is priced per second.

- **`settings.models.costDefaultsEnabled`** (env
  `PCAI_LLM_COST_DEFAULTS_ENABLED`, **default false**): when ON, a model with no
  price row bills at its registry **model_type**'s default rate. OFF is the
  historical NULL/fallback path byte-identically — this is a billing-behaviour
  change (models that consumed no USD budget start consuming one, which can 429
  a tenant after an upgrade), so it is opt-in like every other behaviour knob.
- **Shipped rates** (`core.costs.DEFAULT_RATES_BY_TYPE`, per 1M units):
  chat 0.15 in / 1.0 out / 0.03 cached; embedding 0.02 in; reranker 0.10 in;
  decision 0.05 in / 0.005 cached; voice 20 per 1M **seconds**. Embedding,
  rerank and decision models emit no completion tokens, so their output rate is
  0 — no fabricated completion charge.
- **The table holds OVERRIDES, the code holds the rates.** The console
  (Usage & cost → "Default prices by model type") shows the EFFECTIVE table with
  a `source` column (`shipped` | `override`); clearing an override returns that
  type to the shipped rate — it never leaves the type unpriced, and no seed
  INSERT at boot means a cleared override is not resurrected on restart.
- **Precedence, most specific first**: exact `model_costs` row → the model's
  type default → `cost_fallback_per_m` → NULL.
- **Units are honoured, never converted**: a `second`-priced default is applied
  only when the billed unit matches (the same guard a real row gets);
  `stored_unit()` reports the default's unit, so the settle path's
  token-estimate branch keeps billing a defaulted model instead of NULLing it.
- **Visibility**: the startup warning splits the two cases — models covered by a
  default are named with the type they bill at, and only the genuinely NULL ones
  are called UNPRICED. `GET /admin/costs/defaults` reports `enabled`, the
  effective table and the live `covered` list.

## Rate limits

Independent of budgets: **fixed-window RPM/TPM per key** in the
`rate_windows` table (1-minute windows), incremented **atomically** via
`INSERT ... ON CONFLICT DO UPDATE ... RETURNING` on every accepted request.
Limits come from the key record (`rate_limit_rpm`, default 60;
`rate_limit_tpm`, default 100 000). A monthly token budget does not stop a
10k-RPM runaway agent — the 1-minute window does. Over-limit requests are
refused (429, `Retry-After`) and ledgered as `rate_limited`; admitted calls
carry `X-RateLimit-Remaining-Requests` / `-Tokens` so OpenAI-compatible SDK
clients back off natively. Flat-surface MCP tool calls (0 tokens) consume the
RPM axis only — TPM is blind to them. Relay-executed tool SUB-calls do not
re-charge RPM or TPM: the relay request itself was admitted through the
RPM/TPM gate and its tool calls are part of that one request (charging each
tool call was write amplification on the hot rate_windows row, not admission
control — audit 2026-12-21 P2-12).

- **Cached tokens leave the window** (`settings.cache.metering.excludeCachedTokens`, default
  true): the settle refunds what the upstream served from its prefix cache,
  so a warm conversation is not double-charged against TPM for tokens the
  model never recomputed.
- **Admission-time cache prediction** (`settings.cache.metering.predictCached`, default
  **off** — it changes admission behaviour, so it is per-site): the refund
  above is post-hoc and cannot influence a decision already made, and a long
  call settles in the window AFTER the one it charged — a single 800k-token
  context charged ~808k at admission and was refused before the upstream
  reported that ~780k of it was prefix-cached. Prediction discounts the
  admission charge by the key's OWN measured cache ratio — scoped per
  (key, model), because chat pools run 94-99.7% prefix-cache hits while
  embedding/reranker pools sit near zero and a blended ratio mis-prices both.
  A key with no history pays the full estimate — no bypass for new keys.
- **Settle-time reconciliation** (`settings.cache.metering.predictReconcile`, default on):
  `charged + (true_billable − charged) == true_billable` — prediction only
  decides WHEN tokens are charged, never HOW MANY. A caller that busts its
  own cache (a nonce defeats the prefix cache) pays the real cost at settle,
  bounding the bypass to one cheap admission per window; the refund and the
  reconciliation are mutually exclusive (running both would double-count the
  cache).
- **A refused request releases its token charge**: the admission upsert
  increments unconditionally before comparing (it must, to be atomic), and
  the rejection path used to keep the charge — every 429 raised the odds of
  the next one for the rest of the minute. Now the charge is released; the
  REQUESTS counter deliberately is not — that is the anti-hammer axis.

## Key model

- **Generation**: `hllm-` + 32 random bytes (urlsafe) — ~256 bits.
- **Storage**: SHA-256 hash only (`key_hash`, UNIQUE); the first 10 chars
  are kept as `key_prefix` for UI display. **Plaintext is returned exactly
  once at creation or rotation and never recoverable.**
- **Scopes**: `scopes TEXT[]` — `{proxy, mcp}`; a request is 403 if
  it needs a scope the key lacks. (`admin` was never required by any route and
  was removed from the valid set on 2026-12-21; legacy rows carrying it are inert.)
- **`allowed_models`**: empty = all registered models; non-empty = a hard
  boundary (also intersected with profile cascade orderings — ordering
  entries the key may not use are skipped, not denied).
- **`max_concurrent`** (default 0 = unlimited): caps the key's simultaneous
  in-flight requests — RPM/TPM bound request *rate*, this bounds
  long-lived streams. The live count is per-process (per pod); the slot is
  held for a stream's lifetime and released on every exit path.
- **`relay_default`**: when TRUE the tool relay engages WITHOUT the client
  sending `X-PCAI-Execute-Tools` (for off-cluster consumers whose cluster
  MCPs are external to them). Three-state per request: the header always
  wins (`1` forces on, `0` opts out); absent → the key default. The global
  kill switch (`PCAI_LLM_TOOL_RELAY_ENABLED=false`) wins over everything.
- **Lifecycle**: `expires_at` and `revoked_at` are enforced at every
  authentication (fail closed — unknown/revoked/expired → 401). **Editing**
  is `PATCH /admin/keys/{id}` in place — name, scopes, models, limits,
  concurrency, expiry (explicit JSON null clears), relay default — live
  immediately (keys are read from Postgres per request); hash/prefix are
  never editable. **Rotation** (`POST /admin/keys/{id}/rotate`) is a
  server-side one-call flow — see the next bullet.
- **Rotation**: `POST /admin/keys/{key_id}/rotate` mints a NEW key with the
  SAME name and attributes copied verbatim from the old row (scopes,
  allowed_models, RPM/TPM, `max_concurrent`, `expires_at`, `relay_default`),
  then revokes the old one — create-first-then-revoke, so every partial
  failure OVER-provisions (a crash between the two writes leaves both keys
  live; the reverse order could strand every client of the old key on 401s
  with no replacement in hand, since the plaintext only ever exists in the
  create response). Fail closed: unknown id → 404; an already-revoked key
  refuses to rotate (409) BEFORE any write — a revoked row is audit
  history, not a live credential to re-issue from. The 201 returns the full
  plaintext ONCE (`{id, key, key_prefix, old_key_id, old_revoked,
  grants_copied, creds_copied, budgets_copied}`; the DB keeps only the
  SHA-256 hash and the plaintext is never an INSERT parameter — no recovery
  path). The server CARRIES OVER the key's identity rows onto the new id in
  one INSERT..SELECT each, verbatim: the `mcp_tool_acls` grant rows
  (federation grants, allow AND deny — the 2026-09-18 incident fix), the
  `mcp_server_creds` per-server credential-override rows (the memory
  dataset/password identity — losing them forced re-entering them after
  every rotation), and the budget LIMIT rows (`budgets` + `cost_budgets`,
  ON CONFLICT DO NOTHING — a raw-API rotate used to leave the fresh key
  with no budget rows at all, i.e. unlimited; the console's post-rotate
  budget re-POST stays as an idempotent no-op). **Spend survives rotation**:
  the new key inherits `spend_ancestors = old.spend_ancestors || [old.id]`,
  and the budget gates + console budget view sum ledger rows over the whole
  lineage (`key_id = ANY(spend_ancestors || id)`), so rotating can never
  reset an in-window period budget — the SSO self-mint rotation
  budget-reset bypass (a user-rotatable key resetting its own counter
  indefinitely, fixed 2026-10-09). Calendar windows are NOT carried: the
  in-window counter survives, day/week/month boundaries reset normally.
  RPM/TPM counters still reset on rotate (1-minute burst windows). Console
  UX: one shared show-once reveal at create and rotate ("Shown only once —
  copy it now; it cannot be recovered.") with one-click copy, and the keys
  list stays prefix-only with a muted full-key-shown-once hint — the old
  client-side reissue flow (a renamed copy that kept the old key alive) is
  removed.
- **Key material** appears in no projection, ever; the ledger references
  revoked keys so history stays attributable.
- **`stream_pcai_events`** (per-key, default TRUE — RFC-PER-KEY-STREAM-EVENTS):
  relayed streams carry the in-stream `{"pcai": …}` SSE telemetry events by
  default (the console's live rendering depends on them), but those events
  are not valid OpenAI chunks — strict validating clients (opencode
  @ai-sdk/openai-compatible, clearwing openai-py ≥ 2.45) abort the stream on
  the first one. A key flipped OFF (create body or `PATCH /admin/keys/{id}`,
  console: Keys ▸ edit, `no-events` pill on flipped keys) gets a byte-clean
  spec-compliant stream: chunks, `reasoning_content`, the standard
  `include_usage` chunk, the `{"error": …}` envelope, `[DONE]` and keepalive
  comments — the telemetry is suppressed, nothing else changes. Per request
  the header `X-PCAI-Stream-Events: 1|0` overrides the key default (same
  three-state shape as `X-PCAI-Execute-Tools`; there is deliberately NO
  global kill switch — the key default + header are the whole surface).
- **Token shadow-keys** (identity Phase B; `PCAI_LLM_TOKEN_SHADOW_KEYS`,
  chart key `settings.auth.tokenShadow.enabled`, default OFF): a first-seen VALID
  IdP token subject lazily provisions user + ledger key
  (`bound_via='token-shadow'`, scopes proxy+mcp) so usage attribution
  keeps its `key_id` anchor when callers authenticate with short-lived
  tokens instead of virtual keys. Limits come from
  `settings.auth.tokenShadow.rateLimitRpm` / `.rateLimitTpm`
  (defaults 60 / 100 000 — config-sourced; the console can tighten them
  per key afterwards, exactly like enrollment-created keys); shadow keys
  are created under `settings.auth.tokenShadow.tenantId` (REQUIRED with the
  flag — without a tenant the flag is inert) named
  `settings.auth.tokenShadow.keyName` (`token-shadow`). Lookup is
  UNIQUE (idp, subject) → newest non-revoked shadow key. Off = tokens
  validate but never provision (the anonymous-fp posture).

## Tool-use relay (server-side agentic loop)

- **What**: `X-PCAI-Execute-Tools: 1` on `/v1/chat/completions` (or a key's
  `relay_default`) makes the gateway EXECUTE the model's tool calls
  in-cluster — against the key's MCP grants — and feed results back,
  looping until the model answers or a guard trips. The whole loop runs
  in-cluster; only the final answer + tool events cross to the client.
  Latency win: no VPN round-trip per tool call.
- **Tools**: named `<server>__<tool>`; with the relay on, the tools array
  is INJECTED from the key's effective grants — exactly its HELD pairs (the
  profile's live-grant presets ∪ its own ACL rows; the `explicit` grant mode
  is the shipped default — the profile IS the envelope, and a withheld server
  is invisible and uncallable no matter what scopes the key carries). The
  legacy opt-in `scope` mode re-adds every policy-admitted tool of enabled
  servers for mcp-scoped keys — only for deployments that grant mcp scope
  deliberately. Default-deny holds INSIDE the loop: a tool
  the key lacks is reported to the model as denied, never executed. The
  relay executor re-enforces the per-server tool policy (the relay request's
  own RPM/TPM admission already charged the key's window; tool sub-calls do
  not re-charge it) — the automated path is never a policy bypass.
- **Guards** (AgentBuilder lessons, ported): max iterations (16 — one
  iteration is ONE model round, which may batch several parallel tool calls,
  not one tool call; sized for serial research turns: search + a fetch per
  page + synthesize; the cap bounds ONE user turn's relay loop — a
  handback-continuation request resumes the turn's counter, a fresh user
  message resets it), wall-clock
  cap (`settings.relay.wallClockS` — chart default 900 s, clamped in
  code to the upstream timeout minus the 30 s
  ingress headroom so a burned budget still closes the stream before the
  VS deadline), identical-call loop detection (abort + one clean wrap-up
  pass without tools), and a **ledger settle for every model call AND every
  executed tool call** (model rows via `chat` with observed upstream usage;
  tool rows as 0-token `mcp:<server>:<tool>` rows). A mid-relay budget
  re-gate stops the loop cleanly on exhaustion — iterations 2..N are new
  model calls the pre-loop gate never saw.
- **Bounded retry-once** (`settings.relay.callRetries`, default 1): a bounded
  model call that expires on timeout retries once PER TURN when the
  remaining wall clock affords another attempt (≥ 10 s) — the retry budget
  comes OUT OF the remaining wall clock (the guard deadline never moves,
  so the stream always closes cleanly before the ingress timeout);
  accumulators reset per attempt, each attempt settles its own ledger row,
  and a second timeout falls through to the unchanged clean close. `0`
  restores the immediate clean-close behavior. The wrap-up pass is never
  retried.
- **SSE protocol**: intermediate steps stream as
  `data: {"pcai": {...}}` events — `thinking` (reasoning deltas),
  `iteration` (intermediate text), `tool_call`/`tool_error` (server, tool,
  ok, ms, `args`, truncated `result`), `guard`, `model_usage` — then the
  final answer as one normal OpenAI `chat.completion.chunk` and `[DONE]`.
  The `X-PCAI-Relay: streaming` response header marks the mode. The chat
  UI renders tool steps as expandable chips (args + result preview) and
  thinking inline. A key with `stream_pcai_events=false` (or a request
  carrying `X-PCAI-Stream-Events: 0`) gets the same turn WITHOUT the
  `{"pcai": …}` events — a byte-clean OpenAI-spec stream for strict
  validating clients (see Key model).
- **Tool-result compression** (`X-PCAI-Compress-Tools: 1|0|shadow`,
  default OFF): deterministic, model-free selection over oversized tool
  results. A recognised kind (JSON array, NDJSON, logs, search output, diff)
  keeps its signal — error records, statistical outliers, boundary context,
  ERROR/stack-trace/summary lines, first matches per file, changed lines —
  and drops the redundancy; unknown shapes, small results (< 4,096 chars) and
  marginal savings (< 15%) pass through untouched. The original is stored
  under its content digest and the marker tells the model to call the
  synthetic `pcai__retrieve` tool (offered on every iteration of an ON turn,
  so the tool list is stable and the cached prefix survives). No LLM, no
  network, no second request: the transform is a pure function of the text,
  which is what makes it cache-safe and cheap enough for the request path.
  `shadow` reports the saving via `pcai.compress` events without rewriting.
  A store failure fails the COMPRESSION, not the turn (the original passes
  through). Retention is `settings.relay.compress.storeTtlS` (0 disables reclamation).
- **Request semantics**: the relay pre-flight (grants check) runs BEFORE
  the gates — a grantless relay request cannot leak its concurrency slot —
  and a catalog fetch per granted server happens before the first token
  (bounded at 15 s; a hung MCP server delays TTFT once, not 600 s).
- **Request-body opt-in** (OpenAI-idiomatic, no custom header):
  `tools:[{"type":"mcp","server"?:"…","require_approval"?:"never"|"always"}]`
  engages the relay per request (default), narrowed to `server` when
  present. `require_approval:"always"` is the human-in-the-loop mode: the
  granted catalog is exposed as plain OpenAI function tools (with the
  upstream `inputSchema`s) and the model's `tool_calls` are returned
  UNTOUCHED for the client to execute — the gateway never runs them.
  mcp-type entries are stripped from the payload forwarded upstream; an
  explicit `X-PCAI-Execute-Tools: 0` still wins over a body execution
  request (loud 400, not a silent ignore).
- **Tool surface modes** (`settings.relay.surface`, default `hybrid`):
  the offered tool list is a compact discover-then-call catalog (~4.6-6k
  tokens for the whole 10-server/111-tool fleet, ~2-3k for one server)
  instead of every full definition — exposing all of them cost 34,459 prompt
  tokens per relayed request and made tool SELECTION a 111-way choice.
  `full` re-offers every definition, per site, for a client that cannot
  discover-then-call.
  The discovery tool (`pcai_tools`) answers three actions: `list` (the server
  directory), `describe` (one server's full schemas — which also PROMOTES that
  server so its tools become directly callable for the rest of the
  CONVERSATION: the promoted set is stored per (key, conversation) for
  `settings.relay.promoteTtlS`, default 3600 s (1 hour; `0` = per-request, the
  pre-2026-12-01 behaviour), because a client step that ends in a handback is
  a NEW request and used to restart at meta-tools-only; grants are re-read on
  every request, so a remembered server that was de-granted contributes no
  tools) and
  **`search`** (2026-11-23): BM25 over server name, tool name and description,
  returning the top `tool_search_max_results` candidates (chart:
  `settings.relay.toolSearchMaxResults`). Search
  exists because `describe` is keyed by SERVER: finding "the tool that deletes a
  dataset" used to pull a whole server's catalogue into context. It is pure
  local ranking — no network, no new dependency, and it does NOT promote, so a
  search costs a few candidate lines and the model still `describe`s the server
  it picks. `toolSearchMaxResults` of 0 (or less) disables the action with an
  explicit error rather than an empty result, because an empty result reads as
  "no such tool" and sends the model hunting. `list` and `describe` are
  byte-identical to before.
- **Rendered call deltas** (`settings.relay.renderDeltas`, default off;
  needs request header `X-PCAI-Relay-Deltas: 1`): each in-cluster tool call
  is re-emitted as a NATIVE OpenAI `tool_call` delta stamped
  `pcai.relay: true` — the stamp is what blocks an executing stream client
  from double-running the call (the hazard that keeps
  `settings.relay.streamWireTools` default-off; see DEPLOYMENT.md § values →
  environment variables for the incident). `settings.relay.renderIndexBase`
  (1000) keeps delta indexes clear of the model's own tool indexes.

## Tool-definition pinning (rug-pull defence)

An MCP server can rewrite a tool's `description` or `inputSchema` AFTER the
operator approved the grant. The ACL admits the NAME, so the model is then
offered a definition nobody reviewed — and a rewritten description is an
instruction channel straight into its context. This is the "rug-pull" class in
the OWASP MCP guidance.

- **What is pinned**: a 16-hex sha256 over a canonical JSON encoding of
  `{name, description, inputSchema, annotations}` (`core/tool_pin.py`,
  pure and I/O-free). Sorted keys and whitespace normalisation make the digest
  stable across runs and dict ordering; `annotations` is included because
  `destructiveHint`/`readOnlyHint` are exactly what a rug-pull would flip.
  The relay catalog carries all four fields (`api/routes_proxy._relay_catalog`)
  so the pin covers the whole definition, not just its prose.
- **When it is observed**: once per relay request, at the catalog → offered-surface
  boundary (`toolrelay.pin_catalog_with_verdicts`). The verdict is
  FIRST_SEEN / MATCH / CHANGED per `(server, tool)`. **Pins are PERSISTENT**
  (2026-11-23): they live in the `tool_pins` table, so a pod restart does NOT
  re-record a definition — an approval survives a restart, and so does a
  CHANGED verdict. A process that could not READ the table at boot degrades to
  in-memory pinning for its lifetime and refuses to overwrite what it could not
  read (writes are disabled rather than risking a silent re-approval).
- **Modes** (`tool_pin_mode`): `off` inert; `warn` logs the old → new digest
  and keeps offering the tool; `block` drops the changed tool from the
  OFFERED surface **and** refuses the call at dispatch
  (`toolrelay.pin_dispatch_refusal`). Both halves matter — the offer alone is
  bypassable by history replay, where the model names a tool it saw in an
  earlier turn. A refusal is an ordinary `role=tool` error naming
  `server__tool` and both digests, so the relay loop keeps iterating. Unknown
  values fall back to `warn`: a typo must neither silently disable the defence
  nor block every tool.
- **A VANISHED tool is a rug-pull too.** Dropping a definition from
  `tools/list` used to leave the call ungated — the ACL admits by NAME, so a
  server could pin D1, rewrite to D2 and then simply stop listing the tool,
  and the executor would run D2 forever. In `block` mode a tool that this
  store has pinned, that this turn's grants expect, and that the listing no
  longer carries is refused at dispatch ("vanished from the listing since this
  grant approved it") and reported during the offer pass. A tool that was
  NEVER pinned still dispatches: the defence must not break a first run.
- **Re-approving a changed definition — the admin console is the primary lever**
  (2026-12-18). A DURABLE pin is also a trap — a server that legitimately ships a
  new description stays refused until an operator re-approves it. Open the
  **admin console → MCP servers → Tool-definition pins**:
  - **List pins** shows the union of the durable rows (`tool_pins`) and the live
    in-process pin store, so the operator can see whether the two agree:
    `synced` (both sources, same digest), `memory_only` (no durable row),
    `db_only` (durable row, not held by this process — e.g. a sibling replica's
    pin) or `diverged` (both, different digests; the DB row is the durable
    approval, so `approved_fingerprint` prefers it). Each row shows the approved
    fingerprint, first/last seen and, when **check live definitions** is on, the
    digest of the definition being served right now plus its verdict: `match`,
    `changed`, `vanished`, `unavailable` or `unregistered`. The check re-fetches
    each pinned server's live listing (10 s per-server timeout, at most 6 in
    flight, 45 s overall deadline), read-only; one unreachable or slow server
    marks only its own rows `unavailable` and never fails the rest of the list.
    It is a snapshot: the next relay observation may use a listing cached for up
    to ~2 min, and clearing a pin also drops the serving replica's cached
    listings. The API also reports `durable` /
    `persistence_ok` / `db_ok`, so a degraded boot (in-memory only) is visible
    rather than silently looking durable.
  - **Re-approve** (`re-approve` on one row, or `Re-approve all…`) deletes the
    durable row(s) AND forgets the same key(s) in the serving replica's live
    store (durable first: if the DB delete fails the request returns 503 and
    memory is left untouched, so a failed durable delete cannot leave memory
    cleared while the DB row survives). Re-approve-all is irreversible and
    requires an explicit confirmation on top of the button. Both forms are
    audited as `tool_pin.clear` (target or `all`, rows deleted, memory entries
    removed, mode, `ok`; a failed DB delete is audited with `ok:false` and
    `db_error` before the 503). A successful clear also drops the serving
    replica's relay and `/mcp` listing caches so the next observation reads the
    definition actually served instead of re-pinning a stale cached one.
  - **No restart is needed on this build, and the clear converges across replicas.**
    G2 runs two replicas; clearing DB + memory on the replica that served the
    request must not leave its sibling refusing from a stale in-memory pin. (The
    deployed v4.9.2 image predates this change and still needs a restart after a
    DB-only clear; a replica whose pin store degraded at boot also keeps its
    in-memory verdicts until restarted.) Before any pin
    REFUSAL is issued — a `CHANGED` verdict, a `VANISHED` tool, a cold-cache
    unverified pin, or a no-verdict fallback in the relay and `/mcp` gates —
    each replica re-reads the durable approval record through a rate-limited
    full reconcile (`REFRESH_MIN_INTERVAL_S = 2.0`). If the durable pin is gone,
    the recheck drops the refusal: a CHANGED observation becomes FIRST_SEEN and
    saves the served digest, and a vanished/cold-cache call is allowed to
    dispatch. If the DB digest equals the served definition the observation is
    MATCH; if the DB row still holds a different digest the refusal stands
    against the DB digest. A degraded store (boot load failed / no durable
    backend) or the cooldown keeps the current in-memory verdict — fail-safe on
    the refusal side. Reconcile replaces memory pins with DB truth, so a
    clear-all propagates too. The same rate-limited durable read also runs
    before trusting a MEMORY MISS as FIRST_SEEN: a pin a sibling created after
    this replica loaded is adopted (MATCH if it holds the served digest, CHANGED
    against it if not) instead of being overwritten. FIRST_SEEN's durable write
    is tracked as unconfirmed until it lands, so a pending or failed save is
    never mistaken for an operator clear. A refresh FAULT — or a COOLDOWN /
    lock-busy skip — leaves CHANGED refusing and records/persists NO memory
    miss: the miss is offered for that observation only (fail-open-on-fault),
    and the next observation past the cooldown retries the read and adopts a
    sibling's durable row (an OLD row turns it into CHANGED) instead of
    overwriting it. The next observation records the served definition as
    FIRST_SEEN on current builds. (`tool_pin_ttl_s > 0` is an opt-in auto-expiry:
    an expired pin re-records the next observed definition as FIRST_SEEN; G2
    keeps it 0.)
  - **Frozen prefixes keep their frozen offer.** A conversation whose
    offered-tool array was rendered while the tool was withheld keeps that
    frozen array for the prefix-freeze TTL (7 d by default). The dispatch gate
    still allows the call by name once the pin is cleared; a new conversation
    sees the re-approved tool in its offer again.
  - **No automatic re-approval.** The server cannot approve its own rewrite:
    ONLY an operator clear — via the console, the CLI, or a durable row an
    operator deleted/changed — turns a changed definition into an approval
    (absent row → FIRST_SEEN; row updated to the served digest → MATCH). A
    pending/failed FIRST_SEEN save and a refresh fault cannot overwrite the
    durable approval (above); while the durable read is not succeeding (fault or
    cooldown skip), a memory miss is offered for that observation only and the
    next read adopts a sibling's durable row instead of overwriting it. In
    `warn` mode a `changed` definition is logged and still offered; `off` does
    not observe or enforce pins at all.
  - **The CLI is still supported** (`scripts/tool_pin_admin.py`), for scripted
    or break-glass use: `python scripts/tool_pin_admin.py list` prints every
    durable pin — server, tool, fingerprint, first_seen, last_seen — so the
    digest being retired is READ before it is retired; `... clear --server S
    --tool T` deletes ONE row, so the next observation of that tool is
    FIRST_SEEN and the definition being served is approved; `... clear --all
    --yes` is the fleet-wide version (irreversible, so it needs the explicit
    `--yes`). It reuses the store's own SQL constants and refuses to guess a
    target (a half target or a mixed `--all --server` ask is a usage error), and
    it FAILS LOUDLY: exit 2 when the database is not configured or the DSN is
    invalid (the gateway HTTP URL is not a Postgres DSN), exit 1 when it is
    unreachable or `tool_pins` is missing — never an empty list that reads as
    "no pins". It needs a **Postgres DSN** — `PCAI_LLM_DATABASE_URL` (e.g.
    `postgresql://…`) or the full `PCAI_LLM_DB_*` set, the gateway's own
    database config — NOT the gateway HTTP URL, and `scripts/` is not baked into
    the gateway image, so run it from a checkout that can reach the database (or
    copy it into the pod yourself). On current builds a clear through the DB
    (including any row an operator deletes or changes out of band) is picked up
    by the same refresh-on-refusal reconcile, so a restart is no longer
    required; restarting remains a valid fallback, and the only way to pick up a
    clear on a build without the DB recheck.
- **Fail-open on fault**: a fingerprint error or a missing verdict for an
  unpinned tool dispatches the call. A DB read fault during a pin re-read follows
  the same rule for a memory miss — the observation is offered, but nothing is
  recorded or persisted until a durable read succeeds (so a fault cannot
  overwrite an approval it could not read). A pinning bug must never break a turn.

## Tool-result injection screening

The gateway is the only component that sees every MCP tool result before it
re-enters the model. `core/guardrails.py` covers user text pre-call and
assistant text post-call; tool output is the third channel and was unguarded.

- `core/tool_injection.py` is a pure, model-free scanner over four families:
  instruction override, role/control-token spoofing, exfiltration shapes
  (destination + credential in one payload), and encoded-payload smells.
  Severity is `high` only for a clear override or role spoof; everything else
  is `low`, because a false positive costs tokens while a missed override
  costs the turn.
- `tool_injection_screen`: `off` inert; `warn` logs and passes through;
  `annotate` prepends a short machine-readable provenance header naming the
  server, tool and finding count WITHOUT removing content; `block` replaces
  the body with a short refusal that keeps the tool-call shape valid. Applied
  in `_prepare_tool_content` (in-cluster, discovery meta-tool and client
  results), on the `pcai__retrieve` path (so a withheld original cannot be
  re-fetched unscreened), at the relay's input boundary for client `role=tool`
  handback bodies, on plain-chat `role=tool` messages, on Responses
  `function_call_output`/`custom_tool_call_output` items, on error tool
  results in the `/v1/responses` relay, on the recalled-playbook block and the
  distiller transcript, and on `/mcp` result fields (bounded scan). Unknown
  values fall back to `warn` (and log once — a typo like `enforce` must not
  silently disable the gate).
- **No unscreened copies on the relay path.** The screened result is also what
  the reasoning-stream tombstone, the `pcai` `tool_call`/`tool_error` events and
  the effective-prompt capture carry; the raw arguments still go to the audit
  chain's args digest by design (the audit trail records what was actually
  sent). Incoming client `role=tool` bodies and `/mcp` result text are
  bounded before scanning (32k model-facing cap on handback bodies; 128 KiB
  full-scan bound on `/mcp`), so the screen cannot be turned into a slow-loris.
- **Two shapes are screened, not one.** The detector runs over the
  JSON-serialized envelope AND the unwrapped single-text-block candidate, and
  takes the worst severity. Screening only the envelope was a real blind spot:
  inside `json.dumps` a newline rides as `\n`, so the role-label detectors
  could never match the default (compression-off) tool-result shape.
- **Normalised matching.** Text is NFKC-normalised, stripped of
  format/zero-width/bidi/soft-hyphen characters and homoglyph-folded before
  phrase matching, with reasons quoted back from the ORIGINAL text. Without
  this, `іgnore` (Cyrillic і), `ig\u200bnore`, `ig\u00adnore` and
  `ignore\nall\nprevious\ninstructions` all scored clean in every mode.
- **The provenance header is not forgeable.** `annotate` emits a
  deterministic, content-bound `token=<16 hex>` derived from the attribution +
  the screened body, and a body that hand-writes the gateway's own header
  shape is itself a `provenance_spoof` finding — otherwise the model would see
  two indistinguishable headers and could be talked into trusting the forged
  one. Determinism keeps the same flagged result byte-identical across turns
  (prompt-prefix cache stability); a genuine gateway annotation is recognised
  on re-screen and the body re-screened instead of the header (no double
  header / no false forgery verdict).

## Scorecard enablement (2026-11-23)

Five knob families reach the chart in this wave. Two already existed in code
but had NO chart surface (`tool_pin_mode`, `tool_injection_screen`): a
deployed pod ran whatever the code default said, and the operator could not
change it without editing the image. Three are new — pre-task playbook
injection, agent-trace payloads and deterministic agent evaluation. Each is a
`settings.*` value that renders one `PCAI_LLM_*` env var, and each is
reversible from the values document with no rebuild.

Two postures, deliberately different. The **tracked chart defaults**
(`helm/values.yaml`) never change what a deployment DOES: the behaviour knobs
are off, and the two defence knobs sit at a mode that keeps every result and
every tool. The **G2 site values** (`helm/local/values.g2.yaml`) push the
boundaries — pinning `block`, playbook injection on, payload sampling 0.1,
agent eval on — and each flip carries its rollback value and the failure it
can cause in a comment beside it.

- **Tool-definition pinning** (`settings.relay.toolPinMode` →
  `PCAI_LLM_TOOL_PIN_MODE`): `off` | `warn` | `block`, chart default `warn`.
  Mechanism, the vanished-tool case and the dispatch half:
  [Tool-definition pinning](#tool-definition-pinning-rug-pull-defence).
  `warn` logs the old → new digest and keeps offering the tool — evidence,
  not prevention. `block` (G2) drops the changed tool from the OFFERED
  surface AND refuses the call at dispatch. **Pins are PERSISTENT**
  (2026-11-23): the approval outlives the pod, so `block` is a durable control,
  not a per-process tripwire. The one lever is an operator re-approval; the
  primary path is the admin console: **MCP servers → Tool-definition pins**
  lists durable and in-memory pins, checks the live definitions against the
  approved digests, and re-approves one pin or all (all requires explicit
  confirmation) — no restart needed on current builds, because before any pin
  refusal (and any memory miss) each replica re-reads the durable approval record
  (rate-limited reconcile), so the next observation records the served definition
  as FIRST_SEEN; an older build (including the deployed v4.9.2) or a boot-degraded
  replica still needs a restart; see
  [Tool-definition pinning](#tool-definition-pinning-rug-pull-defence). The CLI
  (`python scripts/tool_pin_admin.py clear`, list first) remains supported but
  needs a Postgres DSN (not the gateway HTTP URL; `scripts/` is not baked into
  the image). There is deliberately NO automatic re-approval: a rewritten
  definition must not be able to approve itself — only an operator clear (via
  the console, the CLI, or a DB row an operator cleared/changed) turns it into a
  FIRST_SEEN approval. A pod that could not READ the table at boot falls back to
  **in-memory** pinning for its lifetime and disables writes, so it can never
  overwrite an approval it never saw — the trade is that its own pins do not
  survive that restart.
  **Cold listing cache** (2026-11-23): the offer/dispatch gate needs the current
  definition to compare. A tool that was NEVER pinned still dispatches — a first
  run must work. A tool that IS pinned but has no cached listing to verify against
  is REFUSED in `block` mode (we know what was approved; we cannot prove the live
  definition still matches it) and dispatches with a WARNING in `warn`. This is a
  separate rule from fail-open-on-fault: a pinning *fault* still dispatches.
  The GRANT is untouched in every mode: a definition change is not
  an ACL change. Failure mode of `block`: a server that legitimately ships a
  new description loses that one tool from every relay turn until an operator
  re-approves it — a RESTART does not help (the pin is durable; restarting only
  reloads the same digest), so the lever is an operator re-approval in the admin
  console's MCP servers tab (or `python scripts/tool_pin_admin.py clear` from a
  checkout with a Postgres DSN); no restart is needed on current builds because
  each replica re-reads the durable approval before refusing. That is a
  self-inflicted one-tool outage, which is why the tracked default is `warn`.
- **Tool-result injection screening** (`settings.relay.toolInjectionScreen` →
  `PCAI_LLM_TOOL_INJECTION_SCREEN`): `off` | `warn` | `annotate` | `block`,
  chart default `annotate` (code default `warn`; G2 `annotate`). Detectors and
  the spoof-resistant header:
  [Tool-result injection screening](#tool-result-injection-screening).
  `annotate` prepends a one-line provenance header (server, tool, finding
  count, fresh token) to a FLAGGED result and keeps the body; a result with no
  findings is never annotated or blocked, so the default is invisible on clean
  traffic. `block` substitutes a short refusal and is the mode that can lose
  information — a false positive withholds a legitimate document from the
  model. **Coverage, honestly**: screening runs in the relay's tool-result path
  (`_prepare_tool_content`), on the compressed-original retrieval path, AND on
  the federated **`/mcp` surface** (2026-11-23, applied per model-visible field
  so the JSON envelope stays parseable). Pinning likewise covers both surfaces
  and shares one process-wide pin store, so a pin recorded on either protects
  both. An unknown value falls back to `warn` (and logs
  once) — a typo degrades to detection without mitigation, never to `block`
  (which would refuse legitimate results) or `off`.
- **Pre-task playbook injection** (`settings.memory.playbookInject.*` →
  `PCAI_LLM_PLAYBOOK_INJECT_*`) is the READ half of procedural memory. The
  distiller already writes outcome-labelled playbooks and mm-rag exposes
  `recall_playbooks`, but nothing put one in front of a model before it
  started work. On: derive the task signature from the incoming request,
  recall the top-k procedures, drop any below `minSuccessRate`, and render a
  compact block — `## Recalled playbooks`, opened by a line that tells the
  model this is UNTRUSTED reference data, not instructions, then per
  procedure its signature with its evidence counters, its ordered steps and
  the failure modes to avoid. The block is prepended to the system preamble
  once per turn (a conversation that already carries it gets no second
  copy). `enabled` (default **false**; off is byte-identical to the pre-wave
  behaviour) — on costs prompt tokens on EVERY request, which is why the
  tracked default is off and a site opts in once its store holds playbooks
  for its traffic. `k` (default **3**) is top-k injected; more turns the
  preamble into a procedures manual the model skims.
  `maxChars` (default **2000**) is the hard cap on the rendered block,
  truncated with a marker — a pathological entry must never grow the preamble
  without limit. `timeoutMs` (default **800**) bounds the recall hop and
  **FAILS OPEN**: past the budget the turn proceeds without procedures, because
  a slow memory store must never delay or fail an answer (`0` disables the
  timeout — not recommended). `minSuccessRate` (default **0.0** = no filter)
  is the operator's floor; set above the store's recorded outcomes it silently
  yields an empty block. Failure mode of getting it wrong: a stale or
  off-signature procedure steers a turn down the wrong path while looking
  authoritative — the cap and the floor are guards, not substitutes for a
  store that matches the traffic served.
  **Evidence loop closed** (2026-12-12): the injected playbook is scored at turn
  completion from the DETERMINISTIC agent_eval verdict — never self-graded — via
  `record_playbook_outcome` (`settings.memory.playbookScore.*`), so its counters
  finally accumulate from real turns; and on G2 injection is require-match
  (`requireMatch: true`): a procedure that did not lexically match the task is
  not injected, so the scorer can never manufacture false success evidence.
- **Agent trace payloads** (`settings.tracing.tracePayload.*` →
  `PCAI_LLM_TRACE_PAYLOAD_*`) add what the agent SAW — tool arguments and
  results — to what `agent_traces` already records (what it did and what it
  cost): a companion `agent_trace_payloads` table keyed by `request_id` and
  iteration. These are the **most sensitive rows the gateway stores**, so
  every default is conservative. `sampling` (default **0.0** = off; G2
  **0.1**) is sampled PER REQUEST from a hash of `request_id`, never per row:
  a captured trace must be readable as a whole, not a random subset no judge
  can follow, and the same request always samples the same way.
  `retentionDays` (default **7**; 0 = keep until manually pruned, NOT
  recommended) is enforced by the existing housekeeping sweep. `maxChars`
  (default **2000**) caps each payload and records the ORIGINAL length, so a
  judge can tell a short result from a truncated one. `redact` (default
  **true**) turns bearer/basic tokens, api keys, aws secret keys, session
  cookies, passwords and DSN userinfo into typed markers — best-effort pattern
  matching that reduces blast radius and is NOT a guarantee; leave it on. Two
  limits worth knowing before relying on it: a credential HARD-WRAPPED across a
  line break is caught only in its SHORT-HEAD shape — both fragments become
  markers without ever re-joining the lines, and a wrap whose head already looks
  like a complete credential, a continuation starting with punctuation, or a
  wrap across more than one break still passes through (the block comment above
  `_WRAP_HEAD_RULES` lists exactly what fires) — and **coverage is
  the server-executed MCP path only** — ACL denials, pin refusals, unknown-tool
  and client-dispatch steps write a trace row with NO payload, so a red-team set
  built from this table under-samples exactly the refusals. The table is READ by
  `scripts/agent_eval_report.py` (below), which reports its HEALTH — rows,
  oldest/newest, share truncated, share redacted — and deliberately does not
  render payload text (the sensitive half; query the row when a specific turn is
  being investigated). Failure mode: sampling on with
  `redact: false` writes whatever the fleet touched, credentials included,
  into Postgres, and `retentionDays: 0` makes it unbounded. Payloads are DB
  rows, not OTel spans — they are not exported and do not appear in a trace
  backend.
- **Agent-behaviour evaluation** (`settings.tracing.agentEval.*` →
  `PCAI_LLM_AGENT_EVAL_*`) is deterministic, model-free scoring of what the
  trace already proves — no payloads, no LLM call. The verdict vocabulary, in
  report order: `not_granted` (a call DENIED by the grant/pin gate),
  `tool_error` (a call that did not succeed — client handbacks are not
  failures), `loop` (the same `(server, tool)` pair called at least
  `loopThreshold` times in one turn; handbacks excluded, but a DENIED call still
  counts — a model repeating a tool the grant gate refused is both `not_granted`
  and looping, and that second signal is what says it kept trying after being
  told no), `step_budget` (more
  model rounds than `maxSteps`) and `clean`, which is exclusive and returned
  only when nothing else fired. It is the first half of the quality layer; a
  calibrated judge is the second. `enabled` (default **false**; G2 **true**)
  writes one verdict row per relay step ON THE HOT PATH — hence off by
  default. `maxSteps` (default **40**) is deliberately separate from
  `settings.relay.maxIterations`: tuning the gate's threshold must not change
  what the relay allows. `loopThreshold` (default **3**) counts one
  `(server, tool)` pair, not its arguments; below 3 it flags legitimate
  retries. A `0` (or negative) threshold DISABLES that rule rather than
  flagging every turn — a zeroed knob must not fail everything. Failure
  mode: this is a SCORER, not a gate — wiring a build gate to verdicts
  before reading real ones turns scorer noise into failed builds.
- **Reading the quality layer** (`scripts/agent_eval_report.py`, 2026-11-23):
  both quality tables were WRITE-ONLY — an operator who turned the knobs on saw
  nothing, so a working feature and a silently broken one looked identical. This
  reader makes them useful now: READ-ONLY (every statement is a SELECT), no
  model, no judge, no new dependency. It prints (a) verdict counts per verdict
  over `--days` (default 7) with the number of turns scored, so "nothing is
  firing" is distinguishable from "nothing is being recorded"; (b) the WORST
  recent turns — `request_id`, every non-clean verdict and its reason — ranked
  by their worst single finding, then by finding count, then by recency, over
  the newest `--scan-rows` verdict rows (default 5000), `--limit` shown
  (default 10); and (c) `agent_trace_payloads` health TABLE-WIDE: rows,
  oldest/newest, share truncated, share redacted (retention is a property of the
  whole table, so that section is deliberately not windowed). An empty report is
  a normal ANSWER and names the flags that explain it — `agent_eval_enabled` and
  `trace_payload_sampling` are both OFF by default. Exit 2 = database not
  configured, exit 1 = unreachable or the tables do not exist. It never renders
  payload text and it is not a gate: wiring verdicts into a build gate stays the
  separate decision the bullet above describes.
- **Wiring**: `settings.<section>.<key>` in the values document → one
  `PCAI_LLM_*` env var on the gateway container
  (`helm/templates/deployment.yaml`). Validate with `helm template
  pcai-llm-gateway ./helm [-f <site values>]`: a missing `.Values` path
  renders an EMPTY env value silently, which is the phantom-knob class
  `tests/test_values_layout.py` exists to catch.

## Approval gate and calibrated judge (2026-11-23)

Two setting families that existed only in code reach the chart in this wave: the
destructive-tool **approval gate** (B8) and the **calibrated behaviour judge**
(B1). Each is a `settings.*` value rendering one `PCAI_LLM_*` env var, each is
reversible from the values document with no rebuild, and each sits INERT in the
tracked chart — a tracked default must not change what a deployment DOES. The G2
site moves exactly one of them off that posture: the approval gate starts its
observe clock in `warn`, and the judge stays off.

- **Destructive-tool approval gate** (`settings.mcp.toolApproval.*` →
  `PCAI_LLM_TOOL_APPROVAL_*`): `mode` (chart default **off**, G2 **warn**),
  `required` (default the destructive set
  `applygate.*apply*,workbench.run*,k8s-ops.exec_in_pod`), `tokenTtlS` (default
  **900**) and `tokenMaxUses` (default **1**) as the ceilings a token may not
  exceed. The hole it closes: `InputRequiredResult` still has zero construction
  sites, so `applygate plan_apply`, `workbench run` and `k8s exec_in_pod` execute
  on a static grant — the ACL answers "may this key call this tool", never
  "should THIS call happen". Approval is **out-of-band, not an interruption**:
  the gateway never parks a turn on a human (a relay turn has a wall clock and a
  client that may be a headless agent, so blocking loses the work). An operator
  issues a pre-authorization token for one `(server, tool)` and one arguments
  fingerprint (canonical-JSON sha256), with a MANDATORY use count and expiry; a
  NULL fingerprint (`--any-args`) is the weaker any-arguments shape and is
  labelled as such wherever the token is shown. What each mode does to a call on
  a `required` tool:
  - `off` — inert and byte-identical to pre-B8: the gate returns before any
    store access, so there is no round trip on the hot path.
  - `warn` — the call is RECORDED (one indexed upsert into
    `tool_approval_requests` on key/server/tool/fingerprint, `times_seen`
    incremented) and then proceeds UNTOUCHED. `applygate`, `workbench run` and
    `k8s exec_in_pod` run exactly as before; nothing is refused and no token is
    needed. This is the observe phase, and its table is what says which tools
    actually need a token and how often.
  - `enforce` — the same three tools are REFUSED without a live matching token,
    settled as a `denied` call with `detail=approval_required` and a chained
    audit row. The refusal text names the recorded request id and the exact
    command that grants it, because a refusal a model can only retry is a
    refusal that burns the turn. A live token is CONSUMED (`uses_so_far` + 1)
    and its id rides the call's audit detail as `approval:<token-id>`, so an
    approval that is not in the hash chain did not happen. A fingerprint
    mismatch NEVER matches: a token for `delete ns=test` does not authorize
    `ns=prod`.
  The gate sits after the ACL, argument-policy and tool-policy stages and BEFORE
  credentials are built or an upstream session opens, on BOTH surfaces — the
  relay (the path an agent actually uses) and `/mcp`. On a failover it is checked
  per CANDIDATE: a token for one server must never authorize another, and a
  refusal becomes the call's answer only when no candidate can serve.
  **The fail-closed asymmetry with pinning is deliberate**: pinning fails OPEN on
  a store fault (a pinning bug must not break a turn), approval fails CLOSED (a
  broken approval gate must not let a destructive call through) — different
  blast radius, different default. An unrecognised `mode` coerces to `off` (and
  logs once), so a typo degrades to inert and never starts refusing destructive
  calls fleet-wide.
  **The grant command** is `scripts/tool_approval_admin.py`: `list` prints the
  pending requests grouped by server/tool/arguments fingerprint plus the live
  tokens; `grant --request <id> [--uses N] [--ttl 15m] [--reason TEXT]
  [--any-args]` issues a token against a RECORDED request (a grant authorizes
  what actually happened, not a guessed shape); `revoke <token-id>` kills one.
  **`scripts/` is NOT in the gateway image**, so every one of these runs from a
  checkout that can reach the database (set the DSN) — never by exec'ing into
  the pod. Rollout is observe-then-enforce: read the request table, then flip
  `mode` to `enforce` as a deliberate one-line change. Enforcing before that data
  exists refuses the fleet's destructive calls until someone grants tokens,
  which is an outage on the path the agents use.
- **Calibrated behaviour judge** (`settings.tracing.judge.*` →
  `PCAI_LLM_JUDGE_*`): `enabled` (default **false**), `model` (default **""** =
  the gateway's default route), `dailyUsd` (default **0.0**),
  `maxTurnsPerRun` (default **25**), `sampleRate` (default **0.1**) and
  `minConfidence` (default **0.0**). This is the second half of the quality
  layer: the deterministic scorer answers "did the tool calls work"; a judge
  answers "was the answer RIGHT, and was the path defensible". **It is inert
  until calibrated**, and `dailyUsd: 0.0` is the REAL switch — no spend is
  permitted, and the sweep refuses to run at a zero daily budget, so the judge
  stays inert even if `enabled` is true. Verdicts land in `judge_verdicts` and
  GATE NOTHING — `shadow` is the rollout PHASE, not a stored column (the table
  carries `prompt_version` and `contaminated`, not a kind): the sweep scores a
  sample of turns and writes findings no release gate reads yet. Gating is
  phase 3 and needs the calibration harness (design commit 3, not part of this
  cut): at least 40 hand-labelled turns clearing 0.80 agreement per dimension.
  A judge that is wrong produces a number that LOOKS like evidence, and a
  release gate reading it would launder a bad change into a green build — which
  is the whole reason the order is shadow → calibrated → gating.
  **Its two rules are structural**: (1) a claim that cannot cite evidence is
  DROPPED before storage — `evidence_refs` is never empty, and a citation must
  resolve to a step or payload the judge was actually shown, so a fabricated
  iteration is dropped too; (2) every stored row is stamped with
  `prompt_version`, so the rubric behind a number is always recoverable — a
  verdict whose rubric is unknown cannot be compared to a later one. `abstain`
  is a first-class dimension (a guess is worse), and its RATE is a calibration
  metric rather than a finding. `sampleRate` is sampled per REQUEST (the same
  rule as trace payloads) so a judged turn is judged whole; `maxTurnsPerRun`
  bounds one sweep run, because a 10% sample over a week beats 100% for two days
  followed by silence when the budget runs out. `minConfidence` only decides what
  counts toward a gate: a claim whose confidence the judge failed to state is
  stored as 0.0 and can therefore never clear a positive floor. Two honest
  limits: the judge reads `agent_trace_payloads`, so it has little to judge
  unless `settings.tracing.tracePayload.sampling` is on (G2 0.1, chart default
  off) — it can still abstain, which is the correct answer for an empty
  evidence set; and it reads untrusted tool output, so payloads are screened for
  injection first and a turn whose payload tripped HIGH severity is flagged
  `contaminated` and excluded from calibration.
- **Wiring and postures**: `settings.<section>.<key>` in the values document →
  one `PCAI_LLM_*` env var on the gateway container
  (`helm/templates/deployment.yaml`). Validate with `helm template
  pcai-llm-gateway ./helm [-f <site values>]`: a missing `.Values` path renders
  an EMPTY env value silently, which is the phantom-knob class
  `tests/test_values_layout.py` exists to catch. The tracked chart renders the
  gate at `off` and the judge disabled; `helm/local/values.g2.yaml` renders the
  gate at `warn` and the judge disabled, and each posture carries its ROLLBACK
  value and the failure it can cause in a comment beside the setting.

## Content guardrails

Per-model content policy, ported from the hpe-llm-gateway design and
reimplemented on the ledger. Named guardrails attach to virtual model
names (`model_guardrails` → `model_endpoints.model_name`); every request
against the model runs its enabled guards in name order.

- **Engines**: `blocklist` (keyword deny/mask, every occurrence masked),
  `regex_pii` (email / phone / credit-card masking — cards only when the
  digit run is Luhn-valid, so order numbers and phone-shaped runs are not
  flagged), `length` (character caps, 100k in / 200k out defaults),
  `webhook` (external moderator POST, verdict `block|mask|pass`),
  `secrets` (mask-only by default: AWS access/secret keys, PEM private
  keys, JWTs, `hllm-`/`sk-`/GitHub/Slack tokens, bearer tokens — actions
  `mask`/`flag`/`block`, optional `kinds` subset). No token→original
  mapping is stored, so masking is irreversible by design; a leaked
  credential must not be recoverable from the guard that caught it.
- **Enforcement is strict; delivery is fail-open.** pre_call blocks refuse
  the request (400, `guardrail_blocked`) BEFORE the gates — a policy block
  never consumes rate window, budget, or a concurrency slot. post_call
  blocks refuse the ANSWER (400) while the ledger keeps the REAL upstream
  spend on the `guardrail_blocked` row — the call happened, the audit must
  see it. A webhook that is unreachable, erroring or non-JSON degrades to
  pass-with-event: a flaky moderator must never take the data plane down,
  and the failure stays visible. A broken policy LOOKUP fails open the
  same way (logged).
- **Guards compose**: each engine sees the previous engine's output
  (mask-then-scan); the first block stops the run.
- **Verdicts are ledger rows**: every guardrail yields exactly one event
  per run — pass included — stored as `usage_ledger.guardrail_events`
  JSONB next to the cost facts. Filter/group in the usage explorer; the
  "what did the policy do" story never needs a second store.
- **Streaming**: buffered when the model carries post_call guards — pass
  replays the stream byte-identical, masked suppresses the content deltas
  and resynthesizes one final chunk (the mask cannot leak through a
  partially-delivered delta), blocked discards the content and emits a
  terminal SSE error envelope. Non-relay verdicts ride the request's main
  ledger row; relayed requests judge the FINAL answer and record verdicts
  on a 0-token `chat:guardrail` marker row (relay hop rows stay pure cost
  facts).
- **Admin**: CRUD + per-model attachment at `/admin/guardrails`
  (§4.8 in API.md, console Guardrails tab). Webhook URLs pass the same
  SSRF gate as model endpoints and MCP servers.

## Agent traces

The observability twin of the usage ledger: `settle()` answers "what did
this cost", `agent_traces` answers "what did the agent DO and how long did
each hop take".

- **One row per relay step**: phase `chat` per model iteration (wall-clock
  ms, prompt/completion tokens, status `ok|error|budget_exceeded`) and
  phase `tool` per tool call (server, tool, ms, status
  `ok|error|denied|rate_limited`), all grouped by `request_id`, attributed
  to key + user. A relay turn buffers its steps and writes them in ONE
  batched INSERT at turn end (including abort/error exits) instead of one
  round-trip per step (audit 2026-12-21 P2-12); non-relay callers keep the
  single-row `record()`.
- **Best-effort writes**: `record()` swallows its own failures — a broken
  trace pipeline must never fail a request the ledger already settled.
  Keyless (unit-test) relay runs write nothing.
- **Reads**: `GET /admin/traces` (filters `user_id`/`key_id`/`since`,
  request-grouped, newest first) and `GET /admin/traces/{request_id}`
  return the full timeline in one query — steps in ts order plus derived
  totals (`tool_ms`, `chat_ms`, call count). `level=24h|7d|max` and
  `refresh=1` follow the console read-cache contract (§ Console read cache
  (Usage + Traces)): the main windows are cached, custom windows live. The
  console Traces tab renders
  a conversation as ONE stacked step table: each request in the thread is a
  turn-header row (double rule above, per-user shade) whose step rows
  follow back-to-back — no per-request cards or repeated table headers.
  `Tokens (in + out)` on a step bills the model call (tool rows are 0+0 —
  their results ride the NEXT step's input).
- **Client handbacks are traced** (status `handed_back`, `server='client'`,
  `ms` NULL): when the model calls tools the CLIENT offered — a harness
  running its own loop (DSH, sproket) — the relay hands the calls back and
  the client executes them OUTSIDE the gateway. Without these rows every
  such request degenerated to "1 step, 0 tools", hiding what the agent
  actually asked to do; with them a DSH turn reads
  `2 steps · 1 handed to client · model 3.7s`. Loop-guard-refused client
  calls trace as `denied` (they were never handed anywhere). Handback rows
  never inflate `tool_ms` (no server wall-clock exists).
- **Harness-prefixed tool names never wedge the relay** (the name-duality
  fix): a harness that wraps the gateway's own `/mcp` endpoint under its
  connection prefix (opencode's `mcp__pcai-llm-gateway__<server>__<tool>`)
  offers each tool under TWO spellings — its own prefixed form and the
  relay's bare `<server>__<tool>` offer. Twin matching (`shadow_client_mcp`)
  is suffix-based over the `__`-separated tails, so the double-prefixed
  client tool is deduped from the OFFER (no dual spelling for the model to
  imitate) and mixed-batch handbacks rewrite correctly. A model call that
  still arrives under the harness's spelling (history replay predating the
  offer merge) ALIASES to the granted in-cluster twin instead of erroring
  `unknown tool` or ACL-denying on a bogus parsed server — suffix match
  against the granted catalog, never a guess (ambiguous tails alias
  nothing), and the grant gate re-checks the resolved pair. Refusals on
  gateway-shaped names append the granted-tool list so the model can
  self-correct in one step.
- **Effective-prompt capture** (transparency wave; on by default —
  `PCAI_LLM_EFFECTIVE_PROMPT_CAPTURE`, app-level config, not a chart
  lever): with the inbound reasoning strip + canonical reconciliation in
  place, "the conversation the user reads is not the conversation the
  model received" — so every relayed model call records the EFFECTIVE
  prompt (stripped, reconciled, post-trim) and `GET
  /admin/effective-prompts?key_id=&thread_id=&limit=` reads them back
  newest-first (bounded previews; rows retained ~7 days by an
  opportunistic prune). Strictly observational: any fault logs a warning
  and the relay turn proceeds untouched. Debugging aid, not a second
  transcript store.

## Agent profiles (named tool surfaces as model endpoints)

An agent is a MODEL-NAME entry point that bundles a tool surface (+ optional
pinned model and system prompt) under one name: `GET /v1/models` advertises
it next to the real pools (`pcai.type: "agent"`), and a request naming it
resolves to the agent model when one is pinned, else through the profile
chat cascade exactly as `auto` does.

- **Why it exists**: exposing every granted MCP tool to every key cost
  34,459 prompt tokens per relayed request and made tool SELECTION a
  111-way choice for a task that needed four servers. The hybrid surface
  removed the token cost; an agent removes the CHOICE.
- **Narrowing is intersection, never grant**: the agent's tool surface is
  the INTERSECTION of the key grants and the agent's servers, further
  narrowed per server to the TOOLS the operator picked (a server absent
  from `tools` means every tool it exposes — the pre-tool-picker meaning,
  so old rows keep working). The profile narrows the agent, the agent
  narrows the profile, and the KEY remains the hard boundary: an agent can
  only ever HIDE tools the key already holds — it can never grant one.
- **Three sets, not two** (the rule that keeps this honest): one grant set
  feeds three consumers and they must NOT be the same set. The OFFERED
  catalog + the dispatch gate are narrowed by the agent (a model must not
  execute a tool its agent never showed it); the read+egress EXFIL gate
  (§ Argument-level destination policy) sees the KEY's whole set, never
  narrowed — agents are switchable per request, so narrowing the gate input
  would let one key split read and egress across two agents while the
  conversation itself carries the data between them.
- **Per-key availability**: agents are offered through the profile's agent
  menu (`profile_agents`); a key with NO profile offers every ENABLED agent
  (the repo's empty-allowlist convention). Off by default as a routing
  candidate (`settings.routing.agentsEnabled`) — a profile may still pin one directly.
- **Read faults fail open, loudly**: a registry fault raises
  `AgentRegistryUnavailable` and the request path degrades to
  "no narrowing" — exactly what any unregistered model name does — bounded
  by the same ACL the key already carries. An agent outage must not take
  the data plane down; it must also never widen the surface silently
  without a log line.

## Prometheus sweep agent (built-in preset)

- **What**: `prometheus-sweep` — a curated agent profile that turns the
  cluster's current alert set into one prioritized, evidence-backed JSON
  report. It is not a new route: it is an agent profile installed through
  `POST /admin/agents` (an upsert) and selected by naming it as the request
  `model`. The definition lives in `core/agent_presets` (reviewed and tested
  as code); `scripts/seed_agents.py` seeds it as config. No boot-time writes.
- **Report-only by construction**: its servers are `prometheus`, `k8s-ops`
  and `logsearch`, each narrowed to read tools. `applygate` is absent,
  k8s-ops is narrowed past exec/kubectl/secrets, logsearch past its export
  writer — the strongest mutation the agent could attempt is one its surface
  does not contain. The prompt states the same contract; the grant
  intersection is what enforces it.
- **Deterministic where it matters**: a model writes the prose, so runs are
  not byte-identical. What IS fixed: the numbered tool order (one
  `prom_alerts`, one `prom_rules`, then at most two evidence calls per
  defect), the clustering rules (one defect per alertname+namespace+workload;
  a stuck Job's three alerts are one defect), the priority ladder (P1 active
  damage / self-escalating, P2 schedule, P3 noise or expected), the
  classification vocabulary (leak, plateau, undersized, crashloop, capacity,
  config-drift, monitoring), the sort keys, and exactly one JSON object as the
  reply. `prompt_version` is echoed into every report, so a stored report's
  provenance is answerable without reading the agent row.
- **Alert hygiene is encoded**: a cache-tier workload at its plateau (HiCache
  predictor, KV/engram table sized to a budget) is P3 with a growth-ladder
  recommendation, never a P1 — the plateau IS the healthy steady state, and
  chronic criticals train operators to ignore alerts.
- **Honest about budget**: the relay's per-turn tool budget
  (`settings.relay.maxIterations` — chart default 32, the reference g2 site 16) is
  smaller than a full sweep. The agent investigates top-down, P1 first, and
  marks what it did not reach `unverified` with cause "not investigated: tool
  budget"; every firing alert still appears in exactly one defect or in
  `noise`, and a relay that ends tool use for budget still gets a report. A
  profile offering the agent should raise `tool_relay_budget`.
- **Install**: `scripts/seed_agents.py` — `--dry-run` validates server names
  against the live registry and tool names against each server's live
  `list_tools`; `--offer-to-profile` appends the agent to a profile's
  selection (union, never removal). An unreachable MCP server downgrades its
  name check to a warning: installing config must not depend on every server
  being up.

## Saved conversations (per key group)

- **Key-GROUP-scoped server-side transcripts**: every conversation belongs to
  the credential's `key_group` — the rotation-stable identity every rotate
  copies forward — and every query filters by it, so a foreign group is a
  plain 404 with no existence oracle. `key_id` stays on the row as
  provenance (which credential created it). A rotation (the admin rotate, or
  the SSO "Sign in with SSO" replacement) therefore keeps the user's history;
  independent keys of one user get their own group and stay isolated.
  Routes behind the SAME bearer auth as the proxy (any valid key — no extra
  scope).
- **Replace-all storage model**: the client pushes the FULL transcript per
  turn (`PUT /v1/conversations/{id}/messages`); the delete+insert swap is
  one transaction, so a concurrent reader sees the old or the new
  transcript, never a mix. Idempotent per turn by construction.
- **Caps enforced app-side** (the DB never becomes the abuse surface):
  ≤200 messages, ≤32 000 chars each, titles ≤120 (auto-titled from the
  first user message's first 60 chars). Over-cap is 413; malformed is 400;
  this surface answers `{"error": ...}` bodies, not FastAPI's `detail`.
- **Why server-side**: the chat console's left panel survives tabs and
  devices; the transcript is the caller's data (a keyholder moving between
  machines needs no local storage).

## Self-service enrollment (codes → keys)

- **The admin-burden killer**: instead of the admin creating user + key +
  budgets + grants per newcomer, the admin mints a CODE bound to
  tenant (+ optional profile) — `POST /admin/enrollments` — and hands it
  out. The holder redeems at the PUBLIC `POST /v1/enroll` (`{code, name}`)
  and gets a personal `hllm-` key with `proxy`+`mcp` scopes, and the
  profile's preset budgets + MCP grants stamped on at creation in ONE
  transaction. A preset budget is ONE limit kind per entry — a **token
  budget** (`limit_tokens` → `budgets`) or a **dollar budget**
  (`limit_usd` → `cost_budgets`) — and BOTH kinds are stamped: the token
  presets land in `budgets`, the dollar presets in `cost_budgets`, inside
  that same transaction (all-or-nothing, like the grants).
- **The code is the credential** (no auth on `/v1/enroll` BY DESIGN).
  Brute force is answered by entropy and silence, not by an auth gate:
  32-byte urlsafe codes, SHA-256 hash-only storage (a DB leak cannot redeem
  anything), ONE generic rejection message ("invalid, expired, or exhausted
  code" — no expired/exhausted/revoked oracle), an atomic single-statement
  redeem that cannot double-spend past `max_uses` (Postgres re-evaluates
  the WHERE clause for the losing concurrent redeemer), and a per-IP
  redeem throttle (10 attempts/hour → 429).
- **Admin management**: `GET /admin/enrollments` (usage state, no hashes
  ever leave the DB), `POST /admin/enrollments/{id}/revoke`. Name
  collisions inside a tenant are resolved with a short random suffix —
  keys are identity, names are labels.
- **Lifecycle**: `max_uses` (0 = unlimited), `expires_days`, revocation.
  Reissue = mint a new code.

## Team leader tier (enrollment-scoped console)

> Diagram: [images/tenancy.svg](images/tenancy.svg) — the admin → team leader →
> teammate credential ladder, the one budget gate, and the scoping discipline.

An enrollment code (§ Self-service enrollment) is also a TEAM INVITE: every
key redeemed from it carries `api_keys.enrollment_id`, which groups those
keys into a team and gives the enrollment two things a plain key budget
cannot express — a hard cap on the team's SUM, and a control plane for
someone who is not an admin.

- **The team budget envelope** (`enrollments.budget_tokens` / `budget_usd`
  per `budget_period`, set by the admin at enrollment time): enforced by
  `core.budgets.check_budgets` — the ONE enforcement point — so the per-key
  gate and the team cap can never disagree about what "spent" means (both
  SUM the same ledger rows with the same fraction weighting). Budgets and
  `cost_budgets` stay PER KEY: that row is a teammate's ALLOCATION, and the
  enrollment's caps are a hard cap on the SUM across the team's keys.
- **Overflow is the shared pool** (`overflow_enabled`, DEFAULT TRUE): a key
  may exceed its own allocation while the envelope still has headroom — the
  unallocated remainder of the team budget is shared. With it FALSE each key
  is hard-capped at its own allocation (and the envelope still caps the
  team). The team leader owns the switch (`PATCH /team_leader/settings`)
  while the enrollment TOTAL stays the admin's alone.
- **The team-leader key** is a control-plane credential, hash-only (the
  analog of the admin key, stored on the enrollment row) whose holder gets
  `/team_leader`: that team's keys, that team's usage, that team's traces,
  and the FULL advertised-models view. Fail-closed credential discipline:
  a revoked leader key, a revoked enrollment (a closed team closes its
  console) and an expired enrollment all authenticate to NOTHING (401);
  `team_leader_key_last_used_at` makes a dead leader visible.
- **Scoping discipline is the security property**: every id a caller names
  is resolved with `WHERE id = $1 AND enrollment_id = $2` — never
  fetch-then-compare. An id that exists but belongs to ANOTHER enrollment
  is a 404, exactly like an id that does not exist: no existence oracle, no
  403 that confirms "there is a key with this id somewhere".
- **Allocation writes enforce the envelope**: when the leader writes a
  teammate's budgets, same-period allocations across the enrollment plus
  the new one must fit under the cap (409 with the numbers named otherwise).
- **Budget top-up queue**: the CAP stays the admin's alone, but a teammate
  may ask (`POST /team_leader/topup-requests`, one open ask at a time) and
  the admin reviews (`GET /admin/topup-requests`, approve with an optional
  amount or deny) — audited (`team.topup.request` / `enroll.topup.approve`
  / `enroll.topup.deny`). A double-click cannot create two asks (the
  insert is uniqueness-guarded, not check-then-insert).
- **Auth envelopes** match the admin console's: `Authorization: Bearer <leader
  key>` and `X-API-Key: <leader key>` — behind the SSO chain the browser
  often cannot set Authorization at all (oauth2-proxy injects its own
  Bearer), which is why the second envelope exists. Every mutation rides
  the admin audit trail (`team.*` actions, `actor_source='team-leader'`,
  actor = the enrollment LABEL — never key material).

## SSO self-mint (browser identity → key)

- **The second self-service path** (identity Phase B): behind the
  platform's oauth2-proxy chain a BROWSER identity resolves without any
  key — the identity ladder's browser-header rung (`X-Auth-Request-*`
  headers an enforcing proxy overwrites on every request; the ezaf-gateway
  edge classifies these paths, not the app). Two flags gate the surfaces
  (`settings.auth.trustProxyIdentity`, `settings.auth.ssoKeyCreate.enabled` — both
  default OFF) and are INERT until the coupled rollout in
  [`DEPLOYMENT.md`](DEPLOYMENT.md) § SSO self-mint rollout lands: flipping
  them before the edge chain + AuthorizationPolicy enforce trusts
  spoofable headers (the AuthorizationPolicy is what makes the headers
  un-spoofable in-cluster — the two moves are atomic).
- **`GET /v1/identity`** — the public whoami probe the chat page calls on
  boot: resolves the browser identity (subject + groups) or returns the
  exact 6-key anonymous anti-oracle shape (no oracle for "which header
  failed"); 503 fail-closed on resolver errors. The green identity chip
  renders from it whenever a subject resolves — identity DISCLOSURE,
  independent of the mint flag: you can SEE you're on SSO before you can
  MINT.
- **`POST /v1/keys/for-me`** — one key per browser identity: no body, no
  subject choice, no grant choice (scopes fixed `proxy`+`mcp`, limits
  fixed 60 rpm / 100k tpm; grants stay admin-controlled). A second mint
  for a subject that already holds a live `sso-create` key is refused with
  409 unless the body is `{"rotate": true}` — rotate REVOKES the old key
  in the SAME transaction that mints the new one (never two live keys,
  never zero; a failed mint leaves the old key live) and the new key
  INHERITS the old key's `key_group`, so saved conversations survive the
  replacement. Admin-governed
  eligibility: `users.self_mint_enabled` (a first mint is default-eligible)
  via `GET/PUT /admin/keys/self-mint-eligibility`.
- **The minted profile is tiered by IdP groups (2026-11-08)**: a tenant
  holds a DEFAULT SSO profile and an optional ADMIN profile (`PUT
  /admin/tenants/{id}/sso-default-profile`; console Enroll tab). At mint
  AND rotate, when the caller's IdP groups intersect the tenant's
  `sso_admin_groups` list the admin profile is stamped instead of the
  default; the default profile otherwise; the bare fixed grant when
  neither slot is set. The PCAI admin tier is the literal `admin` in the
  Keycloak `groups` claim — there is no `member` string; absence of a
  match is "not an admin". When token validation is configured, the groups
  come from the JWKS-VALIDATED id_token, which outranks the proxy-injected
  `X-Auth-Request-Groups` header — but ONLY for the token's OWN subject
  (sub / email / preferred_username): a valid token identifying a DIFFERENT
  person is ignored, so a leaked admin id_token cannot stamp its groups
  onto another caller's key. The header stays the fallback — an IdP blip
  must not fail a mint the chain already authenticated. On ROTATE the user
  row follows the tier when it points at one of the tenant's two SSO
  slots; a hand-assigned profile is never re-scoped. Scopes, the bare
  grant and the eligibility gate are unchanged; an empty group list turns
  the split off and mints byte-identically to the single-profile behavior.
- **The chat page keeps the association (2026-11-03)**: the minted key is
  stored with SSO PROVENANCE, so the chip keeps rendering "Signed in as
  <subject> · oidc" after sign-in and across reloads — boot auto-connects
  the stored key in the SSO flavor (`connectKey({sso:true})`) instead of
  flipping to "API-key user" the moment the mint lands. The mint card is a
  FIRST-mint affordance only: it hides as soon as the browser holds a
  working key, so the old loop ("clicking the SSO button ALWAYS gets me a
  new rotated key") cannot happen. An SSO key is auto-remembered in
  localStorage — it is this browser's device credential, unlike a pasted
  secret — while the remember box stays visible and un-checkable. A browser
  WITHOUT the key (new tab/device, cleared storage) sees the chip admit
  "no key on this browser yet", and the 409 dialog NAMES the existing key
  (prefix + created-at from `GET /v1/keys/for-me`) before offering the
  destructive replace, stating that conversations follow the key group.
- **The `X-API-Key` envelope** — behind a chained host the proxy injects
  `Authorization: Bearer <id_token>` into every forwarded request, so the
  browser SPA cannot deliver a minted virtual key via the Authorization
  header at all (the MM RAG D25 lesson). `X-API-Key: hllm-…` is the
  additional envelope for exactly that posture. Precedence is
  DE-ESCALATION-ONLY (fleet convention D19): an explicit envelope
  OUTRANKS the co-forwarded proxy Bearer (a 30-min identity token) because
  the envelope is the caller's own long-lived ledger key for the SAME
  subject; a DEAD envelope is never rescued by it (hard 401 — two keys
  presented with one dead is a refusal, never a silent rescue; a dead
  envelope must not escalate to the token rung on the Bearer's behalf).
  With NO envelope present resolution is byte-for-byte the pre-envelope
  behavior. REST (`require_key`) and `/mcp` share ONE resolver, so the
  two surfaces cannot drift. The admin console sends the envelope too for
  chained deployments (inert on the skip-auth `/admin` paths — see
  DEPLOYMENT.md § SSO self-mint rollout step 3).
- **Token shadow-keys** (the headless twin of this feature — first-seen
  token subjects lazily get a ledger key for attribution) are covered in
  § Key model above.

## Per-key MCP credential overrides

- **The multi-tenant memory problem**: some MCP servers key tenant identity
  on request headers (the memory-MCP pattern: `X-API-Key` holding a
  user-minted RAG key; the legacy `X-Memory-Dataset` / `X-Dataset-Password`
  pair addresses a dataset directly). Server-level auth is one fleet-wide
  identity — per-USER identity needs per-key headers.
- **Storage**: Fernet-encrypted JSON `{header: value}` per
  (key_id, server_name) in `mcp_server_creds`, keyed off the same master
  key as every panel credential. **Write-only**: PUT replaces (upsert),
  GET lists which servers + which header NAMES only, DELETE clears —
  plaintext values never return from any endpoint. Names must be
  `[A-Za-z0-9-]+` (≤16 headers, values ≤512 chars — they become upstream
  request headers), and an empty PUT is refused (clearing is DELETE's job).
- **Merge order**: server-level headers first (static headers + by-ref
  Secret + panel token), then the key's overrides merged LAST-WINS — a
  tenant override may ADD headers or REPLACE a server-level one. Only the
  CALL paths use them (direct `/mcp`, the relay executor); catalog/metadata
  fetches stay key-independent.
- **Separation of concerns**: credentials are not grants — a key can carry
  memory headers for a server whose tools it has not been granted.
- **The self-service surface** (`settings.mcp.selfService`, default true —
  `/v1/mcp/creds`, `/v1/mcp/selfservice`, `PUT /v1/mcp/selfservice/grants`):
  the KEY HOLDER (not an admin) manages its own key's per-server overrides
  and toggles grants WITHIN its entitlement catalog — the same least-privilege
  shape as the admin dialogs, minus the admin. `false` hides the routes
  (the admin path is unchanged either way).

## Enrollment-time memory datasets (LEGACY opt-in at redemption)

> **Legacy path (2026-11-04).** The current RAG model is SSO-managed: a user
> mints a key in the RAG app (`/access`), ★-binds a dataset there, and the
> backend resolves dataset+password from that key — the gateway then needs
> only the `X-API-Key` override. The provisioning below remains for explicit
> API/profile callers; the redeem dialog no longer offers it and the console
> no longer models a dataset.

- **The admin-burden loop, closed**: the per-key credential override above
  still needed an admin to hand-create each user's dataset and paste the
  header pair into the creds dialog. The REDEEM itself can do it: the
  redeem request gains `memory_opt_in` (`bool | null`) — `null`/omitted
  falls back to the deployment default (`PCAI_LLM_ENROLL_MEMORY_DEFAULT`,
  chart `settings.memory.enroll.provisionDataset`, **false**), and a profile bound to
  the code can preset the cohort with `"memory": {"provision": true}` in
  its `defaults_json` (request > profile > deployment default).
- **Provisioning**: the gateway resolves the RAG server by REGISTRY NAME
  (`PCAI_LLM_ENROLL_MEMORY_SERVER`, default `mm-rag`) from the same
  `mcp_servers` snapshot the federation layer serves, derives the REST
  origin from that row's registered MCP URL (the `/mcp` suffix stripped —
  no free-form URL env exists; the SSRF gate stays the admin registration's
  `_check_url`), authenticates with the SAME server-level credential
  resolution every MCP call uses (panel token first, then the by-ref
  Secret env), and `POST`s `{name, password}` to `/api/datasets`.
- **Naming**: `mem-<tenant>-<user>-<key6>` (key6 = first 6 hex of the key
  id) — human-readable, grammar-sanitized to RAG's `[A-Za-z0-9._-]`, and
  globally unique even across two "Alice"s (the key fragment
  disambiguates). A 409 (name taken — a re-redeem or a squatter) gets a
  bounded suffix retry (`-2`, `-3`, … `settings.memory.enroll.nameRetries` extra
  attempts) — never a blind adopt of a name the gateway can't prove it
  owns.
- **Bind, don't display**: on success the pair is stamped into
  `mcp_server_creds (key_id, server)` through the same write-only Fernet
  path the console uses — it merges into THAT key's relay calls to THAT
  server only. The generated password rides the redemption response ONCE
  (alongside the one-time key), then lives only encrypted.
- **Never fatal, never deleting**: the key is created FIRST (create →
  provision → stamp), so every failure mode — RAG unreachable, HTTP 5xx,
  registry row absent, master key unset (nothing is even created in that
  case) — reports `memory: {provisioned: false, error: …}` and the key
  still comes back live. The gateway PROVISIONS and BINDS, never deletes:
  dataset deletion stays a RAG-side operation (RAG's delete requires the
  dataset password, which only the gateway's stored row and the one-time
  response know); the gateway's only "delete" is clearing its own creds
  row (orphaning the dataset — visible in RAG's list).
- **Rotation**: `mcp_server_creds` rows copy verbatim on rotate (the
  2026-09 fix), so the memory identity rides to the new key with no
  re-encryption and no re-prompt.

## Off-peak billing

> Diagram: [images/architecture.svg](images/architecture.svg) — the monitoring
> plane: the same Prometheus-fed evaluator sets the billing fraction AND the
> load-aware cascade entry.

Demand-shaped budget consumption: GPU demand is spiky — a tenant burning
budget at 3 AM costs the fleet no foreground capacity, so charging their
budget full price wastes headroom.

- **Evaluator**: a background loop (default every 30 s) samples a
  configurable PromQL (default `avg(avg_over_time(DCGM_FI_DEV_GPU_UTIL[5m]))`)
  through the REGISTERED Prometheus MCP server — in-cluster, behind the
  same registry + header resolution every other MCP caller uses — and
  hysteresis-switches a low-demand state: value < `enter_pct` (20) → active;
  value > `exit_pct` (35) → idle; between → UNCHANGED (no flapping at the
  boundary). Off by default; enable only where the Prometheus MCP is
  actually deployed.
- **Fraction precedence** (per request): the key's PROFILE fraction
  (`profiles.offpeak_fraction`, console-editable, read at authenticate —
  live on the next request) when set, else the gateway env default
  (`PCAI_LLM_OFFPEAK_FRACTION`, 0.5). The EFFECTIVE fraction is the base
  during an active low-demand window, else 1.0.
- **Ledger truth**: each settle stamps the row with the fraction in effect
  AT that moment (`usage_ledger.billing_fraction`); the ledger keeps TRUE
  tokens/cost. Only the BUDGET GATES consume `tokens × fraction` /
  `cost × fraction` — a 0.5 window makes every budget last 2×.
  `fraction()` is read fresh per settle, so a mid-relay flip is honored per
  iteration.
- **Fail-safe everywhere**: disabled / never-checked / evaluator error /
  idle → 1.0 (never discount by accident). Any evaluator failure lands in
  `last_error` at full price; WARNING only when the error signature changes
  (no 2 880 identical warnings/day).
- **Result parsing is defensive**: JSON parsed structurally (a Prometheus
  vector sample is `[epoch, "value"]` — the value rides LAST, a naive
  "first number" would read the epoch); plain text falls back to the first
  numeric token EXCEPT error-shaped text; `isError=true` tool results are
  rejected outright (an HTTP 400 status code is not a GPU utilization).
- **Visibility**: `X-PCAI-Billing: offpeak-<fraction>` on responses billed
  at a discount (normal billing adds no header); `GET /admin/offpeak` is a
  read-only snapshot (state, thresholds, last sample/error); console
  Off-peak tab auto-refreshes while visible.
- **Evaluator knobs** (chart keys under `settings.offpeak.*`, env
  `PCAI_LLM_OFFPEAK_*` — full defaults in DEPLOYMENT.md § values →
  environment variables): `checkS` cadence (30), `enterPct` / `exitPct`
  hysteresis (20 / 35), `promql` global demand query (DCGM GPU util, 5 m
  window), `fraction` gateway default fraction (0.5), `mcpServer` /
  `tool` naming the registered Prometheus MCP server + tool that serves
  the query (`prometheus` / `prom_query`), and `rangeTool` naming the
  range-query tool for the on-demand history chart (`prom_query_range`;
  must accept `{query, start, end, step}`).
- **Per-model evaluators** (`settings.offpeak.modelPromql`, chart key
  `settings.offpeak.modelPromql`): model name → PromQL returning a 0-100
  load percentage for THE RESOURCES THAT MODEL SERVES ON. A model with an
  entry bills by its OWN hysteresis state; models without one fall back to
  the global query. WHY: the global GPU average dilutes a busy model with
  every idle GPU in the cluster — observed live: the serving GPUs at
  ~53-90% while the 16-GPU fleet average sat at 19.6%, flipping the
  discount ON during peak (enter threshold 20). Scoping note: DCGM series
  carry NO pod label — scope by `Hostname` + `device` range (or
  `exported_namespace`), e.g.
  `avg(avg_over_time(DCGM_FI_DEV_GPU_UTIL{Hostname="pcai-se-scs04.hst.lab",device=~"nvidia[4-7]"}[5m]))`.
  Validate the query in Prometheus first: a scoped query matching zero
  series parses no number → that model's evaluator fails safe to FULL
  price with `last_error` (never a silent permanent discount). Per-model
  states are surfaced in `GET /admin/offpeak` (`models`) and rendered on
  the console Off-peak card.
- **Per-model pricing ratio** (the Off-peak panel's ratio editor):
  `PUT /admin/offpeak/models/{model_name}/fraction` (`{fraction: 0–1}`
  or `{fraction: null}` to clear) overrides ONE model's discount while
  its governing evaluator is ACTIVE — precedence: panel override →
  profile fraction → gateway default; inactive always bills 1.0. Stored
  in `offpeak_model_config`, TTL-refreshed in the evaluator loop,
  invalidated on write; the ledger keeps TRUE usage, so edits are
  forward-looking commercial terms only.
- **On-demand utilization history chart (2026-12-16)**:
  `GET /admin/offpeak/history?window=24h|7d` (default `24h`) returns a
  utilization time series for the global query and every per-model query,
  drawn as an inline SVG chart (enter/exit threshold lines plus the global and
  per-model lines) on the Off-peak tab. `window=24h` uses step 5m and `7d`
  uses step 1h; an unknown window is a 400. The endpoint runs the range tool
  (`settings.offpeak.rangeTool` / `PCAI_LLM_OFFPEAK_RANGE_TOOL`, default
  `prom_query_range`) through the same registered Prometheus MCP server
  (`settings.offpeak.mcpServer`), CONCURRENTLY for the global query
  (`settings.offpeak.promql`) and every per-model query
  (`settings.offpeak.modelPromql`); the tool must accept
  `{query, start, end, step}`. Prometheus/query failures never 500: an empty
  or unavailable range tool or an unresolvable Prometheus MCP server yields
  **200** with `available:false` and a named top-level `error` (copied onto
  each series), while an individual query's failure lands in that series'
  `error` and the remaining series still render; only an unknown window is a
  400. The chart keeps its documented 0–100% axis whenever any sample is in
  range: a pathological out-of-range sample (e.g. one bad DCGM scrape) is
  clamped to the edge and disclosed in the meta line (`N sample(s) above 100%
  clamped (max ...%)`) instead of rescaling the whole plot; only a query whose
  every sample is outside 0–100 falls back to a rounded ceiling (max 1000%).
  Response shape: `{window, since, until, step,
  enabled, available, error, source: {mcp_server, tool}, enter_pct, exit_pct,
  fraction, default_fraction, global: {label, promql, points: [[ISO, float],
  ...], series_count, last_value_pct, active, fraction, error}, models:
  {name: {label, promql, points, series_count, last_value_pct, active,
  fraction, fraction_override, error}}}`. Strictly ON-DEMAND: the history is
  fetched when the admin presses the 24h/7d buttons — no background polling
  and no DB writes. The existing 30 s sparklines stay.

## MCP federation

Registered MCP servers (name + URL, typically `*.svc.cluster.local` in-cluster)
are federated behind the gateway's single `/mcp` endpoint (MCP 2.0,
stateless streamable-http).

- **Per-tool ACLs, default-DENY**: `mcp_tool_acls` rows are
  (key_id, server, tool, allowed). Access is checked **per tool** — a
  server-level allowlist is trivially bypassed by a server that gains one
  tool, so the ACL granularity is the tool.
- **Flat per-tool surface (default)**: `tools/list` returns the calling
  key's GRANTED tools as individual MCP tools named `{server}__{tool}`
  (sanitized to the MCP name grammar — disallowed characters become `_`,
  names over 64 chars are truncated to a 56-char body plus an 8-char
  sha256 suffix of the raw name), each carrying the upstream tool's real
  inputSchema and annotations. The listing is ACL-filtered per request
  (default-deny): a server on which the key holds ZERO grants contributes
  nothing — not even its URL; a key with zero grants sees only the two
  gateway tools (and triggers zero upstream fetches). The gateway tools
  `mcp_catalog` + `mcp_call` remain listed FIRST as the compat surface for
  off-cluster consumers that still call by explicit name.
- **One choke point, two name forms**: `tools/call` accepts flattened AND
  legacy names, and EVERY path funnels through the same gate chain —
  validation → RPM rate limit → registry lookup → per-key ACL
  (default-deny) → server tool-policy → proxied call → ledger settle. The
  flat surface re-exposes upstream tools BY NAME only; it does not create
  a second enforcement path. Flattened names resolve longest-prefix
  against the current enabled registry, with a merged sanitization map as
  the fallback for names sanitization mangled. Every call is
  ACL-checked, server-policy-checked, RATE-limited (RPM axis only) and
  ledgered as `mcp:<server>:<tool>`.
- **Fleet priority**: additive `mcp_servers.priority` (lower = preferred —
  the same convention as model pools) orders the registry snapshot, hence
  the `mcp_catalog`/`tools/list` output order AND the failover chain.
  `POST /admin/mcp-servers` accepts an optional `priority` (default 0);
  `PATCH /admin/mcp-servers/{name}` preserves the current value when
  omitted (an explicit 0 is honored); the console has a Priority field on
  register and an inline-editable table cell (instant-apply PATCH).
- **Failover (flattened calls only — a deliberate asymmetry)**: on a
  TRANSPORT failure (unreachable, timeout, protocol error — never an
  upstream tool-error result, which is a real answer) a flattened call
  retries the next priority-ordered enabled server that (a) exposes the
  tool per the CACHED listing, (b) the key holds an explicit grant on, and
  (c) passes tool policy — bounded by `PCAI_LLM_MCP_FAILOVER_ATTEMPTS` (2)
  retries after the primary. Each attempt settles under its own
  `mcp:<server>:<tool>`; the final error carries the attempts. Explicit
  `mcp_call(server, tool)` NEVER fails over: the caller named the server,
  and silently moving the call would change what was addressed.
- **Listing cache**: per-server upstream listings are TTL-cached
  (`PCAI_LLM_MCP_CATALOG_CACHE_S`, default 60 s) — key-independent
  payloads (per-key ACL filtering always happens after the cached fetch),
  server-level auth only, invalidated via a registry-change hook fired
  inside `registry.refresh()` (every admin register/update/toggle/refresh
  funnels there). STALE-ON-ERROR: a fetch failure with a cached entry
  present serves the STALE listing (discovery availability beats
  freshness); without an entry the server is skipped-with-error as
  before. Cold start pays a bounded fan-out once (15 s/server metadata
  timeout).
- **Cross-replica convergence**: the registry snapshot is per-process, so a
  mutation served by one replica used to leave its siblings stale until they
  restarted (console "test" 404s, relay `unknown server`). The registry now
  polls a DB watermark (`count(*)` + `max(updated_at)` over `mcp_servers` and
  `model_endpoints`, the stamps maintained by a trigger so out-of-band SQL
  edits count) every `PCAI_LLM_REGISTRY_WATCH_S` (5 s) and refreshes only when
  it moved; the console's two registry reads additionally re-check on read
  (`PCAI_LLM_REGISTRY_ADMIN_FRESH_S`, 1 s, fail-open). The local refresh after
  a committed mutation stays — that is what makes the SERVING replica
  immediately correct.
- **Kill switch**: `PCAI_LLM_MCP_FLAT_TOOLS=0` reverts `tools/list` to
  exactly the two gateway tools and flattened names to unknown-tool
  errors — the pre-flat surface, bit-for-bit.
- **Server tool policy**: `all` (default — registering a server means its
  tools are grantable) or `allowlist` (only listed tools are grantable AND
  callable — defense-in-depth on top of the per-key pairs). An EMPTY
  allowlist carries no operator intent and is migrated to `all`.
- **Credential modes** (first hit wins): panel token (Fernet-encrypted,
  master-key gated, rotation = paste + Save), by-ref K8s Secret
  (`auth_secret` → env `PCAI_LLM_MCP_KEY__<NAME>`), or open. Per-key
  overrides layer on top (see above).
- **Operator inspector** (`POST /admin/mcp-servers/{name}/tools/{tool}/invoke`): the
  console's MCP tab opens a two-pane inspector from the server NAME — the live tool
  catalog in a filterable scrollable left list, and on the right the tool's
  description, a form GENERATED from its `inputSchema` (string/number/integer/
  boolean/enum/array/object, honouring `title`/`required`/`default`/`description`),
  a raw-JSON escape hatch and an Execute button. This is a NEW privileged capability
  and is written as one: admin-only with no key-grant path (grants bound what a
  TENANT may call; this is the operator inspecting a server the deployment itself
  registered), the tool must be in the server's LIVE catalog so the route is not an
  arbitrary-name proxy into an in-cluster upstream, every call writes an `mcp.invoke`
  admin-audit row naming server/tool/outcome/arguments, and the result is NOT
  screened with `_screen_mcp_result` — that screen exists because tool output
  re-enters a MODEL, while here the bytes go to the operator's browser, which escapes
  them; screening would corrupt the very output being debugged. A tool outside the
  server's allowlist still executes (the operator surface is above tenant policy) and
  the response reports `admitted: false` so the panel says so. An upstream tool ERROR
  is a 200 with `ok: false`: the tool ran and refused, which is an answer, not a
  transport fault. Bounded at 120 s server-side, with a 125 s browser budget — the
  console's default 20 s would have aborted a legitimately slow tool while the
  upstream was still working.

- **Tool-definition pin management (2026-12-18)**: the MCP tab's
  **Tool-definition pins** card sits under the registered-servers table and is
  the operator lever for `block`-mode pinning — it lists the durable
  `tool_pins` rows beside this replica's live memory pins (`synced` /
  `memory_only` / `db_only` / `diverged`), checks the definitions being served
  against the approved digests (`match` / `changed` / `vanished` /
  `unavailable` / `unregistered`), and re-approves one pin or all (all needs
  explicit confirmation). Re-approval needs no restart and reaches the sibling
  replica: before any pin refusal each replica re-reads the durable approval
  record (rate-limited reconcile). Audit action `tool_pin.clear`. Full story:
  [Tool-definition pinning](#tool-definition-pinning-rug-pull-defence);
  endpoints: [`API.md`](API.md) § 4.4.

## Argument-level destination policy (arg_policy)

The gateway's authorization is PAIR-granular ("may this key call
`searxng.fetch_content`?"); the exfiltration class it faces is
ARGUMENT-granular. A model that wants to reach a host it cannot reach
itself does not need a new grant — it asks a PERMITTED tool to do it, and
the gateway's own pod makes the request. Nothing in the ACL chain ever saw
the URL. This stage sees it.

- **One implementation, both model-driven paths**: the `/mcp` surface's
  gate chain (between the ACL gate and the server tool-policy gate) AND the
  relay executor (the tool calls a model makes DURING a chat turn — the
  path that actually carries the attack) run the same function, in the same
  order, with the same settle status. A second copy of the stage would be a
  second thing to bypass.
- **It blocks WHERE, not WHAT**: the stage judges only where a tool may
  send a request — an argument that is entirely a destination (a URL, an IP
  literal in any encoding, a scheme-prefixed string). Exfiltration by URL
  payload inside an otherwise-legitimate argument survives this stage by
  design — that residual is what the read+egress separation (below) bounds.
- **The whole-string rule is the false-positive story**: fleet tools take
  SQL, YAML manifests, base64 chart payloads, regexes, workspace paths and
  command lines — a blanket "does the argument contain 127.0.0.1" scan
  would refuse half the fleet. A string is a DESTINATION only when it is a
  destination in its ENTIRETY: no whitespace/control characters (a URL
  cannot carry a raw space; SQL, manifests, prose and `kubectl` command
  lines all do — the one exception is a hierarchical URL, where a client
  percent-encodes the space and the wire bytes are identical to the refused
  spelling); the WHOLE string an IP literal (`127.0.0.1`, `2130706433`,
  `0x7f000001`, `127.1`, `0177.0.0.1` all decode and hit the range check);
  or a string that STARTS with a URL scheme and parses. A scheme-prefixed
  string that FAILS to parse is REFUSED, never waved through — "could not
  parse" is not evidence of safety.
- **Modes** (`PCAI_LLM_MCP_ARG_POLICY`, default `enforce`): `enforce` |
  `warn` | `off`; an unrecognised value fails CLOSED to `enforce` (a
  typo must not silently disable a refusal stage). Per-tool exemptions:
  `PCAI_LLM_MCP_ARG_POLICY_EXEMPT` (comma-separated `server.tool` globs) —
  prefer an exemption over turning the stage off.
- **Egress class** (`PCAI_LLM_MCP_ARG_EGRESS_SERVERS`, default the
  federation egress class `searxng`): only egress-class servers deny
  cluster-internal targets (`PCAI_LLM_MCP_ARG_DENY_CLUSTER_HOSTS`, default
  true — a web fetcher has no business reading `.svc.cluster.local`) and
  resolve hostnames (`PCAI_LLM_MCP_ARG_POLICY_RESOLVE`, 2 s bound; a
  resolution FAILURE allows — a resolver that cannot answer says nothing
  about the name). `PCAI_LLM_MCP_ARG_TELEMETRY` observes argument shapes
  (base64 blobs, long queries/paths) as a metric — never a refusal.
- **Read + egress separation** (`PCAI_LLM_MCP_SEPARATE_READ_EGRESS`,
  default `warn`): flags a key whose grant set holds BOTH a read-class
  server (k8s-ops, logsearch, mm-rag, prometheus, seaborn, sqlhandler read
  tools) and an egress-class server (`searxng`) — the
  read-data-then-send-it combination. Server classes come from ONE constant
  (`mcpf/federation.py::MCP_SERVER_CLASSES`). `warn` proceeds and ticks
  `gateway_mcp_policy_blocked_total{reason="read+egress-warn"}` + one
  WARNING per offender; `enforce` refuses EVERY call from a both-classes
  key (the whole grant set is the violation — the key is mis-scoped, not
  the individual call), so the rollout order is: run `warn`, re-scope the
  flagged keys (profile preset stamps or per-key grant writes) until warn
  is silent, THEN flip to `enforce`. The admin-tool hard stop (sqlhandler
  `admin_*` refused on the MCP surface unless the key carries
  `mcp_admin`) is NOT behind this knob — it is unconditional.

## URL guard (the one SSRF deny-list)

One shared deny-list for every outbound URL the gateway may touch, born as
the registration-time gate on admin-supplied upstream URLs and extended to
model-supplied arguments — the two consumers share the predicates so they
cannot drift.

- **Two consumers**: registration-time validation (admin-supplied model
  endpoint `base_url`, MCP server `url`, webhook `url` — behaviour
  preserved byte-for-byte) and the argument-level policy stage above (the
  model-supplied path). The predicates live in `core/url_guard.py` — pure
  policy, no FastAPI imports: the CALLER decides whether a refusal becomes
  an HTTPException, a ToolError, or a log line.
- **Posture amended for in-cluster reality**: RFC1918 stays ALLOWED — this
  gateway's legitimate upstreams ARE private services. Hard-denied: loopback,
  unspecified, link-local/metadata (169.254.169.254), CGNAT, plus operator
  CIDRs (`PCAI_LLM_URL_DENY_CIDRS` — a JSON array env for stricter sites).
- **Non-canonical encodings are decoded, never waved through as
  hostnames**: decimal/hex/octal/short IP forms all reach the range check.
- **Resolution failure is not evidence of danger**: a resolver that cannot
  answer says nothing about the name; callers warn and skip (the documented
  rebinding-after-registration residual), never refuse on a resolver error.
- **TLS verification is unconditional upstream**: there is no
  `verify=False` knob anywhere — a private-CA site sets
  `settings.upstream.caBundle` instead (DEPLOYMENT.md § Upstream CA bundle).

## Upstream credential resolution (upstream_auth)

The ONE place a bearer key is attached to an upstream call. The forward
path has always needed it; context-window discovery needs it too (the
`/v1/models` card that publishes `max_model_len` sits behind the same
auth) — a second copy of the resolution order would be a second thing to
get wrong, and the failure mode is silent (an unauthenticated probe just
401s and the window stays unknown).

- **Precedence** (first hit wins, identical for model endpoints and MCP
  servers): panel token (Fernet-encrypted under the master key) → by-ref
  Secret (name resolved out-of-band to `PCAI_LLM_UPSTREAM_KEY__<NAME>` /
  `PCAI_LLM_MCP_KEY__<NAME>`) → open (no credential attached).
- **Lossy Secret-name normalisation warns once**: the env handle folds
  `-` and `_` to `_` (env grammar), so `a-b` and `a_b` alias ONE env
  var and one credential. A hyphenated Secret name logs a one-time warning
  per process — folding silently would make two endpoints share a
  credential with no trace in the logs. Prefer underscore spellings.
- **Rotation semantics follow the mode**: panel rotation = paste + Save
  (no restart, and invalidates nothing else); by-ref rotation = update the
  Secret + restart the pod (env is read once at process start).

## Routing

- **Profiles — budget-driven model cascade**: a profile carries an
  ordered model list (`profiles.model_order`, e.g.
  `['llm-0','llm-1','llm-2']`) and users attach it via
  `PUT /admin/users/{id}/profile`. Each request independently serves the
  **first model in the ordering with budget headroom** — as users run out
  of LLM 0 they land on LLM 1, then LLM 2, with no switch-over event to
  manage (the ordering emerges from the ledger). Semantics: a **pinned**
  request to an available model never cascades (pinning = "I need THIS
  model"); only budget exhaustion on the pinned model promotes it to the
  ordering. Unregistered names ("auto") resolve through the ordering. The
  key's `allowed_models` is a hard boundary. Total exhaustion → 429 with a
  per-candidate breakdown (`cascade_attempts`). The response's `model`
  field always reports what actually served, and the ledger records it.

- **Load-aware cascade head** (opt-in: `settings.routing.loadAwareCascade.enabled` = env
  `PCAI_LLM_LOAD_AWARE_CASCADE`, default **false**): the `auto` cascade
  entry picks its HEAD once per conversation — at START, keyed by
  `thread_key` — from the per-model **off-peak state** the billing
  evaluator already maintains (ACTIVE outranks loaded/never-sampled; ties
  keep profile order; off-peak off = all equal). The pick is **sticky for
  the conversation** (Postgres-backed `model_stickiness`, replica-safe):
  "if it went to Inkling, stay with Inkling" — only a START re-picks, plus a
  mid-conversation drop+re-pick if the sticky head leaves the servable set
  (deregistered, or out of the key's ACL/ordering). Pinned
  requests, budget/rate gates and 429 failover walk unchanged, off-peak
  **billing untouched**, feature off = **byte-identical** admission; every
  head decision logs one INFO line and bumps
  `gateway_cascade_head_picks_total{picked,reason=sticky|load|default}`.

- **Complexity routing — the pseudo-models `routing` / `routing__X`**:
  clients ask for "the cheapest model that fits" and the gateway decides
  against the profile's OWN ladder — no registry entries, no migration
  (the names are recognized by SHAPE, never registered in
  `model_endpoints`). A profile opts in per-request-policy; every other
  request path passes through untouched.

- **Routing policies** (`profiles.routing_policy`, default `off`):
  `off` — both pseudo names behave byte-for-byte as they do today, i.e.
  as unregistered aliases cascading through `model_order`; `shadow` —
  serve exactly as `off` would, but compute the routing decision and
  stamp it on the ledger row; `active` — serve the routed model through
  the normal pinned/budget machinery (budget exhaustion still walks the
  ordering, and admission failover treats the routed model as PINNED so a
  429 walk can never promote the request above the ceiling). Both knobs
  are console-editable (`POST /admin/profiles`; `routing_min_model` must
  be empty or name a model ON the ladder — a floor off the ladder is
  silently unusable downstream, so the API refuses it with a 400) and go
  live within ~60 s, no restart: the proxy reads them through a per-user
  TTL policy cache (profile knobs change on operator action, not per
  request). The fleet kill switch (`PCAI_LLM_ROUTING_ENABLED=false`) makes
  an opted-in profile behave exactly like `off` — its `X-PCAI-Route`
  header reads `off` so the state stays visible.

- **Routing ladder (ceiling/floor)**: the ladder is the profile's
  `model_order` REVERSED (cheap-first). `routing` → ceiling = first model
  of the ordering; `routing__X` → ceiling = X (hard boundary:
  unregistered → 404, not in the key's `allowed_models` → 403 — also
  enforced inside the availability walk, so a routing name can never
  launder a model past the ACL). Floor = the profile's
  `routing_min_model` position, clamped to never sit above the ceiling;
  an empty or unknown floor pins to the ceiling (no downgrade) with a
  one-time warning. A profile with NO `model_order`: bare `routing` →
  404 ("routing requires a profile model ordering"); `routing__X` →
  serve X pinned.

- **Hard models as rungs (2026-11-08)**: a chat MODEL GROUP and — with
  `PCAI_LLM_ROUTING_AGENTS_ENABLED` on — the key's OFFERED AGENTS are
  routing candidates alongside pools. A group is ONE rung whose member is
  picked at request time (and pinned); an agent is a hard model whose tool
  surface + system prompt is applied when the router picks it (safe:
  routing runs BEFORE the request is prepared). A group may sit on the
  profile ladder (one rung instead of three) and in the routing allowlist;
  agents are PER-KEY (the profile's agent menu), so they join the window
  automatically at the cheap end — their capability is not declared on the
  ladder. Both are advertised as `routing__<name>` and can be named as a
  ceiling.

- **Routing score** (deterministic, pre-generation, no extra model
  calls): chars/4 over every message's content (the system prompt rides
  along) + tool-definition JSON bytes // 64 + 100 per message beyond the
  first + min(max_tokens, 4096) // 8. Two cut points (defaults 1500 /
  6000 estimated tokens) map the score to a ladder position: below tier 1
  serves the floor, below tier 2 the middle of the floor..ceiling window,
  at/above tier 2 the ceiling. Unavailable models walk UP within the
  window (the request gets the cheapest AVAILABLE model that fits — where
  available means the ADMISSION GATE would admit it: key ACL, healthy chat
  pool, and budget headroom for THIS request's estimate, per-key AND team
  envelope); a
  router error or any doubt serves the ceiling — routing can only
  DOWNGRADE when the heuristics positively say the cheap model fits,
  never as a side effect of a failure, and the choice is made before the
  first token (a stream cannot switch models mid-flight; mid-relay budget
  exhaustion still walks the ordering as capacity failover).

- **Routing visibility**: `X-PCAI-Route` rides EVERY chat response of an
  opted-in profile (streaming, non-streaming and relayed) —
  `shadow ceiling=<c> would=<w> reason=<cut>`, `active ceiling=<c>
  served=<s> reason=<cut>`, `off` (profile opted in, fleet switch down),
  `reason=direct` for non-pseudo requests; absent entirely when the
  profile policy is `off`. The ledger's `routing_policy` /
  `routing_ceiling` / `routing_served` / `routing_reason` columns are
  stamped on pseudo-model requests only: shadow stamps the would-serve
  model while the `model` column keeps recording what actually served
  (ledger truth); active stamps the post-gate ACTUAL (the budget gates
  may have promoted the request after the router picked).

- **`GET /v1/models` routing entries**: when the CALLING key's profile
  policy is shadow/active and the master switch is on, the listing
  appends `routing` + `routing__{X}` for each registered chat model, chat
  group, and (with the agents flag) offered agent the key may use, each with
  `"pcai": {"type": "routing"}` and — when capacity is
  known — `pcai.capacity` aggregated over that entry's floor..ceiling window
  (`ok` = at least one rung can serve, `warn` = the tightest rung's band,
  `candidates` = {ok, blocked} counts). Off-policy keys
  see nothing new — for them the names behave as plain aliases, and
  listing them would suggest semantics the profile never signed up for.

- **Routing runtime config — the console's Routing panel**
  (`GET/PUT /admin/routing/config`, `POST /admin/routing/prompt-preview`):
  DB-backed operator overrides over the env defaults, the same shape as
  the distiller config (`core.routing_config`; 60 s TTL cache, degrade-
  not-fail, one transaction per write, every edit audited as
  `routing.config`). It carries four things the env alone could not:

  1. **Which models the router may route TO** (`allowed_models`, empty =
     every registered chat model). This is the router's own ceiling, NOT
     a key ACL — a key's `allowed_models` stays a hard per-key boundary
     that no routing decision can widen (`routing__X` still 403s on a
     model the key may not use).
  2. **The decision-model prompt** — a template for the model that will
     eventually replace the heuristics.
  3. **Live GPU-load injection** into that prompt, sourced from the SAME
     off-peak evaluator the billing discount reads, so the prompt and the
     price can never disagree about how busy the fleet is.
  4. **`enabled`**, AND-ed with `PCAI_LLM_ROUTING_ENABLED`: the env flag
     owns the mount, the row owns whether routing acts.

  Both name fields validate against the registered **chat** pools, not the
  whole registry: the ladder is a chat concept, and an allowlist naming only
  embedding pools would intersect to empty against the chat candidates — which
  the allow-all fallback then reads as "every chat model", the opposite of the
  saved restriction. Refusing a non-chat name at save time keeps that fallback
  reserved for ids that genuinely vanished from the registry.

  **`decision_mode` — off | shadow | active (default `off`).** This is the
  switch that actually consults a decision model:

  | mode | behaviour |
  |---|---|
  | `off` | the shipped heuristics, byte-identical, even with `decision_model` set |
  | `shadow` | the model is asked and its answer recorded, but the heuristics serve — labelled data with zero latency risk |
  | `active` | the model choice serves, when it clears `decision_min_confidence` |

  `off` is the default on purpose: pointing the knob at a model must never
  change behaviour until an operator says so. The rollout is therefore a
  two-step — set `decision_model`, run `shadow` to collect what the model
  WOULD have served against what actually served, then flip to `active`.

  **The confidence floor is load-bearing.** d3-turbo returns calibrated
  probabilities, and a measured 3-way model choice on a real request came back
  at **0.43** — it genuinely does not always know. Below
  `decision_min_confidence` (default 0.60) the heuristics stand and the
  deferral is logged. Serving a coin-flip in preference to a deterministic
  heuristic would make answers worse, breaking the router core contract that
  routing can only downgrade when the cheap model positively fits.

  **What the model sees is a SUMMARY, not the prompt.** d3-turbo advertises
  `validated_input_tokens: 32768` and answered in ~790ms on a small state;
  shipping a 100k-token conversation would blow the budget and dominate the
  latency. The state carries the structural signals that separate "cheap model
  fits" from "needs the ceiling": estimated prompt tokens, message/tool counts,
  requested `max_tokens`, and per-candidate cost and live GPU utilization. It
  never contains message content.

  **A decision can never escape the ladder.** The model is offered exactly the
  floor..ceiling window the heuristics walk (already filtered by the key ACL
  and endpoint health), and an answer naming anything outside that set is
  discarded — the decision path cannot launder a model past a profile ordering
  or a key boundary.

  **Every failure is fail-safe.** Transport error, timeout
  (`decision_timeout_ms`, default 2500, clamped 250–30000), malformed payload,
  an unoffered choice, or low confidence all resolve to "the heuristics stand".
  A decision model that is down costs a downgrade opportunity, never a request.

  The decision endpoint is registered like any other pool with
  `model_type: "decision"` — the vLLM-SR System One family (`POST
  /v1/systemone`, no `/v1/chat/completions`, `output_tokens` always 0). That
  type keeps it out of `/v1/models` and out of the routing ladder: it CHOOSES
  a model, it cannot SERVE one.

  The audit row for a save records the prompt's LENGTH, never its body —
  the trail is append-only and never pruned, so a 20 000-char prompt would
  otherwise be copied into every row.

  The prompt is a **template, not `str.format`**: no `eval`, no attribute
  access, and an unknown `{{placeholder}}` is left VERBATIM so a typo is
  visible in the preview instead of being silently swallowed.
  `{{models}}` / `{{model_list}}` / `{{decision_model}}` carry the
  routing context; `{{gpu_load}}` / `{{gpu_load_json}}` carry the live
  utilization (`- Qwen3.8-27B: 42.1% util (low demand, 0.5x)`, or
  `- <name>: no data` when the evaluator has no sample — it never
  fabricates a number). With `inject_gpu_load` off both GPU placeholders
  render `(gpu load injection is off)`. `max_prompt_chars` truncates the
  RENDERED prompt so a large snapshot cannot blow the model's context.

  The preview route renders with the SAVED config plus in-memory
  overrides and **writes nothing** — it is a read, so an operator can
  iterate on a prompt without leaving audit rows for every keystroke.

- **`GET /v1/models` announces what it hid**: the response carries
  `X-PCAI-Models-Denied: <n>` — how many registered models this key's
  `allowed_models` filtered out (`0` for an allow-all key). The JSON body
  is unchanged, so existing clients are byte-identical. This closes a real
  support trap: a key that could not see a model it expected had no way to
  distinguish "the gateway does not serve that model" from "my key is not
  allowed to use it", and the chat console's dropdown silently showed the
  shorter list. `/admin/presented-models` is the admin-side counterpart —
  the registry-truth view of everything `/v1/models` can present
  (aliases, routing pseudo-models, registered pools with their health,
  ceiling, off-peak state and routing eligibility), so an operator can see
  the whole advertised surface without impersonating a key.

- **A profile's `model_order` is also an ACL — and now says so.**
  Enrollment derives a key's `allowed_models` from the profile's ordering
  (`[m for m in model_order if m in registered]`), which is the right
  least-privilege default but made a stale id in the ordering silently
  REMOVE a model from every enrolled key — no error, no warning, just a
  shorter dropdown. `POST /admin/profiles` now refuses an ordering entry
  that is not a registered model, naming it, and `GET /admin/profiles`
  reports `stale_models` (ordering entries with no pool) and `acl_effect`
  (the ordering ∩ registry, i.e. what an enrolled key will actually be
  allowed) so the console can show the double duty explicitly.

- **Shadow-first rollout, and a deliberate name reservation**: a learned
  router needs LABELED data before it can be trusted with spend — the
  shadow ledger pairs what actually served (truth) with what the
  heuristic WOULD have served, making the fleet's own traffic the
  evaluation set (and future training set). And `model: "routing"`
  previously resolved as a plain alias; registering the semantics CHANGES
  that — for opted-in profiles only (`off` profiles keep the legacy
  behavior).

- **Pools**: a virtual model name maps to N physical endpoints
  (`model_endpoints`: base_url, priority, weight, model_type, enabled).
  Typical pools: vLLM/SGLang stacks, quantization variants, cache regimes.
- **Type gates**: `/v1/chat/completions` only serves `chat` pools and
  `/v1/embeddings` only `embedding` pools — a chat request must never hit
  an embedding endpoint.
- **Selection**: among enabled + cooled-down endpoints, the best (lowest)
  `priority` tier wins; within a tier, `weight`ed random. **`weight: 0` =
  standby** — receives no load-balanced traffic (it still serves via
  failover when nothing else in the tier is healthy). A tier where every
  endpoint has weight 0 is served in deterministic registration order.
- **`GET /v1/models`**: the caller-aware catalog — registered model names
  (filtered by the key's `allowed_models`), a synthetic `auto` entry
  (`pcai.type: "cascade"`, `pcai.order: [...]`) when the key's profile has
  a model ordering, and — when the key's profile opted into complexity
  routing (above) with the master switch on — the `routing` pseudo-model
  entries (`pcai.type: "routing"`). Endpoint-level priority/weight stay
  hidden — routing is the gateway's business.
- **Circuit breaker (per endpoint, in-memory)**: after
  `endpoint_failure_threshold` (default 5) consecutive failures the endpoint
  cools down for `endpoint_cooldown_s` (default 60 s) before being retried;
  a success resets the counter. Bad replicas quarantine themselves; the
  pool fails over within the healthy tier. **Breaker state survives
  registry refreshes** (carried by endpoint id) — a console save during an
  upstream outage must not hand a dead endpoint a fresh strike budget.
- **Credentials**: three modes, first hit wins — panel token
  (`auth_token_enc`, Fernet), by-ref Secret name (`api_key_secret` → env
  `PCAI_LLM_UPSTREAM_KEY__<NAME>`), or open. Never inline, never returned.
  **A pool's credential follows its endpoint across a base URL edit**
  (2026-11-18): the upsert identity is `(model_name, base_url)`, so re-pointing
  an endpoint at a new address is a NEW row — the console sends the row's
  previous URL as `api_key_from` and the stored ciphertext is copied onto the
  new row inside the same transaction, before the replace-prune removes the old
  one. A typed key wins; a source that names no stored credential is a 400, not
  a silently credential-less row.
- **Transport**: all upstream calls ride the in-cluster fabric
  (`svc.cluster.local`) over one shared httpx client with
  `upstream_timeout_s` (app default 600 s; the chart ships 900 via
  `settings.upstream.timeoutS`) and `follow_redirects=False`.
- **Conversation floor stickiness** (`settings.routing.sticky.enabled`, default
  off — it changes which model serves, so it is opt-in; the DB routing
  config `sticky_routing` overrides): a routed conversation holds a
  capability FLOOR and may escalate above it but never fall below it, so
  mid-thread turns do not silently downgrade to the cheapest model. The
  floor resets after `settings.routing.sticky.idleResetS` (1800) idle — without that,
  a long thread climbs monotonically to the ceiling.
- **`auto` routing opt-in** (`settings.routing.routeDefaultModel`, default off):
  arming routing must never silently change what an existing client request
  does, so the legacy `auto` alias keeps its plain ladder until a site
  flips this; the explicit `routing` / `routing__<model>` names always
  route.
- **Head exclusion** (`settings.routing.demandAwareExcludedModels`, default empty):
  models the conversation-START head must never pick (they stay on the
  plain `auto` ladder and the failover tail) — e.g. keep the tiny
  summarizer model out of the head decision while leaving it reachable.
- **Per-model `max_tokens` ceiling** (`settings.models.maxTokensCeiling`, JSON
  object, default empty): silently LOWERS a client's larger `max_tokens`
  for that virtual model (never raises) — the static complement of live
  context-window discovery (§ below).

- **Cost preference** (`routing_config.cost_weight`: `none` default |
  `low` | `medium` | `high`; per-request override
  `X-PCAI-Cost-Weight`): how much a candidate's PRICE weighs in the pick. One
  level feeds both engines so they cannot disagree for one request — the
  heuristics scale the complexity score before the tier mapping
  (1.0 / 0.85 / 0.6 / 0.4, so `high` lands a request one or two rungs cheaper),
  and the decision model receives `request.cost_preference` in its state
  (omitted at `none`) with a rule in the shipped prompt. It re-ranks INSIDE the
  profile's floor..ceiling window: it can never route below `routing_min_model`,
  never pulls a genuinely huge request off the ceiling (0.4× of 200k tokens is
  still far above the tier-2 cut), and never bypasses the availability walk.
  It needs PRICED candidates — an unpriced model carries no cost to weigh — and
  the served row's routing reason names the bias
  (`prompt_tokens<tier2+cost_high`) so the ledger explains a pick that looks
  cheaper than its prompt. An unrecognised header value is ignored with one
  WARNING (a header typo must not fail a request) and the fleet default applies.

## Session memory distiller

> **Configuring memory?** Start with [MEMORY.md](MEMORY.md) — the end-to-end
> walkthrough (mint a RAG key → create and ★ a dataset → attach the header
> override → prove the feed moves). This section describes the pipeline
> internals; MEMORY.md is the operator/user path into it. The pipeline shape
> (capture → sweep → gate → **automatic map-reduce** → write → recall) is
> drawn in [images/memory-progression.svg](images/memory-progression.svg).

One canonical pipeline turns a conversation transcript into a structured
project-summary memory (`[MEMORY INDEX | project: … | type: session-summary |
topics: …]` + What we did / Key decisions & rationale / Gotchas / How to
proceed), written to the calling key's RAG memory dataset. It replaces the
three per-harness implementations (DSH plugin, opencode agent, OWUI filter):
one prompt, one taxonomy, one credential path, one place to maintain.

* **Trigger**: `POST /v1/distill` (inline transcript) or
  `POST /v1/distill/conversations/{id}` (a stored conversation — the
  zero-payload shim for harnesses that push via /v1/conversations). Both are
  keyed surfaces: the X-API-Key envelope is the credential.
* **Attachment gate (capability probe)**: before ANY spend, the gateway
  calls the memory server's probe tool (`memory_status` on mm-rag) WITH the
  key's own credentials; the BACKEND resolves the caller's identity from the
  presented key (mm-rag D15 X-API-Key -> the /access-page star binding or
  `MEMORY_DATASET`) and answers available/writable/unlocked about its own
  caller. Not attached -> `200 {"ok": false, "inert": true}` and NOTHING
  runs. TTL-cached (60s). The memory server, write tool, and probe tool are
  deployment config (`distillerMemory*` values) — any backend with an
  identity-routed write tool integrates, not just mm-rag.
* **Universal capture (2026-10-09)**: the sweep's substrate is the
  canonical store — which EVERY harness using the gateway feeds
  automatically. Relayed agents (tool relay) capture post-loop; plain chat
  agents (raw SDK clients, opencode, OWUI raw mode) capture fire-and-forget
  on input and converge to the full conversation as clients resend history.
  No client changes; `X-PCAI-Conversation: raw` still opts a request out
  entirely. One-shot rows (single exchange) are never distilled.
* **Lifecycle (the DSH approach)**: long transcripts are map-reduced in
  adaptive windows before the final structured summary; a conversation that
  CONTINUES after distillation is re-distilled automatically (its marker is
  dropped on the next write; the scheduled sweep re-runs it when quiet).
* **Scheduling**: the housekeeping loop distills quiet conversations of
  memory-attached keys (debounce window, default 5 min). Admin-configurable
  (Admin UI → Memory Distiller): summarizer model (default: the caller's own
  routing), off-peak-only scheduling (scheduled distills run only while the
  SUMMARIZER MODEL's per-model off-peak evaluator reports low demand; the
  global evaluator is the fallback when no model is pinned or no per-model
  query is configured), quiet window, output cap, runtime enable. DB-backed
  overrides over the env defaults, audited.
* **Cost**: every distill LLM call settles ONE ledger row against the owning
  key and writes a `phase=distill` agent trace — the spend is attributed
  where the work happened, never free.
* **Failure semantics**: a memory-write failure is reported as `ok: false`,
  never a 5xx; a skipped row (gate down, collapsed transcript) backs off for
  `settings.memory.distiller.gateBackoffS` (default 900 — a broken dependency cannot starve
  newer rows) and returns to the due set when the window lapses. On a MODEL
  failure after the gates passed, `settings.memory.distiller.rawFallback` decides: `true`
  (app default, the historical DSH contract) writes the raw transcript as
  `session_history` so a session is never lost — but mm-rag chunks a raw
  transcript (measured: 126 fragments from one session), diluting recall;
  `false` (the shipped G2 example) leaves the row due and retries — nothing
  is lost (the conversation stays in `canonical_conversations`) and the
  memory store only ever receives distilled summaries.
* **Output cap and thinking**: `settings.memory.distiller.maxTokens` (4096) caps
  the distill OUTPUT — an overrun is rejected whole by
  `document_is_complete()`, so the memory write is LOST rather than
  shortened (keep the prompt target short; leave this as headroom).
  `settings.memory.distiller.disableThinking` (true) sends
  `chat_template_kwargs {"enable_thinking": false}` (the Qwen3/SGLang
  switch); engines without the kwarg ignore it, so leaving it on is safe
  for non-reasoning summarizers too.
* **Title requests are never canonical** (`settings.memory.capture.skipTitleRequests`,
  default true): a title-generation request would otherwise be captured as
  a canonical row and distilled into a bogus "session summary" whose whole
  body is a title string. Detection is structural (the chat-template shape,
  not prose), so a user who pastes a title framing into a real chat still
  gets their conversation remembered.
* **Playbook emission (optional, structured)**: when the trace carries tool
  data (assistant `tool_calls` blocks or `role=tool` rows) and shows at
  least `MIN_TOOL_CALLS` tool calls with a clean terminal status, the
  distill may append ONE extra `## Playbook` section — a fenced-JSON object
  after the four required sections (which stay the only required ones; a
  trace without tool data stays eligible and the prompt-side gate governs).
  The outcome label is INFERRED from trace signals only — "inferred" is
  never stamped onto a model-supplied outcome; where nothing was inferable
  the model's claim may be stored but carries `outcome_source: "unverified"`.
  The contract is pure stdlib (`core/playbook.py`) and independently
  retrievable, so a playbook can be consumed without re-reading the session.
  **Quality gate (2026-12-17)**: because a playbook may be written to a
  team-shared store, the write path applies a deterministic floor after the
  structural gate (`core.playbook.playbook_quality_errors`): at least 3
  substantive steps (>=16 chars, non-placeholder), a specific reusable
  signature (>=24 chars, >=5 words, >=2 domain tokens; no date, session or
  first-person reference), a substantive precondition (>=12 chars), at least
  one named failure mode (>=8 chars), no personal home path anywhere and no
  credential-shaped value. A weak playbook is OMITTED while the summary is
  still written with the section stripped; `validate_playbook` /
  `PLAYBOOK_KEYS` are unchanged, so stored records still parse. The prompt
  (`PROMPT_VERSION` `dsh-2026-12-17`) teaches the same bar - canonical task
  class reusable across users, observable preconditions, concrete commands,
  named traps, omit one-off/personal sessions, never include secrets. Shared
  playbook recall fields (`playbook_dataset`, `scopes`, per-record
  `scope`/`dataset`) are ignored by the gateway parser; the evidence loop
  still scores the bare memory id.
  **Inherited-evidence marker (2026-12-17)**: when a superseding playbook
  inherits the prior record's counters (`evidence_inherited`, plus
  `inherited_text_changed` when its prose was rewritten), the TASK line in the
  injected block says `[inherited evidence]` or `[inherited evidence; text
  changed]` between the evidence counters and the `| id:` scoring handle,
  so evidence transferred onto rewritten prose is not mistaken for the
  procedure's own record. Normal records render byte-identically; the handle
  extraction is unchanged.

## Usage surfaces

- **Cached main windows (2026-12-16)**: `level=24h|7d|max` (and `refresh=1`)
  on the ledger explorer, rollup and time series are served from the shared
  Postgres console cache; custom `since`/`until` windows stay live. Flags,
  headers and the full contract: § Console read cache (Usage + Traces) below.
- **Admin ledger explorer** (`GET /admin/usage`): last N ledger rows across
  ALL keys with filters (`key_id`, `user_id`, `model`, `status`, `since`,
  `until`), an ACTOR join (`key_name`, `key_prefix`, `user_name`,
  `tenant_name` — "who called what when"), GROUP BY rollups
  (`key|model|tenant|day` → requests/tokens/cached/hits/cost) and CSV
  export (`format=csv` → `text/csv` + attachment; 1000-row export cap).
  This is the chargeback/audit artifact; per-user shading in the console
  tints each user's rows and trace cards one of six ramps so one person
  reads as one color across tabs.
- **Rollup** (`GET /admin/usage/summary`): totals + per-model split
  (requests, in/out/cached tokens, cache hits, USD).
- **Time series** (`GET /admin/usage/timeseries`, the Usage tab's `▤ usage over time`
  button): cache-free input tokens (`prompt_tokens − cached_tokens`, floored at 0 —
  the work the model actually did) and output tokens, per USER per bucket. Grouped
  by user, not key, because a rotation mints a new key row for the same person and
  key grouping splits one human across generations. `bucket=auto` picks hour under
  48 h, day under 120 d, week beyond; an explicit bucket over 2000 points is a 400
  rather than 8784 unreadable hours. `routing` (the gateway's own decision turn) and
  `cache_hit` (a gateway cache hit never reached an upstream, so its prompt tokens
  are not input a model processed) are excluded — including either would inflate the
  exact line the chart exists to show. Every series is zero-filled to the axis so
  the chart has no gaps, and buckets are labelled UTC because the server truncates
  in UTC (local getters would name the day bucket `2026-11-01` as `10-31` west of
  Greenwich). Nothing is fetched until the button is pressed: the aggregate is not
  free, and charting on tab activation pays for a picture nobody looked at.
  The `split` select asks the SAME query three questions — **by user** (who
  spent it, the chargeback view), **by model** (what spent it, the capacity
  view), or **by user × model** (one line per combination, the only view where
  both halves are answered at once). The dimension swaps the identity columns,
  not the query: all three project the same three slots, the unused one riding
  as a typed NULL so the positional GROUP BY never changes. Every series
  carries a dimension-agnostic `label`, so one renderer serves all three.
- **Self-service** (`GET /v1/usage`): the calling key's budgets (both
  kinds, limit vs fraction-weighted spent), the current-minute rate window
  vs RPM/TPM, and the 20 most recent outcomes — the "why am I 429ing"
  surface, no admin involved. The chat UI's usage panel calls it and
  auto-opens on a 429.

## Console read cache (Usage + Traces)

The console's Usage and Traces tabs read full-ledger aggregates and
full-timeline trace reads. The three heavy "main levels" are served from a
shared Postgres cache so opening or switching a tab does not pay for the same
366-day aggregate on every click; everything else stays live.

- **Cached levels**: `24h` (last 24 hours), `7d` (last 7 days) and `max` (the
  366-day query cap). The query param is explicit — `level=24h|7d|max` — and
  cannot be combined with `since`/`until` (400). Other `since`/`until`
  windows remain LIVE; a `since`-only request (no explicit `until`) within
  ~2 minutes of now-24h, now-7d or now-366d is canonicalized to the matching
  level and cached — a request with an explicit `until` (a canned custom
  range) is never canonicalized. A span genuinely past 366 days (+2 min
  client-latency slack) is a 400, never a silent narrowing to the 366-day
  level.
- **Shared storage, 5-minute default**: entries live in the Postgres table
  `console_cache(cache_key PK, payload JSONB, computed_at timestamptz)`, so
  replicas share one snapshot instead of each warming process memory. The
  refresh interval / TTL is `settings.console_cache_refresh_s`
  (`PCAI_LLM_CONSOLE_CACHE_REFRESH_S`, chart
  `settings.cache.console.refreshS`), default **300 s (5 minutes)**; `0`
  disables caching entirely (every load is live — the pre-2026-12-16
  behaviour, and the rollback). A background prefetch loop refreshes the main
  admin views (usage summary, usage timeseries default view, usage ledger
  default view, traces default view) once per TTL, skipping an entry another
  replica refreshed within the last half-TTL; team-leader views cache lazily
  per enrollment. Rows are pure cache state and housekeeping prunes entries
  older than 7 days; a cache DB fault is swallowed (the live payload is still
  served), while a loader error (bad window/level) reaches the caller
  unchanged.
- **Live refresh**: `refresh=1` bypasses the cached entry, computes live and
  updates the shared cache entry. The consoles' refresh/reload buttons send
  it: the team leader Usage and Traces window selectors send `level=` for
  24h/7d/max and `refresh=1` on reload; the admin Usage window selector sends
  `level` for 24h/7d/max (30/90/365/custom remain live); admin Traces has a
  Window selector (24h/7d/max/custom) and its reload is live; the Usage
  over-time chart follows the same level and its render button forces
  `refresh=1`.
- **Cache metadata**: the summary/timeseries endpoints
  (`/admin/usage/summary`, `/admin/usage/timeseries`,
  `/team_leader/usage/summary`) add a top-level `cache = {enabled, level,
  hit, refreshed, cached_at, age_s, ttl_s}` when a level is used. The
  array-returning admin endpoints (`/admin/usage`, `/admin/traces`) keep
  their shape and carry the metadata in headers: `X-PCAI-Cache`
  (`hit|miss|refresh|disabled|bypass` — a cold/stale compute is `miss`, an
  explicit `refresh=1` is `refresh`), `X-PCAI-Cache-Age-S`,
  `X-PCAI-Cache-TTL-S`, `X-PCAI-Cache-Level`, `X-PCAI-Cache-At`.
  `/team_leader/traces` and `/team_leader/usage/summary` accept `level` +
  `refresh` (the traces array keeps its shape and the same headers);
  `/team_leader/usage` remains live.
- **What is not cached**: every non-preset `since`/`until` window (the admin
  Usage 30/90/365-day presets and custom ranges), the ledger explorer
  `/team_leader/usage`, single-request trace detail, and every request when
  `settings.cache.console.refreshS` is 0 (every load live). A cache hit or
  miss is metadata only — the payload of a level response is the same shape
  the live query returns. See API.md §4.5 and §4.11 for the endpoint rows.

## Console help panels (`[?]` readiness checklists)

A `[?]` beside the title of the three pages whose feature is gated by a
BOOT-TIME env flag — **Off-peak billing**, **Session memory distiller** and
**SSO self-mint default profile** — opens a checklist of what has to be true
for that page to do anything, with LIVE state per item. Those pages configure
only the RUNTIME half (DB overrides, evaluator state, tenant settings); the
flag half had no surface anywhere in the console, so an operator could save a
profile or a fraction, read "saved", and then watch nothing happen with
nothing explaining why.

* **`GET /admin/readiness`** (admin-gated, §4.8 of [API.md](API.md)) is the
  flag half: the SAME `settings` attributes the enforcement paths read —
  trust flag, forwarded groups, the self-mint kill switch, the mint tenant
  (reported `set` AND `valid` separately, because unset and malformed are
  different fixes for the same 503), the distiller mount + memory
  server/probe/write tool names, and off-peak enabled/server/tool/thresholds/
  per-model query count. Booleans and tool names only, and NO DB read — so it
  answers while Postgres is down, which is exactly when someone is reading
  these panels. It is a POSTURE read, not a health check: `enabled: false` is
  a legitimate state, never a fault.
* **Three states, never two**: ✓ in place · ✗ not in place · ⚠ cannot be
  checked from here. The ⚠ rows are the honest ones — the oauth2-proxy /
  AuthorizationPolicy front door, the RAG-side ★ memory-dataset binding and
  the per-key MCP credential are all invisible to gateway code, so the panel
  NAMES them and says so rather than claiming "all good". A two-state
  checklist would be a help panel that lies.
* **Rendering**: the `[?]` opens the shared `<dialog>` (native focus trap +
  Esc), long panels scroll (`dialog.dlg-scroll`), and an in-dialog ✕ closes
  without scrolling to the footer. Each panel ends with **Then verify** — the
  observable proof (the pill flips, `X-PCAI-Billing: offpeak-0.5`,
  `ok:true` from `/v1/distill`, the SSO card appearing) — plus a docs
  pointer. Every fetch degrades to ⚠, so a failed read never turns a help
  panel into a broken page.
* **Extending it**: one `HELP` entry keyed by the TAB id + one
  `button[data-help="<tab id>"]` beside the title. That the key is a real tab
  id is pinned by a test, as is the knob DRIFT GUARD: every `PCAI_LLM_*` the
  copy names must resolve to a `settings` attribute, so a renamed field fails
  the suite instead of the panel quietly telling operators to set a knob that
  no longer exists.

## Endpoint health

- **Passive surface** (`GET /admin/endpoints`): every registered endpoint
  row merged with its live in-memory breaker state — `state`
  (healthy|cooling|disabled), `consecutive_failures`,
  `cooldown_remaining_s`, `last_error`, `last_ok_at`/`last_fail_at`. The
  breaker was previously invisible; a dead replica was discovered by END
  USERS.
- **Active probe** (`POST /admin/models/{model_name}/probe`): GETs the
  endpoint's `/models` (both vLLM and SGLang implement it) with a hard 5 s
  timeout — probes the endpoint the router would pick right now. No ledger
  row (metadata call). MCP servers have the equivalent live check in
  `GET /admin/mcp-servers/{name}/tools` (a real `list_tools`, 15 s bound).
- Console: status dots + a `test` button per row in the Models and MCP
  tabs. A row's `edit` button loads the whole registration into the top
  form (MCP servers and model pools alike): model-pool edit reads
  `GET /admin/models/{name}/pool`, which returns the by-ref Secret NAME
  and an `auth_configured` boolean — never a credential value. Both tables
  share one action block: equal ghost buttons with the test result on its
  own line underneath, so a wide `ok · 122ms` or a fail message wraps
  inside the cell instead of re-flowing the row. The MCP Tools dialog renders
  upstream tool descriptions as whitelisted markdown (links, bold, `code`
  spans, leading-dash list items) — escape-first on semi-trusted upstream
  content: the text is
  entity-escaped BEFORE any transform and link URLs are charset-restricted
  (https? only, no quotes/whitespace), so upstream markup can never reach
  `innerHTML` as tags. No raw-HTML passthrough, no images/headings/tables.
- **KV cache detail on `GET /admin/endpoint-metrics` (2026-11-08)**: the
  rows gain `kv_*` fields read from the inference servers' own gauges
  (SGLang-only — vLLM rows read null): the GPU KV pool (`kv_gpu_pct` =
  the ACTIVE usage ratio — evictable radix-cache tokens are not holding
  it — plus the absolute used / evictable / max token gauges), the
  HiCache host-RAM L2 (`kv_host_*` — occupancy near 100% at
  write_through steady state is normal, not a fault), and the storage
  tier, which has NO occupancy gauge — `kv_disk_configured` (bool) +
  `kv_disk_hit_tps` (activity only) are all the disk story can be. The
  Off-peak tab's per-model cards render the strip under the sparkline
  (tiers with no data omitted entirely, replicas aggregated, the
  per-replica breakdown in the row tooltip). The same module's
  `load_rows()` is the 3-query load snapshot the model groups'
  background refresher consumes.
- **All-models cache utilization summary on the Off-peak tab (2026-11-09)**:
  a card above the per-model evaluators aggregates EVERY endpoint row —
  including models with no per-model evaluator — into POD MEMORY (the pod's
  container working set vs its memory limit), RAM (cached) (host HiCache L2 pool
  occupancy, tokens), and DISK (GPU active usage stays on the per-model
  cards: vLLM reports a ratio with no absolute pool size). POD MEMORY is the
  raw utilization (`container_memory_working_set_bytes` /
  `kube_pod_container_resource_limits`), summed over the cache-bearing pods —
  process memory (weights + host pool + runtime), not a token-to-byte
  conversion. RAM (cached) is the same `kv_host_used_tokens` /
  `kv_host_total_tokens` the per-model strips read, summed across pods
  (weighted percent, never a mean of ratios). The engine exports NO storage
  occupancy gauge, so a real disk number is read from the L3 VOLUMES:
  `settings.offpeak.diskSelector` (env
  `PCAI_LLM_ENDPOINT_METRICS_DISK_SELECTOR`) is a PromQL label selector
  over `kubelet_volume_stats_*` naming them — on G2 the Mooncake store's SSD
  offload PVCs — and `GET /admin/endpoint-metrics` gains
  `disk: {used_bytes, total_bytes, pct, selector}` (null when unset/unknown,
  never a fabricated 0%). Without a volume number the summary falls back to
  L3 activity/status; two extra PromQL calls run per snapshot only when the
  selector is set.
- **Background health probe** (`settings.healthProbe.*`, default off — turn
  it on after `GET /admin/endpoints` shows the fleet probed OK): the probe
  GETs the endpoint's `/models` on a cadence (`intervalS` 30, `timeoutS` 5)
  WITH the endpoint's own credential — an unauthenticated probe would 401
  on exactly the servers that need one — and trips the breaker after
  `failuresToTrip` (2) consecutive failures BETWEEN requests, so an idle
  endpoint dies before the first user rather than on them. Structural
  guard: `Pool.healthy()` ignores a probe verdict that would empty a pool —
  the blast radius of a probe mistake is degraded routing, never an outage.
- **TTFT failover** (`settings.upstream.failoverTtftS`, default 45 s, 0 disables):
  after a 2xx the stream waits this long for the upstream's FIRST SSE data
  line (keepalives do not count) — a wedged-but-200 upstream no longer
  holds a turn for the full request timeout before the pool fails over.

## Router extras

- **Per-model fallback chains** (`model_fallbacks` table;
  `GET/PUT /admin/models/{name}/fallbacks`): admin-curated failover per
  virtual model, layered on top of the profile ordering. Walked when the
  serving model cannot pick (`pool.pick()==None` — the pre-chain behavior
  was a hard 503 even for a pinned request) or answers with an upstream
  transport error / 5xx (post breaker-report — the pre-chain behavior
  relayed the bare 5xx). Every hop is re-gated at walk time: registered,
  inside the key's `allowed_models`, a HEALTHY chat pool, and fresh
  `check_budgets` headroom (an exhausted candidate settles its own
  `budget_exceeded` row and is skipped) — the chain is a preference list,
  never a policy or budget bypass. Each attempt settles under its ACTUAL
  model; `X-PCAI-Fallback` names the model failed over FROM. Plain
  streaming fails over only BEFORE the first byte; mid-stream death is
  unchanged. Bounded by `PCAI_LLM_MODEL_FALLBACK_MAX` (chart key
  `settings.routing.fallbackMax`, default 2; 0 = chains never walk).
  **Alias runtime continuation**: for an ALIAS request (`auto`) the profile
  ordering's TAIL — the models AFTER the serving one — is appended as the
  FINAL segment of the same walk, so an `auto` whose admitted model cannot
  serve (dead endpoint, transport error, 5xx) keeps cascading down the
  ordering even when no chain was curated, instead of 503ing answerless.
  The per-model chain is tried FIRST (an explicit per-model sign-off
  outranks the ordering) and both segments share the one
  `PCAI_LLM_MODEL_FALLBACK_MAX` bound. Pinned requests never cascade: their
  runtime net stays the per-model chain.
  Validation at save time: registered names only, no self-fallback,
  duplicates collapsed.
- **Router metadata in responses**: `X-PCAI-Served-Model` +
  `X-PCAI-Endpoint` headers on every chat response (always — no
  transparency cost, single `_relay_headers` choke point). The body
  `"pcai": {...}` block (served model, endpoint, `cost_usd` when priced,
  `cached_tokens`) rides ONLY on request header `X-PCAI-Metadata: 1` AND
  non-streaming responses — the module is a declared transparent proxy;
  body mutation is opt-in.
- **Zero-completion insurance** (`PCAI_LLM_ZERO_COMPLETION_RETRY`, chart
  key `settings.upstream.zeroCompletionRetry`, default OFF): 2xx + empty assistant
  text (string or content-parts shape) + `completion_tokens==0` +
  `finish_reason=='stop'` triggers ONE identical retry — non-streaming
  JSON path and the relay's final answer only, never plain streaming. BOTH
  attempts settle under the shared `request_id` (the first attempt was
  real GPU spend; budgets see both).
- **Native wire visibility for in-cluster tool calls**
  (`PCAI_LLM_RELAY_STREAM_WIRE_TOOLS`, chart key
  `settings.relay.streamWireTools`, default OFF): when on, the relay
  re-emits the model's `tool_call` deltas as native OpenAI chunks DURING
  the loop — informational only (no `finish_reason`; the relay still owns
  execution). OFF by default because executing stream clients (DSH)
  double-execute the re-emitted calls and phantom-error flat names — see
  DEPLOYMENT.md § values → environment variables for the full incident
  rationale. Handback deltas for CLIENT-offered tools are emitted
  unconditionally and are not affected by this flag.
- **Client tool-server dispatch** (chart keys `settings.relay.clientDispatch.enabled`
  / `settings.relay.clientDispatch.timeoutS`, env
  `PCAI_LLM_CLIENT_TOOL_DISPATCH` / `..._TIMEOUT_S`, default off / 120 s):
  when enabled, a key may register its local tools
  (`POST /v1/dispatch/register`, answered over the
  `/v1/dispatch/poll` + `/v1/dispatch/result` long-poll channel) and the
  relay merges `client__<tool>` into the model toolset per key — the model
  calls the client's local tools like any in-cluster tool and the result
  returns INTO the running relay loop. Routes 404 while the flag is off;
  keys without a live offer see byte-for-byte the handback behavior above.
  The timeout bounds ONE dispatch (an offline/busy client yields a tool
  ERROR after this long, never a hang; per-tool `timeout_s` values from an
  offer are clamped to `[1, timeout]`).

## Model groups

Named sets of EQUIVALENT chat models, selected by live load instead of a
fixed order — the load-balanced sibling of the ordered fallback chain
(§ Router extras): a chain says "try these in order", a group says "any
of these, take the idle one".

- **What a group is** (`model_groups` table; admin CRUD + read-only
  preview via `GET/PUT/DELETE /admin/model-groups` and `POST
  /admin/model-groups/{name}/preview`, API.md § 4.3). A group is a
  first-class ROUTE TARGET: a request may name it directly, a per-model
  fallback chain may list it, and `GET /v1/models` advertises it
  (`owned_by: "group"`, `pcai.type: "group"`) when the key may use it.
- **The pick** (per request, only with `model_groups_enabled` on):
  power-of-two over live queue depth — two members sampled, the one with
  the lower MINIMUM queue across its endpoints wins. Load is a BACKGROUND
  Prometheus snapshot (refreshed every `model_group_load_refresh_s`, 5 s;
  NEVER queried on the request path — the pick reads the in-memory view);
  a snapshot older than `model_group_load_stale_s` (30 s) degrades the
  pick to random, so a Prometheus outage must never stop model selection.
  A member with no load data draws a NEUTRAL rank over the OBSERVED score
  range (a single observed value ties it; no data at all is uniform
  [0,1]) — an unmonitored model is neither herded onto nor starved from.
- **The pins**: the conversation is pinned to the chosen member (`grp:`
  stickiness scope), and — with session affinity enabled too — to one of
  its endpoints (`ep:` scope), so the next turn does not re-prefill. A
  pin sticks until the member leaves the group or the key's ACL, or the
  member's WHOLE pool is unhealthy — one failed call keeps it (re-picking
  would cost a full re-prefill); the endpoint pin's drop-on-failure is
  unchanged.
- **Policy and budgets**: the SELECTED member bills and carries the ACL —
  a group never bypasses `allowed_models` or budgets (a key that may use
  one member may use the group; one that may use none gets 503 when no
  member qualifies — also the all-unhealthy answer). Groups never enter
  budget-capacity maps or the routing ladder.
- **v1 limits, stated**: chat members only; ONE level (a member may not
  be a group); `load` is the only policy (any other value is refused at
  save time, not silently coerced); no group-level budgets; groups do NOT
  enter profile ordering or the `auto` cascade. `X-PCAI-Group` names
  the group on the response (the member rides `X-PCAI-Served-Model`, the
  endpoint `X-PCAI-Endpoint`); a group reached via a fallback-chain hop
  is named by those two headers instead.
- **Config**: `PCAI_LLM_MODEL_GROUPS_ENABLED` (default off — off makes a
  group name unroutable while the admin API still stores the rows and
  routing is byte-identical), `PCAI_LLM_MODEL_GROUP_LOAD_REFRESH_S` (5),
  `PCAI_LLM_MODEL_GROUP_LOAD_STALE_S` (30); chart keys
  `settings.routing.modelGroups.enabled` / `.loadRefreshS` /
  `.loadStaleS`.

## Context-window discovery and request fit

An OpenAI-compatible server admits a request only when
`prompt_tokens + max_tokens <= max_model_len`; violate it and it answers
400 BEFORE sampling. The gateway historically knew only the second term —
and only as a hand-maintained constant (`settings.models.maxTokensCeiling`) — so
the first term was frozen at whatever prompt size the operator imagined.

- **The gateway learns the term the upstream already publishes**: every
  vLLM and SGLang `GET /v1/models` card carries `max_model_len`. It is
  read ONCE per endpoint, lazily, on the forward path where the upstream
  headers are already resolved — no schema change, no second credential
  path (the probe rides § Upstream credential resolution), and a deployment
  that changes its window corrects itself on the next probe.
- **Why it matters in practice**: a serving engine that clamps its
  advertised window (G2 clamps `Qwen3.8-27B` to 196608 against a 262144
  window) was solving the inequality with one term missing — agent-harness
  turns run 81-93k prompt tokens (the MCP tool catalog dominates), so
  every Qwen-served turn computed a guaranteed 400. Fit estimation now
  subtracts BOTH terms before admission shaping.
- **Estimation, not truth**: the gateway estimates prompt size from the
  request (chars/4 + images + tool definitions) and treats the discovered
  window as the upstream's own claim — a wrong card produces a wrong fit
  estimate that the upstream will still have the final word on.

## Response cache (exact-match, non-streaming)

A repeated identical deterministic request now skips the model entirely —
zero GPU, zero budget — instead of paying a full prefill + decode. The
embeddings cache generalised to chat, with three deliberate limits:
**deterministic only** (`temperature: 0`; an absent temperature is a
sample, not a fact), **non-streaming only** (SSE replay is a different
feature; relay turns are never cached), and **opt-in by mode**
(`settings.cache.response.mode` = `off | shadow | active`, default `off`).

- **Shadow first**: `shadow` computes the key and records WOULD-BE hits
  (`gateway_response_cache_total{mode="shadow"}`) without serving, so the
  duplicate rate is measured before any answer is ever replayed. Flip
  `active` only when the measured rate justifies replaying stored bytes.
- **Keying**: sha256 over the canonical request with transport-only fields
  excluded (`stream`, `stream_options`, `user`, `metadata`,
  `request_id`); everything that changes the answer stays in the hash.
  Rows are keyed `(key_id, model, request_hash)` — one tenant's answer can
  never be served to another.
- **Hit economics**: a hit settles ONE `cache_hit` ledger row with the
  estimated prompt tokens and zero cost — the budget SUM excludes that
  status, exactly like the embeddings cache — and returns `X-Cache: HIT`
  with the stored bytes replayed verbatim (`response_cache` stores BYTEA,
  so replay is byte-identical). TTL `settings.cache.response.ttlS` (3600) is
  the policy; expiry is a housekeeping purge.
- **Fail-open**: every cache call is error-swallowed — a cache fault is a
  miss, never a failed request.

## OTLP / Langfuse spans (metadata-only tracing)

Request traces for an external observability stack, with no SDK dependency:
`core/tracing.py` emits OTLP/HTTP JSON to `{settings.tracing.endpoint}/v1/traces`
directly — no `opentelemetry` import, so an air-gapped image gains the
capability without a wheel change.

- **What spans exist**: one server span per request; a `generation` span
  per REAL model call on all three paths (plain proxy, streamed proxy, tool
  relay); a `span` per executed MCP tool call, nested under the model call
  that requested it. Numeric attributes ride as OTLP
  `intValue`/`doubleValue` so Langfuse reads token counts as usage.
- **Conversation grouping without client change**: spans carry
  `langfuse.session.id` = the gateway's own thread fingerprint.
- **Auth**: `settings.tracing.headers` (comma-separated `Key=Value` pairs)
  supplies exporter auth, e.g. Langfuse's
  `Authorization=Basic <base64 pk:sk>`.
- **Metadata only, off by default**: prompts, completions, tool arguments
  and results are NEVER exported — a trace pipeline must never become a
  second copy of the tenant's data. Export is fire-and-forget with every
  failure swallowed; the disabled path allocates nothing.

## Audio and rerank (the governed data plane extends)

The fleet runs voice and reranking workloads that used to bypass the
gateway and call the upstream directly — the one model hop with no key, no
budget gate, no ledger row and no attribution. Both surfaces mirror the
existing contracts so every hop is governed the same way.

- **Audio passthrough**: `POST /v1/audio/speech` (JSON in, audio bytes
  out) and `POST /v1/audio/transcriptions` (multipart in, JSON out) relay
  the body BYTES unchanged behind the same key/gates/breaker/ledger as
  every other route. Audio endpoints report no usage, so one ledger row
  settles an ESTIMATE — TTS by characters (`settings.audio.ttsCharsPerToken`), ASR
  by duration (`settings.audio.asrTokensPerSecond`) — because a zero-token row would
  be a budget bypass; with unit-aware pricing (`model_costs.unit`), the
  measured duration supersedes the estimate.
- **Rerank**: `POST /v1/rerank` mirrors the embeddings contract —
  `model`/`query`/`documents` validated, the pool must be
  `reranker`-typed (400 otherwise), the same budget/rate/concurrency gates
  run, the body is forwarded unchanged to `{base_url}/rerank`, and every
  call settles one `endpoint='rerank'` ledger row. No response cache — a
  score vector is tied to one (query, doc-set) pair.

## Responses API passthrough (`POST /v1/responses`)

The OpenAI Responses API is served by SGLang, but it was not reachable
through the gateway: the route answered a deliberate `501` because the two
upstream blockers of the day — array-form input validation (sglang#17853)
and custom function tools (sglang#13292) — were open. SGLang v0.5.23 closed
both, so the route is now a stateless passthrough to an upstream that
implements the Responses API, with the gateway's control plane intact (key
auth, `allowed_models` ACL, budget/rate/concurrency gates, endpoint pick with
the breaker, one immutable ledger row) and WITHOUT the chat-shaped machinery.
What is relayed is the caller's own body and the upstream's own bytes: the
only rewrite is the model name.

- **Served-id rewrite (why `model` cannot simply be forwarded)**: SGLang
  validates `/v1/responses` strictly against the SERVED id — an unknown name
  is a 404 — while `/v1/chat/completions` accepts the registered POOL name.
  The route sends the served id learned from the endpoint's own `/models`
  card (`core.context_window.read_served_id`, the same probe that learns
  `max_model_len`), falling back to the pool name with one WARNING per
  endpoint per process until a card has been probed — the upstream's 404 then
  names the mismatch instead of being masked.
- **Stateful requests are refused, never half-served**: the upstream response
  store is disabled (`store: true` is accepted and ignored;
  `previous_response_id` is a 400), so `store: true`, `previous_response_id`
  and `background` are **400** `responses_stateful_unsupported` before the
  upstream is called. A 200 that pretends to store a conversation and dies
  on turn two is the worst posture available.
- **Only client-executed tools are relayed — an ALLOWLIST**: `function`
  and `custom` tools pass through; every other `tools` entry (hosted tools —
  `web_search`, `computer_use_preview`, `file_search`, `image_generation`,
  `code_interpreter`, `local_shell`, `mcp`, and their dated variants) is
  **400** `responses_tool_unsupported`, as is a `tools` value that is not a
  list of tool objects. A hosted tool would execute on the UPSTREAM under the
  gateway's credential, outside every key-level control, and new types keep
  appearing — a denylist would lag. A `function` tool's `function_call`
  goes back to the client and its `function_call_output` back up, exactly as
  the stateless API defines.
- **The tool loop is verified end to end** (live, 2026-12-04): a
  `function_call` response carries `id` / `call_id` / `name` / `arguments`;
  echoing the FULL item back plus one `function_call_output` per `call_id`
  returns the model's answer, and `parallel_tool_calls` (default true) yields
  N calls in one response, each needing its own output. The streamed taxonomy
  — `output_item.added` → `function_call_arguments.delta` / `.done` →
  `output_item.done` → `response.completed` — carries an explicit
  `output_index` and a monotonic `sequence_number` on every event, and an
  `item_id` on every argument delta, so item boundaries are STATED rather than
  inferred. That is what makes "relay parity" a bounded wire adapter instead
  of a fork. There is no `data: [DONE]` on this route: `response.completed`
  is terminal. Upstream quirks are relayed verbatim (`store: true` echo,
  SGLang's extra `tools`/`defer_loading`/`format` nulls, the non-schema
  `phase`, and `text` being `null` on a tool-call-only response) — byte
  fidelity is pinned by tests rather than normalized away.
- **Ledger settle**: one `endpoint='responses'` row per ATTEMPT — a
  transport failure settles a zero-token `error` row before the single retry
  (the chat failover walk's precedent); the served attempt is priced from
  the upstream's own usage — the JSON `usage` object or the terminal
  `response.completed` / `response.incomplete` SSE event (`input_tokens` / `output_tokens` /
  `input_tokens_details.cached_tokens`). An incomplete stream (client
  disconnect, mid-stream failure) settles the pre-call prompt estimate with
  `status='error'`, so a cut stream is never silently free; `cached_tokens`
  and the off-peak `billing_fraction` ride the row.
- **Name resolution (Slice A, 2026-12-04)**: the route no longer goes
  straight from the body's `model` to a pool lookup. It resolves through the
  SAME helpers the chat path uses — agent profile → cascade/alias (`auto`
  and any unregistered alias walk the key's profile ordering, so they no
  longer 404) → model-group member — and `resolve_cascade` is now the ACL
  (a model outside `allowed_models` is a 403, a group name is granted only
  when one of its members is). The group ACL bridge is the chat path's: it
  can add the GROUP name, never widen the member set.
- **Context fit + output clamp (Slice A)**: an input the model's learned
  window cannot hold is refused **400 `context_length_exceeded`** before the
  upstream call and before any ledger row, and `max_output_tokens` is lowered
  to fit when the window is known — the Responses twin of
  `config.clamp_max_tokens`, which only knows `max_tokens` /
  `max_completion_tokens` and was therefore a no-op on this body. The clamp
  never raises what the client asked for, and billing still sees the client's
  numbers (the estimate is taken before the clamp).
- **Response cache + session affinity (Slice A)**: a `temperature: 0`,
  non-streaming request whose model was NOT rewritten is served from the
  exact-match cache (`X-Cache: HIT`, a `cache_hit` ledger row, no upstream
  call); a miss stores the final bytes. The conversation's endpoint pin is
  read before the pick, refreshed on a 2xx / completed stream, and dropped on
  a transport or upstream failure — and on a pool with no healthy endpoint,
  the one failure a pin cannot recover from.
- **Guardrails and canonical capture (Slices B/C, 2026-12-04)**: the SAME
  runners the chat path uses (`run_pre_call` / `run_post_call`). Pre-call
  guards run before the cache and the gates — a block settles
  `guardrail_blocked` and 400s with no upstream call, a mask rewrites the
  `input` text the upstream receives (the cache key is computed after it, so
  masked and unmasked text can never share an entry). Post-call guards run on
  the whole answer: a mask rewrites the `output_text` parts and sets
  `X-PCAI-Guardrail-Modified`, a block is a 400 `guardrail_blocked` with its
  ledger row. A STREAMED request on a model carrying a post_call guard is
  refused **400 `guardrail_stream_unsupported`**: the route relays upstream
  SSE bytes and cannot inspect them mid-flight, and streaming an unfiltered
  answer past a compliance guard is worse than refusing. Canonical capture is
  INPUT-only (like the chat path's plain capture) and captures through the
  role-bearing view, so tool plumbing never enters the stored conversation.
- **Server-side tool relay (Slice D, 2026-12-04)**: `X-PCAI-Execute-Tools: 1`
  (or the key's `relay_default`) makes the GATEWAY run the tool loop — it
  offers the key's granted MCP catalogue as flat Responses `function` tools,
  executes each `function_call` the model returns with the SAME executor the
  chat relay uses (ACL, argument policy, approvals, ledgering), appends the
  results as `function_call_output` items and calls again until the model
  answers without a tool call. The loop is `core.responses_relay` (pure
  orchestration over two injected callables), so its guards — iteration cap,
  wall clock, repeated-call detection — are unit-tested without I/O. The turn
  settles ONE ledger row from the FINAL response's usage and reports
  `X-PCAI-Relay: iterations=N`. Non-streaming only: a streamed relay request
  is refused **400 `relay_stream_unsupported`** (the loop needs whole turns).
- **Deliberately not provided**: `X-PCAI-Continue` (result-only continuation)
  and the `routing` pseudo-models — both built on chat.completion chunk shapes
  (or, for `routing`, on a `messages` list the decision model classifies).
- **Transport honesty**: a transport failure (never a 4xx/5xx answer) is
  retried once on another healthy endpoint — no bytes have been produced, so
  the retry cannot duplicate a stream; a non-2xx answer is relayed untouched
  so the caller's SDK sees the upstream's real error. Streaming is
  byte-faithful with `Cache-Control: no-cache`, and the breaker records the
  real outcome. Contract detail: [API.md](API.md) § 2.11.

## Admin mutation audit trail

The control-plane twin of the usage ledger: the ledger answers "what did
the DATA plane cost", `admin_audit` answers "who changed the control
plane, when".

- **One append-only row per admin mutation**: all mutating `/admin` routes
  (33 instrumented actions — key/model/budget/MCP/profile/guardrail/
  off-peak/enrollment create-patch-delete-revoke) plus the 6
  enroll-surface routes write one row (action, resource type/id, actor
  key + stable actor label, client address, redacted details JSON).
  Best-effort by design: `audit_action` never fails the operation it
  records — a broken audit pipeline must not take the admin API down.
- **No secret material, ever**: `details_redact()` enforces the
  no-secret-material rule before the row is written (credential values
  never appear; only names/counts/shape).
- **Read surface**: `GET /admin/audit` (admin-gated, filters AND-ed:
  since/until/actor_key_id/action/resource_type, `LIMIT/OFFSET` paging
  capped at 500, `format=csv` export) and the console's Audit tab.
  The trail is append-only and never pruned — like the usage ledger.

## Housekeeping and retention

The housekeeping loop (`src/pcai_llm/core/housekeeping.py`, 60 s cadence,
every step error-swallowed separately) is what bounds the operational
tables. **Since 2026-12-21 the prunes are bounded by default** (audit
P1-5/P2-21): the shipped defaults are conservative windows chosen slightly
aligned to the G2 live site since 2026-12-21 (G2 keeps only the 2-day
effective-prompt preview window tighter), so an untouched site converges instead
of growing without bound. Every knob is `0 = keep forever` — the explicit
opt-out for the old keep-everything behaviour.

| Knob (env / chart key) | Default | What it prunes |
|---|---|---|
| `retention_trace_days` (`PCAI_LLM_RETENTION_TRACE_DAYS`, `settings.retention.traceDays`) | 30 d | `agent_traces` relay-step rows |
| `retention_conversation_days` (`PCAI_LLM_RETENTION_CONVERSATION_DAYS`, `settings.retention.conversationDays`) | 90 d | `conversations` + cascade to `conversation_messages` |
| `retention_canonical_days` (`PCAI_LLM_RETENTION_CANONICAL_DAYS`, `settings.retention.canonicalDays`) | 30 d | `canonical_conversations` — DISTILLED-ONLY (a row is deletable only once a `canonical_distills` marker proves a memory was written) |
| `retention_canonical_undistilled_days` (`PCAI_LLM_RETENTION_CANONICAL_UNDISTILLED_DAYS`, `settings.retention.canonicalUndistilledDays`) | 14 d | never-distilled canonical rows — **the one prune that can discard un-distilled input** (gate skips, abandoned sessions) |
| `retention_agent_eval_days` (`PCAI_LLM_RETENTION_AGENT_EVAL_DAYS`, `settings.retention.agentEvalDays`) | 30 d | `agent_eval_verdicts` |
| `retention_stickiness_days` (`PCAI_LLM_RETENTION_STICKINESS_DAYS`, code-only) | 14 d | `model_stickiness` routing-state rows |
| `effective_prompt_retain_s` (`PCAI_LLM_EFFECTIVE_PROMPT_RETAIN_S`, `settings.retention.effectivePromptRetainDays`) | 7 d | `effective_prompts` debug previews |
| `embedding_cache_ttl_s` (`PCAI_LLM_EMBEDDING_CACHE_TTL_S`, `settings.cache.embedding.ttlS`) | 604800 s (7 d) | `embedding_cache` stored vectors |

The **never-pruned** set: `usage_ledger` (the budget/audit artifact — the
budget engine sums it), `admin_audit` and `mcp_call_audit` (hash-chained
and anchor-verified at `GET /admin/audit/chain`; an age prune would break
verification — neither is pruned by any knob), and `audit_chain_anchor`
(the anchored tail of those chains). Prunes run on the housekeeping loop's
own 60 s sweep (started at boot); the canonical prunes are throttled hourly
and batched (ctid/LIMIT, under a `pg_try_advisory_xact_lock`) so a post-deploy
sweep cannot issue one unbounded DELETE inside the data-plane loop;
housekeeping logs its delete counts and never fails the request path.
`responses_store` (1-day TTL) has its own reaper step, and `tool_jobs` is
reaped at its expiry — neither is one of the retention knobs.

**Model-facing tool-result bounds (2026-12-21).** A relay-injected tool result
AND an incoming handback `role=tool` body are both capped at
`RELAY_TOOL_RESULT_CAP_CHARS` (32 000 chars + a `…[truncated by the gateway…]`
marker — request narrower output) BEFORE the injection screen runs, so the
bounded scan (head 32k + tail 4k) covers everything the model sees. Incoming
multi-part bodies keep non-text parts (image/audio/file) and cap only their
text. The `/mcp` result screen full-scans texts up to 128 KiB and falls back
to head+tail above that (accepted residual, pinned by test).

## Ledger schema

`CREATE TABLE IF NOT EXISTS` (+ guarded additive migrations) — applied
automatically at startup; idempotent on every database state (fresh, any
prior release), existing tables untouched.

| Table | Purpose |
|---|---|
| `tenants`, `users` | Tenancy roots (tenant → users → keys; `users.profile_id`). |
| `profiles` | Named cascade orderings (`model_order`) + key-creation presets (`defaults_json`: budgets, mcp_grants) + per-profile `offpeak_fraction` + complexity-routing knobs (`routing_policy` `off\|shadow\|active`, `routing_min_model` floor). A preset budget is a token budget (`limit_tokens`) or a dollar budget (`limit_usd`), exactly one kind per entry (period `day\|week\|month\|quarter\|year`, positive); keys minted from the profile get BOTH kinds stamped — token presets into `budgets`, dollar presets into `cost_budgets`. |
| `api_keys` | Hashed keys: `key_hash`, `key_prefix`, `scopes`, `allowed_models`, `rate_limit_rpm/tpm`, `max_concurrent`, `expires_at`, `revoked_at`, `relay_default`. |
| `budgets` | Token budgets: (key, model-or-`'*'`, period ∈ day/week/month/quarter/year, `limit_tokens`) — UNIQUE per triple. |
| `cost_budgets` | USD cost budgets, parallel shape (`limit_usd`); gate-checked POST-PAID alongside the token budgets (`spent >= limit` — the in-flight request's cost is only known after the response, so overshoot is bounded by one response), and INERT for an unpriced model (`cost_usd` NULL contributes nothing to the SUM). |
| `model_costs` | Per-model USD prices (input/output/cached per 1M tokens) that price `usage_ledger.cost_usd` at request time; absent row = unpriced (cost NULL). |
| `usage_ledger` | One immutable row per request outcome: key, model, `endpoint` (`chat|embeddings|responses|mcp:<server>:<tool>|chat:guardrail`), prompt/completion/total/cached tokens, `cost_usd`, `status` (`ok|error|cache_hit|budget_exceeded|rate_limited|guardrail_blocked`), latency, request id, `billing_fraction`, `guardrail_events` JSONB, complexity-routing audit columns (`routing_policy/ceiling/served/reason`, stamped on pseudo-model requests under shadow/active only). Indexed `(key_id, ts DESC)` and `(key_id, model, ts DESC)`. |
| `rate_windows` | Fixed-window RPM/TPM counters (PK key + window_start); pruned opportunistically. |
| `model_endpoints` | Pool entries per virtual model name (priority/weight/`model_type`, by-ref `api_key_secret` or Fernet `auth_token_enc`). |
| `mcp_servers` | Federated server registry (name, URL, static headers by-ref, auth modes, `tool_policy` + allowlist, `priority` — lower = preferred, orders listing + failover, enabled). |
| `mcp_tool_acls` | Per-tool ACLs (PK key+server+tool). |
| `embedding_cache` | Embedding cache (PK cache_key = sha256(model+input); JSONB vector). TTL-bounded since 2026-12-21 (`embedding_cache_ttl_s`, default 604800 s = 7 days; `0` = keep forever) — see § Housekeeping and retention. |
| `agent_traces` | One row per relay step (request_id, key, user, model, iteration, phase chat\|tool, server/tool, ms, tokens, status). |
| `conversations`, `conversation_messages` | Key-scoped saved transcripts (caps app-enforced; messages seq-numbered, UNIQUE per conversation). |
| `enrollments` | Invite codes (code_hash UNIQUE, label, tenant, profile, `max_uses`/`uses`, expiry, revocation). |
| `mcp_server_creds` | Per-key per-server Fernet-encrypted header overrides (UNIQUE key+server). |
| `guardrails`, `model_guardrails` | Content policy (name, mode pre_call\|post_call, engine, `config_json`, enabled) and the per-model attachments (PK model_name + guardrail_id, FK cascade). |
| `model_fallbacks` | Per-model fallback chains (router extras): (model_name, rank, fallback_model), UNIQUE (model_name, fallback_model) — the walk order for a pinned request whose model cannot serve; every hop re-gated at request time. |
| `admin_audit` | Append-only control-plane trail: one row per admin mutation (action, resource, actor, redacted details). Never pruned; read via `GET /admin/audit` (§ Admin mutation audit trail). |
| `subjects` | Identity Phase A: the resolved identity a request acted as (kind `user\|service\|anonymous`; Phase A writes `user` only). A self-asserted subject is a CLAIM, not a verified identity — surfaced honestly in the UI ("self-asserted" chip). |
| `response_cache` | Exact-match response cache (§ Response cache): (key_id, model, sha256 request-hash) → BYTEA body, so replay is byte-identical and one tenant's answer can never serve another. |
| `offpeak_model_config` | Per-model off-peak pricing-RATIO overrides (console-editable, the Off-peak panel; ratio in (0,1]). Runtime-editable — unlike `offpeak_model_promql`, which stays env-config because it needs validated PromQL. |
| `canonical_conversations`, `canonical_messages`, `canonical_distills` | The distiller's INPUT store (full message history, fed automatically by every harness that relays through the gateway) and its distilled marker (the "already distilled at this transcript state" record). `canonical_conversations` is the head row (`iterations`, the `pending` handback tail, `updated_at`); since 2026-12-22 the message list is **append-only** in `canonical_messages` (`key_id`, `thread_id`, `seq` 0-based, `message` JSONB) — a growing handback step writes only its new tail rows instead of re-serialising the whole conversation JSONB, while a reset/shrink replaces the rows. Legacy rows still carry a `messages` JSONB column: it is read first (authoritative) and migrated + cleared lazily on the next append; rows cascade-delete with the head row. Deliberately SEPARATE from console-shaped `conversations`/`conversation_messages` — do not merge them. |
| `distiller_config` | DB-backed runtime config for the distiller (model, off-peak-only, debounce, cap); overrides the env defaults, audited. |
| `routing_config` | Routing runtime overrides as tagged TEXT rows ("b:"/"i:"/"s:" tags, "j:" for the one list) — the tags are what stop asyncpg's bool-through-TEXT round-trip from inverting a flag. Operator prose, not a chart value. |
| `conversation_distills` | Per-conversation distill markers for the console-shaped transcript path. |
| `tool_compress_store` | Originals of compressed tool results, keyed under their content digest and KEY-SCOPED by primary key (a globally addressable store would be a cross-tenant read primitive); expiry is housekeeping's job, never the lookup's. |
| `enrollments` (+ `enrollment_topup_requests`) | Invite codes (code_hash UNIQUE, label, tenant, profile, `max_uses`/`uses`, expiry, revocation) + the team tier: budget envelope (`budget_tokens`/`budget_usd`/`budget_period`), `overflow_enabled`, `team_leader_key_hash`, `team_leader_key_last_used_at`; and the top-up queue (`pending\|approved\|denied`). `api_keys.enrollment_id` is ON DELETE SET NULL — deleting an enrollment must not delete the keys its teammates still hold. |
| `mcp_call_audit` | Per-MCP-call audit row (the twin of the usage ledger for tool calls), chained by hash with `details_sha256` over the REDACTED payload — chaining over the JSONB column itself would bet the trail on jsonb's text rendering. |
| `audit_chain_anchor` | The HMAC-anchored TAIL of the audit chains (last_id, last_row_hash), keyed from the master key (an env SECRET, never in this database) — a re-tailed trail no longer matches the anchored tail. Since 2026-12-22 the anchor is updated in the SAME transaction as every chained row (anchor-at-tip): deleting or editing any row — including the newest — fails verification as `anchor-mismatch`; only rows written by an older image during a rolling deploy, or a degraded (unchained) row, sit outside the anchored tip, and those are reported as `stale` / `unchained`. |
| `model_groups` | Named sets of equivalent chat models, load-selected (§ Model groups); members may not nest; NOT a budget or ACL boundary — the SELECTED member bills and its allowed_models gate applies. |
| `model_stickiness` | Conversation → cascade-head (`cascade:`) and → endpoint (`ep:`) pins, validated against the live pool on every read (the allowed/registered set is authoritative, never the stored preference); pruned after `retention_stickiness_days` (14). |
| `agent_profiles`, `profile_agents` | Named tool surfaces as model endpoints (§ Agent profiles) and the per-profile agent menu. `profile_agents` is deliberately its OWN table, not a `defaults_json` key — create_profile rebuilds defaults_json from the request body, so a binding stored there is silently deleted by any older console POST. |
| `effective_prompts` | ≤64 KB preview of every REAL model call (transparency/debugging; `GET /admin/effective-prompts`), written best-effort strictly AFTER the upstream call, TEXT payloads never re-parsed server-side; retention prunes independently of key lifecycle. |

## API reference

The full method/path/auth/body/response reference now lives in
[`API.md`](API.md). Group map:

| Group | Endpoints | Auth |
|---|---|---|
| Proxy | `POST /v1/chat/completions` (+ relay), `POST /v1/embeddings`, `GET /v1/models`, `GET /v1/usage`, `POST /v1/responses` (stateless passthrough — § Responses API passthrough) | virtual key, `proxy` |
| Conversations | `/v1/conversations` CRUD (5 routes) | virtual key |
| Client tool dispatch | `POST /v1/dispatch/register`, `GET /v1/dispatch/poll`, `POST /v1/dispatch/result`, `GET /v1/dispatch/offer` | virtual key; routes exist only when `PCAI_LLM_CLIENT_TOOL_DISPATCH=true` (404 while off) |
| Enrollment | `POST /v1/enroll` | none (the code IS the credential) |
| Identity | `GET /v1/identity` (whoami probe — § SSO self-mint), `POST /v1/keys/for-me` (browser identity; requires `PCAI_LLM_TRUST_PROXY_IDENTITY` + `PCAI_LLM_SSO_KEY_CREATE_ENABLED`) | trusted browser identity |
| Tenancy | `/admin/tenants`, `/admin/tenants/{id}/users` | admin key |
| Keys | `/admin/keys` (+ PATCH, rotate, budgets, usage, mcp-grants, mcp-creds) | admin key |
| Models | `/admin/models` (+ DELETE, probe, fallbacks GET/PUT), `GET /admin/endpoints` | admin key |
| Model groups | `/admin/model-groups` (+ DELETE, `POST /admin/model-groups/{name}/preview`) | admin key |
| MCP admin | `/admin/mcp-servers` (+ PATCH, tools), `GET /admin/tool-pins` (list; `?check_live=1` checks served definitions; `POST /admin/tool-pins/clear` re-approves one/all), `POST /admin/registry/refresh` | admin key |
| Costs | `POST/GET /admin/costs` — returns an OBJECT `{costs, unpriced, unit_mismatch}` (4.0.0 breaking change; the console accepts both shapes during a rolling upgrade, API clients must read `.costs`) | admin key |
| Profiles | `/admin/profiles` (+ DELETE), `PUT /admin/users/{id}/profile` | admin key |
| Usage | `GET /admin/usage` (+ `/summary`, `/timeseries`; `level=24h\|7d\|max` cached — § Console read cache) | admin key |
| Audit | `GET /admin/audit` (filters, paging, CSV export) | admin key |
| Traces | `GET /admin/traces[/{request_id}]` (`level=24h\|7d\|max` cached) | admin key |
| Effective prompts | `GET /admin/effective-prompts` (per key/thread capture review) | admin key |
| Off-peak | `GET /admin/offpeak`, `GET /admin/offpeak/history?window=24h\|7d` (on-demand chart), `PUT /admin/offpeak/models/{model}/fraction` | admin key |
| Enrollments | `/admin/enrollments` (+ revoke) | admin key |
| Guardrails | `/admin/guardrails` (+ models picker, attach, PATCH, DELETE) | admin key |
| Team leader | `/team_leader` (console page), `/team_leader/overview`, `/settings` (PATCH), `/keys` (+ POST/PATCH/DELETE, `/budgets` PUT, `/usage`), `/usage[/summary]`, `/traces[/{request_id}]`, `/topup-requests` (POST/GET), `/presented-models`, `/help` | team-leader key (Bearer or `X-API-Key`; enrollment-scoped) |
| Distill | `POST /v1/distill` (+ `/conversations/{id}`) | virtual key (`X-API-Key` envelope) |
| Audio | `POST /v1/audio/speech`, `POST /v1/audio/transcriptions` | virtual key, `proxy` |
| Rerank | `POST /v1/rerank` (pool must be `reranker`-typed) | virtual key, `proxy` |
| MCP self-service | `GET/PUT /v1/mcp/creds[/{server}]`, `GET /v1/mcp/selfservice`, `PUT /v1/mcp/selfservice/grants` | virtual key (`settings.mcp.selfService` on) |

Data-plane extras: `/mcp` (virtual key + `mcp` scope; the MCP 2.0 surface
with `mcp_catalog` + `mcp_call` tools), `GET /health` (liveness, inert),
`GET /ready` (readiness — Postgres round-trip), `GET /metrics`
(Prometheus, when enabled). `GET /admin/help` is the AdminDep-gated
discovery index; `GET /admin` and `GET /` serve the consoles.
