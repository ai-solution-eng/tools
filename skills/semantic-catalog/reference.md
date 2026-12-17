# semantic-catalog — reference

Supporting material for the `semantic-catalog` skill: the subagent brief, profiling recipes, authoring examples, and the validate/apply/verify cheat-sheet. Grounded in SQLhandler 4.1.x (`docs/semantic-catalog.md` and `src/sqlhandler/` in your SQLhandler checkout).

## 1. Copy-paste subagent brief

Fill `<...>`; send as the complete task (the subagent does not see the lead's conversation). Keep the table list exact, pass existing entries, one owner per output file, budget explicit.

```text
You are documenting the <DATABASE> database for a SQLhandler semantic catalog.

Scope (catalog key -> SQL identifier to query; nothing outside this list):
<KEY> -> <SQL_NAME>
<KEY> -> <SQL_NAME>

Existing catalog entry for any already-documented table (verbatim; keep its wording):
<CURRENT_ENTRY or "none">

Tools (read-only). Use your harness's names for these — prefix with the SQLhandler
server name when tools are namespaced (e.g. <SERVER>__list_tables); bare names otherwise:
list_tables, whoami, describe_table, profile_table, column_stats, sample_rows,
run_sql, explain_query. For each table: describe_table -> profile_table /
column_stats(top_n=20) -> sample_rows(limit=20) -> bounded run_sql to prove grain,
coded values, units/currency/timezone, join keys, freshness/append pattern, sentinels,
PII. Bound every probe (aggregate or LIMIT); check explain_query before a heavy scan.

Tables that already have catalog docs: keep the supplied description/aliases wording
verbatim and add only missing or incorrect columns. Put any proposed rewording under
open questions instead of editing it in.

EVIDENCE RULES: every factual claim needs a cited tool result or SQL output. Never
invent business meaning or decode a code you did not observe; if unclear, state the
observed domain only, mark the inference (unverified), and list it under open
questions. Never copy PII or sample values into the YAML or the evidence file. Keep
each description <= 3 sentences (grain first, then cadence/gotchas), aliases 3-8 as a
YAML list, and only non-obvious columns (exact-case names, one line each, <= ~12).

Write ONLY these two files (create parents; nothing else):
- <OUT_YAML>: a top-level `tables:` mapping for exactly your tables, keys as listed.
- <OUT_EVIDENCE>: per-table claim | evidence (tool + SQL/result) | confidence, plus
  skipped tables and open questions for the data owner.

RULES: read-only. Do NOT upload, POST/PUT/DELETE, save queries, or edit the catalog,
values, or any tracked file. No git checkout/restore/clean/stash. Timeout-wrap long
local commands (`timeout 120 ...`). If a table is unreadable, masked, outside the
SQLhandler lake/federated scope, or already complete (existing wording is preserved;
only gaps are filled), skip it and say so. Budget: <= <MAX_TABLES> tables /
<MAX_COLUMNS> documented columns / <MAX_MINUTES> min. Return a partial result rather
than stalling.

Final message: paths of both files, counts (tables, columns, skipped), and open questions.
```

## 2. Profiling recipes (DuckDB dialect; bound every probe)

`search_tables` is keyword search (it tokenizes on non-alphanumerics — `search_tables('b/c')` can match everything); use it for discovery, then confirm identity with `describe_table`'s URI/columns and `whoami`'s qualified name, not as a key lookup.

`run_sql` references a table by its **SQL identifier** — the `qualified_name` from `whoami` (`<source>_<schema>_<name>`, or `<source>_<name>` for a flat federated table; in a single-source deployment simply `<schema>_<name>` / the bare name) or the bare name only when it is unique. The `schema/name` catalog key is NOT valid in SQL (`FROM sales/orders` is a parser error). `describe_table`, `profile_table`, `column_stats`, `sample_rows` accept key, path, qualified or bare name. Add `LIMIT`/aggregates; run `explain_query` before a join or aggregate that scans a big table; attached databases are live systems — keep those probes tiny.

**Sampling and caps.** `profile_table`/`column_stats` statistics cover `profiled_rows`, capped by `SQLHANDLER_PROFILE_MAX_ROWS` (default 1,000,000); if `profiled_rows < n_rows`, `approx_unique`, null %, and fill rates are sampled — get exact grain counts with `count(DISTINCT ...)` in `run_sql`. `run_sql` returns at most `SQLHANDLER_MAX_ROWS` (default 1,000) rows, and every MCP tool text is capped at `SQLHANDLER_MAX_RESULT_BYTES` (default 100,000) with a truncation marker naming the next `offset` — page it or aggregate; do not assume a truncated listing is complete.

| Extract | First tool | Probe / check | Licensed catalog claim |
|---|---|---|---|
| Grain / PK | `describe_table` + `profile_table` | `SELECT count(*) AS n, count(DISTINCT id) AS k FROM t`; composite: `count(DISTINCT (a, b))` | "One row per ..." only when a key's distinct count equals `n`; otherwise state the child grain the duplicates reveal |
| Coded values | `column_stats(col, top_n=20)` | `SELECT col, count(*) n, round(100.0*count(*)/sum(count(*)) over (), 1) pct FROM t GROUP BY ALL ORDER BY n DESC LIMIT 20` | Decode only from observed labels, docs, a lookup join, or operator; else list codes + `(mapping unverified)` |
| Units / currency | `sample_rows`, `profile_table` | min/max/avg/negatives; cross-check `qty * unit_price`-style relations | Unit/currency only when values + naming or operator agree; put the unit on the column, not the description |
| Dates / freshness | `profile_table` min/max | `SELECT min(ts), max(ts), count(*) FROM t`; per-day counts `... GROUP BY ALL ORDER BY day DESC LIMIT 14`; duplicate keys | Coverage, latest snapshot, append-vs-overwrite only when observed or operator-confirmed |
| Join keys | `describe_table` both sides | same name+type first; then a bounded anti/semi-join on a `LIMIT 1000` sample | "FK to b.pk" only with aligned type/domain and a high match rate; "100% matched" is a join signal, not referential-integrity proof |
| Nulls / sentinels | `profile_table` null % | nulls; `trim(CAST(c AS VARCHAR)) IN ('', 'NA', 'N/A', '-1')`; zero/negative counts | Non-obvious defaults only ("0 = not applicable; NULL = unknown") |
| Derived columns | `sample_rows` | recompute the formula; count matches within tolerance | State formula + scope/tolerance, or "not simply X" only if checked |
| PII | `sample_rows`, names | inspect shape only | Flag ("PII — do not project in bulk"); never copy a value |

```sql
-- Grain / candidate keys (whole table; exact)
SELECT count(*) AS rows, count(DISTINCT order_id) AS distinct_orders FROM orders;
SELECT count(*) AS rows, count(DISTINCT (order_id, line_no)) AS distinct_keys FROM order_lines;
-- Duplicate keys: which values repeat?
SELECT order_id, line_no, count(*) AS n FROM order_lines GROUP BY ALL HAVING count(*) > 1 ORDER BY n DESC LIMIT 10;
-- Coded column: exact top-20 domain and share (quick look: column_stats top_n=20)
SELECT status, count(*) AS n, round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS pct
FROM orders GROUP BY ALL ORDER BY n DESC LIMIT 20;
-- Coverage / freshness / append pattern
SELECT min(order_ts) AS first_ts, max(order_ts) AS last_ts, count(*) AS rows FROM orders;
SELECT date_trunc('day', order_ts) AS day, count(*) AS n FROM orders GROUP BY ALL ORDER BY day DESC LIMIT 14;
-- Nulls / sentinels (adapt literals to the type; c = 0 fails on VARCHAR)
SELECT count(*) AS rows, count(*) FILTER (WHERE c IS NULL) AS nulls,
       count(*) FILTER (WHERE trim(CAST(c AS VARCHAR)) IN ('', 'NA', 'N/A', '-1')) AS blank_like FROM orders;
-- Join validity: name+type match first, then a bounded anti-join on a sample
SELECT count(*) AS unmatched FROM (SELECT customer_id FROM orders WHERE customer_id IS NOT NULL LIMIT 1000) o
ANTI JOIN customers c ON o.customer_id = c.customer_id;
-- Derived-column formula check
SELECT count(*) AS rows, count(*) FILTER (WHERE abs(total - qty * unit_price) <= 0.01) AS matches FROM order_lines;
```

DuckDB notes: `count(DISTINCT a, b)` errors — use `count(DISTINCT (a, b))`; `GROUP BY ALL` works; `count(DISTINCT ...)` ignores NULLs; `c = 0` fails on VARCHAR (cast or probe string literals); `current_setting('TimeZone')` is the server session, never proof of a column's timezone. A latest timestamp proves the observed load boundary, not guaranteed freshness.

## 3. Authoring rules, good vs bad

Budgets: description <= 3 sentences; aliases 3-8; documented columns <= ~12 (wide/hot tables up to ~15-20 only when each line prevents a wrong filter/join/aggregate); merged catalog aim <100 KB (hard upload cap 1,000,000 bytes). Every word is injected into every query's context.

- **Description:** sentence 1 = grain ("One row per order header; line items live in ..."). Sentence 2 = scope/cadence/coverage/gotcha. Sentence 3 only if a trap remains (row explosion, dedupe, soft deletes). Never enumerate columns; no filler.
- **Aliases:** a YAML list of names people/agents actually type — business synonyms, abbreviations, plural/singular, legacy names, translations. No generic spam (`data`, `table`, `report`), no copies of the table name, no alias that is another table's canonical name. A scalar `aliases: a, b` becomes character-split — always a list.
- **Columns:** only non-obvious/trap semantics. Skip `order_id: Order identifier`. Quote YAML values containing `: `, `#`, `[`, or leading punctuation.
- **Unknowns:** write the observed fact and mark the inference `(unverified)`; list the question in the evidence file for the operator. Never promote a guess later without new evidence.

```yaml
# GOOD: grain first, observed coverage, only trap columns documented
sales/orders:
  description: >-
    One row per sales order header; line items live in sales/order_lines.
    Observed history 2025-01..2026-12, latest order_ts 2026-12-14.
  aliases: [sales orders, order headers, purchases, order book]
  columns:
    status: "Lifecycle: open=new, ship=shipped, canc=cancelled, hold=credit hold (operator-confirmed)"
    total_cents: "Order total in USD cents, ex-tax; negative values are refunds; integer"
    customer_id: "FK to customers.customer_id; ~2% of sampled values have no match (orphans)"
    order_ts: "UTC timestamp (operator-confirmed)"

# BAD: filler, name-restating, invented facts, broken YAML, alias spam
sales/orders:
  description: This table contains sales order data used for reporting and analytics.
  aliases: [orders, sales, data, table, report, records, sales data, order info, sql, analytics]
  columns:
    order_id: "The order ID"                      # restates the name
    status: "The status of the order"             # no decode
    total: "Total amount: in dollars"             # unquoted ': ' breaks YAML; unit unproven
    order_ts: "When the order was created, UTC"   # timezone invented
```

### Virtual tables — only when worth it

Add a `definition` when the user asks, or when one query shape clearly recurs (latest-snapshot join, canonical/decoded entity, rollup, hierarchy/gap analysis). Not for a trivial filter/rename, a copy of a physical table, or anything reading attached databases.

- Key must be a clean bare identifier (`^[A-Za-z_][A-Za-z0-9_]*$`); `definition` is one non-empty read-only `SELECT`/`WITH` in DuckDB dialect (no DDL/PRAGMA/ATTACH/COPY, no multiple statements). Snowflake `GROUP BY ALL`, `GREATEST`, `::INT`, CTE column lists, `iff` and `ARRAY_CONSTRUCT_COMPACT` are supported; port other Snowflake-isms.
- Base tables are lake/federated tables and other virtual tables only — attached DBs are not in scope (a definition naming `<alias>.<schema>.<table>` fails to bind unless the caller's own SQL names `<alias>.`). A physical table with the same name wins; the virtual is ignored.
- The first query touching a virtual table materializes its full result to parquet (cache TTL default 3600s; invalidated by definition/base snapshot/policy changes); filters push down, but unfiltered blocking aggregates still materialize the full result. Document required filters and expected size. The REST/engine `scan_table` path refuses pyarrow filters on virtual tables; via MCP use `run_sql`.
- Test the body first: `SELECT * FROM (<definition>) LIMIT 20` (and `explain_query` if heavy). Then document grain, inputs, required filters and every output column. `virtual: true` without `definition` is a docs-only marker — no table appears.

## 4. Worked example (illustrative)

Evidence gathered first: 120,000 rows; `order_id` distinct = 120,000; `status` values (`open` 61,204, `ship` 44,910, `canc` 9,112, `hold` 4,774) with labels confirmed by the operator; `amount` -420..98,500 with 311 negative rows, operator-confirmed net USD with negatives as refunds; `order_ts` spans 2025-01-01..2026-12-14 and the operator confirmed US/Eastern; `customer_id` distinct 8,400 and a 1,000-row anti-join found 20 unmatched.

```yaml
tables:
  sales/orders:
    description: One row per sales order (header grain); ~120k orders, observed history 2025-01..2026-12.
      Negative amount rows are refunds.
    aliases: [sales orders, order headers, purchases, order book]
    columns:
      status: "Order lifecycle: open=new, ship=shipped, canc=cancelled, hold=credit hold"
      amount: "Order total in USD, ex-tax; negative rows are refunds"
      customer_id: "FK to customers.customer_id; ~2% of sampled values have no match"
      order_ts: "Order timestamp, US/Eastern"
```

| Claim | Evidence |
|---|---|
| ~120k rows, one row per order | `count(*)` = 120000; `count(DISTINCT order_id)` = 120000 |
| status decodes | `column_stats` top values + operator confirmation |
| amount is net USD, negatives are refunds | profile range/negative count + operator |
| customer join | 980/1000 sampled rows matched; FK-like, not a constraint |
| order_ts is US/Eastern | operator statement; observed range 2025-01-01..2026-12-14 |

## 5. Validate, apply, verify, roll back

### Checklist (all must pass before apply)

- [ ] YAML/JSON parses; top-level `tables` mapping; each entry a mapping; `description` string, `aliases` list of strings, `columns` string->string; UTF-8; <= 1,000,000 bytes (aim <100 KB). The starter template's sample `workorder/work_order` entry is not real documentation — do not include it unless the table exists and you documented it.
- [ ] Every key maps to the intended table: `describe_table(key)` shows the intended URI/columns; **for a bare key**, confirm from the inventory (`GET /api/tables`, `whoami`, `list_tables`) that exactly one table has that name — `describe_table` returns the first match while a bare key documents every same-named table; promote to `schema/name` or the source-qualified `qualified_name` when the name repeats.
- [ ] Every documented column exists in that table's `describe_table` output with exact case; any mismatch is dropped.
- [ ] No attached-DB keys; virtual entries use clean bare identifiers, do not collide with a physical table, and their definition parses as one read-only statement (tested via `run_sql`).
- [ ] Existing entries preserved verbatim; only intended additions/changes in the diff; any existing join/grain claim you rely on was checked against the data, and contradictions are listed for the operator rather than silently copied or rewritten; no secrets/PII; no evidence or TODOs inside the catalog.
- [ ] Evidence file exists per database; skipped tables have a reason; open questions listed for the operator.

### API cheat-sheet (base `https://<endpoint>`; auth via `X-API-Token` / `X-API-Key` / `Authorization: Bearer`, never printed)

| Purpose | Call |
|---|---|
| Inventory | `GET /api/tables` -> `{name, path, qualified_name, schema, format, source}` per lake/virtual table |
| Status | `GET /api/semantic-catalog` -> `{uploads_enabled, active_source, active_tables, configured, uploaded, ...}` |
| Snapshot | `GET /api/semantic-catalog/content?format=json` -> `{format, text, tables, source, path, uploads_enabled}`. When `tables` is 0 the `text` is the commented starter with a sample `workorder/work_order` entry (`source: "none"` or an empty upload) — not real documentation. |
| Full upload | `POST /api/semantic-catalog` with the raw YAML/JSON body -> `{ok, tables, path}`; writes the upload store, which overrides the configured/values catalog until deleted. 400 invalid/too large; 401 write gate; 413 body cap (2 MiB transport cap; catalog cap 1,000,000 bytes) |
| Upsert one | `POST /api/semantic-catalog/table` body `{"table": "<SQL name or key>", "content": "<entry YAML>"}` -> `{ok, tables, key, path}`; preserves the existing serving key, otherwise uses the table's `path` (not a source-qualified key; `content` cannot name a key). Also writes the merged effective catalog to the upload store. |
| Remove one | `DELETE /api/semantic-catalog/table?table=<...>` -> `{ok, removed, key, tables}` |
| Remove upload | `DELETE /api/semantic-catalog` -> `{ok, removed, ...status}`; falls back to the configured file; still works when `uploads_enabled` is false |

**Auth and write gate.** When `SQLHANDLER_API_TOKEN` is set it gates every `/api/*` call, reads included — send the header on status/content/tables GETs. Catalog mutations additionally need a valid key (static or minted) or a policy-designated admin identity once any credential env is configured (`SQLHANDLER_API_TOKEN`, `MCP_API_KEYS`, `SQLHANDLER_API_KEYS`); with none configured they are open (single-user-local). There is no approval queue. If `uploads_enabled` is false, POST upload, POST `/table` and DELETE `/table` all return 400 and the `/ui` upload/apply controls are disabled too — hand the YAML to the operator for the values route (paste under `semanticCatalog.tables` and re-apply) or their out-of-band ConfigMap; only `DELETE /api/semantic-catalog` still works, clearing a pre-existing upload.

### Verify

1. `GET /api/semantic-catalog` -> expected `active_source` (`upload` or `configured`) and `active_tables` count.
2. `GET /api/semantic-catalog/content` matches what you intended (spot-check). Under policy, the returned `tables` count can be lower than `active_tables` (hidden entries omitted) — compare within your visible scope.
3. Per applied table: `describe_table(<table>)` shows `Description:`, `Also known as:`, and column docs; `list_tables` shows the description; `search_tables("<alias>")` finds the table. For a virtual table, `describe_table` shows `Kind: VIRTUAL` and the derived schema.
4. No restart needed (hot reload on mtime). If docs do not appear, check in order: key form (`path`/`qualified_name`/`name`, exact case), column-name case, active source (upload vs configured), attached-DB limitation, replica convergence (shared PVC/ConfigMap seconds to a minute; an emptyDir upload exists only on the pod you hit). During a rolling update, replicas can transiently disagree on `Table:` labels and catalog wording — trust the URI/columns and re-check after the rollout.

### Roll back

- Branch on the pre-apply `active_source`. If it was `upload` with real entries, re-POST `catalog.before.yaml` to restore it. If it was `configured`, `null`, or empty, use `DELETE /api/semantic-catalog` — re-POSTing a values snapshot would create a stale upload that shadows the values file.
- `DELETE /api/semantic-catalog` removes the whole upload and falls back to the configured file — it wipes all uploaded entries, so prefer the snapshot if the store predated you. It still works when `uploads_enabled` is false.
- Never upload `tables: {}` to "clear" — it is a valid empty override that hides the values catalog until deleted.
- One entry: `DELETE /api/semantic-catalog/table?table=<key>` (400 while uploads are disabled) or re-POST the old entry. Values route: revert the values file and re-apply.