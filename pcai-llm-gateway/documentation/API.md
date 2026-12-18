# API Reference — pcai-llm-gateway

Method/path/auth/body for every HTTP surface, sourced from the route code
(`api/routes_proxy.py`, `routes_conversations.py`, `routes_enroll.py`,
`routes_admin.py`, `routes_mcp.py`, `routes_dispatch.py`,
`routes_effective.py`). Behavior and rationale live in
[`FEATURES.md`](FEATURES.md); deploy knobs in [`DEPLOYMENT.md`](DEPLOYMENT.md).

## 1. Basics

**Base URL**: the gateway serves on port 9200 (in-cluster
`http://pcai-llm-gateway-service.<ns>.svc.cluster.local:9200`); through the
PCAI Istio gateway it is `https://pcai-llm-gateway.<your-domain>` with the
same paths. No Swagger/OpenAPI on prod pods (`docs_url=None` — the control
plane stays minimal); `GET /admin/help` is the curl-friendly discovery
index.

**Four credential classes:**

| Token | Shape | Carries | Unlocks |
|---|---|---|---|
| Virtual key | `hllm-...` bearer (minted via `/admin/keys` or `/v1/enroll`) | scopes + budgets + ACLs | `/v1/*` (`proxy` scope), `/mcp` (`mcp` scope), its own conversations + usage |
| Admin key | operator Secret, comma-separated list | the admin plane only | `/admin/*` |
| Enrollment code | `enroll-...` (minted via `/admin/enrollments`) | one redemption | `POST /v1/enroll` only |
| IdP token (Phase B, optional) | `Authorization: Bearer eyJ...` (Keycloak JWT) | identity claims (sub/email/groups) | nothing BY ITSELF — validates for attribution; authorizes only through its subject's shadow key (`PCAI_LLM_TOKEN_SHADOW_KEYS`) |
| Browser identity (Phase B, optional) | `X-Auth-Request-*` headers injected by the platform oauth2-proxy (subject: Preferred-Username → User → Email; groups: `X-Auth-Request-Groups` (the proxy spelling); `X-Forwarded-Groups` only behind `PCAI_LLM_TRUST_FORWARDED_GROUPS` (default false — the platform proxy never sends the forwarded spelling, so an arriving value is client-supplied and must not outrank the proxy's group)) | a subject + groups — no credential material | nothing BY ITSELF — trusted only when `PCAI_LLM_TRUST_PROXY_IDENTITY=true`; identifies the caller on `GET /v1/identity` and `POST /v1/keys/for-me` (whose identity IS these headers) and never authorizes a request alone |

The three credential tokens are stored/compared in SHA-256 hash space;
plaintext is returned exactly once at mint time and never again. Fail
closed everywhere: missing/unknown/revoked/expired → 401; scope missing →
403; an empty admin config DISABLES the whole admin surface (503), never
"allow all".

**The `X-API-Key` envelope (data plane).** Behind an SSO-chained host the
proxy injects `Authorization: Bearer <id_token>` into every forwarded
request, so a client cannot deliver its virtual key via the Authorization
header at all — `X-API-Key: hllm-…` is the additional envelope for exactly
that posture. REST (`require_key`) and `/mcp` share ONE envelope+precedence
resolver, so the two surfaces cannot drift. Precedence is
DE-ESCALATION-ONLY (fleet convention D19): an explicit envelope OUTRANKS the
co-forwarded proxy Bearer; a DEAD envelope is never rescued by it (hard 401
— two keys presented with one dead is a refusal, never a silent rescue, and
a dead envelope must not escalate to the token rung on the Bearer's behalf);
with NO envelope present, resolution is byte-for-byte the pre-envelope
behavior. The admin console sends the envelope too on chained deployments —
inert on the skip-auth `/admin` paths (DEPLOYMENT.md § SSO self-mint rollout
step 3).

**Response headers worth reading** (data plane):

| Header | Meaning |
|---|---|
| `X-Request-ID` | Correlate client↔ledger↔traces↔logs |
| `X-Budget-Warning: 80%\|95% ...` | A matching period budget crossed the threshold (visibility only, never a refusal) |
| `X-RateLimit-Remaining-Requests` / `-Tokens` | Fixed-window counters after the increment (SDKs back off natively) |
| `Retry-After` | On 429 refusals (rate/concurrency) and the enroll throttle |
| `X-Cache: HIT` | Embeddings answered from the cache (zero upstream spend) |
| `X-PCAI-Billing: offpeak-<fraction>` | Settled at a discounted billing fraction (absent = normal billing) |
| `X-PCAI-Relay: streaming` | The tool relay answered this request (SSE with `pcai` events) |
| `X-PCAI-Compress-Tools` | The tool-result compression mode in effect for this relayed turn (`on` / `shadow`); absent = off |
| `X-PCAI-Route` | The complexity-routing decision in effect for THIS chat response — on every response of a profile whose `routing_policy` is `shadow`/`active`: `shadow ceiling=<m> would=<m> reason=<cut>`, `active ceiling=<m> served=<m> reason=<cut>`, `off` (profile opted in, fleet switch down), or `... reason=direct` for non-pseudo models. Absent when the profile policy is `off` |
| `X-PCAI-Served-Model` | The model that ACTUALLY answered (post-cascade/post-routing/post-fallback truth) — on every chat response |
| `X-PCAI-Endpoint` | The endpoint id (a `model_endpoints` row) that served this response — on every chat response |
| `X-PCAI-Group` | The model GROUP the route named (the served member rides `X-PCAI-Served-Model`, the endpoint `X-PCAI-Endpoint`) — set on chat responses whose `model` resolved through a group, INCLUDING the response's non-2xx (it names the route, not the outcome). A group reached via a fallback-CHAIN hop is named by `X-PCAI-Fallback` + `X-PCAI-Served-Model` instead (the header is decided at the route level, before the walk) |
| `X-PCAI-Fallback` | The model this request was failed over FROM (the per-model fallback chain, an alias's profile-ordering tail, or an admission-time budget/rate promotion). Absent = the primary answered |

Request header `X-PCAI-Stream-Events: 1|0` overrides the key's
`stream_pcai_events` default for THIS relayed stream: `0` strips the
in-stream `{"pcai": …}` telemetry events for a byte-clean OpenAI-spec
stream (strict validating clients); `1` forces them on; absent → the key
(NEW keys default FALSE since the 2026-09-24 consumer inventory — the
console and enrollment surfaces opt their own keys in explicitly)
default (see FEATURES.md § Key model).

Request header `X-PCAI-Compress-Tools: 1|0|shadow` opts a RELAYED turn
into deterministic tool-result compression: oversized results of recognised
kinds (JSON arrays, NDJSON, logs, search output, diffs) are rewritten by
selection — error records, boundary context, changed lines and first matches
survive, redundancy is dropped — and the original is stored under a content
digest so the model can expand it with the synthetic `pcai__retrieve` tool
(offered only while the mode is `on`; `{"digest", "offset", "limit"}` pages
the text). The header outranks the deployment default
(`settings.relay.compress.mode`, chart key; the code setting is `tool_compress_default`); an unknown value is OFF, never an error.
`shadow` computes and reports the saving — in-stream `pcai.compress` events
carry kind/digest/before/after — and rewrites nothing. Compression is
deterministic and model-free: the same bytes in produce the same bytes out,
so a client that re-sends its history keeps the provider's prefix cache warm.
A store failure passes the original through untouched (never a marker
pointing at an unretrievable digest).

Request header `X-PCAI-Metadata: 1` opts a NON-STREAMING chat response's
body into the `"pcai": {"served_model", "endpoint", "cost_usd"?, "cached_tokens"?}`
block (serving facts + computed cost when the model is priced). Without it —
or on any stream — the upstream JSON/SSE bytes are relayed byte-identical
(transparent proxy; body mutation is strictly opt-in).

### Result-only continuation (§7 wave C)

A relayed turn that ends in a handback (finish_reason=tool_calls for
client-side tools) carries `"thread": "<id>"` on its final `{"pcai":
{"event": "handback"}}` SSE event. A client MAY then answer with a
RESULT-ONLY request instead of re-sending the whole transcript:

- Header: `X-PCAI-Continue: <thread>` (the thread ref from the handback
  event; the conversation is keyed to YOUR key — other keys' threads are
  invisible).
- Body: `messages` = ONLY the new role=tool results answering the
  handed-back calls. The gateway stitches its stored canonical list + the
  awaiting handback state + your results, verifies the continuation shape,
  and relays — no transcript re-send (a full-history relay turn measured
  214k input tokens; this protocol sends the results alone).

Errors (fail loud, never a silent mis-relay): 400 unknown thread / no
awaiting handback / results don't answer the handed-back calls; 503 when
canonical conversations are disabled. `X-PCAI-Conversation: raw` still
opts a request out of all conversation handling. Loop accounting is
PER-TURN (2026-09-25, supersedes the earlier per-conversation counter):
the relay's iteration guard resumes from the stored counter ONLY while the
requests keep answering handbacks (continuation shape) — a fresh user
message resets the budget, so `settings.relay.maxIterations` bounds one user
turn's relay loop, not the whole conversation.

**Error shapes**: the `/v1` proxy + `/admin` use FastAPI's `{"detail": ...}`;
the conversations surface uses `{"error": ...}` (one shape for the chat
console). Unknown → 404, malformed → 400, over-cap → 413, gates → 429,
pool saturation → 503 `{"error": "database busy, retry shortly"}`.
Unexpected 500s are opaque with the request id attached.

---

## 2. Data plane (`/v1`)

All `/v1` routes require a virtual key with the `proxy` scope
(`Authorization: Bearer hllm-...`), except conversations (any valid key) and
enroll (public).

### 2.1 `POST /v1/chat/completions`

OpenAI-compatible passthrough: the body leaves exactly as it arrived
(streaming supported via `"stream": true`), the upstream JSON comes back
exactly as received. Body must be a JSON object with `model` + `messages`
(400 otherwise); body cap `PCAI_LLM_MAX_BODY_BYTES` (32 MiB default, 413 —
chunked bodies are bounded too).

Pipeline: model resolution (pinned direct / profile cascade for aliases or
exhausted models / complexity-routed pseudo-models, below) → pre_call
guardrails → relay pre-flight (if requested) →
gates (budgets → RPM/TPM → concurrency) → pool pick → upstream →
post_call guardrails → settle ledger.

| Status | When |
|---|---|
| 200 | Served (or SSE stream opened) |
| 400 | Body not JSON / missing `model`+`messages` / non-chat endpoint type / relay requested with no MCP grants / malformed `tools` mcp entry / mcp execution requested while the relay is off / requested MCP server not registered or ungranted / **guardrail blocked (pre- or post-call; `error.code = "guardrail_blocked"`)** |
| 403 | Key lacks `proxy`, or model not in `allowed_models` (including a `routing__X` ceiling the key may not use) |
| 404 | Model not registered / bare `routing` against a profile without a model ordering / `routing__X` naming an unregistered model |
| 413 | Body over the cap (declared or chunked) |
| 429 | Budget exhausted / RPM-TPM exceeded / concurrency cap (all with reasons; cascade exhaustion includes `cascade_attempts`) |
| 502 | Upstream connection failed |
| 503 | No healthy endpoint (all in breaker cooldown) / database busy |

**Complexity routing (pseudo-models)** — when the key's profile opted in
(`profiles.routing_policy` = `shadow` or `active`, fleet switch
`PCAI_LLM_ROUTING_ENABLED` on), `model` may be `routing` (ceiling = the
profile ordering's best model) or `routing__X` (ceiling = X — 404 when
unregistered, 403 when outside `allowed_models`); the gateway serves the
cheapest profile-ladder model the request's complexity score fits — never
above the ceiling, never below the profile's `routing_min_model` floor.
With `PCAI_LLM_ROUTING_AGENTS_ENABLED` on, the key's OFFERED agents are
candidates too (per-key: the profile's agent menu, not the global
allowlist); `routing__<agent>` is a legal ceiling and a pick applies the
agent's tool surface + prompt for the turn (routing runs before the
request is prepared). Agents join the window at the cheap end because
their capability is not declared on the ladder.
`shadow` serves exactly as if routing were off but stamps the would-serve
model on the ledger; `active` serves the routed model through the normal
pinned/budget machinery (a 429 walk can never promote above the ceiling).
`X-PCAI-Route` (§1) announces the decision on every response of an
opted-in profile. A profile without a model ordering 404s bare `routing`
(`routing__X` serves X pinned). Mechanism and rollout rationale:
[FEATURES.md](FEATURES.md) § Routing.

**Tool relay** — request header `X-PCAI-Execute-Tools: 1` (or the key's
`relay_default` when the header is absent; `0` opts out). With the relay
on, `tools` is injected from the key's MCP grants (`<server>__<tool>`
naming) and the response is SSE (`X-PCAI-Relay: streaming`):

```
data: {"pcai": {"event": "thinking",    "iteration": 0, "text": "<reasoning delta>"}}
data: {"pcai": {"event": "iteration",   "iteration": 0, "text": "<intermediate text>"}}
data: {"pcai": {"event": "tool_call",   "server": "logsearch", "tool": "search_logs",
                "ok": true, "ms": 812, "args": {...}, "result": "<truncated preview>"}}
data: {"pcai": {"event": "tool_error",  "server": "...", "tool": "...", "detail": "denied by ACL", "args": {...}}}
data: {"pcai": {"event": "guard",       "detail": "max tool iterations (16) reached"}}
data: {"pcai": {"event": "model_usage", "iteration": 1, "prompt": 431, "completion": 87}}
data: {"id": "...", "object": "chat.completion.chunk", "model": "...",
       "choices": [{"index": 0, "delta": {"content": "<final answer>"}, "finish_reason": "stop"}]}
data: [DONE]
```

The final answer is one chunk BY DESIGN (token streaming inside the relay is
a roadmap item). Guards: max iterations (default 16 — one iteration is ONE
model round, which may batch several parallel tool calls, not one tool call),
wall clock (600 s, clamped in code to the upstream timeout minus the 30 s
ingress headroom), identical-call loop detection; a placeholder client
`run_code` program that invokes no tool is refused in-loop (never handed back)
and the turn aborts after three such placeholders in one request; every model
call and tool call settles the ledger, and a mid-relay budget exhaustion closes
the stream with a `guard` event. Every tool execution re-checks the key's
grants, the server's tool policy and the RPM window.

**MCP request-body opt-in** (OpenAI-idiomatic; no custom header needed) —
include in `tools` an entry `{"type": "mcp", "server"?: "<registered name>",
"require_approval"?: "never" | "always"}`:

- `require_approval: "never"` (default) — in-cluster execution for THIS
  request (same as the header). With `"server"`, the relay narrows to that
  server's granted tools (unregistered server → 400; nothing granted →
  400 with the reason). An explicit `X-PCAI-Execute-Tools: 0` still wins —
  a body execution request under it is a 400 pointing at
  `require_approval: "always"`, never a silently ignored tool request.
- `require_approval: "always"` — NO server-side execution: the granted
  catalog (including upstream `inputSchema`s) is exposed as ordinary
  OpenAI function tools and the model's `tool_calls` come back untouched
  for the CLIENT to execute (human-in-the-loop flows, off-cluster
  harnesses). Continue the conversation by sending the tool result back
  as a `tool` message; each client-side call against `/mcp` is settled
  and ACL-checked there as usual.
- mcp-type entries are stripped from the payload forwarded upstream in
  both modes.

**Content guardrails** — models may carry guardrails attached in the admin
console (§4.8). `pre_call` guards run BEFORE the gates: a block is a 400
(`error.code = "guardrail_blocked"`, message names the guardrail) that
never consumes rate window, budget or a concurrency slot; a mask rewrites
the request messages before they leave. `post_call` guards run on the
assistant text AFTER the upstream answer: a block is a 400 (the REAL token
spend is settled as a `guardrail_blocked` ledger row — the upstream call
happened); a mask rewrites the response body and adds
`X-PCAI-Guardrail-Modified: <guardrail names>`. Streaming responses are
buffered when the model has post_call guards: pass replays the stream
byte-identical, masked suppresses the content deltas and resynthesizes one
final chunk, blocked discards the content and emits a terminal SSE error
envelope (`data: {"error": {...}}` + `[DONE]`). On the relay path pre_call
always applies and post_call judges the final answer; guardrail verdicts
land on the settled ledger rows (relay path: a 0-token `chat:guardrail`
marker row). Every verdict — pass included — is recorded in
`usage_ledger.guardrail_events`.

**Session affinity** (`session_affinity_enabled`, default off). A chat request
pins its conversation to the ENDPOINT that served it (not just the cascade
head), so its prefix keeps hitting the same server's KV cache. The pin KEY
is the request's `X-PCAI-Session: <id>` when it sends one, else —
2026-11-08, a BEHAVIOR CHANGE for flag-on deployments without client
headers — the CONVERSATION FINGERPRINT (`canonical.thread_key`, the same
thread id the canonical store and the load-aware cascade head use), so a
conversation is pinned per conversation with NO client change. The key is
computed whenever session affinity OR model groups is on; each pin scope
keeps its own gate (`ep:` under session affinity, `grp:` under model
groups — see § 4.3, Model groups), and a request with neither a header nor a
fingerprint takes no pin. The pin is routing state, never policy: it is
validated against the live pool on every read, refreshed on a successful
serve — 2026-11-08, INCLUDING at stream completion (previously a streamed
turn read a pin but never refreshed it) — and dropped on a breaker trip or
transport error; a disconnected stream leaves the pin untouched. Relayed
turns ignore the ENDPOINT pin (the relay re-picks per iteration).

**Exact-match response cache** (`response_cache_mode` = `off|shadow|active`,
default off). Only **deterministic, non-streaming, non-relay** requests are
eligible: `temperature` must be present and exactly `0`, the body must not
set `stream`, and the turn must not be relayed. `shadow` computes the key
and records would-be hits (`gateway_response_cache_total{mode="shadow"}`)
without serving; `active` replays a stored answer with `X-Cache: HIT` and
settles ONE free `cache_hit` ledger row (estimated prompt tokens, zero cost —
the budget SUM excludes that status, exactly like the embeddings cache). The
key is sha256 over the canonical request with transport-only fields excluded
(`stream`, `stream_options`, `user`, `metadata`, `request_id`), scoped to
`(key_id, model)` so one tenant's answer is never served to another. Entries
expire after `response_cache_ttl_s` (default 1 h) and are purged by the
housekeeping sweep. Every cache call is fail-open: a cache fault is a miss,
never a failed request.

### 2.2 `POST /v1/embeddings`

OpenAI-compatible passthrough; body must carry `model` + `input`. Identical
`(model, input)` **string** inputs are answered from the Postgres cache —
`X-Cache: HIT`, zero upstream work, zero budget (a `cache_hit` ledger row
stays visible). List inputs pass through uncached (a cached hit would
return one embedding where N were requested). Cached rows can also ride
upstream prompt-cache (`cached_tokens`).

### 2.3 `GET /v1/models`

Registered virtual model names in OpenAI shape
(`{"object":"list","data":[{"id","object":"model","created","owned_by"}]}`),
filtered by the key's `allowed_models`. No gate, no ledger row. Additive
synthetic entries: `auto` (`pcai.type: "cascade"`, `pcai.order: [...]`)
when the key's profile has a model ordering with a callable candidate, and
— when the key's profile `routing_policy` is `shadow`/`active` with the
fleet switch on — `routing` plus `routing__{X}` for each registered chat
model the key may use (each `pcai.type: "routing"`). Off-policy keys see
none of the routing names.

**Agents** (2026-10-29) are advertised as model entries too:
`{"id": "<agent name>", "pcai": {"type": "agent", "description", "servers", "model"}}`,
filtered by the key's PROFILE (the same resolver the request path uses, so the
listing cannot offer an agent the request would then 403). `model` is the
agent's pinned model, or `"auto"` when it rides the profile cascade. An agent
pinned to a model this key may not call, or to one that cannot serve chat, is
not advertised. Naming an agent as `model` selects it: its tool surface is the
INTERSECTION of the key's grants and the agent's servers, and its system prompt is
prepended to every model call of the turn — after a leading client system/developer
message when one is present, never merged into it, and never written into the stored
conversation. An agent the profile does not offer is a **403**
`{"type": "agent_not_offered"}` — never a silent cascade with the profile's
full surface. A case-only typo of an agent id is a **404**
`{"type": "agent_name_case", "did_you_mean": "<name>"}` for the same reason: model
ids are exact, so the typo would otherwise ride the ordinary alias path.

**Model groups** (2026-11-08, `model_groups_enabled`, off by default) are
advertised as model entries too: one entry per group this key may use —
`{"id": "<group name>", "owned_by": "group", "pcai": {"type": "group",
"members": [...]}}`, sized by the SMALLEST member window (the same
"an alias is sized by its smallest candidate" rule the `auto` entry
follows). A group is a callable model id: naming it picks a member by live
load and pins the conversation to it (FEATURES.md § Model groups). A group
the key's ACL reaches neither by name nor through any member is never
listed — an entry that would always 403 is a lie. With the flag off the
listing is byte-identical to before.

**Silent truncation is now announced.** The response carries
`X-PCAI-Models-Denied: <n>` — the number of registered models this key's
`allowed_models` filtered out (`0` when the ACL is empty = allow-all).
Without it a key owner could not tell "the gateway does not have that
model" from "my key may not use it", which is exactly the confusion the
chat console's dropdown used to produce. The JSON body is unchanged, so
existing clients are byte-identical; the header is additive metadata for
consoles and operators. `/admin/presented-models` is the admin-side view
of the same registry.

### 2.4 `GET /v1/usage`

The calling key's own state — the "why am I 429ing" surface:

```json
{
  "key": {"id", "name", "prefix"},
  "limits": {"rpm", "tpm"},
  "this_minute": {"requests", "tokens"},
  "budgets": [ {"kind": "tokens", "model", "period", "limit", "spent", "window_start"},
               {"kind": "usd",    "model", "period", "limit_usd", "spent_usd", "window_start"} ],
  "recent": [ {"ts","model","endpoint","prompt_tokens","completion_tokens",
               "total_tokens","status","latency_ms"} ]   // 20 most recent
}
```

### 2.5 Conversations — `/v1/conversations`

Any valid virtual key (no extra scope); every route is scoped to the
calling key — a foreign/unknown id is a plain 404, identical to missing.
Errors are `{"error": ...}` bodies.

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/v1/conversations` | — | `{"data": [{id, title, updated_at, message_count}]}` (newest activity first) |
| POST | `/v1/conversations` | `{title?}` | 201 `{id, title, updated_at}` |
| GET | `/v1/conversations/{id}` | — | `{id, title, updated_at, messages: [{seq, role, content, ts}]}` |
| PATCH | `/v1/conversations/{id}` | `{title}` | `{id, title, updated_at}` (title sanitized, ≤120) |
| PUT | `/v1/conversations/{id}/messages` | `{messages: [{role, content}]}` | `{saved, updated_at}` — REPLACE-ALL transcript; roles `user\|assistant`; caps 200 messages / 32 000 chars (413 over-cap) |
| DELETE | `/v1/conversations/{id}` | — | `{"deleted": true}` (messages cascade) |

### 2.6 Session distiller — `/v1/distill`

Any valid virtual key. Turns a transcript into the calling key memory
dataset (project-summary via the canonical prompt; errors `{"error": ...}`).
**Inert contract**: a key the backend reports as unattached (no enabled
`mm-rag` registry row, or the backend's capability probe answering
`memory_available=false`/`writable=false` for this key's credential merge)
gets `200 {"ok": false, "inert": true}` and nothing runs — harnesses call
unconditionally. The gateway does not inspect the backend's dataset model:
per-user memory identity is whatever header override the key carries. Feature flag `PCAI_LLM_DISTILLER_ENABLED` unmounts
both routes (404) when false.

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/v1/distill` | `{transcript, session_id?, max_tokens?}` | `{ok, inert, kind, detail, session_id}` — kind `project-summary`; model failure on the inline surface writes nothing |
| POST | `/v1/distill/conversations/{id}` | — | `{ok, inert, kind, detail, conversation_id}` — distills the STORED conversation; model failure degrades to the raw transcript as `session_history` (a session is never lost) |

Scheduled distillation (housekeeping sweep of quiet, memory-attached
conversations; re-distill on continuation) is admin-configurable —
`GET/PUT /admin/distiller/config` (summarizer model, off-peak-only
scheduling, quiet window, output cap, runtime enable).

**Attaching a key** (the credential chain behind the inert contract):
`PUT /v1/mcp/creds/{server}` (self-service, `mcp` scope) or
`PUT /admin/keys/{key_id}/mcp-creds` (admin) store per-key header overrides
write-only; `GET` returns header NAMES only. Full walkthrough, including the
mm-rag key/★-dataset side: [MEMORY.md](MEMORY.md).

**The self-service dialog** (homepage → *MCP tools*): `GET /v1/mcp/selfservice`
lists the entitled servers, their tools, and per server the stored
credential-override header NAMES (`cred_header_names`; values never leave the
DB). There is deliberately **no gateway-modelled memory object**: per-user
memory identity is ONE header override on the memory server — for `mm-rag`,
`X-API-Key` holding a key minted in the RAG app — over an SSO-managed ★
dataset that the backend resolves server-side from that key. The dialog's
generic header/value row is the attachment surface for every server,
including the memory one; it is never superseded, and it shows the stored
names so a legacy set stays replaceable/clearable. Enrollment provisioning
(`/v1/enroll` `memory_opt_in`, below) remains an API/profile-level opt-in
that stamps the LEGACY `{X-Memory-Dataset, X-Dataset-Password}` pair — it is
no longer offered in the redeem dialog.

**The self-service MCP surface** — `/v1/mcp`. Every route requires a key with
the `mcp` scope and manages the CALLING key only: there is no `key_id`
parameter to squat on. The whole surface is **404, never 403**, when
`settings.mcp_self_service` is off — an off surface is indistinguishable from
one that was never deployed.

| Method | Path | Body / notes | Response |
|---|---|---|---|
| GET | `/v1/mcp/selfservice` | — | the homepage dialog in ONE call: the entitled servers, each tool's EFFECTIVE call-time grant state, the stored credential-override header NAMES, and per pair `self_grantable` (whether a self-grant may still touch it). Only pairs the key ALREADY holds are listed (its ACL rows ∪ the owner profile's live presets; under legacy scope mode also the policy-admitted catalog, marked `via_scope`), and a server with no visible pair is OMITTED entirely — a withheld server must not appear as a probe-able disabled row. `granted` mirrors the relay's admission set exactly, so an unchecked box means "not callable": `{grant_mode, scope_mode, servers: [{server, cred_header_names, tools: [{tool, description, granted, via_scope, self_grantable}]}]}` |
| PUT | `/v1/mcp/selfservice/grants` | `{server, tool, allowed}` — allow/deny ONE pair on the caller's own ACL. `allowed: true` is accepted only for a pair the key ALREADY holds (**403** outside it: self-service TIGHTENS the profile envelope, it never re-opens it); `allowed: false` is unrestricted within listed servers (a deny only shrinks) but is verified against the server's LIVE catalog — **404** unknown tool, **503** when the catalog cannot be fetched (a deny is never recorded blind). **404** unknown server. Audit `mcp.grants.self` | `{server, tool, allowed}` |
| GET | `/v1/mcp/creds` | — | `[{server, header_names}]` — the caller's stored credential overrides, NAMES only (values are write-only, admin-path parity) |
| PUT | `/v1/mcp/creds/{server}` | `{server, headers: {Name: value}}` — same validation, Fernet storage and audit vocabulary as `PUT /admin/keys/{key_id}/mcp-creds`: ≤16 headers, values ≤512 chars of printable ASCII + TAB, names `^[A-Za-z0-9-]+$`, an empty set is **400** (clearing is DELETE), and the gateway's own attribution stamps (`X-MCP-Caller`, `X-MCP-Caller-Subject`, `X-MCP-Caller-Class`) are reserved (**400**). URL and body `server` must match (**400**); **404** unregistered server; **503** without the secrets master key. Credentials change the IDENTITY of calls the key can already make — they never expand what it can call | `{server, header_names}` |
| DELETE | `/v1/mcp/creds/{server}` | — | `{deleted: true, server}` (**404** when nothing is stored) |

### 2.7 `POST /v1/enroll` — redeem an enrollment code

PUBLIC by design — the code is the credential. Body `{"code": "enroll-...",
"name": "Alice"}` (name 1–64 chars after trim). Optional `subject` (self-
asserted binding, ignored when trusted browser headers are present) and
`memory_opt_in` (`bool | null` — see below). Throttled 10 redemptions/
hour per client IP (429, `Retry-After: 3600`); every dead-code path answers
the same `400 "invalid, expired, or exhausted code"` (no per-cause oracle).

```json
// 201
{"key": "hllm-...", "key_prefix": "hllm-xxxxxx", "user": "Alice",
 "tenant": "fleet", "budgets": [...],
 "subject": null, "idp": "",
 "memory": {"provisioned": false},
 "message": "copy this key now — it is shown once"}
```

The minted key carries `proxy` + `mcp` scopes; a profile-bound code stamps
the profile's preset budgets + MCP grants on at creation.

**Memory opt-in** (`memory_opt_in`): `true` provisions a private RAG dataset
`mem-<tenant>-<user>-<key6>` on the registered memory MCP server
(`PCAI_LLM_ENROLL_MEMORY_SERVER`, default `mm-rag`) and stamps
`X-Memory-Dataset` / `X-Dataset-Password` onto the key's per-server
credential row; `null`/omitted falls back to the profile preset
(`"memory": {"provision": …}` in `defaults_json`) then the deployment
default (`PCAI_LLM_ENROLL_MEMORY_DEFAULT`, false). On success the `memory`
block is `{"provisioned": true, "dataset": "…", "password": "…"}` — the
password is shown ONCE here, then only stored Fernet-encrypted. Provisioning
failure NEVER fails the redemption: `memory` reports
`{"provisioned": false, "error": "…"}` and the key is still issued (a
missing/unset `PCAI_LLM_SECRETS_MASTER_KEY` prevents even the create —
nothing is provisioned that cannot be bound). The gateway never deletes
datasets.

### 2.8 Identity probe + SSO self-service key (Phase B)

**`GET /v1/identity`** — the whoami probe the SPA calls BEFORE it has a key.
PUBLIC by design (no auth dependency — there is nothing here to authorize;
the response only describes the calling request back to itself) and resolved
by the SAME shared envelope resolver the enforcement paths run
(`require_key` / `/mcp`), so the probe cannot drift from enforcement. The
response carries EXACTLY six top-level keys, never more — the anti-oracle
contract (a refused shape must not become a distinguishable oracle for
"which credential failed"). RESOLVED-anonymous is exactly:

```json
{"authenticated": false, "subject": null, "idp": null,
 "key_prefix": null, "scopes": [], "flags": {"self_mint": false}}
```

- `authenticated` — a LEDGER KEY anchors the request (bearer key, `X-API-Key`
  key, or a validated token's shadow key). A browser-header identity alone is
  `authenticated: false` — enforcement still 401s it until a key exists; the
  probe surfaces its subject so the SPA can show who it is pre-mint.
- `subject` / `idp` — the resolved browser subject, or the key's subjects
  binding (`oauth2-proxy` / `keycloak` / `enrollment` / `self-asserted` /
  `admin-asserted`); browser-header and token-only identities have no
  binding row, so `idp` is null there.
- `flags.self_mint` — the exact precondition under which `POST
  /v1/keys/for-me` would succeed: `PCAI_LLM_TRUST_PROXY_IDENTITY=true` +
  `PCAI_LLM_SSO_KEY_CREATE_ENABLED=true` + a browser-header identity on THIS
  request + the subject's admin-governed eligibility
  (`users.self_mint_enabled` via `GET/PUT /admin/keys/self-mint-eligibility`;
  a subject with no live `sso-create` key is default-eligible — first mint).
- Fail-closed: resolver/DB/JWKS failures → **503** ("identity resolution
  unavailable") — never the anonymous shape (an unavailable IdP must not
  read as "you are anonymous").

Behind the ezaf-gateway SSO chain, an unauthenticated BROWSER is 302'd to
Keycloak by the EDGE before the app sees the route — correct and required
(the identity IS the headers the chain injects; DEPLOYMENT.md § SSO
self-mint rollout step 3).

**`POST /v1/keys/for-me`** — for a BROWSER caller behind oauth2-proxy with
`PCAI_LLM_TRUST_PROXY_IDENTITY=true` (and `PCAI_LLM_SSO_KEY_CREATE_ENABLED=true`,
default false): mints a key bound to the CALLER'S OWN identity — no body, no
subject choice, no grant choice (scopes fixed `proxy`+`mcp`, default limits,
grants stay admin-controlled). 403 when trust is off, 401 without identity
headers. The plaintext is shown once, like every mint.

```json
// 201
{"key": "hllm-...", "key_prefix": "hllm-xxxxxx", "subject": "alice", "idp": "oauth2-proxy",
 "message": "copy this key now — it is shown once"}
```

**One key per identity:** a second mint for a subject that already holds a
live `sso-create` key is refused with **409** unless the body is
`{"rotate": true}` — rotate REVOKES the old key in the SAME transaction that
mints the new one (never two live keys, never zero; a crash mid-rotate
leaves the retryable pre-rotate state — old key live, none minted). Junk or
absent body = legacy semantics (`rotate=false`). Subject eligibility is
admin-governed (`users.self_mint_enabled`); a blocked subject reads the SAME
403 a flags-off deployment gives — the refusal never distinguishes "surface
off" from "not eligible" — and an eligibility-store failure is 503, never a
403.

**`GET /v1/keys/for-me`** — the owner-safe masked view of the calling
identity's own key, same gates as the POST (403 trust-off/blocked, 401
without browser headers). HTTP 200 ALWAYS — a 404 would be
indistinguishable from route-absent on older backends — with the state in
the body: `{"exists": false}`, or `{"exists": true, "key_prefix", "name",
"created_at"}`. Never the plaintext: prefix/name/timestamp only.

**Token validation (Phase B, optional):** when `PCAI_LLM_TOKEN_ISSUER` /
`PCAI_LLM_TOKEN_JWKS_URL` / `PCAI_LLM_TOKEN_AUDIENCE` are all set, a JWT-shaped
bearer is validated against the IdP's JWKS (issuer+audience pinned, keys
TTL-cached with a refresh-once on an unknown kid). An INVALID or EXPIRED token
never hard-401s a request that also authenticates as a virtual key (the
ladder falls through — this is what keeps the ~30-min token TTL invisible to
headless key holders); a VALID token with no matching key resolves an identity
for attribution but authorizes nothing (401) unless token shadow-keys are
enabled, in which case the subject's newest non-revoked `token-shadow` key
(first sighting lazily provisions user + key) is the authorization anchor.

### 2.9 `POST /v1/audio/speech` and `POST /v1/audio/transcriptions`

Transparent audio passthrough over `voice`-typed pools. The request body
**bytes** are forwarded unchanged (JSON for speech, multipart for
transcriptions — the audio is never parsed or re-encoded) with the client's
`Content-Type`, and the upstream status/content-type/bytes come back the same
way. Model resolution: the JSON `model` field for speech; for transcriptions
`?model=` first, then `X-PCAI-Model`, then the multipart `model` field — a
request naming none is a **400**. The pool must be `voice`-typed (**400**
otherwise) and the key's `allowed_models` still applies.

Audio endpoints report no token usage, so each call settles ONE ledger row.
Since 2026-11-10 the row prefers a REAL measured quantity and falls back to
an estimate, recording which it used in `unit_kind`:

| | measured (preferred) | fallback |
|---|---|---|
| TTS | duration from the upstream response (`X-Audio-Duration`, or a sample-count/sample-rate pair) → `unit_kind='second'` | `len(input) // audio_tts_chars_per_token` → `'char_estimate'` |
| ASR | duration, in this precedence: `?duration=` (seconds) > `X-PCAI-Duration` > the upstream response header → `'second'` | `audio_bytes / audio_asr_bytes_per_second` (default 32000, i.e. raw 16 kHz 16-bit mono) → `'second_estimate'` |

**`?duration=` / `X-PCAI-Duration`** let an ASR client state the clip length
in seconds when the upstream does not report it. The hint is **bounded
against the byte-proxy estimate** (audio is never more than ~16× smaller than
raw PCM, nor larger) and a clamped hint is logged; an unbounded hint would
let a caller zero its own bill with `?duration=0.001` or write a four-figure
row with `?duration=99999999`. A junk hint (non-finite, ≤ 0) is ignored, not
a 400. **Compressed uploads (mp3/m4a/opus) are 2-8× smaller than raw PCM, so
without a hint the byte proxy UNDER-bills them — send the hint.**

Pricing follows `model_costs.unit`: a voice model priced `unit='second'`
bills `billable_units` seconds at the per-1M-second rate. If the model is
priced `token` (the legacy default) the row keeps the legacy token
arithmetic and is merely tagged, so upgrading the gateway never changes an
existing site's bill. The row carries `endpoint = audio.speech` /
`audio.transcriptions`.

### 2.10 `POST /v1/rerank` — rerankers behind the key

Body: `{"model", "query", "documents"}` (`query`/`documents` may be strings or
multimodal content dicts; vendor knobs such as `mm_processor_kwargs` pass
through untouched). The route resolves the model's pool, requires a
`reranker`-typed endpoint (**400** for any other type — a chat pool must never
answer `/rerank`), runs the same budget/rate/concurrency gates as chat and
embeddings, forwards the body **unchanged** to `{base_url}/rerank`, and
settles ONE ledger row with `endpoint='rerank'`. Responses carry the usual
`X-PCAI-Served-Model` / `X-PCAI-Endpoint` headers; the upstream's
`usage.total_tokens` is used as the prompt count when it reports no
`prompt_tokens` (vLLM's shape), falling back to the `len//4` estimate.
No response cache: a score vector is tied to one (query, document-set) pair.
The native vLLM spelling **`POST /rerank`** (no `/v1`) is also served, because
clients that speak the native shape strip the trailing `/v1` from their
base_url before posting — the RAG pipeline's `MultiModalReranker` does exactly
that, and a 404 there would push it back to calling the upstream directly.

### 2.11 `POST /v1/responses` — OpenAI Responses passthrough

Stateless, wire-faithful passthrough of the OpenAI Responses API to an SGLang
upstream that implements it: the request leaves unchanged apart from `model`
(below), and the upstream's JSON or SSE bytes come back untouched. The
control plane is intact — key auth, `allowed_models` ACL, budget / RPM-TPM /
concurrency gates, endpoint pick with the breaker, one immutable ledger row,
and (since 2026-12-04) the chat path's **name resolution, context fit,
exact-match response cache, session affinity, content guardrails and canonical
capture, the server-side tool relay, the `routing` / `routing__X`
pseudo-models (decision model included) and gateway-side `store` /
`previous_response_id`**. `X-PCAI-Continue` is not provided: it exists to
stitch a chat handback together, and `previous_response_id` is the API's own
mechanism for the same job.

**Server-side tool relay.** With `X-PCAI-Execute-Tools: 1` (or the key's
`relay_default`), the gateway runs the tool loop itself: it offers the key's
granted MCP catalogue as flat `function` tools, executes each `function_call`
the model returns, appends the results as `function_call_output` items and
calls again until the model answers without a tool call. The client sends ONE
request and receives the final answer; the response carries
`X-PCAI-Relay: iterations=N` and settles a single ledger row from the final
turn's usage. Guards: the iteration cap
(`key.tool_relay_budget` else `PCAI_LLM_TOOL_RELAY_MAX_ITERATIONS`), the wall
clock, and a repeated-call detector — all owned by `core.responses_relay`.
Non-streaming only: a streamed relay request is **400
`relay_stream_unsupported`**, because the loop needs whole turns.

**Name resolution.** `model` is resolved through the SAME helpers the chat
path uses, in this order: an **agent profile** name (a per-key surface; the
agent's pinned model serves, `offered: false` is 403 `agent_not_offered`, and
a case-only near miss is 404 `agent_name_case` — never a silent fallback) →
**cascade/alias** (`auto` and any unregistered alias walk the key's profile
ordering and serve the first model with budget headroom; no profile ordering
is still a 404) → **model group** (a group name resolves to a member, 503
when no member can serve). `resolve_cascade` is also the ACL: a model outside
`allowed_models` is a 403, and naming a GROUP grants its members only when
the key's ACL names one (the group bridge can add the group name, never
widen the member set).

**Context fit and the output clamp.** An input the model's learned window
cannot hold is **400 `context_length_exceeded`** before the upstream call and
before any ledger row (a group is sized by its smallest member). When the
window IS known, `max_output_tokens` is lowered to
`window - estimated prompt - margin` — the Responses twin of
`config.clamp_max_tokens`, which only knows `max_tokens` /
`max_completion_tokens` and is therefore a no-op on this body. The clamp
never raises what the client asked for, and billing/admission still see the
client's numbers.

**Response cache and session affinity.** A request with `temperature: 0`,
non-streaming, whose model was NOT rewritten, is served from the exact-match
cache when one is live: `X-Cache: HIT`, a `cache_hit` ledger row (billed
zero — served from our store), and no upstream call. A miss stores the final
bytes (streamed answers are never stored). The conversation's endpoint pin is
read before the pick, refreshed on a 2xx / completed stream, and dropped on a
transport failure, an upstream non-2xx, or a pool with no healthy endpoint —
the one failure a pin cannot recover from.

Body must be a JSON object with `model` + `input` (**400** otherwise); body
cap `PCAI_LLM_MAX_BODY_BYTES` (32 MiB default, 413). `input` may be a string
or an item array (both forms verified live); `instructions`,
`max_output_tokens`, `tool_choice` and the other stateless knobs pass through
untouched. `"stream": true` relays the SSE stream byte-for-byte (terminal
`response.completed` included) with `Cache-Control: no-cache`.

**Served-id rewrite.** The gateway registers POOL names, but SGLang validates
`/v1/responses` strictly against the SERVED id (an unknown name is a 404,
where `/v1/chat/completions` accepts the pool name). The wire body therefore
carries the served id learned from the endpoint's own `/models` card by
`core.context_window` (`read_served_id` / `served_id`), in the SAME probe that
learns `max_model_len` (registry refresh + the housekeeping stale sweep).
Until a card has been probed the pool name is sent and one WARNING per
endpoint per process is logged — the upstream's own 404 then names the
mismatch instead of being masked.

**Refusals (400, before the upstream call and before any ledger row).** The
upstream response store is DISABLED (`store: true` is accepted and ignored;
`previous_response_id` is a 400), so stateful requests are refused up front
rather than half-served:

| Body | `detail.code` | `detail.param` |
|---|---|---|
| `store: true`, `previous_response_id`, `background` | `responses_stateful_unsupported` | the offending field |
| any `tools` entry that is not a `function` or `custom` tool (hosted tools: `web_search`, `computer_use_preview`, `file_search`, `image_generation`, `code_interpreter`, `local_shell`, `mcp`, and any dated variant), or `tools` not being a list of tool objects | `responses_tool_unsupported` | `tools` |

Only client-executed `function` and `custom` tools are relayed. The check is
an ALLOWLIST, deliberately: hosted tools execute on the upstream under the
gateway's credential, outside every key-level control, and new hosted types
(and dated variants) keep appearing — a denylist would lag the thing it is
supposed to stop.

**Tool calling (client-executed).** The gateway relays `tools` and does NOT
execute them — the loop is the API's own, driven by the client:

1. send `input` + `tools`; `output[]` returns one `function_call` item per
   requested call (`id`, `call_id`, `name`, `arguments`, `status`);
2. execute each call client-side;
3. send a new request whose `input` is the previous `input` plus the
   `function_call` item(s) plus one `function_call_output` per `call_id`;
4. repeat until `output[]` holds no `function_call`.

`call_id` is minted by the upstream and must be round-tripped verbatim.
Echoing the FULL item back (with `id` and `status`) is accepted, so an SDK that
returns the item as received needs no field stripping. `parallel_tool_calls`
defaults to true: one response can carry N `function_call` items, and each one
needs its own `function_call_output` on the next turn.

Streaming emits the standard taxonomy, relayed byte-for-byte (captured from the
live deployment, 2026-12-04):

```
response.created -> response.in_progress
  -> response.output_item.added            (a message item, when the model emits one)
  -> response.content_part.added -> response.output_text.delta
  -> response.output_text.done -> response.content_part.done
  -> response.output_item.done
  -> response.output_item.added            (the function_call)
  -> response.function_call_arguments.delta -> ...done
  -> response.output_item.done
  -> response.completed
```

Every event carries `output_index` and a monotonic `sequence_number`, and each
`function_call_arguments.delta` carries its `item_id`, so item boundaries and
argument fragments are EXPLICIT — nothing is inferred. There is **no
`data: [DONE]`** on this route: the terminal event is `response.completed`,
which also carries the accumulated `output[]` and `usage`.

Upstream quirks the passthrough relays rather than repairs (byte fidelity is
the contract, pinned by `tests/test_responses_proxy.py`): the response echoes
`"store": true` although the request never asked and the store is disabled; an
echoed `tools` entry carries SGLang's own `tools` / `defer_loading` / `format`
nulls beside `strict`; message items carry a non-schema `phase`
(`commentary` / `final_answer`); and `text` is `null` when the response has no
message item but `{"format": {"type": "text"}}` when it has one. A client that
validates strictly must tolerate these: a normalizer here would change bytes a
working SDK already parses, and would hide an upstream schema change instead of
surfacing it.

| Status | When |
|---|---|
| 200 | Served (JSON), or the SSE stream opened |
| 400 | Body not JSON / missing `model`+`input` / stateful field / hosted tool |
| 403 | Key lacks `proxy`, or model not in `allowed_models` |
| 404 | Model not registered (an upstream 404 — a wrong served id, for one — is relayed with its own body) |
| 413 | Body over the cap (declared or chunked) |
| 429 | Budget exhausted / RPM-TPM exceeded / concurrency cap (`Retry-After` on rate/concurrency) |
| 502 | Upstream connection failed on the attempt and its one retry |
| 503 | No healthy endpoint (all in breaker cooldown) / database busy |

**Ledger.** One row per ATTEMPT, `endpoint='responses'`: a transport
failure settles a zero-token `error` row before the single retry (exactly like
the chat failover walk), and the served attempt settles from the upstream's own
usage: the JSON body's `usage` (`input_tokens`,
`output_tokens`, `input_tokens_details.cached_tokens`) or the terminal
`response.completed` / `response.incomplete` SSE event's `response.usage`
(`response.incomplete` is a SUCCESS outcome — `max_output_tokens` / content
filter — and is billed as such; `response.failed` settles `error` and still
takes its usage when present). An incomplete stream
(client disconnect, mid-stream upstream failure) settles the pre-call prompt
estimate with `status='error'`, so a stream is never silently free; the row
also carries `cached_tokens` and the off-peak `billing_fraction`. A transport
failure is retried ONCE on another healthy endpoint (no bytes have been
produced, so the retry cannot duplicate a stream); a non-2xx answer is
relayed untouched with its real status and body, and the breaker records the
real outcome. Response headers: `X-Request-ID`, `X-PCAI-Served-Model` (the
registered model that answered — the pool name; the upstream served id is not
exposed), `X-PCAI-Endpoint`, `X-PCAI-Billing: offpeak-<fraction>` when the
request settles at a discounted fraction, and the gate's
`X-RateLimit-Remaining-*` / `X-Budget-Warning`.

---

## 3. MCP surface (`/mcp`)

MCP 2.0 streamable-http (stateless — any replica serves any request),
behind a pure-ASGI wrapper that authenticates the caller (401) and requires
the `mcp` scope (403) before the MCP session manager ever sees the request.
Authentication runs the SAME shared envelope resolver as REST (§1 —
`X-API-Key` envelope + bearer, one code path), so `/mcp` and `/v1` cannot
drift in how a key is resolved.

**`tools/list`** (flat surface, default): the two gateway tools FIRST
(compat surface for off-cluster consumers), followed by the calling key's
GRANTED upstream tools as individual MCP tools named `{server}__{tool}`
(sanitized to the MCP name grammar — disallowed chars → `_`; names over 64
chars → 56-char body + 8-char sha256 suffix of the raw name), each carrying
the upstream tool's real `inputSchema` and `annotations`. ACL-filtered per
request (default-deny): a server with zero grants for the key contributes
nothing — not even its URL; zero grants → only the gateway tools. Kill
switch `PCAI_LLM_MCP_FLAT_TOOLS=0` reverts to exactly the two-gateway-tool
listing (flattened names become unknown-tool errors — the pre-flat
surface).

| Tool | Arguments | Returns |
|---|---|---|
| `mcp_catalog` | — | The federated tool catalog filtered to what THIS key's ACLs allow (default-deny: nothing appears until granted), servers in fleet priority order (`priority` ASC, then name) |
| `mcp_call` | `{server, tool, arguments}` | The upstream tool result; refusals are structured (`denied by ACL`, `denied by server policy`, rate limited) |
| `{server}__{tool}` | the upstream tool's own inputSchema | The same gated execution as `mcp_call`; may fail over on transport failure (below) |

**`tools/call`** accepts flattened AND legacy names; every call funnels
through ONE gate chain — validation → RPM rate limit → registry lookup →
per-key ACL (default-deny) → server tool-policy → proxied call → ledger
settle. **Failover asymmetry (deliberate)**: a flattened call that hits a
TRANSPORT failure (unreachable/timeout/protocol error — never an upstream
tool-error result, which is a real answer) retries the next priority-ordered
enabled server whose cached listing exposes the tool, that the key holds an
explicit grant on, and whose tool policy admits it — up to
`PCAI_LLM_MCP_FAILOVER_ATTEMPTS` (2) retries after the primary; each
attempt settles under its own `mcp:<server>:<tool>`; the final error
carries `attempts`. Explicit `mcp_call(server, tool)` NEVER fails over —
the caller named the server. Upstream listings are TTL-cached per server
(`PCAI_LLM_MCP_CATALOG_CACHE_S`, default 60 s; key-independent, invalidated
on every registry mutation, stale listing served on upstream error).
Per-key MCP header overrides (below) merge into the upstream headers
last-wins on the call path. On every keyed call the gateway stamps the
upstream with `X-MCP-Caller: <subject or key-fp>@gateway` (audit
legibility; attribution-never-authorization) and — only when the key is
bound to a real subject — `X-MCP-Caller-Subject: <subject>` (bare, no
suffix) + `X-MCP-Caller-Class: <subject_kind>` (`browser|token|key-bound|
key-anon` — the fleet receiver's vocabulary); all three names are reserved
from per-key overrides, and an unbound key emits only `X-MCP-Caller`.

---

## 4. Admin plane (`/admin`)

Every route requires `Authorization: Bearer <admin key>` (503 when no admin
keys are configured). `GET /admin` is the console; `GET /admin/help` the
JSON discovery index.

### 4.1 Tenancy

| Method | Path | Body / notes | Response |
|---|---|---|---|
| POST | `/admin/tenants` | `{name}` | 201 `{id, name, created_at}` (409 duplicate) |
| GET | `/admin/tenants` | — | `[{id, name, created_at, sso_default_profile_id, sso_default_profile_name, sso_admin_profile_id, sso_admin_profile_name, sso_admin_groups}]` — the SSO self-mint tier (2026-11-08): the profile every browser mint stamps by default, the profile stamped INSTEAD when the caller's IdP groups intersect `sso_admin_groups` (empty = tier split off → default profile or the bare grant), and the group list itself. Both profile names are LEFT JOINs — an unset slot reads `null` |
| PUT | `/admin/tenants/{tenant_id}/sso-default-profile` | `{profile_id: <uuid\|null>, admin_profile_id?: <uuid\|null>, admin_groups?: <str>}` — the profile(s) every SSO self-mint AND rotate of this tenant stamps (budgets, limit presets, MCP grants; scopes stay the mint's fixed grant). EVERY field is applied only when PRESENT in the body (absent = unchanged; `null` clears that slot; an empty body is 400) — a `profile_id`-only body cannot clear the tier, and a tier-only body cannot clear the default profile. `admin_profile_id: null` clears the admin slot; `admin_groups` is comma-separated — normalized (trim, drop empties, dedupe preserving order), case-sensitive, one entry ≤64 chars, no control characters (400); `''` = tier split off. Both slots are validated at wire time: 404 unknown profile, 400 a profile whose budget preset is invalid ("cannot be the SSO default" / "cannot be the SSO admin profile"). A tenant with only the ADMIN slot set is legal (members bare-grant, admins tiered) | the updated row (`id, name` + all three profile fields — the STORED state the mint will read). Live immediately: the mint reads the columns per request. Audit `tenant.sso_default_profile.set` carries the stored ids + groups |
| POST | `/admin/tenants/{tenant_id}/bind-sso-users` | — (no body) — the explicit BACKFILL for a tenant whose SSO default profile was set after its people had already signed in: binds every `profile_id IS NULL` user of the tenant to `sso_default_profile_id`. **ONLY NULL** — a user an operator placed by hand is never re-scoped — and idempotent, so re-running it after adding people is safe. 404 unknown tenant; 400 when the tenant has no SSO default profile (set one first). Audit `tenant.sso_users.bind` | `{bound, profile_id, tag}` |
| GET | `/admin/tenants/{tenant_id}/users` | — | `[{id, tenant_id, name, profile_id, created_at}]` |
| POST | `/admin/tenants/{tenant_id}/users` | `{name}` | 201 (409 duplicate in tenant) |

### 4.2 Keys

| Method | Path | Body / notes | Response |
|---|---|---|---|
| POST | `/admin/keys` | `{user_id, name, scopes?, allowed_models?, rate_limit_rpm?, rate_limit_tpm?, expires_at?, relay_default?, stream_pcai_events?, profile_id?}` — `stream_pcai_events` defaults FALSE (spec-clean; console/enroll opt in). With `profile_id`: attaches the profile to the user AND stamps its preset budgets + MCP grants in one transaction | 201 `{id, key, key_prefix}` — **plaintext shown once** |
| GET | `/admin/keys` | `?include_revoked=`, `?enrollment_id=` (exact enrollment), `?enrollment=` (case-insensitive SUBSTRING match on the enrollment LABEL — "show me everything minted from the *station* codes"; trimmed, 100-char cap, blank = no filter). The two enrollment filters are AND-ed with everything else | `[{...key fields, enrollment_id, enrollment_label, budget_status: [...]}]` — hashes never included. `subject`/`subject_idp`/`bound_via` are the SSO identity that PICKED UP the key (unbound keys read `null` — that column is the honest "who redeemed this" answer) |
| PATCH | `/admin/keys/{key_id}` | any of `{name, scopes, allowed_models, rate_limit_rpm, rate_limit_tpm, max_concurrent, expires_at, relay_default, stream_pcai_events}`; `expires_at: null` CLEARS expiry; omitted fields untouched; identity material absent | the updated row — live immediately (keys are read per request) |
| DELETE | `/admin/keys/{key_id}` | — | `{"revoked": bool}` (idempotent revoke) |
| POST | `/admin/keys/{key_id}/rotate` | — | 201 `{id, key, key_prefix, old_key_id, old_revoked, grants_copied, creds_copied, budgets_copied}` — mints a NEW key with the SAME name + attributes copied verbatim (scopes, allowed_models, RPM/TPM, max_concurrent, expires_at, relay_default), then revokes the old (create-first-then-revoke: a partial failure leaves both keys live, never none). **Plaintext shown once** — the DB keeps only the hash. The server CARRIES OVER the identity rows in one INSERT..SELECT each: `mcp_tool_acls` grants (allow AND deny; `grants_copied`), `mcp_server_creds` per-server credential overrides (`creds_copied` — the memory dataset/password identity survives rotation verbatim), and the `budgets`/`cost_budgets` LIMIT rows (`budgets_copied`, ON CONFLICT DO NOTHING). **Spend survives rotation**: the new key inherits `spend_ancestors` (+ the old id) and the budget gates sum the lineage's in-window ledger spend — rotating never resets a period budget (calendar windows still reset normally; RPM/TPM counters reset — 1-minute burst windows). 404 unknown key; 409 already-revoked (refused before any write) |
| POST | `/admin/keys/{key_id}/budgets` | `{"budgets": [{model, period, limit_tokens\|limit_usd}]}` — exactly one limit per entry; REPLACE-ALL both kinds in one transaction | `{key_id, budgets: [...status]}` |
| GET | `/admin/keys/{key_id}/usage` | — | `{budgets: [...], recent: [50 ledger rows]}` |
| GET | `/admin/keys/{key_id}/mcp-grants` | — | `[{server, tool, allowed[, source]}]` — the key's TRUE grants AND `allowed=FALSE` deny rows, unioned with the owner profile's LIVE grant presets (`allowed: true, source: "profile"`; a key-level deny always wins, so a pair never appears twice) |
| PUT | `/admin/keys/{key_id}/mcp-grants` | `{"grants": [{server, tool}], "denies": [{server, tool}]?}` — replace-all of the GRANT set in one transaction; `denies` (≤500) writes `allowed=FALSE` rows for unticked-but-offered pairs, and pre-existing denies survive a grants-only body. A pair in BOTH lists resolves to the grant. Re-granting a pair that holds a deny row upserts it TRUE (`ON CONFLICT … DO UPDATE SET allowed = TRUE`) — the console's per-tool re-enable gesture | `{key_id, grants: N, denies: N}` |
| PATCH | `/admin/keys/{key_id}/mcp-grants/{server}` | `{"mode": "off"\|"on"\|"catalog"}` — one-press per-server deny op (audit `mcp.acl.server.set`). `off` writes FALSE rows for the key's held pairs (TRUE rows + profile presets) ∪ the server's live catalog, capped at 500 pairs; `on` deletes the server's FALSE rows (grants untouched); `catalog` restores the server's deny rows exactly as they stood (capture → delete → re-insert), never touching a TRUE row | `{key_id, server, mode, pairs_written[, catalog_ok]}` — `catalog_ok: false` marks an `off` whose live-catalog fetch failed (degraded to the held pairs; also in the audit row). 404 unknown key/server, 400 past the cap |
| POST | `/admin/keys/{key_id}/mcp-grants/copy-from` | `{"source_key_id": "…"}` — replace-all refill from the DONOR key's rows in one INSERT..SELECT, so allow AND `allowed=FALSE` deny rows both survive (the plain PUT is upsert-safe: a re-granted pair flips its deny row TRUE, and a grants-only body leaves existing denies in place). Self-copy is a no-op (returns the current count); unknown target/source → 404 | `{key_id, source_key_id, grants: N}` |
| POST | `/admin/keys/{key_id}/apply-profile` | `{profile_id, apply_budgets?, apply_grants?}` — attach the profile to the key's owner AND re-stamp its presets onto THIS key in one transaction (`apply_budgets`/`apply_grants` default true). A profile declaring NO budgets (or NO grants) is a 400 — never a silent clear; a `live_grants` profile skips the grant write (the profile layer already decides every call) and reports `live_grants: true`. Grants use the PUT /mcp-grants replace contract: TRUE rows are replaced, a deny for a granted pair flips TRUE, and deny rows for pairs the profile does not grant survive. Audit `key.profile.apply` | `{key_id, user_id, profile_id, budgets: N, grants: N, live_grants}` |
| PUT | `/admin/keys/{key_id}/mcp-creds` | `{server, headers: {Name: value}}` — per-key MCP credential overrides; ≤16 headers, values ≤512 chars, names `[A-Za-z0-9-]+`; empty refused (clearing is DELETE); 503 without the master key | `{key_id, server, header_names}` — **values never return** |
| GET | `/admin/keys/{key_id}/mcp-creds` | — | `[{server, header_names}]` |
| DELETE | `/admin/keys/{key_id}/mcp-creds/{server}` | — | `{"deleted": true, "server"}` |

### 4.3 Models + endpoint pools

| Method | Path | Body / notes | Response |
|---|---|---|---|
| POST | `/admin/models` | `{model_name, model_type?, endpoints: [{base_url, priority?, weight?, api_key_secret?, api_key?, api_key_from?}]}` — upsert per (model, base_url); endpoints NOT in the payload are PRUNED; `api_key` is panel credential (`null` keep, `""` clear, value set — stored Fernet, never returned); `api_key_from` (a base_url, consulted only when `api_key` is `null`) carries that row's stored CIPHERTEXT onto this one — the base-URL-edit path, since the new (model, url) row has no stored key of its own and the prune deletes the old row; a source with no stored credential is a 400 (never a silently credential-less row); URLs pass the SSRF guard; registry refreshed | live pool names `["..."]` |
| GET | `/admin/models` | — | live pool names (post-refresh state) |
| GET | `/admin/models/{model_name}/pool` | — | full registration for the console edit form: `{model_name, model_type (null when the rows disagree), endpoints: [{base_url, priority, weight, api_key_secret, auth_configured, model_type}]}`. `api_key_secret` is the by-reference Secret NAME (never the credential), and `auth_configured` is the boolean "a panel-managed token is stored" — no credential value is ever returned. 404 when the pool has no rows |
| DELETE | `/admin/models/{model_name}` | — | `{deleted, endpoints_removed, live_models}` — cascade entries skip unregistered models; no data loss |
| POST | `/admin/models/{model_name}/probe` | — | `{ok, status_code, latency_ms, endpoint[, error]}` — GET `{base_url}/models`, 5 s timeout, no ledger row |
| POST | `/admin/models/{model_name}/detect-type` | — | `{model, endpoint, served_id, type, current_type, reason, evidence, suggested_model_type}` — probes each capability surface with a VALID minimal payload and reports the detected `model_type`. **`200` is the only status that proves a surface is SERVED**; a `400`/`422` only proves the route is mounted (vLLM/SGLang mount `/embeddings` and `/rerank` even on a chat model), and an empty probe body cannot tell the two apart. The native vLLM-SR runtime is identified from its card (`surfaces`/`family`) with no probe at all. `type: ""` = could not tell — an honest unknown rather than a guess. Explicit admin action: each surface is a real upstream request, so it never runs on a registry refresh and writes no ledger row |
| GET | `/admin/models/{model_name}/fallbacks` | — | `{model, fallbacks: [names in walk order], max: PCAI_LLM_MODEL_FALLBACK_MAX}` |
| PUT | `/admin/models/{model_name}/fallbacks` | `{fallbacks: [names in walk order]}` — replace-all; every name must be a registered model, self-fallback refused, duplicates collapsed, length capped at `PCAI_LLM_MODEL_FALLBACK_MAX`. The chain is walked when the model cannot pick or answers 5xx/transport-error; each hop re-checks registration, the key's ACL, a healthy chat pool, and budget headroom — a fallback is never a policy or budget bypass | `{model, fallbacks}` |
| GET | `/admin/endpoints` | — | every endpoint row merged with live breaker state: `{id, model_name, base_url, priority, weight, model_type, enabled, state: healthy\|cooling\|disabled, consecutive_failures, cooldown_remaining_s, last_error, last_ok_at, last_fail_at}` |

#### Model groups — `/admin/model-groups`

Named sets of EQUIVALENT chat models a request can name as its `model`
(§ 2.3 for the `/v1/models` entries, FEATURES.md § Model groups for the
routing semantics). These endpoints only CURATE the rows — resolution
happens in the data plane, and the routing cache is invalidated after each
committed write (best effort: an invalidate fault keeps the previous
snapshot until its TTL lapses, never a 500 on the write).

| Method | Path | Body / notes | Response |
|---|---|---|---|
| GET | `/admin/model-groups` | — | `{groups: [{name, model_type, policy, members: [str], description, created_at}]}` — DB truth, not the routing cache: what is STORED, even while the loader still serves its previous snapshot. `members` are names (the stored `[{model, weight}]` weights are reserved for a future policy and deliberately not exposed) |
| PUT | `/admin/model-groups/{name}` | `{model_type?, policy?, members: [str], description? (≤1000)}` — UPSERT (replace-all member set; no 409-on-duplicate in v1). `model_type`/`policy` default to the only v1 values (`chat`/`load`) and any other value is REFUSED (400), not coerced — the data plane would treat an unknown policy as `load`, so a typo must not look saved. Rejects BEFORE any write, each a 400 with the reason: name must be a SLUG (no whitespace, no `/`, no control/HTML-metacharacters, ≤200 chars; `auto` / `auto-demand-aware` reserved; a group may not shadow a REGISTERED model at create); members must be registered CHAT models — empty set, unknown name, duplicate, more than 32, a member that is itself a group (one level), and a non-chat pool are all refused | the stored group (same shape as GET). Audit `model_group.create` / `model_group.update`; cache invalidated |
| DELETE | `/admin/model-groups/{name}` | — | 404 when absent (a delete of nothing is not a success). Audit `model_group.delete`; cache invalidated |
| POST | `/admin/model-groups/{name}/preview` | — | read-only "would pick now": `{member: <str\|null>, candidates: [{model, score, healthy}]}` — `score` = the member's minimum queue across its endpoints (null = no load-snapshot data), `healthy` = its pool's breaker state. Never pins and never writes: the per-(key, conversation) `grp:` pin is one only a real request may take. 404 unknown group |

All routes AdminDep-gated.

### 4.4 MCP registry

| Method | Path | Body / notes | Response |
|---|---|---|---|
| POST | `/admin/mcp-servers` | `{name, url, headers?, auth_secret?, auth_token?, tool_policy? (all\|allowlist), allowed_tools?, enabled?, priority? (int, default 0 — lower = preferred, orders the registry snapshot: catalog/listing output AND the flattened-call failover chain)}` — upsert by name; `auth_token` null=keep / `""`=clear / value=set (Fernet); SSRF-guarded URL | the row incl. `priority` (`auth_configured: bool`, never the token) |
| GET | `/admin/mcp-servers` | — | registry snapshot in fleet priority order (ciphertext stripped → `auth_configured`) |
| PATCH | `/admin/mcp-servers/{name}` | any of `{enabled, tool_policy, allowed_tools, priority}` — omitted fields PRESERVE the current value (`enabled` so a policy-only edit must not resurrect a killed server; `priority` so an inline edit cannot silently reset it — an explicit 0 is honored) | updated row |
| GET | `/admin/mcp-servers/{name}/tools` | — | `{server, policy, allowed_tools, tools: [{..., allowed}]}` — LIVE `list_tools` (full admin view, 15 s bound); also the MCP "test" button |
| POST | `/admin/mcp-servers/{name}/tools/{tool}/invoke` | `{arguments?: object}` (default `{}`; a non-object is a 422) — the console's MCP **inspector** executes ONE tool with operator-supplied arguments and returns the raw result. Admin-only and audited (`mcp.invoke`, arguments truncated to 2000 chars). Deliberately NO key-grant check and NO injection screening: the caller is the operator, and the result goes to a browser that escapes it, never back into a model (screening would corrupt the bytes being debugged). The tool must be in the server's LIVE catalog (404 otherwise), so the endpoint cannot fire arbitrary names at an upstream. Bounded at 120 s — interactive, well under the 600 s model-paced upstream timeout. | `{ok, is_error, server, tool, elapsed_ms, admitted, content: [<MCP content blocks>], structured}` — an upstream tool ERROR is a **200 with `ok:false`** (the tool ran and refused; that is an answer, not a transport fault). `admitted` is false when the server's allowlist does not include the tool — the call still runs, because an inspector must be able to test a tool BEFORE admitting it. |
| GET | `/admin/tool-pins` | `?check_live=0\|1` (default 0) — the read side of `block`-mode pinning. Returns the UNION of durable `tool_pins` rows and the live in-process pin store, sorted by server, tool; `state` says whether the two agree: `synced` (both, same digest) \| `memory_only` (no durable row) \| `db_only` (durable row, not in this process) \| `diverged` (both, different digests; `approved_fingerprint` prefers the DB). With `check_live=1`, each pinned server's LIVE `list_tools` is fetched (10 s per-server timeout, at most 6 in flight, 45 s overall deadline; servers unfinished at the deadline read `unavailable`) and each pinned tool is fingerprinted: `current_state` is `match` (served == approved) \| `changed` (served != approved) \| `vanished` (server answered, tool absent) \| `unavailable` (listing failed; `current_error` set) \| `unregistered` (server not in the enabled registry). One unreachable server never 500s the list; a DB read failure reports `db_ok:false` + `db_error` and still lists any memory pins (a missing `tool_pins` table is a `db_ok:false` case). No DB writes or audit rows on GET (it may sync the store's `ttl_s` and trigger its one-time pin load) | `{mode, ttl_s, count, pins: [{server, tool, approved_fingerprint, first_seen, last_seen, in_db, db_fingerprint, in_memory, memory_fingerprint, state, current_fingerprint, current_state, current_error}], durable, persistence_ok, db_ok, db_error}` — `first_seen`/`last_seen` are ISO-8601 or null (DB row only); `current_fingerprint`/`current_state` are populated only with `check_live=1` |
| POST | `/admin/tool-pins/clear` | body (`extra=forbid`) either `{server, tool}` or `{all: true, confirm: true}` — the operator re-approval lever. 400 on: neither target nor all; a half target; `all` combined with `server`/`tool`; `all` without `confirm: true`; empty/whitespace-only target; NUL in a name. Names are matched EXACTLY as pinned (padding included; no length cap). Deletes the durable row(s) FIRST on the gateway's pool, then forgets the same key(s) in the live store (`PinStore.forget` / `forget_all`); a DB delete fault other than a missing table is a **503** with memory untouched (an audit row with `ok:false` and `db_error` is written before the 503), while a missing `tool_pins` table counts as 0 rows deleted, sets `db_error`, and still clears memory. Audit AFTER the writes (or before the 503 on a DB delete fault): action `tool_pin.clear`, resource_type `tool_pin`, resource_id `<server>__<tool>` or `all`, details `{server, tool, all, mode, ok, db_rows_deleted, memory_removed, db_error}`. A successful clear also drops the serving replica's relay and `/mcp` listing caches. Nothing matched is 200 with `cleared:false` (idempotent, not 404) | `{ok: true, cleared: bool, target: "<server>__<tool>\|all", db_rows_deleted: int, memory_removed: int, note: str, db_error: str or null}` — `cleared` = `db_rows_deleted > 0 or memory_removed > 0` |
| POST | `/admin/registry/refresh` | — | `{models, mcp_servers}` — resync caches after out-of-band changes (breaker state survives) |

**Tool-definition pin re-approval (2026-12-18).** `GET /admin/tool-pins` is
the read side of `block`-mode pinning; `POST /admin/tool-pins/clear` is the
operator lever (the admin console's MCP servers → Tool-definition pins card
drives both). Clearing a pin means "the next observation is a first
observation": the definition being served is recorded as FIRST_SEEN and becomes
the approved digest. There is NO automatic re-approval — the server cannot
approve its own rewrite; only an operator clear (via the console, the CLI, or a
durable row an operator deleted/changed) turns a changed definition into an
approval. **No restart is needed on builds with this change; the deployed v4.9.2
predates it and needs a restart, as does a boot-degraded replica. The clear
converges across replicas:** before any pin refusal — and before trusting a
memory miss as FIRST_SEEN — each replica re-reads the durable approval record
through a rate-limited full reconcile (`REFRESH_MIN_INTERVAL_S = 2.0`): DB row
gone → FIRST_SEEN; DB digest equals the served definition → MATCH; DB still
holds a different digest → refused against the DB digest. A memory miss whose
row a sibling created after this replica loaded is therefore adopted, not
overwritten; FIRST_SEEN's write is unconfirmed until it lands (a pending/failed
save is never a clear); a refresh FAULT — or a COOLDOWN / lock-busy skip — keeps
CHANGED refusing and records no miss: the miss is offered for that observation
only, and the next observation past the cooldown retries the read and adopts the
durable row (OLD → CHANGED) instead of overwriting it; a degraded store keeps
the current in-memory verdict (fail-safe on the refusal side). Reconcile
replaces memory pins with DB truth, so a clear-all propagates as well.
`tool_pin_ttl_s > 0` is an opt-in auto-expiry (an expired pin re-records the
next observed definition as FIRST_SEEN); G2 keeps it 0. `check_live` is a
snapshot (fresh listing; the next relay observation may use a listing cached for
up to ~2 min) — clearing also drops the serving replica's caches. **Frozen relay prefixes:** a
conversation whose offered-tool array was rendered while a tool was withheld
keeps that frozen array for the prefix-freeze TTL, so the re-approved tool
reappears in the offer on a NEW conversation; dispatch by name is gated only by
the pin and ACL (cleared, so allowed).

### 4.5 Costs, profiles, usage, traces, off-peak

**Console read cache (2026-12-16).** `/admin/usage`, `/admin/usage/summary`,
`/admin/usage/timeseries` and `/admin/traces` accept the three cached main
windows `level=24h|7d|max` (plus `refresh=1` to bypass the cached entry, read
live and update it). The shared Postgres cache TTL/refresh is 300 s by default
(`settings.cache.console.refreshS` / `PCAI_LLM_CONSOLE_CACHE_REFRESH_S`; `0`
disables caching — every load live). `level` cannot be combined with
`since`/`until` (400); custom `since`/`until` windows stay live, and a
`since`-only request landing on one of the main presets is canonicalized to
it. Summary/timeseries bodies gain a top-level `cache` block;
array-returning endpoints carry the same provenance in `X-PCAI-Cache*`
headers. Full contract: [FEATURES.md](FEATURES.md) § Console read cache.

| Method | Path | Body / notes | Response |
|---|---|---|---|
| POST | `/admin/costs` | `{model_name, input_per_m, output_per_m, cached_per_m, unit?}` — USD per 1M **units**, where `unit` defaults to `token` and may be `token\|char\|second\|image\|request` (out-of-vocabulary is a 422). A voice model billed by duration is `unit: "second"`. | `{model_name, priced: true}` |
| GET | `/admin/costs` | — | `{costs: [...all configured prices...], unpriced: [model names with NO price row], unit_mismatch: [...]}` — an OBJECT since 2026-11-10 (it was a bare array; the console accepts both shapes during a rolling upgrade). `unpriced` is the spend-control warning: a model with no `model_costs` row ledgers `cost_usd` NULL, and `SUM(cost_usd * billing_fraction)` ignores NULL — so an unpriced model consumes ZERO of every USD budget. `unit_mismatch` is empty until the unit column exists (see below). |
| — | `model_costs.unit` | `token\|char\|second\|image\|request` (default `token`) | **Landed 2026-11-10.** `input_per_m`/`output_per_m`/cached_per_m read as USD per 1M **units**, so a TTS model priced per second is `unit='second'`. `token` keeps the legacy per-1M-token arithmetic byte-identical, so every existing row is unaffected. A row whose `unit` does not match the unit its route bills ledgers `cost_usd` **NULL** and is reported (never billed at the wrong rate). `usage_ledger.billable_units`/`unit_kind` record the measured quantity and its provenance (`second`, `char_estimate`, `second_estimate`, `token_estimate`). The routing/decision model now settles its own row with `status='routing'` — priced and visible in chargeback, but deliberately **outside** every token/completion budget SUM. |
| DELETE | `/admin/costs/{model_name}` | — | `{deleted: bool}` (404 when not priced) — removes the price row; ledger history stays put (costs were computed AND stored per row at request time; removal affects future requests only, which ledger NULL = unpriced). `{model_name:path}` carries slash-containing names ("Qwen/Qwen3.8-27B-FP8"). Declared AFTER `/costs/defaults/*`: the path converter matches any suffix, so a defaults DELETE placed below it would be parsed as a model name |
| GET | `/admin/costs/defaults` | — | `{enabled, defaults: [{model_type, input_per_m, output_per_m, cached_per_m, unit, source: shipped\|override}], covered: [{model, model_type, unit}]}` — the per-TYPE default price table (what a model with NO price row bills at) plus the live list of models currently billed by it. `enabled` is the deployment knob `PCAI_LLM_COST_DEFAULTS_ENABLED`; `covered` is empty when it is off |
| POST | `/admin/costs/defaults` | `{model_type: chat\|embedding\|reranker\|decision\|voice, input_per_m, output_per_m, cached_per_m, unit?}` — upserts an OVERRIDE of the shipped rate (same numeric bounds as `/admin/costs`; out-of-vocabulary type/unit is a 422). Never flips the master switch: whether a default bills at all is a deployment decision, so a console write cannot silently start consuming tenants' USD budgets | `{model_type, saved: true, unit}` |
| DELETE | `/admin/costs/defaults/{model_type}` | — | `{deleted: true}` (404 = unknown type or no override) — clears the override so the SHIPPED rate applies again; it never leaves a type unpriced, which is the state the feature exists to abolish |
| POST | `/admin/profiles` | `{name, model_order?, budgets? [{model, period, limit_tokens\|limit_usd}], mcp_grants? [{server, tool}], offpeak_fraction? (0–1, null = inherit), routing_policy? (off\|shadow\|active, default off — anything else 422), routing_min_model? (default "" = no downgrade; must be "" or name a model IN `model_order`, else 400), memory? ({provision: bool} — the enrollment-memory preset; null = undeclared), agents? ([agent names] — THREE-STATE: omitted = leave the selection untouched, [] = clear, [names] = replace; an unknown name is a 400)}` — upsert by name, and a **MERGE**: a field the caller OMITS keeps its stored value (this used to rebuild every preset from the body, so a partial POST silently wiped the model order, budgets and grants). Sending an explicit `[]` or `null` still REPLACES or CLEARS that field, and unknown keys already in `defaults_json` survive; each `budgets` entry carries exactly ONE limit kind (`limit_tokens` = token budget → `budgets`, `limit_usd` = dollar budget → `cost_budgets`), period `day\|week\|month`, positive | profile incl. expanded presets (both budget kinds round-trip) + both routing fields + the memory preset |
| GET | `/admin/profiles` | — | all profiles (cascade + presets + fraction + `routing_policy`/`routing_min_model`); `budgets` round-trips both limit kinds (`limit_tokens` and `limit_usd`) exactly as POST accepted them |
| POST | `/admin/profiles/{profile_id}/propagate-limits` | — (no body) — EXPLICIT "apply now" for a profile whose limit presets changed: pushes `defaults_json.limits` (`rate_limit_rpm`, `rate_limit_tpm`, `max_concurrent`) onto EVERY non-revoked key of attached users. Only the fields the profile actually presets are written (one it does not declare is left alone), and keys are read per request, so the change is live immediately. 404 unknown profile; 400 when the profile presets no limits at all. Audit `profile.limits.propagate` | `{propagated: <pg tag>, fields: [<written columns>]}` |
| POST | `/admin/profiles/{profile_id}/propagate-grants` | — (no body) — the grants twin: **REPLACES** every attached key's grant rows with the profile's `mcp_grants` in one delete-then-insert CTE (a half-applied fleet is not a reachable state; per-key exceptions are replaced — this is a re-stamp, not a merge; a surviving `allowed=FALSE` row for a pair the profile now grants flips TRUE). Refuses **400** when the profile declares NO grants: an accidental click must never zero a fleet's tool surface (clear per key, or edit the profile). Prefer a `live_grants` profile when the set is still being edited — live grants need no propagation at all. 404 unknown profile. Audit `profile.grants.propagate` (pair and key COUNTS, never the pair list) | `{propagated: <attached key count>, grants: <pair count>, tag}` |
| DELETE | `/admin/profiles/{profile_id}` | `?force=true` detaches attached users | `{deleted, detached_users}` (409 while users are attached, without force) |
| PUT | `/admin/users/{user_id}/profile` | `{profile_id: <uuid\|null>}` (null clears) | the user row |
| GET | `/admin/usage` | filters `key_id, user_id, model, status, since, until, limit (≤1000)`, `group_by=key\|model\|tenant\|day`, `format=json\|csv`; plus `level=24h\|7d\|max` and `refresh=1` — `level` cannot be combined with `since`/`until` (400); custom `since`/`until` windows stay live. Only the plain JSON list (no `group_by`, `format=json`) is cached; CSV exports and grouped rollups stay live | ledger rows with actor join (`key_name`, `key_prefix`, `user_name`, `tenant_name`), rollups, or `text/csv` attachment. A cached `level` request keeps the array shape and carries the metadata as headers: `X-PCAI-Cache` (`hit\|miss\|refresh\|disabled\|bypass`), `X-PCAI-Cache-Age-S`, `X-PCAI-Cache-TTL-S`, `X-PCAI-Cache-Level`, `X-PCAI-Cache-At`; a non-level, CSV or grouped request reports `X-PCAI-Cache: bypass` (shared Postgres cache, 5 min default; FEATURES.md § Console read cache) |
| GET | `/admin/usage/summary` | `?since=&until=` or `?level=24h\|7d\|max&refresh=1` — `level` cannot be combined with `since`/`until` (400); `refresh=1` bypasses the cached entry, computes live and updates the shared entry | `{totals: {requests, tokens in/out/cached, cache_hits, cost_usd}, by_model: [...], window: {since, until}}` — both bounds ISO-8601 **with offset**; `until ≥ since`; span ≤ 366 days (400 otherwise). Omitted `since` = the 30-day default; omitted `until` = now. The chargeback explorer's Custom range sends both. A `level` response adds top-level `cache: {enabled, level, hit, refreshed, cached_at, age_s, ttl_s}` (shared Postgres cache, 5 min default; FEATURES.md § Console read cache). |
| GET | `/admin/usage/timeseries` | `?since=&until=&bucket=auto\|hour\|day\|week&dimension=user\|model\|pair&limit= (1–200, default 50)`, or `level=24h\|7d\|max` (+ `refresh=1`) instead of `since`/`until` — `level` mixed with `since`/`until` is a 400; `refresh=1` computes live and updates the shared entry — per-**user** (default), per-**model**, or per **(user, model) pair** time series for the Usage tab chart. Same window validation as `/usage/summary` (ISO-8601 with offset, `until ≥ since`, span ≤ 366 days). `auto` = hour under 48 h, day under 120 d, else week; an explicit bucket that would exceed 2000 points is a 400 (hour over a year is 8784). Rows with status `routing` (the gateway's own decision turn) and `cache_hit` (never reached an upstream, so its prompt tokens are not input a model processed) are excluded — counting either would inflate the very line the chart exists to show. Grouped by **user**, not by key: a rotation mints a new key row for the same person, so key grouping splits one human across generations. | `{window: {since, until}, bucket, t: [ISO-8601 Z...], series: [{user_id, user_name, input_uncached: [int...], output: [int...], total_input_uncached, total_output}], users_total, users_shown, truncated}` — every array has the same length as `t` and is already zero-filled, so the chart has a gap-free axis. `input_uncached` = `SUM(GREATEST(prompt_tokens - cached_tokens, 0))` — the tokens the model actually had to process. Series are ordered by total volume and capped at `limit`; `truncated` says how many series the cap hid. `dimension` swaps the identity columns, never the query: `model` series carry `model` + `label` with empty user fields; `pair` series carry BOTH halves (`user_id`/`user_name`/`model`) labelled `<user> · <model>`, one line per combination — the only view where "who spent it" and "on what" are the same line. `users_total`/`users_shown`/`truncated` count SERIES (users, models or pairs) and keep their names for the console that already reads them. Every series carries `label` whatever the dimension, which is the one field the chart renders. Sums cross the wire as JSON **numbers** (`::bigint`, not numeric→Decimal→string). A `level` response adds top-level `cache: {enabled, level, hit, refreshed, cached_at, age_s, ttl_s}` (shared Postgres cache, 5 min default; FEATURES.md § Console read cache). |
| GET | `/admin/traces` | `?user_id=&key_id=&since=ISO-8601&limit= (≤200, default 50)`, or `level=24h\|7d\|max` (+ `refresh=1`) — `level` cannot be combined with `since` (400); custom `since` windows and the reload stay live | request-grouped timelines: `[{request_id, key_id, user_id, user_name, key_name, model, started_ts, last_ts, steps: [{iteration, phase, server, tool, ms, prompt_tokens, completion_tokens, status}], totals: {steps, tool_ms, chat_ms, tool_calls}}]` — the array shape is kept; a level request carries cache metadata in headers: `X-PCAI-Cache` (`hit\|miss\|refresh\|disabled\|bypass`), `X-PCAI-Cache-Age-S`, `X-PCAI-Cache-TTL-S`, `X-PCAI-Cache-Level`, `X-PCAI-Cache-At`; a non-level request reports `X-PCAI-Cache: bypass` (shared Postgres cache, 5 min default; FEATURES.md § Console read cache) |
| GET | `/admin/traces/{request_id}` | — | one request's timeline (404 when nothing traced) |
| GET | `/admin/offpeak` | — | read-only evaluator snapshot: `{enabled, active, fraction, enter_pct, exit_pct, check_s, promql, mcp_server, tool, last_value_pct, last_check, last_error, state_since}` (plus live `history` sparkline samples and `default_fraction`; the on-demand history chart's range tool is `settings.offpeak.rangeTool` / `PCAI_LLM_OFFPEAK_RANGE_TOOL`, default `prom_query_range` — see `/admin/offpeak/history`) |
| GET | `/admin/offpeak/history` | `?window=24h\|7d` (default `24h`) — on-demand utilization history for the global query (`settings.offpeak.promql`) and every per-model query (`settings.offpeak.modelPromql`), fetched CONCURRENTLY through the registered Prometheus MCP server (`settings.offpeak.mcpServer`) using the range tool `settings.offpeak.rangeTool` (`PCAI_LLM_OFFPEAK_RANGE_TOOL`, default `prom_query_range`; must accept `{query, start, end, step}`). `24h` step 5m, `7d` step 1h; unknown window → **400**. No background polling and no DB writes | `{window, since, until, step, enabled, available, error, source: {mcp_server, tool}, enter_pct, exit_pct, fraction, default_fraction, global: {label, promql, points: [[ISO, float], ...], series_count, last_value_pct, active, fraction, error}, models: {name: {label, promql, points, series_count, last_value_pct, active, fraction, fraction_override, error}}}` — Prometheus/query failures never 500: an empty/unavailable range tool or an unresolvable Prometheus MCP server is a **200** with `available:false` and a named top-level `error` (also copied per series), while an individual query's failure lands in that series' `error` and the remaining series still render; the admin Off-peak tab draws the result as an inline SVG chart (threshold lines + global/per-model lines) |
| PUT | `/admin/offpeak/models/{model_name}/fraction` | `{fraction: <0–1>}` or `{fraction: null}` (clear — falls back to profile fraction, then the gateway default). Precedence while the model's governing evaluator is ACTIVE: override → profile → default; inactive bills 1.0. `{model_name:path}` carries slash-containing names | the updated row |
| GET | `/admin/presented-models` | — | the admin-side "what does `/v1/models` advertise" view: `{aliases: [{id, type, order, demand_aware, present, reason}], models: [{id, type, primary, endpoints, healthy, max_tokens_ceiling, offpeak{value_pct,active,fraction}, demand_aware_excluded, routing_eligible}], routing: [{id, type, present, reason}], agents: [{id, type, description, servers, model, enabled, profiles, present, reason}], env{routing_enabled, load_aware_cascade}, counts{presented,registered}}`. Registry truth + config truth — an admin key holds no profile, so `order` is derived (the CHAT pools, name-sorted — non-chat pools are never cascade steps) and each alias `reason` says so. `agents` lists every enabled agent with the profiles that offer it |
| GET | `/admin/endpoint-metrics` | `?window_s=300` | live per-ENDPOINT throughput and load, read from the inference servers' own Prometheus metrics (vLLM): `{available, source, window_s, endpoints: [{namespace, pod, instance, model_name, pool, prefill_tps, decode_tps, running, waiting, kv_cache_pct, kv_gpu_pct, kv_gpu_used_tokens, kv_gpu_evictable_tokens, kv_gpu_max_tokens, kv_host_used_tokens, kv_host_total_tokens, kv_host_pct, kv_disk_configured, kv_disk_hit_tps, ram_used_bytes, ram_limit_bytes, ram_pct, prefill_share, idle}], disk: {used_bytes, total_bytes, pct, selector} \| null, error}`. The KV detail fields (2026-11-08; SGLang-only gauges — vLLM rows read null): `kv_gpu_pct` is `kv_cache_pct` under the card-facing name (same value — the ACTIVE usage ratio, evictable radix-cache tokens are not holding it) with the absolute `kv_gpu_used_tokens` / `kv_gpu_evictable_tokens` / `kv_gpu_max_tokens` beside it, because a percentage of a multi-million-token pool cannot say whether it is 3 conversations or 300; `kv_host_used_tokens` / `kv_host_total_tokens` / `kv_host_pct` are the HiCache host-RAM tier (L2 — occupancy near 100% at write_through steady state is normal, not a fault; total missing or 0 reads null, never 0%); the storage tier has NO occupancy gauge, so the disk story is `kv_disk_configured` (bool — an L3 backend is configured at all) plus `kv_disk_hit_tps` (the storage-hit prefill token rate — activity, not occupancy). `disk` is the OPTIONAL all-models L3 volume occupancy: when `settings.offpeak.diskSelector` (env `PCAI_LLM_ENDPOINT_METRICS_DISK_SELECTOR`) names the volumes backing the L3 store (a PromQL label selector over `kubelet_volume_stats_*`, e.g. the Mooncake SSD PVCs), two extra queries sum used/capacity across the matched volumes and the snapshot carries `{used_bytes, total_bytes, pct, selector}`; unset, empty or unknown reads `null` (the page then shows L3 activity/status, never a fabricated 0%). `ram_used_bytes` / `ram_limit_bytes` / `ram_pct` are the RAW per-pod RAM: the container working set (`container_memory_working_set_bytes`, cAdvisor's pod-level aggregate excluded) against the pod's summed memory limit (`kube_pod_container_resource_limits{resource="memory"}`) — PROCESS memory (model weights + host pool + runtime), NOT the prefix-cache pool the `kv_host_*` token gauges describe; absent container metrics read null, never 0. `prefill_tps`/`decode_tps` are `rate()` over the window; `prefill_share` is prefill request-time / (prefill+decode) request-time — vLLM runs CHUNKED prefill, so a single iteration carries both phases and this is a mix, not a state. `pool` is a best-effort join (endpoint address, then normalised model name); a pod that matches neither is still returned with `pool=""` rather than dropped. `idle` means no traffic in the window (not a fault). Read-only; NEVER raises — an unreachable Prometheus answers `available=false` plus `error` |

#### Agents — `/admin/agents`

An **agent** is a named tool surface a request selects by naming it as its
`model`. It exists because exposing every granted MCP tool to every key cost
~34k prompt tokens per relayed request and made tool selection a 111-way
choice; the hybrid surface removed the token cost, an agent removes the choice.

An agent can only ever **hide** tools: the effective surface is the
intersection of the key's grants and the agent's `servers` — optionally
narrowed, per server, to specific `tools` (2026-11-04) — so a server that
gains a tool still grants that tool to nobody new. A server ABSENT from
`tools` is whole-server (every tool it exposes), which is also the
pre-2026-11-04 meaning, so older agents keep working untouched. A tool name
the server does not expose matches nothing (hiding, never adding), so the
picker can be saved while a server is briefly down. The profile is the
envelope, the agent is the role inside it, and the key stays the hard
boundary — which is also why the read+egress gate keeps evaluating the key's
WHOLE grant set, not the agent-narrowed one.

| Method | Path | Body / notes | Response |
|---|---|---|---|
| POST | `/admin/agents` | `{name, description?, servers? [names], tools? {server: [tool, ...]}, model? ("" = profile cascade), system_prompt?, enabled? (default true)}` — upsert by name. `tools` narrows a listed server to those tools; a server omitted from it keeps ALL its tools, and a key that is not in `servers` is a 400 (dead config), as is an empty/blank tool list (remove the server instead) or more than 2000 narrowed names. Refused (400) when the name shadows a registered model, `auto`, `auto-demand-aware`, or the `routing*` namespace; when a server is not registered; or when a pinned `model` is not a registered CHAT model | the agent row (`tools` parsed) |
| GET | `/admin/agents` | — | every agent + its `servers` and `tools` map + `profiles` (the profiles that offer it) + `system_prompt_chars` (the prompt body is operator prose; the listing shows its length, not a token bill) |
| DELETE | `/admin/agents/{name}` | — | 204 (404 when it does not exist). `profile_agents` rows cascade; a key still naming the deleted agent falls back to the ordinary alias path |

The profile side is `POST /admin/profiles` with `agents` (see §4.5); the
selection lives in its own table (`profile_agents`) because `create_profile`
rebuilds `defaults_json` from the request body, which would silently delete a
binding stored there.

#### Built-in presets — `prometheus-sweep`

One curated agent definition ships in code (`core.agent_presets`) and is
installed through the SAME `POST /admin/agents` endpoint an operator uses by
hand — no preset-only code path, and no boot-time row:

```bash
export ADMIN_KEY=$(kubectl -n pcai-llm get secret pcai-llm-gateway-admin \
    -o jsonpath='{.data.admin-api-keys}' | base64 -d)
python3 scripts/seed_agents.py --dry-run       # validate servers + tool names
python3 scripts/seed_agents.py                 # install/update every preset
python3 scripts/seed_agents.py --only prometheus-sweep --offer-to-profile user
```

`prometheus-sweep` turns the current alert set into ONE prioritized JSON
report. Its servers are `prometheus`, `k8s-ops` and `logsearch`, each
narrowed to read-only tools: applygate is absent, k8s-ops loses
exec/kubectl/secrets, logsearch loses its export writer. The report-only
posture is therefore enforced by the grant intersection, not only by the
prompt.

Invoke it as a model id with the relay on (header, body `tools:[{"type":"mcp"}]`,
or a key with `relay_default`):

```bash
curl -s "$GW/v1/chat/completions" -H "Authorization: Bearer $KEY" \
  -H "X-PCAI-Execute-Tools: 1" -H "Content-Type: application/json" \
  -d '{"model":"prometheus-sweep","messages":[{"role":"user","content":"sweep"}]}'
```

The reply is exactly one JSON object (`schema_version: "sweep-1"`):
`counts`, `defects[]` (priority, alertnames, namespace/workload,
active-since, quoted rule `expr`, classification, evidence, cause,
remediation, blocked_on), `noise[]`, `decisions_owed[]`,
`limitations[]`. Ordering is fixed — priority, then alertname, then
namespace — so two reports over the same alert set diff cleanly, and
`prompt_version` is echoed in every report.

**Budget.** The relay charges every tool call against the per-turn budget
(`settings.relay.maxIterations` — chart default 32, the reference g2 site runs 16);
a full sweep is ~20–30 calls. A profile offering this agent should raise
`tool_relay_budget` (§4.5). Under the site default the agent investigates
top-down, P1 first, and marks the rest `unverified` with cause "not
investigated: tool budget" — every firing alert still appears in exactly one
defect or in `noise`, and a relay that ends tool use for budget still gets a
report.

**Requirements.** The key needs `mcp` scope and grants for the three servers
(the profile's `mcp_grants` presets or per-key grants); a profile that offers
the agent still bounds it, and installing the preset grants nothing by itself.

### 4.6 Model routing (decision-model prep)

Runtime configuration for the complexity router (`core.model_routing`) and
for the DECISION model that will replace its heuristics (vllm-sr /
d3-turbo). Storage is DB-backed with a 60 s TTL cache — `core.routing_config`
mirrors `core.distiller_config`: the env flags are deployment defaults, these
rows are the operator override layer, and a DB blip keeps the last known
policy rather than resetting it mid-flight.

`enabled` is AND-ed with `PCAI_LLM_ROUTING_ENABLED` — the env flag still owns
the route/mount, the DB row owns whether routing *acts*. The effective state
is what `/admin/routing/config` reports as `effective_enabled`.

| Method | Path | Body / notes | Response |
|---|---|---|---|
| GET | `/admin/routing/config` | — | `{config, defaults, overridden: [keys present in DB], registered, chat_models, env_enabled, effective_enabled, placeholders, criteria_placeholders, card_coverage, gpu}` |
| GET | `/admin/routing/stats` | — | live routing counters for the panel, read off the SAME Prometheus registry `/metrics` exports, so the panel and the scrape cannot disagree — plus where the decision-model PROMPT came from (an empty `routing_config` row falls back to the built-in template silently, so `prompt.source` is the only place "is it using my prompt?" is answerable). Counters are **PER PROCESS**: a multi-replica deployment shows one pod at a time (`pod` names which), which is why every rate is reported beside the raw counts it came from: `{pod, counters: {decision, switches, cascade_head_picks}, decision_latency_ms: {count, mean, p50, p95}, derived: {decision_calls, served_rate, abstain_rate, switch_rate}, config: {decision_mode, decision_model, min_confidence, switch_margin, inject_gpu_load}, prompt: {source: operator\|default, chars, preview}}` |
| PUT | `/admin/routing/config` | any of `{enabled, decision_model, allowed_models, prompt, model_cards, inject_gpu_load, gpu_load_source, max_prompt_chars, cost_weight}`; a field explicitly `null` CLEARS its row back to the default; an OMITTED field is untouched (the console sends `null` when the operator unticks every model); unknown keys 400. `decision_model` must be `""` or a registered **chat** pool; every `allowed_models` entry must be a registered **chat** pool (an embedding/reranker pool can never be a routing candidate, and an allowlist of them would intersect to empty — which reads as "every chat model", the opposite of the intent); `gpu_load_source` is `offpeak` only; `max_prompt_chars` 200–60000; `prompt` ≤ 20 000 chars. The audit row records the prompt's LENGTH, not its body (the trail is append-only and never pruned) | `{config}` (merged, effective) |
| POST | `/admin/routing/prompt-preview` | `{prompt?, decision_model?, inject_gpu_load?, model_cards?}` — renders with the SAVED config plus these in-memory overrides. **Writes nothing**, no audit row | `{rendered, truncated, chars, gpu, models, used_placeholders, criteria, used_criteria_placeholders, card_coverage}` |

`model_cards` is `{model: {description: str}}` — one card per routable
model, rendered into the decision model's CRITERIA at call time (the option
description it scores against), with per-model live tokens substituted
(`{{gpu_util}}`, `{{low_demand}}`, `{{cost}}`, `{{modalities}}`, `{{model}}`, `{{gpu_line}}`).
This is where a model's ROLE belongs: criteria is the only channel whose text
is bound to an option label, and the candidate set is per-request (profile
ladder, ACL, health, context fit), so a prompt that names models is wrong on
every site whose ladder differs. A model with no card renders as its bare
name; the GET reports `card_coverage` so a router that has lost every
description is visible instead of silently classifying on labels alone.
Descriptions are capped at 4000 chars each (they are inlined into every
decision call), and an entry naming an unregistered chat pool is a 400.

`allowed_models` is the set of models the router may ROUTE TO (empty = every
registered chat model); it is deliberately separate from a key's
`allowed_models` ACL, which remains a hard per-key boundary the router can
never widen.

**`cost_weight` — how much a candidate's price matters** (`none` default |
`low` | `medium` | `high`; anything else is a 400). `none` is the
pre-existing behaviour, byte-identical. One level feeds both engines so they
cannot be told different preferences for one request: the heuristics scale the
complexity score before the tier mapping (1.0 / 0.85 / 0.6 / 0.4), which
re-ranks inside the profile's floor..ceiling window without ever violating the
floor; the decision model receives it as `request.cost_preference` in the state
(omitted at `none`) and the shipped prompt's rule 7 tells it what to do with it.
A per-request `X-PCAI-Cost-Weight` header overrides the fleet default for one
chat call (an unknown value is ignored with one WARNING and the fleet default
applies). It only bites on PRICED candidates: an unpriced model carries no cost
for the router to weigh. The served row's routing reason names the bias
(`prompt_tokens<tier2+cost_high`).

**Prompt templating.** The decision-model prompt is a template, not a
`str.format` string — no `eval`, no attribute access, and an unknown
`{{placeholder}}` is left VERBATIM so a typo is visible in the preview
instead of being silently eaten:

| Placeholder | Renders |
|---|---|
| `{{models}}` | the router's allowed models, comma-joined |
| `{{model_list}}` | one `- <name>` line per model |
| `{{gpu_load}}` | one line per model with its live utilization and demand state — `- Qwen3.8-27B: 42.1% util (low demand, 0.5x)`, or `- <name>: no data` |
| `{{gpu_load_json}}` | the same data as JSON (sorted keys) for a structured prompt |
| `{{decision_model}}` | the configured decision model name |

GPU load comes from the SAME off-peak evaluator the billing discount uses
(`core.offpeak`, the panel documented in §4.5) — one signal, so the prompt
and the price can never disagree about how busy the fleet is. When
`inject_gpu_load` is false the two GPU placeholders render as
`(gpu load injection is off)`; when the evaluator has no data (disabled, or
no per-model PromQL configured) they render the `no data` form rather than
fabricating a number. `max_prompt_chars` truncates the RENDERED prompt, so a
large GPU snapshot cannot blow the decision model's context.

### 4.7 Enrollment codes

| Method | Path | Body / notes | Response |
|---|---|---|---|
| POST | `/admin/enrollments` | `{label, tenant_id, profile_id?, max_uses (required, strictly positive — 0 is refused), expires_days?, budget_tokens?, budget_usd?, budget_period? (day\|week\|month, default month), overflow_enabled? (default true), with_team_leader? (default false), model_acl_mode? (profile\|all\|explicit, default profile), allowed_models? (required non-empty when model_acl_mode=explicit; every name must be a registered model)}` — the budget fields are the TEAM ENVELOPE (§4.11); `budget_period` is validated against the code-owned vocabulary (400). `with_team_leader` also mints the team leader key in the same call, minted AFTER the insert commits (a failure can only leave an enrollment without a leader key, never a leader key without an enrollment) | 201 — includes `"code": "enroll-..."` **shown once**, plus `team_leader_key`/`team_leader_key_prefix` **shown once** when requested |
| GET | `/admin/enrollments` | — | all codes with usage state (tenant/profile names, uses, expiry, revocation; hashes never leave the DB). ADDITIVE team columns: `budget_tokens, budget_usd, budget_period, overflow_enabled, model_acl_mode, allowed_models, team_leader_key_prefix, team_leader_key_created_at, team_leader_key_revoked_at, team_leader_key_last_used_at, key_count, spend_tokens, allocated_tokens` — `last_used_at` is stamped (best-effort, throttled to ~1/hour) on every successful leader-console auth, so the admin can see whether the credential is actually in use; the console renders a stale/never-used/rotate-age nudge from it (spend/allocated use the gate's own helpers; a lookup fault degrades that row to 0 rather than 500ing the listing) |
| PATCH | `/admin/enrollments/{enrollment_id}` | `{budget_tokens?, budget_usd?, budget_period?, overflow_enabled?, max_uses?, expires_days?, model_acl_mode?, allowed_models?}` — omitted fields untouched; `model_acl_mode=explicit` needs `allowed_models` in the same call (400 otherwise), and moving the mode away from `explicit` clears the stored list so a later flip cannot silently re-activate it; audited as `enroll.envelope.patch`; the gate's enrollment cache is invalidated on write | the updated row |
| POST | `/admin/enrollments/{enrollment_id}/revoke` | — | `{"revoked": true}` (idempotent) |
| POST | `/admin/enrollments/{enrollment_id}/team-leader/rotate` | — | 201 `{team_leader_key, team_leader_key_prefix}` — mints a NEW leader key (also the way to create the first one), invalidating the old hash. **Plaintext shown once** |
| POST | `/admin/enrollments/{enrollment_id}/team-leader/revoke` | — | `{"revoked": true}` (idempotent; the hash + prefix stay as the audit trail of the credential that existed) |
| GET | `/admin/topup-requests` | `?status=pending\|approved\|denied`, `?limit` (≤200, default 100) | every ask, newest first, with `enrollment_label` + `tenant_name`: `[{id, enrollment_id, requested_tokens, requested_usd, note, status, created_at, resolved_at, resolved_by, enrollment_label, tenant_name}]` |
| POST | `/admin/topup-requests/{id}/approve` | `{tokens?: int>0, usd?: float>0}` — OPTIONAL override (omitted = approve as requested). Raises the enrollment cap **additively in SQL** (`COALESCE(cap,0) + applied`), so concurrent approvals serialize on the row lock and both add; a NULL cap + an approved amount **establishes** the cap. One transaction for resolve + cap; the conditional `UPDATE … WHERE status='pending'` makes a double-click a 409 without ever double-adding. `teams.invalidate()` after commit; audited as `enroll.topup.approve` | `{…resolved row…, applied: {tokens, usd}, enrollment_caps: {budget_tokens, budget_usd, budget_period}}` — `requested_*` stay what was ASKED, `applied` is what was GRANTED |
| POST | `/admin/topup-requests/{id}/deny` | `{note?: str≤500}` — caps are never touched; the note rides the audit details (`deny_note`), since the queue table deliberately has no deny-note column | `{…resolved row, status: "denied"}` |

**Model ACL on minted keys (2026-11-23).** Every key a code mints gets
`api_keys.allowed_models` stamped at redeem time, and *which* set it gets is
per-enrollment: `profile` (the default, and the only behaviour before this)
stamps the profile's `model_order` ∩ registered models — a **snapshot**, so a
model deployed later does not reach keys that already exist; `all` stamps
nothing, which the request path reads as "every registered model" (the repo's
empty-ACL convention), so roster changes apply with no re-stamp; `explicit`
stamps the enrollment's own `allowed_models` list. An `explicit` list whose
models have ALL been decommissioned by redeem time does **not** degrade to
allow-all: it falls back to the profile's signed-off order and logs. Changing the
mode affects only keys minted AFTER the change — an already-issued key keeps the
ACL it was stamped with, so re-stamping it is `PATCH /admin/keys/{key_id}`.

### 4.8 Ops

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/help` | Admin-gated discovery index (endpoint map; the kubectl recipe was deliberately removed — an authenticated admin already holds the key) |
| GET | `/admin/readiness` | **Deployment posture for the console's `[?]` help panels** — the boot-time env flags no other admin GET exposes: `sso.{trust_proxy_identity, trust_forwarded_groups, sso_key_create_enabled, token_shadow_tenant_id_set, token_shadow_tenant_id_valid}`, `memory.{distiller_enabled, memory_server, probe_tool, write_tool, enroll_memory_default}`, `offpeak.{enabled, mcp_server, tool, per_model_queries, enter_pct, exit_pct, fraction}`. Values are the SAME `settings` attributes the enforcement paths read, so a help panel cannot drift from the gate. Booleans and tool names only — never a credential, never a URL — and no DB read (it answers while Postgres is down, which is when someone is reading these panels). A **posture** read, not a health check: `enabled:false` is a legitimate state |
| GET | `/health` | Liveness — process up; returns `{"status":"ok","version":...}` |
| GET | `/ready` | Readiness — a real Postgres round-trip; 503 takes the pod out of the Service |
| GET | `/metrics` | Prometheus exposition (when `metrics.enabled=true`) |
| GET | `/oauth2/sign_out` | **SSO sign-out** (public; `?rd=` = return path, relative only). Always a 302, never a 404: with `PCAI_LLM_SSO_SIGN_OUT_URL` set it redirects to the platform oauth2-proxy's sign-out (`rd` appended), which clears the domain-wide session cookie; unset it redirects to `/?signout=local` and the console says the platform session is still active. WHY the gateway owns the path: the SSO cookie is `HttpOnly` and domain-wide, so page JS cannot clear it, and the path used to fall through the VirtualService catch-all to a JSON 404 with the cookie alive. `ezua.virtualService.ssoProxy` (chart, off by default) supersedes this handler by routing `/oauth2/` on this host straight to the proxy — same-origin, no configuration. |
| GET | `/`, `/ui` | Chat UI (key holders); `GET /admin` console (admin key via sessionStorage, Bearer on every fetch — never a cookie); `GET /team_leader` the enrollment-scoped team console (§4.11 — same sessionStorage discipline, distinct key). Both consoles carry a `← Chat` link back to `/` |

### 4.9 Guardrails (content policy)

Named guardrails attached per virtual model name. Engines: `blocklist`
(`{"keywords": [...], "action": "block"|"mask"}`), `regex_pii`
(`{"entities": subset of EMAIL/PHONE/CREDIT_CARD}` — cards require a
Luhn-valid digit run), `length` (`{"max_chars": N}`; defaults 100k in /
200k out), `webhook` (`{"url", "api_key_env"?, "timeout_s"?}` — verdict
`{"verdict": "block"|"mask"|"pass"}`; FAIL-OPEN on transport/HTTP errors,
visible in the verdict event). Webhook URLs pass the same SSRF gate
(`_check_url`) as model endpoints and MCP servers. All routes admin-gated.

Any pre_call guardrail may carry a non-empty `reply_text` (validated as a
string on every engine): a block by that guardrail is then a SOFT block —
the request still settles as a `guardrail_blocked` ledger row with the
verdict event, but the client receives a normal 200 chat completion whose
assistant message is the `reply_text` notice (stream requests get a
single-shot SSE answer), zero usage, plus an `X-PCAI-Guardrail-Blocked:
<guardrail name>` response header for clients that want to detect the
block and purge the offending turn from their conversation history. The
gateway is stateless — the purge itself is the client's job; absent the
header handling, the notice re-fires every turn (the blocked text keeps
riding in `messages`). Without `reply_text` the block is the documented
hard 400.

| Method | Path | Body / notes | Response |
|---|---|---|---|
| GET | `/admin/guardrails` | — | list (name-ordered) with attached `models` |
| POST | `/admin/guardrails` | `{name, mode, engine, config}` | 201; per-rule 400s; duplicate name 409 |
| GET | `/admin/guardrails/models` | — | `{"models": [...]}` registered model names (attachment picker) |
| PUT | `/admin/guardrails/{id}/models` | `{"model_names": [...]}` (replace-all; empty = detach all) | updated attachment list; unknown names 400 with zero writes |
| PATCH | `/admin/guardrails/{id}` | `{mode?, engine?, config?, enabled?}` | updated row (mode/engine/config validated as a triple) |
| DELETE | `/admin/guardrails/{id}` | — | 204 (attachments cascade) |

### 4.10 Admin audit trail + effective prompts

Append-only control-plane trail (the write side instruments every mutating
admin + enroll route; behavior in FEATURES.md § Admin mutation audit trail)
and the effective-prompt review surface (FEATURES.md § Agent traces →
Effective-prompt capture).

| Method | Path | Body / notes | Response |
|---|---|---|---|
| GET | `/admin/audit/chain` | — | verify BOTH hash-chained trails (`admin_audit` + `mcp_call_audit`) by re-deriving every `row_hash` from `(prev_hash, row fields)`: `ok=false` + `kind="break"` is an edited row (**tamper**); `kind="fork-or-legacy"` is a row that is internally consistent but does not follow its predecessor (a concurrent-writer fork, or a row written before chaining existed); `first_bad_id` names the first offender so an auditor can page straight to it with `GET /admin/audit`. `anchored=false` + `anchor_status="anchor-mismatch"` is the full-recompute tamper the hash walk ALONE cannot see (every hash re-derived consistently — the HMAC tail anchor is what catches it); the top-level `anchored`/`anchor_status` are the WORST of the two trails, per-trail detail stays in each block. READ-ONLY but **not cheap**: a full pass over both never-pruned trails on the pool the data plane shares — call it once per incident, never poll it: `{ok, anchored, anchor_status, admin_audit, mcp_call_audit}` |
| GET | `/admin/audit` | filters AND-ed: `since`/`until` (ISO), `actor_key_id`, `action` (exact, e.g. `key.create`), `resource_type`; `limit` (default 100, cap 500), `offset`; `format=json\|csv` (csv = text/csv attachment, same projection) | newest-first rows `{id, ts, actor_key_id, actor_subject, actor_source, action, resource_type, resource_id, details, request_id, source_ip}` — details are secret-redacted at write time; rows immutable, never pruned |
| GET | `/admin/effective-prompts` | filters: `key_id` (primary), `thread_id` (one conversation's per-call prompts in order), `limit` (default 50, cap 200) | newest-first captured effective prompts (post reasoning-strip, post canonical reconciliation, post trim) — the rows themselves are the bounded artifact; capture-off/faulted → `{"rows": []}` with 200 |

### 4.11 Team leader plane (`/team_leader`) — enrollment-scoped mini admin

An **enrollment code is a team invite**. Each enrollment may carry a **team
leader key**: a control-plane credential (hash-only, the analog of an admin key
for one enrollment) whose holder gets `/team_leader` — a console scoped to
exactly that team. It is a SEPARATE credential space from both the admin keys
(K8s Secret, never DB rows) and the data-plane `hllm-` keys: a leader key
authorizes nothing on `/admin` and nothing on `/v1`.

`GET /team_leader` serves the console page; every route below requires
`Authorization: Bearer <team leader key>` (or `X-API-Key: <team leader key>` —
the same two envelopes the data plane accepts) and answers **401** for a
missing, unknown, revoked or expired credential (one message — no oracle). A
**revoked or expired enrollment closes its console too**: the leader key stops
resolving, so a closed team cannot keep managing its keys.

Scope is the enrollment. Every id-taking route resolves its row with
`WHERE id = $1 AND enrollment_id = $2`, so a key from another team is
**indistinguishable from a missing one (404)** — never a 403 that would leak
existence.

| Method | Path | Body / notes | Response |
|---|---|---|---|
| GET | `/team_leader/help` | — | JSON discovery index — the `/admin/help` shape scoped to this team (`include_in_schema=False`): `{service, scope, auth, endpoints: [...]}` |
| GET | `/team_leader/overview` | — | `{enrollment: {id, label, tenant_name, profile_name}, budget: {period, tokens\|null, usd\|null, overflow_enabled}, spend: {tokens, usd}, allocated: {tokens, usd}, committed: {tokens, usd}, available: {tokens\|null, usd\|null}, unallocated: {tokens\|null, usd\|null}, keys: {total, active}, leader: {key_prefix, created_at}}` — spend/allocated come from the SAME helpers the budget gate uses, so the card cannot disagree with enforcement |
| PATCH | `/team_leader/settings` | `{overflow_enabled: bool}` — the ONE policy knob a team leader owns (`extra="forbid"`: a typo is a loud 422, and there is no cap field to abuse — the enrollment TOTAL stays admin-only). Audited as `team.settings.set`; the gate's enrollment cache is invalidated | `{enrollment_id, overflow_enabled}` |
| GET | `/team_leader/keys` | `?include_revoked=` | the `/admin/keys` row shape + `budget_status`, restricted to `api_keys.enrollment_id = <this enrollment>` |
| POST | `/team_leader/keys` | `{name, subject?, rate_limit_rpm?, rate_limit_tpm?, expires_days?, budget_tokens?, budget_usd?}` — mints a teammate key in ONE transaction: user row in the enrollment's tenant, key stamped with `enrollment_id` + the enrollment profile's presets, optional allocation, optional subject binding (`idp=admin-asserted`, `bound_via=enrollment`). Scopes are FIXED (`proxy,mcp`) and there is no `mcp_admin` — a delegated console can never mint a credential-minting key. The envelope check runs BEFORE the transaction, so a 409 burns nothing | 201 `{id, key, key_prefix, message}` — **plaintext shown once** |
| PATCH | `/team_leader/keys/{key_id}` | any of `{name, rate_limit_rpm, rate_limit_tpm, max_concurrent, expires_at}` (`expires_at: null` clears); scoped UPDATE — a concurrent re-scope can never patch across teams | the updated row |
| DELETE | `/team_leader/keys/{key_id}` | — | `{"revoked": bool}` (idempotent) |
| PUT | `/team_leader/keys/{key_id}/budgets` | `{"budgets": [{model, period, limit_tokens\|limit_usd}]}` — replace-all both kinds in one transaction, PLUS the **envelope check**: same-period allocations across the team (minus this key's own current rows) + the request must fit under the enrollment's cap for that kind. Only rows whose period equals the enrollment's `budget_period` are envelope-bound; an enrollment with no cap of that kind treats allocations as advisory | `{key_id, budgets: [...status]}`; **409** names the cap, the already-allocated amount and the request |
| GET | `/team_leader/keys/{key_id}/usage` | — | `{budgets, recent: [50 ledger rows]}` (the `/admin` shape) |
| GET | `/team_leader/usage` | `key_id, model, status, since, until, limit (≤1000)`, `group_by=key\|model\|tenant\|day\|subject`, `format=json\|csv` (always live — no `level`/cache; the console read cache applies to the summary and trace views, not the ledger explorer) | scoped ledger rows / rollups / CSV — the enrollment scope is the FIRST predicate of every query; a `key_id` naming a foreign key is a 404 |
| GET | `/team_leader/usage/summary` | `?since=&until=` or `?level=24h\|7d\|max&refresh=1` — `level` cannot be combined with `since`/`until` (400); a `since`-only request landing on a main preset is cached too; team-leader views cache lazily per enrollment; `refresh=1` computes live and updates the shared entry | scoped totals + `by_model` + `by_key` (30-day default window, 366 max); a `level` response adds top-level `cache: {enabled, level, hit, refreshed, cached_at, age_s, ttl_s}` (shared Postgres cache, 5 min default; FEATURES.md § Console read cache) |
| GET | `/team_leader/traces` | `?key_id=&since=&limit=` (≤200, default 50), or `level=24h\|7d\|max` (+ `refresh=1`) — `level` cannot be combined with `since` (400); custom `since` windows stay live | request-grouped agent timelines, scoped by `api_keys.enrollment_id`; the array shape is kept and a cached `level` request carries the same `X-PCAI-Cache` (`hit\|miss\|refresh\|disabled\|bypass`), `X-PCAI-Cache-Age-S`, `X-PCAI-Cache-TTL-S`, `X-PCAI-Cache-Level`, `X-PCAI-Cache-At` headers as `/admin/traces` (a non-level request reports `bypass`; FEATURES.md § Console read cache) |
| GET | `/team_leader/traces/{request_id}` | — | one request's timeline; **404** when it belongs to another team |
| POST | `/team_leader/topup-requests` | `{tokens?: int>0, usd?: float>0, note?: str≤500}` — asks the admin for a bigger envelope. **One open ask at a time**: a second pending request for the same enrollment is a 409; neither amount is a 400. Audited as `team.topup.request` | 201 `{id, enrollment_id, requested_tokens, requested_usd, note, status:"pending", created_at, resolved_at}` |
| GET | `/team_leader/topup-requests` | — | newest 50 for THIS enrollment: `[{id, requested_tokens, requested_usd, note, status, created_at, resolved_at}]` |
| GET | `/team_leader/presented-models` | — | the **full** `/admin/presented-models` payload (byte-identical — the Advertised tab is not scoped) |

#### Team budget envelope (enforced by the data plane, not the console)

The envelope is a **hard cap on the whole team** and is enforced in
`core.budgets.check_budgets` — the same single gate as every per-key budget, so
"spent" means the same thing in the console and in the gate (same ledger rows,
same `status IN ('ok','error')` predicate, same `billing_fraction` weighting,
same cache-discount expression). Per-key `budgets`/`cost_budgets` rows are a
teammate's **allocation** — a claim on that pool, not a separate budget.

**Grant-time rule — spend consumes the pool too.** A seat allocated *later*
gets less, because the team has already burned part of what it would be
claiming. With `T` the cap for the period, `S` the team's spend in the window,
and `aᵢ`/`sᵢ` each other key's allocation and spend:

```
committedᵢ = max(0, aᵢ - sᵢ)          # what key i can still consume under its own allocation
available  = T - S - Σ committedᵢ      # what a leader may still grant (clamped at 0)
```

A grant (or a replace-all) larger than `available` is refused **409**, naming
all of it: `team month token budget: cap 12000000, spent 9000000, committed to
other keys 3000000, available 0, requested 1000000`. Nothing is written on a
refusal. Worked example — 12 seats × 1M/month, six allocated, 9M already spent
(so every one of the six is past its own allocation and reserves nothing more):
`available = 12M − 9M − 0 = 3M`. Seats 7–9 get their 1M; seat 10 sees 0 and is
refused. Had only 2M been spent, `available = 12M − 2M − 4M = 6M` — which is
simply `T − Σ allocations`.

**Run-time rule — overflow decides whether an allocation is a ceiling.**

* `overflow_enabled = TRUE` (default): a key may **exceed its own allocation**
  while the pool still has headroom (the envelope is what stops the call). The
  unallocated remainder is a shared pool, first-come-first-served.
* `overflow_enabled = FALSE`: a key is **hard-capped at its own allocation**,
  and the envelope still caps the team. A key with NO allocation has no per-key
  cap, so it draws on the pool.
* An enrollment with **no cap** of a kind enforces nothing: its keys behave
  exactly as they did before the tier existed (per-key budgets only).
* The **team leader owns this switch** (`PATCH /team_leader/settings`); the
  enrollment TOTAL is the admin's alone.

The envelope test is **post-paid** (`spent >= limit`) and never charges the
admission estimate: it is a pool several concurrent teammates draw from, and
charging one request's estimate against a team-wide cap would refuse a teammate
for tokens another may never use. A non-finite (NaN/Infinity) envelope refuses
with a named reason rather than enforcing nothing.

**Do not invert `available` to recover `committed`** (`T − S − available`): the
helper clamps at 0, so the inversion reports a wrong commitment exactly when
the pool is over-committed — the state an operator is most likely looking at.

