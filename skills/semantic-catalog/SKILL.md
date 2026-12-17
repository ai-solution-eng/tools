---
name: semantic-catalog
description: Use when asked to create, refresh, or extend the SQLhandler semantic catalog for a set of databases or schemas, or when agents guess at coded columns and table meanings. Covers scoping the databases, a per-database subagent fan-out, evidence-backed table/column docs, validation, and the upload/values handoff. NOT for dbt manifest imports (use import-dbt) or virtual-table SQL alone.
---

# semantic-catalog — build the data dictionary for a set of databases

## What you are producing

One YAML/JSON document that SQLhandler merges into `list_tables`, `describe_table`, `search_tables` and its MCP resources:

```yaml
tables:
  sales/orders:
    description: One row per sales order (header grain); refreshed nightly. Status is the order lifecycle state.
    aliases: [sales orders, order headers, purchases]
    columns:
      status: "Order lifecycle: open=new, ship=shipped, canc=cancelled, hold=credit hold"
      amount: Order total in USD, ex-tax; negative rows are refunds
      customer_id: FK to customers.customer_id
```

- `description` — 1-3 sentences: what one row is (grain first), cadence, gotchas. No filler.
- `aliases` — a YAML list of 3-8 names people actually search for; `describe_table` shows the first 8, `search_tables` uses all.
- `columns` — exact column name -> one line. Only non-obvious/trap columns: coded values, units/currency/timezone, joins, PII/sentinels, derived meaning. Name-restating docs are noise.
- `definition` (optional) — a single read-only SELECT/WITH that makes the entry a VIRTUAL table.
Unknown fields are preserved but never rendered — keep evidence out of the catalog.

**Keys (lookup: `path` → `qualified_name` → bare `name`, exact case, first hit wins).** Emit an identifier that is unique in this deployment:
- flat unique table -> bare name (`orders`);
- schema'd table -> `schema/name` (`sales/orders`);
- federated/multi-source, or when a bare/path name repeats -> the exact `qualified_name` from `whoami` (`<source>_<schema>_<name>`, or `<source>_<name>` for a flat table).
A bare key matches **every** table with that name; only the source-qualified form distinguishes duplicates. Copy keys from the listing — never invent one — and match the existing key style for tables already documented. `run_sql` takes the SQL identifier (`qualified_name`, or a unique bare name), **not** the `schema/name` path. Live check (2026-12-17): `list_tables` prints `orders` / `c` / `employees` / `emcp_signals` while `whoami` reports `sales_orders` / `b_c` / `sales_employees` / `voltagrid_g3520_emcp_signals` — the listing name is a key candidate, the `whoami` `table` is the SQL identifier; never assume they match.

**What is catalogable.** Tables in the lake/federated section of `list_tables` and virtual tables. Attached external databases (`Attached database <alias> ...`; `<alias>.<schema>.<table>`) are queryable and joinable, but as of 4.1.x the catalog never attaches docs to them (no `describe_table`/`list_tables`/`search_tables` merge, `ask_data` never sees them, and the per-table editor rejects them). If the user's databases are attached external DBs, profile them for join/decoding context, tell the user the catalog cannot carry them today, and document only lake/federated tables; do not emit `<alias>.<schema>.<table>` entries expecting them to appear. The catalog is keyed to what SQLhandler lists — if the databases are not reachable through any SQLhandler deployment yet, ask the operator to wire them (backend/`sources:`) or point you at a local SQLhandler instance.

**Inventory comes from the API, not the pod filesystem.** `exec_in_pod` is gated (pod label + approval) and is NOT opted in on this deployment (2026-12-15/17), so the upload-store file and the active ConfigMap are unreadable from an agent shell. Use `GET /api/tables`, `GET /api/semantic-catalog*` and the SQLhandler MCP tools; do not plan a step around reading the catalog off a pod.

## 1. Scope and inventory (lead)

**Inputs:** the SQLhandler endpoint/MCP access, the databases to document, a live-catalog snapshot, and the apply route (write token or a values handoff). One catalog per deployment; split by deployment if the set spans several.

1. Resolve the set into tables. The SQLhandler MCP surface (verified live 2026-12-17): `whoami`, `list_tables`, `describe_table`, `profile_table`, `column_stats`, `sample_rows`, `run_sql`, `search_tables`, `explain_query`, `ask_data`, plus the async `query_*` tools. `GET /api/tables` (HTTP) is the cleanest inventory: `{name, path, qualified_name, schema, format, source}` per listed table. Without HTTP: `list_tables` (bare names + descriptions + attached blocks; its text is capped at `SQLHANDLER_MAX_RESULT_BYTES`, so on a big lake enumerate via `search_tables`/`describe_table` rather than trusting the dump), `whoami` (`datasets[].table` = `qualified_name`, plus visibility/masks), `search_tables` (shows `schema/name` paths). Group tables by the user's databases using `source`/URI (`describe_table` prints the URI); ask if the mapping is unclear.
2. Record per table: catalog key, SQL identifier for `run_sql`, URI/source, docs status, column count, owner subagent.
3. Snapshot the effective catalog: `GET /api/semantic-catalog/content` (`?format=json` if you prefer) -> `.scratch/semantic-catalog/catalog.before.yaml`; record `active_source` from `GET /api/semantic-catalog`. If the response's `tables` is 0, the text is the starter example (`workorder/work_order`), not documentation — treat the baseline as `{}` and never merge or restore it. If `content.tables` < status `active_tables` (or `whoami` shows `visible:false` tables), the snapshot is policy-filtered: never full-upload it; use per-table upsert (which rewrites the full underlying catalog) or ask the operator for the authoring snapshot.
4. Existing entries are the operator's work: preserve them verbatim and extend (gaps, missing columns), never reword unless asked. Treat existing claims as hypotheses — if a join/grain you rely on contradicts the data, report it to the operator as an open question instead of silently copying or rewriting it.
5. Partition: one subagent per database/source, or per 8-15 tables when large; write `plan.md` (table -> key -> SQL name -> owner -> output file). One owner per table and per output file.

## 2. Fan out (subagents)

Use the harness's subagent/teammate tool; if none exists, run the same loop sequentially. One subagent per database or batch, named for it (`cat-docs-<db>`). Each brief is self-contained (the subagent does not see your conversation):
- its exact tables and catalog keys, any existing entries for tables already documented, the SQLhandler tool server name (or namespaced prefix, e.g. `sqlhandler__<tool>`), and the output contract;
- private output files `.scratch/semantic-catalog/<db>.yaml` + `<db>-evidence.md`; only it writes those, and the lead is the only writer of the merged catalog;
- read-only rules: no uploads, no catalog edits, no saved queries, no `git checkout/restore/clean/stash`; timeout-wrap long runs;
- a budget (tables, columns, minutes) and permission to return partials.
Copy the brief from `reference.md`.

Fan out only as wide as you will read; the server's default query gate is 8 concurrent queries, so keep probes bounded and stagger heavy profiling. Collect by completion notice/message; if a subagent looks missing, `list_agents` before re-spawning (a live spawn can be invisible; a re-spawn duplicates work). Retire agents once their fragment is integrated. Team mechanics: `subagent-teams`, `team-collect-loop`, `guard-uncommitted-work`.

## 3. Evidence per table (the profiling pass)

Counts as evidence: `describe_table`, `profile_table`/`column_stats` (bounded samples — if `profiled_rows` < `n_rows`, stats are sampled and `approx_unique` is not exact), `sample_rows` (shape only; never copy values), bounded `run_sql` (default 1,000 rows), and an operator statement recorded as operator-confirmed. Column names, type names, industry priors, how a 20-row sample looks, and code guesses are NOT evidence. Under policy, `whoami` shows row filters/masks: counts are filtered, masked columns must not be documented.

1. `describe_table(table)` — freeze exact column names/types. Never document a column absent here; column docs match by exact case.
2. `profile_table(table)` / `column_stats(table, column, top_n=20)` — row count, min/max, approx distinct, null %, quantiles, top values.
3. `sample_rows(table, limit=20)` — row shape, formats, sentinels, PII presence; never copy values.
4. `run_sql` (bounded: aggregate or LIMIT) for what profiles miss:
   - **Grain:** `SELECT count(*) AS n, count(DISTINCT id) AS k FROM t`; test candidate keys. `n = k` proves "one row per ...".
   - **Coded values:** `SELECT kind, count(*) c FROM t GROUP BY 1 ORDER BY c DESC LIMIT 20`; decode only when the mapping is observed (lookup labels, docs, operator). Otherwise list the observed domain and mark the mapping unverified.
   - **Time/units:** `SELECT min(ts), max(ts) FROM t`; unit/currency/timezone only with evidence — a column name is a hint.
   - **Joins:** name+type match is a candidate; validate with a bounded anti/semi-join before writing `FK to <table>.<col>`.
   - **Freshness:** max(updated_at), append vs overwrite, duplicate keys.
5. Mark confidence in the evidence file. Never invent meaning. The lead batches open questions for the operator instead of guessing.

SQL recipes, DuckDB gotchas and a worked example: `reference.md`.

## 4. Merge, validate, apply, verify (lead only)

1. Merge fragments into the snapshot: existing entries preserved; new/updated entries added. Validate locally:
   - parses as YAML/JSON; top-level `tables`; each entry a mapping; description/aliases/columns the right types (a scalar `aliases: a, b` becomes character-split — use a list); UTF-8; **<= 1,000,000 bytes** (hard cap; aim <100 KB). Global upload checks only the outer shape, so validate types yourself.
   - every key maps to the intended table: `describe_table(key)` must show the intended URI/columns, and for a **bare** key confirm from the inventory (`GET /api/tables`, `whoami`, `list_tables`) that exactly one table has that name — `describe_table` returns only the first match while a bare key attaches to every same-named table; promote to `schema/name` or the source-qualified `qualified_name` when the name repeats. Every documented column exists in its `describe_table` output with exact case; no duplicate keys; no attached-DB keys; virtual keys clean bare identifiers, non-colliding, with a tested single read-only SELECT/WITH.
   - read the merged catalog end to end: grain claims supported, no invented decodes/units/TZ, no filler, no secrets/PII.
2. **Operator approval** before writing a shared catalog — there is no server-side approval queue; a 200 hot-reloads immediately for every agent. Show added/updated/skipped tables, decoded values, open questions.
3. Apply one route (never print the token):
   - **Full upload** — writes the upload store, which overrides the configured/values catalog until deleted; the body must be the whole merged document: `curl --data-binary @catalog.merged.yaml -H "X-API-Token: $TOKEN" https://<endpoint>/api/semantic-catalog`.
   - **Per-table upsert** — merges one entry into the effective catalog; safer on a live/policy-filtered deployment: `POST /api/semantic-catalog/table` with `{"table": "<SQL name or key>", "content": "<entry YAML>"}`. It also writes the upload store (same override); on a new table the key becomes the table's `path`, not a source-qualified key — use full upload when you need that form.
   - **Values route** — durable baseline: paste under `semanticCatalog.tables` and re-apply.
   - If `uploads_enabled` is false, POSTs 400 and the `/ui` upload/apply is disabled too: hand the YAML to the operator for the values route or their ConfigMap; only `DELETE /api/semantic-catalog` still works.
4. **Verify** (hot reload, no restart): `GET /api/semantic-catalog` -> `active_source`/`active_tables`; `GET .../content` matches (under policy, `content.tables` can be lower than `active_tables` — compare within your visible scope); `describe_table(<table>)` shows `Description:` + column docs; `list_tables` shows the description; `search_tables("<alias>")` hits. If docs do not appear: key form, column-name case, active source, attached-DB limitation, or replica convergence (shared PVC/ConfigMap seconds to a minute; during a rolling update replicas can also disagree transiently on `Table:` labels/docs — trust URI/columns and re-check). A mutable tag can be mid-rollout: 2026-12-15 observed 2 old + 1 new digest behind chart 4.1.1, so digest comparisons are unreliable during a rolling update.
5. **Rollback:** branch on the pre-apply `active_source`. If it was `upload` with real entries, re-POST `catalog.before.yaml`; if it was `configured`, `null`, or empty, use `DELETE /api/semantic-catalog` (falls back to the configured file; works even when uploads are disabled) — re-POSTing a values snapshot would create a stale upload that shadows the values file. Never upload `tables: {}` to clear. One entry: `DELETE /api/semantic-catalog/table?table=<...>` (400 while uploads are disabled).

## Failure modes

| Symptom | Cause / fix |
|---|---|
| Entry accepted, no docs show | Key does not match `path`/`qualified_name`/`name`; column-name case; attached-DB table |
| One entry shows on two tables | Bare key matches every same-named table — use `schema/name` or the source-qualified name |
| Upload wiped or hid other docs | The upload store replaced the uploaded catalog and shadows the configured/values catalog; merge into the full effective snapshot first or use per-table upsert (which also creates the upload store) |
| Configured docs vanished after an upload | An upload store overrides the values file until deleted; never upload a fragment or `tables: {}` — merge the full snapshot, or `DELETE` the store |
| Coded values wrong | Guessed mapping — decode only from observed labels/operator; otherwise list the domain |
| Descriptions are filler | No evidence-based grain/decode — re-run the profiling pass |
| Aliases never hit / look odd | Missing search words, or a scalar string instead of a list — test with `search_tables` |
| Existing docs changed silently | Merge must preserve existing entries verbatim unless the operator asked for a rewrite |
| `exec_in_pod` refused / no pod access | not opted in on this deployment (label gate + approval); the catalog files are unreadable from the pod | use the API (`GET /api/semantic-catalog*`, `GET /api/tables`); never plan on reading the upload store off the filesystem |
| `run_sql` says a documented table does not exist | used the `list_tables` display name where `whoami` names a qualified SQL identifier | key from the listing, SQL from `whoami`'s `datasets[].table`; confirm with `describe_table(key)` |
| Duplicate subagents on one database | Re-spawned without `list_agents` — one owner per output file |

## Reference instantiation (2026-12-17)

Dated observations from the deployment this skill was authored on; re-derive locally.

- Built 2026-12-15 against SQLhandler 4.1.1 (`live-inventory` on 3 replicas, one S3 source root `s3://sqlhandler`).
- Live inventory 2026-12-17: 17 tables (10 physical + 7 virtual), 13 documented. `list_tables` prints `orders`/`c`/`employees`/`emcp_signals`; `whoami` reports `sales_orders`/`b_c`/`sales_employees`/`voltagrid_g3520_emcp_signals` and 7 virtual tables (`dept_payroll`, `orders_eu`, `orders_eu_premium`, `orders_line_totals`, `orders_union_eu_apac`, `revenue_by_region`, `vip_revenue`).
- Active catalog served from ConfigMap `sqlhandler-semantic-catalog` (13 keys matching `helm/local/g2_semantic.yaml`); no upload override; no attached external DBs.
- `exec_in_pod` not opted in; the upload-store file is unreadable — inventory came from the API.

Supporting detail: `reference.md` beside this skill has the copy-paste subagent brief, SQL recipes, a worked example and the validation checklist.