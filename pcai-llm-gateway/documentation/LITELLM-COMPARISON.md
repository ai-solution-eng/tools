# LiteLLM & Bifrost vs. pcai-llm-gateway — the short version

> **Companion to the deep-dive.** The full analysis — nine sections, a 26-row
> master table, the SSO end-to-end walkthrough and the claim-to-source map —
> lives in `general_documentation/LiteLLM_Comparison/PCAI_LLM_Gateway_vs_LiteLLM_Bifrost_v4.md`
> (external documentation repo, read-only). This page is the five-minute version
> to read next to [`architecture.png`](images/architecture.png) (source:
> [`architecture.dot`](images/architecture.dot)). Gateway claims are grounded in this
> repo with section anchors and `file:line` citations
> (schema.py / values.yaml); the competitor columns summarize the long
> doc's research against LiteLLM's and Bifrost's public documentation
> (September 2026) — re-verify there before quoting externally.

## Positioning in one paragraph

LiteLLM and Bifrost are products in the *model routing* market: they make many
LLM providers safely usable behind one OpenAI-compatible endpoint. The PCAI LLM
Gateway is the **governance substrate for an agentic fleet on a private PCAI
cluster** — the component that makes it safe to run cluster-mutating MCP servers
(applygate), cluster reads (k8s-ops), web search (searxng) and model pools
behind one endpoint, because authority is enumerated per tool, every call is
attributed to a key or subject, and every call is an immutable ledger row
([README.md § What it is](../README.md#what-it-is), long doc §1). Concretely, on top of being an
LLM proxy it is: a **budget engine** (day/week/month token + USD budgets derived
as SUMs over an append-only `usage_ledger` — no "remaining" column, no
read-modify-write race; [README.md § What it is](../README.md#what-it-is), [FEATURES.md § Budget semantics](FEATURES.md#budget-semantics)),
a **federated MCP plane** with per-(key, server, tool) default-DENY ACLs
([README.md § The problem it solves](../README.md#the-problem-it-solves), [FEATURES.md § MCP federation](FEATURES.md#mcp-federation)), a
**server-side tool relay** that runs the model↔MCP agentic loop in-cluster
([README.md § Capabilities, by theme](../README.md#capabilities-by-theme), [FEATURES.md § Tool-use relay](FEATURES.md#tool-use-relay-server-side-agentic-loop)), an
**SSO self-service front door** where a signed-in human mints their own governed
key ([README.md § Capabilities, by theme](../README.md#capabilities-by-theme), [FEATURES.md § SSO self-mint](FEATURES.md#sso-self-mint-browser-identity--key)), and
a **session-memory distiller** that turns conversations into structured project
memories in the calling key's RAG dataset
([FEATURES.md § Session memory distiller](FEATURES.md#session-memory-distiller),
[pipeline diagram](images/memory-progression.svg)).
The architecture diagram draws exactly this: one entry point, routing and
fallback deciding *which* model serves, the relay corridor reaching the MCP
fleet, and the demand evaluator feeding both the head pick and the price.

## At a glance — the rows that matter for the architecture diagram

Legend: **Gateway** = pcai-llm-gateway (this repo) · competitor claims per the
long doc (§2 master table, §6, §8). ✔ ships · ◐ partial/config-dependent ·
💰 enterprise-licensed · ✘ absent.

| # | Capability | pcai-llm-gateway | LiteLLM | Bifrost |
|---|------------|------------------|---------|---------|
| 1 | **Ledger-derived budgets** | Spend is `SUM(...)` over `usage_ledger` per (key, model, period), in tokens AND USD; no mutable counter to corrupt; USD checked post-paid (overshoot bounded by one response); fraction-weighted during off-peak while the ledger keeps true usage — [FEATURES.md § Budget semantics](FEATURES.md#budget-semantics), [schema.py:290](../src/pcai_llm/db/schema.py) (budgets), [schema.py:333](../src/pcai_llm/db/schema.py) (usage_ledger) | Mutable spend counters on key/team/user, reconciled from logs; documented fail-open with no DB (long doc §2 row 1) | Counter + reconciliation model; immutable audit trail is paid-tier (long doc §2 row 1) |
| 2 | **Per-tool MCP ACLs, default-deny** | ACL row = (key, server, tool); a server that gains one tool grants nothing new; a zero-grant key discovers nothing — zero upstream fetches — [FEATURES.md § MCP federation](FEATURES.md#mcp-federation), [schema.py:636](../src/pcai_llm/db/schema.py) (mcp_tool_acls) | Server-scoped access control with tool-level options; authority widens silently when a server ships a new tool (long doc §2 row 2, §4 D1) | Per-virtual-key tool allow-lists (long doc §2 row 2) |
| 3 | **In-cluster tool relay** | `X-PCAI-Execute-Tools: 1` (or the key's `relay_default`, or `tools:[{"type":"mcp"}]`) runs the model↔MCP loop in-cluster — the client sees only the request and the final answer; guards: 16 model rounds per turn, wall-clock clamp under the ingress timeout, loop detection; every model call AND tool call settles the ledger; `require_approval:"always"` hands calls back untouched — [FEATURES.md § Tool-use relay (server-side agentic loop)](FEATURES.md#tool-use-relay-server-side-agentic-loop) | Client-side tool loops: every tool call surfaces to the harness, which calls the MCP and re-sends the transcript (long doc §2 row 16) | Gateway-side agent mode, not fabric-resident (long doc §2 row 16) |
| 4 | **Complexity routing (`routing` / `routing__X`)** | Profile-opted pseudo-models: a deterministic score (chars/4 + tool JSON//64 + …) walks the profile's own ladder cheap-first; can only DOWNGRADE on positive evidence, never on error; `off\|shadow\|active` rollout stamps `X-PCAI-Route` and ledger columns — [FEATURES.md § Routing](FEATURES.md#routing) | Router strategies / cost-based routing configured per deployment; no budget-coupled ladder (long doc §2 rows 10-11) | Routing/fallback layer (long doc §2 row 10) |
| 5 | **Per-model fallback chains** | Admin-curated chains (+ the `auto` ordering tail) walked when the primary cannot serve; EVERY hop re-gated at walk time: registered + key-allowed + healthy pool + fresh budget headroom — failover can never become a budget bypass; settles under the actual model — [FEATURES.md § Router extras](FEATURES.md#router-extras), [schema.py:1380](../src/pcai_llm/db/schema.py) (model_fallbacks) | Router fallbacks + retries; no spend re-gating documented (long doc §2 row 10) | Routing/fallback layer (long doc §2 row 10) |
| 6 | **Off-peak demand billing** | PromQL evaluator (DCGM GPU util via the registered Prometheus MCP, 30 s loop, 20/35 hysteresis) switches a discount fraction consumed by the budget gates only; per-profile override + per-model evaluators; any evaluator failure bills full price — [FEATURES.md § Off-peak billing](FEATURES.md#off-peak-billing), [values.yaml:599-622](../helm/values.yaml) (`offpeak` block) | ✘ no equivalent documented (long doc §2 row 1 note) | ✘ (long doc §2 row 1 note) |
| 7 | **Session memory distiller** | `POST /v1/distill` (+ the per-conversation route): one gateway-owned prompt + map-reduce call writes the calling key's RAG memory dataset; attachment-gated (an unattached key gets an inert 200 — nothing runs, nothing spends); off-peak sweep re-distills on continuation; every distill call settles one ledger row — [FEATURES.md § Session memory distiller](FEATURES.md#session-memory-distiller), [API.md § 2.6 `/v1/distill`](API.md) | ✘ not in docs — memory is harness-side plugin work, each harness carrying its own credentials (long doc §2 row 26, §4 D9) | ✘ not documented (long doc §2 row 26) |
| 8 | **SSO self-service** | `GET /v1/identity` whoami probe + `POST /v1/keys/for-me`: one key per browser identity, fixed scopes/limits, transactional rotate, spend lineage survives rotation (`spend_ancestors`); grants stay admin-controlled — [FEATURES.md § SSO self-mint](FEATURES.md#sso-self-mint-browser-identity--key), [schema.py:103](../src/pcai_llm/db/schema.py) (api_keys), [schema.py:154](../src/pcai_llm/db/schema.py) (subjects), [schema.py:209](../src/pcai_llm/db/schema.py) (spend_ancestors) | SSO-driven key generation is 💰 enterprise; invitation flows are admin-run (long doc §2 row 8, §3.2) | IdP integration 💰 enterprise; no self-service mint (long doc §2 row 8) |
| 9 | **Deployment surface** | One stateless container + external Postgres (embedded single-node PG 16 for units without a site DB); values-only Helm; credentials by-reference; exposure via the PCAI Istio gateway; the gateway itself holds no Kubernetes API access — [README.md § How it fits in PCAI](../README.md#how-it-fits-in-pcai), [values.yaml:60-95](../helm/values.yaml) (Secrets by-reference + `database`/`embedded` PG 16) | Postgres + Redis recommended for production; some governance/UI behind enterprise (long doc §2 row 19) | Redis for clustering/HA; clustering/RBAC/IdP/audit 💰 enterprise (long doc §2 row 19) |
| 10 | **Provider breadth** | Registered local endpoint pools (vLLM/SGLang, priority/weight, circuit breaker) — deliberately no cloud API translation — [FEATURES.md § Routing](FEATURES.md#routing) (pools / priority / weight / breaker) | **✔ wins: 100+ providers** — the category leader (long doc §2 row 20, §6) | 20+ native providers (long doc §2 row 20) |
| 11 | **Ecosystem & community** | Single-team internal product; HPE-internal support; the self-audit loop (`Audits/` → per-fix regression tests; the original v1.5.1 pair is archived under `history/audits-2026-09/`) is the differentiator | **✔ wins: large community, hosted UI, plugins, mature gateway knobs** (long doc §2 row 21, §6) | Go performance (~11 µs added at 5k rps), WASM plugins, community (long doc §2 rows 21, 24) |
| 12 | **Design center** | In-cluster MCP + agentic relay; fleet identity + metering plane (long doc §8) | Provider breadth, cloud spend (long doc §8) | Raw throughput, router knobs (long doc §8) |

## Reading the diagram with this table

The current [`architecture.dot`](images/architecture.dot) (rendered as
[`architecture.png`](images/architecture.png)) shows one request path from the harness
through the gateway, with the ways a model gets picked — the routing plane (blue),
the fallback cascade (green), and the demand-aware head (orange) — each maps to the
rows above:

- **Blue — routing (row 4).** The gateway asks **d3-turbo** (vLLM-SR System One,
  `decision_mode: shadow | active`), which picks exactly ONE model: DeepSeek
  V4.1 for hard code / builder work, Inkling-2-Small for review / accuracy, and
  Qwen3.8-27B for lighter, cheaper work. It sees a SUMMARY of the request —
  estimated tokens, message/tool counts, per-candidate cost and live GPU load —
  never the message content, and a confidence under 0.60 leaves the heuristics
  standing rather than downgrading on a guess
  ([FEATURES.md § Routing](FEATURES.md#routing)). The blue plane also holds the
  deterministic complexity router (`routing` / `routing__X`) and load-balanced
  **model groups**; every blue path into the gate means "one model chosen"
  ([FEATURES.md § Model groups](FEATURES.md#model-groups)).
- **Green — fallback (row 5).** With no routing decision the gateway walks the
  cascade **DeepSeek V4.1 → Inkling-2-Small → Qwen3.8-27B** (the green arrows in
  the model panel), promoting on budget exhaustion or a dead / 5xx primary.
  Every hop is re-gated at walk time — registered, inside the key's
  `allowed_models`, a healthy chat pool, fresh budget headroom — so failover can
  never become a budget bypass, and each attempt settles under the model that
  actually served ([FEATURES.md § Routing](FEATURES.md#routing)).
- **Orange — the demand-aware path (row 6, opt-in).** The load-aware head picks
  the cascade's ENTRY point once per conversation from the per-model off-peak
  state and stays sticky for the thread; the *same* evaluator that picks the
  head also switches the off-peak discount the billing fraction applies, so the
  head pick and the price cannot disagree (the decision prompt's live GPU-load
  injection reads the same evaluator)
  ([FEATURES.md § Routing](FEATURES.md#routing), [FEATURES.md § Off-peak billing](FEATURES.md#off-peak-billing)).
- **The MCP fleet panel (bottom) — rows 2-3.** Broken out by task group —
  **data** (memory, knowledge, SQL), **viz** (charting), **research** (searxng
  web search + page fetch), **cluster ops** (read-only + gated deploy), and
  **workbench** (scratch write + execution env) — client tool calls reach every
  server only through the gateway's in-cluster relay (③ tool call, ④ result back
  to the model), gated per tool by the key's default-DENY ACLs
  ([FEATURES.md § MCP federation](FEATURES.md#mcp-federation)). The memory
  pipeline's own `add_memory` write reaches mm-rag in-cluster as well (the teal
  branch into the data group), because it is not a client tool call.

## Where LiteLLM / Bifrost are genuinely better

Stated honestly, unchanged in substance from the long doc (§6):

- **Provider breadth.** LiteLLM's 100+ provider translation layer and Bifrost's
  20+ native providers dwarf the gateway's endpoint-pool model. For a team whose
  center of gravity is cloud model access with frequent provider churn, they
  are the right tools (long doc §6; the gateway's posture:
  [FEATURES.md § Endpoint health](FEATURES.md#endpoint-health)).
- **Raw latency.** Bifrost documents ~11 µs added overhead at 5 000 rps. The
  gateway publishes its own number: ~100 µs of framework stack per request
  (p99 ≈ 127 µs) and ≈ 1.3 ms p50 through a real loopback gateway hop — roughly
  two orders of magnitude behind Bifrost's proxy cost, and irrelevant next to
  hundreds-of-ms GPU TTFT. The bench harness ships in-tree
  ([scripts/bench_overhead.py](../scripts/bench_overhead.py); long doc §2 row 24, §6).
- **Ecosystem and staffing.** Large communities, plugin ecosystems, hosted UIs,
  commercial support. The gateway is a single-team internal product with
  HPE-internal support (long doc §6).
- **Mature gateway knobs & enterprise bundles.** LiteLLM's callbacks, caching
  integrations and observability sinks; Bifrost's clustering/HA and audit
  exports — real, mature capabilities (some behind a license) that the gateway
  does not attempt to match feature-for-feature (long doc §6).

## When to choose which

Condensed from the long doc (§7):

**Choose LiteLLM or Bifrost when** the workload is many *cloud* providers and
the pain is API translation; the deployment is public cloud or a non-tenant
cluster, and budgets are a cost-*reporting* concern rather than a hard
multi-tenant boundary; you need raw proxy throughput (Bifrost) or ecosystem
breadth (LiteLLM) more than per-tool governance; or you already pay for the
enterprise tier carrying the identity/SSO features you need — and your SSO
story can stop at login.

**Choose the PCAI LLM Gateway when** the deployment is an air-gapped,
Kubernetes-hosted PCAI cluster serving local models (vLLM/SGLang) to multiple
tenants; SSO should be the front door, not just the login page (humans help
themselves to a governed key, headless tokens still get ledger anchors);
session memories should be written by the fabric once instead of every harness
carrying its own plugin, prompt copy and RAG credentials; MCP tool authority
must be least-privilege *per tool* and survive upstream server upgrades (fleet
servers include cluster-mutating surfaces, where a server-level allowlist is
not an acceptable primitive); spend must be *enforced* as a query over
immutable facts — including aborted streams, mid-loop iterations and across key
rotation; and the audit story matters — findings, fixes and open items in
writing, with the regression tests that pin them.

**One sentence:** LiteLLM and Bifrost are gateways that make many providers
safely usable; the PCAI LLM Gateway is the governance plane that makes a
private model+tool fleet safely *shareable* (long doc §7).

## Sources

- Long external deep-dive (read-only):
  `general_documentation/LiteLLM_Comparison/PCAI_LLM_Gateway_vs_LiteLLM_Bifrost_v4.md`
  — 9 sections, 26-row master table, SSO walkthrough (§3), differentiators
  LiteLLM cannot replicate (§4), the self-audit (§5), the honest
  genuinely-better list (§6), when-to-choose (§7), positioning summary (§8),
  claim-to-source map (§9).
- This repo: [README.md](../README.md) · [FEATURES.md](FEATURES.md) (budget
  semantics, relay, off-peak billing, MCP federation, routing, session memory
  distiller, router extras, ledger schema) · [API.md](API.md) ·
  [MEMORY.md](MEMORY.md) · [DEPLOYMENT.md](DEPLOYMENT.md) · [Audits/](Audits/) (the
  self-audit trail row 11 above references; the v1.5.1 pair is archived under
  [history/audits-2026-09/](history/audits-2026-09/)).
- Diagrams: [architecture](images/architecture.svg) · [memory progression](images/memory-progression.svg) · [tenancy](images/tenancy.svg) — each with its `.dot` source beside it; re-render BOTH formats from the repo root:
  `dot -Tpng -Gdpi=150 documentation/images/<name>.dot -o documentation/images/<name>.png` and
  `dot -Tsvg documentation/images/<name>.dot -o documentation/images/<name>.svg`.
- Version note: the long doc documents gateway v2.3.1; this repo is at 4.11.1
  (`helm/Chart.yaml`, `pyproject.toml`). The structural rows above (ledger budgets, per-tool
  ACLs, relay, SSO self-mint, distiller) are design properties, not release
  snapshots; competitor claims were verified against September 2026 public
  documentation as recorded in the long doc — re-verify there before quoting
  externally.
