---
name: agent-teams
description: 'Use when spawning, routing, steering, or collecting subagents, when an agent goes invisible or a job id fails. Covers the 0.2.3-alpha.4 surface (subagent, subagent_fork, list_agents, send_message, wait_agent, interrupt_agent), route pinning, message-first collection. NOT for model choice (cross-validate), zone partitioning (audit-wave), or uncommitted-work safety (guard-uncommitted-work).'
---

# agent-teams — spawn, route, collect (0.2.3-alpha.4; verified live 2026-12-17)

## What changed (0.2.2-rc.2 rework; rc.3 carried it; 0.2.3-alpha.4 is the running host)

The AgentTeams rework removed the team-specific spawn path: **teammates are subagents now.** Calls written against the rc.1 surface fail outright.

| Dead (rc.1 surface) | Live replacement |
|---|---|
| `spawn_teammate({name, description, prompt})` | `subagent({description, prompt, name?, ...})` |
| "`subagent`/`subagent_fork` are disabled by the Team bundle" | they ARE the spawn path |
| "`team_task_*` are hidden" | live while the root Session's Team mode is on; this deployment defaults it on (below) |
| `send_message({target})` / `interrupt_agent({target})` | `{agent, message}` / `{agent}` |

Probe before relying on a shape: `await tools.__schema("subagent")` (object — stringify it). `list_subagent_models` returns a STRING — stringify, never iterate. Probed 2026-11-16/18: `tools.spawn_teammate` is gone; the team `maxMembers` cap is gone, the subagent pool is not.

## The surface

| Tool | Args | Notes |
|---|---|---|
| `subagent` | `{description, prompt, name?, provider?, model?, reasoning_effort?}` | fresh context; no `cwd` — the model tools never pass one |
| `subagent_fork` | `{description, prompt, name?}` | inherits completed turns only; no route args at all |
| `list_agents` | `{}` | `{running, limit, agents}`; rows carry `name`/`status`; `running` includes starting/stopping children; tree-wide capacity, limit 12 here (live 2026-12-17: 6 running); descendant names are slash-separated paths (`reviewer/checker`), direct children the bare name |
| `send_message` | `{agent, message}` | address = `name` from `list_agents`; a working agent receives at its next step, an idle one starts a turn |
| `wait_agent` | `{timeout_ms}` | 10 000–3 600 000; resolves immediately when input is pending; `timedOut:false` ⇒ a message/completion notice is waiting — read it, do not spin |
| `interrupt_agent` | `{agent}` | your own subtree only (child or deeper descendant); external executions stop permanently, local ones remain continuable; returns before it stops |

## Enabling the shared board

Team tools and the Team policy ship in the binary, but every step filters them out while the **root** Session's Team mode is off. `dsh-base` mounts `agent-team` + `tool-agent-team`; the profile only sets the default.
- **One session:** root conversation → model/reasoning menu → **Enable agent teamwork** (UI label in this build; upgrade guides still say "Use Agent Teams"). Saved as `team/mode`.
- **Every new root:** this deployment sets `agent-team.defaultEnabled: true` (2026-11-18); existing/resumed Sessions keep their saved selection, forks inherit the root's.
- **Verify:** `await tools.__schema("team_task_create")` resolves. This 2026-12-17 review wave ran seven shared tasks through compare-and-set — the board is live when Team mode is on.

## Limits in this deployment

- **Delegation depth 2** (`subagent.maxDepth`): lead 0 → child 1 → grandchild 2; a great-grandchild fails with "subagent depth N exceeds maxDepth 2". **12 active children** (`subagent.maxActiveSubagents`).
- **Program budget** (`run_code`): 120 s default, 600 s maximum — pass `timeoutMs`; a `wait_agent` timeout longer than the program budget never returns, so chunk at ~90 s and re-list between chunks.
- **Board:** `maxTasks` 256 non-deleted tasks; ids `task-<n>`; updates are compare-and-set on the `revision` read with `team_task_get`/`list` (stale ⇒ rejected); `write_scopes` are advisory prefixes — in-progress overlaps add warnings, never block.

## Route choice

| Need | Use |
|---|---|
| A result you must steer, re-prompt, or stop | `subagent` with a stable `name` — the default |
| A follow-up that builds on this conversation | `subagent_fork` |
| A bounded non-LLM command | a background `bash` job, not an agent |

## Pinning the child's route

- `provider` and `model` go **together**; omit both to inherit the Lead's route. `reasoning_effort` requires both. Enumerate first: `list_subagent_models({})`, then `({provider})`, then `({provider, model})` for advertised efforts — ids rot.
- The child route here is `pcai-model-endpoint-subagent`, all four models tagged `[no-distill]`: `Deepseek-V4.1-Flash-1017`, `Inkling-2-Small`, `Qwen4-35B-A3B` (replaced `Qwen3.8-27B` on 2026-12-10 — memories 82438505, 363ae6b6), and `routing` (a gateway cascade alias — never a reviewer cell). All four advertise `off|minimal|medium|high|max` (default `max`), verified live 2026-12-17.
- `pcai-model-endpoint-flow` is the Lead route and is **not** an allowed subagent pin: `subagent-model-selection-settings.allowedModels` (enabled, four `provider/model` rows) refuses it, and `list_subagent_models({provider: 'pcai-model-endpoint-flow'})` raises `LLM provider "pcai-model-endpoint-flow" is not allowed by the current subagent model selection setting` (verified live 2026-12-17). `Qwen3.8-27B` likewise fails closed.
- `[no-distill]` works because children send `X-PCAI-Conversation: raw`: child chatter never enters the canonical store. Deliberate — N children on one task otherwise write N near-identical summaries (2026-10-22: 19 summaries of one investigation in 100 s). Distillation is gateway-side here; the DSH `session-memory-distiller` plugin is not mounted in the profile.
- **Exec-heavy children want Deepseek; Inkling-2-Small stays a reviewer.** Inkling emits tool calls as plain text at ~0.29% of messages (~50× fleet baseline), 17% of its stops are silently dropped tool calls, 22% of sessions lose ≥1 turn; its SGLang serve is the only tool-calling model in the catalog without `--enable-auto-tool-choice` (memory 30638825). Reviews are fine; structured loops are not.
- **Direction-matched review needs the pin.** Reference incident (2026-10-10): two "different-cell" reviewers both ran the GLM cascade; the DeepSeek one identified itself only by guessing from its teammate name. An unpinned reviewer is the Lead's model under another name. Keep the reviewer at **low** effort — all four cells default to `max`, and overthinking a diff review is pure cost.

## Spawn discipline

1. **Name for the role** — `reviewer-factual-integrity`, not `agent-2`; the name is the address. Record it in `todo_write` (and on the board) at spawn time.
2. **Verify addressability immediately**: `list_agents` must show it. Id returned but not listed → do NOT spawn again.
3. **State the write scope** — plus the git prohibition from `guard-uncommitted-work` whenever the child can write; on the board record it as `write_scopes` on the task.
4. **Tell the child its invocation path** (see PTC below); the child inherits the same relay rules and does not otherwise know them.

## Collection: messages first, chunks only as fallback

Completion notices arrive as messages to the lead. So: do not poll. With nothing else to do, END YOUR TURN and let the message wake you; then spot-check the report, route cross-zone items, retire the agent.

Chunk only when notices do not wake the lead, the user asked you to keep waiting, or the run is unattended and the chunk is a budget heartbeat. If every row is inactive and the reports are on disk, stop waiting: the 2026-12-15 loop failure was ~15–17 identical no-op `run_code` programs, not a wait loop (memory c7e5311c); the gateway's no-op screen now refuses placeholder programs in-loop (below).

```js
const agents = await tools.list_agents({});            // re-list FIRST
const w = await tools.wait_agent({ timeout_ms: 90000 });
// w.timedOut === false -> an input is pending: read it.  true -> re-list.  NEITHER means "spawn one more".
```

**Report convention, set at spawn time** (waves over ~3 agents): each child writes `.scratch/<wave>/<name>.md` and replies with the one-line pointer. Reports are one-shot and context-bounded; files are re-readable and survive compaction. Then **verify the path exists on disk**: the 2026-12-15 audit wave received reports in-conversation with file writes unconfirmed for its relay, proxy, admin and core zones (memory e7149e9d) — presence in the chat is not the deliverable.

**Silent ~20 minutes** with zero completions → one `send_message` asking for a partial report; do not re-send. Corroborated: an `hf-diff` child ran ~20 min with no artifact until nudged (memory 4530360b); a `live-inventory` child made 29+ `mcp_call` attempts and never wrote its file until re-driven (memory d11025f1) — re-drive with the corrected path, don't re-spawn blind.

## When an agent goes invisible

1. **Re-list, never re-spawn first**: `list_agents`, then `job_list`, then one bounded `wait_agent`.
2. If it can write, read `guard-uncommitted-work` before any second spawn — a duplicate writer on one zone is a rollback hazard. On the board, reconcile `team_task_list`: a stale `in_progress` row still shows the zone and its overlap hints.
3. Reconcile against a **visible artifact** (report file, `git status` in its zone). Only when the first instance demonstrably produced nothing AND cannot be stopped, spawn a replacement — and say in its prompt that a prior instance may exist.

Reference incident (2026-10-06): an anonymously spawned reviewer returned `unknown job <uuid>`; the lead re-spawned and the SAME review ran twice (7m19s + 6m16s). Two verdicts on one artifact also invite cherry-picking the convenient one.

## Shared task board (Team mode)

- **Tasks do not wake anyone.** Task changes never end `wait_agent`, add inbox messages, or start idle agents. If an agent needs to act on a board change, `send_message` it — a claimed task alone is inert.
- **Claiming is compare-and-set**: `team_task_update({task_id, expected_revision, action: "claim"})`. Read the revision first (`team_task_get`/`list`); never guess it. Claims only succeed on a `pending` task with completed dependencies; a blocked claim reports `TEAM_TASK_BLOCKED`.
- **Ownership**: any member claims for itself; only the root may `reassign`; stale updates lose to the committed revision. `release` un-claims, `reopen` re-queues; deleting tombstones.
- **Write scopes** are normalized advisory prefixes (relative, no absolute paths or `..`); pending/in-progress tasks with overlaps carry warnings — a review queue, not a lock. Use the board for **who owns what** and dependencies; `todo_write` for your own checklist; messages or files for verdicts.

## Contention

Stagger children that hit the same upstream service. Reference incident (2026-09): six concurrent research agents exhausted searxng-mcp's engines at once; one looped on retries because the error led with "No results found, try rephrasing". Fewer, staggered, plus a prompt fallback ("on engine failure, fall back to a direct URL fetch — do not retry in a loop"). Reuse an inactive member with `send_message` when its carried context is the point.

## Invocation path (PTC)

`run_code` is the only general direct tool; SDK tools are `tools.*`:

```js
const r = await tools.subagent({description: "review the auth diff", prompt: "..."});
```

Two surfaces exist; do not mix the namespaces (verified 2026-12-17 — both are mounted):

- **Relay (top level)**: `<server>__<tool>` (double underscore), e.g. `k8s-ops__list_pods`; call directly. Promote an unpromoted server once with `pcai_tools({action:"describe", server:"<name>"})`. A relay tool missing from your list means "describe its server again", never "wrap it in run_code". If `pcai_tools` is absent, the relay is OFF — say so once.
- **Local MCP client** (harness tools, `run_code` only, two tools): `tools["mcp__pcai-llm-gateway__mcp_catalog"]({})`, then `tools["mcp__pcai-llm-gateway__mcp_call"]({server, tool, arguments})`. Use it when a relay tool is unpromoted or missing and the relay cannot be exercised from inside a program.
- `tools.searxng__search` inside a program is `undefined`; that is the wrong invocation path — answer with the top-level call, never a wrapped call.

Two loop bear traps from Dec-2026 (memories d11025f1, c7e5311c):

1. **A child that only knows the `mcp_call` path** still gets there eventually, but burns many calls — the `live-inventory` child made 29+ `describe_table` attempts via `mcp_call` and never wrote its file until re-driven. Put the direct relay path in the prompt.
2. **A placeholder `run_code`** (body only `inspect("...")`) does nothing. The gateway screens that shape in-loop and refuses it without executing (`_NOOP_RUN_CODE_MAX=2`, third refusal aborts the turn; live on G2 v4.8.1) — and the DSH harness has no no-op guard of its own. Never emit one; make a real call in the same message or say so in text. The advisory loop guard (`repeat-tool-reminder`, dsh base) flags identical repeats at 3/5/8; change the plan, not the wording.

## Playbook memory

Since 2026-12-12 (gateway v4.8.1) the gateway scores every playbook id it injected into your turn at turn completion from the deterministic `agent_eval` verdict — up to 3 ids, deduped per thread. **Never call `mm-rag__record_playbook_outcome` for an injected playbook: it double-counts and is the self-grading the design avoids.** `mm-rag__recall_playbooks(task=..., k=3)` is explicit lookup only.
- Injection is live (2,587 injections/24h measured 2026-12-13; the scoring knobs shipped default-OFF in v4.7.2 for G2 to opt in — memory 15916178). `requireMatch` is ON: no block when nothing lexically matched is normal, not an error.
- Children inherit `[no-distill]`; they never write playbooks and never carry block injections for you.
- Two playbooks for one signature with different steps is a state, not an error — pick deliberately; do not average. An `[unproven]` playbook is a procedure, never evidence a wave or fix is sound — machines dispose.

## Anti-patterns

- Re-spawn after a visibility failure, or trust `list_agents` over the completion notice — re-list first; the first instance is usually alive and the registry goes stale both ways.
- `provider` without `model`; `reasoning_effort` on a model that does not advertise it.
- Collecting five big reports through messages instead of files; letting "not my zone" items pile up until the wave ends.

## Handoff

Which model reviews what: `cross-validate`. The audit arc and zone partitioning: `audit-wave`. Protecting uncommitted work: `guard-uncommitted-work`. Applied a playbook injected into your block? The gateway scores it — do not double-score.
