# AEGIS scan triage — `scan_651dd504f399` (2026-12-16)

External scan (**AEGIS**, joint mode: S3-packaged archive + in-cluster URL), completed 2026-12-16 16:54Z.
Target: `s3://aegis/in/204385cf…/PCAI_LLM.tar.gz` + `http://pcai-llm-gateway-service.pcai-llm.svc.cluster.local`
(`authorized_by: Andrew Bydlon`). **874 findings** — 4 critical, 47 high, 52 medium, 3 low, 768 info; risk
83.2. By engine: opengrep 854, llm_code 12, secret 8. 324 files scanned, **0 endpoints probed**.
Disposition: **no source change** — one real item (fixed packaging-side, 2026-12-17); the rest are the
recurring false-positive classes of [AEGIS-SCAN-2026-12-10.md](AEGIS-SCAN-2026-12-10.md) re-derived, plus
ruleset noise. Every non-FP call below was verified against the code, not taken on the scanner's word.

## Coverage reality — read before believing any count

- **DAST probed nothing**: the scope guard refused the private in-cluster address, so the "joint" scan was
  code-only. There are no runtime or auth findings in either direction.
- **The LLM prong ran deterministic heuristics only** — the 12 `llm_code` findings are pattern matches, not
  reasoned analysis. The scan's own summary ("fix these first: two SQL queries…") is its worst call.
- govulncheck skipped (not a Go module); the fix / sandbox_deploy phases were skipped, so no verified patch
  exists for anything.
- The scan config read **only `.aegisignore`** (`ignore_files: [".aegisignore"]`), so the standing
  `.dockerignore` coverage caveat (it hides `tests/` and `documentation/` from image-oriented scans) did not
  bite here — the `tests/` findings prove `tests/` was scanned.

## The one real item: live alaris credentials reached the scanner in full

`helm/local/secrets.alaris.yaml` (gitignored, never shipped) was packaged into the intake archive.
SECRET-010 (high) + three gitleaks findings (info) recorded it — and unlike the 12-10 scan, which masked
the password (`ef9a…037b (len=48)`), the gitleaks snippets carry the **complete values**: `admin-api-keys`
(:34), the Postgres `password` (:46), `master-key` (:59). Exposure: anyone with dashboard/report access or
S3 bucket read.

**Operator disposition (2026-12-17, Andrew): no rotation — the keys are dead and the file was never
public.** The fix is packaging-side, applied 2026-12-17 to `scripts/tar-for-aegis.sh` (the
`.scratch/aegis-skills-work/scripts/` copy + the Aegis repo copy): `DEFAULT_EXCLUDES` gains `helm*/local`,
so the site values never enter an archive again. Verified end to end: the archive went 566 → 506 members,
30.7 MB → 5.9 MB, with `helm/local/`, `.venv31410/` and `.scratch-*/` gone and the root ignore files still
present. (`.venv` → `.venv*` and `.scratch` → `.scratch*` fix the same exact-name bug class: the 222 MB
py3.14 venv and 21 MB of agent reports had been slipping through.)

Why the scan-side ignore did not save it: the wiring exists and is correct —
`orchestrator.drop_ignored_findings` → `filter_findings` is "the one place every finding passes
through" — and `ignored_findings: 0` means the ignore spec simply had **no rules** at scan time. Either the
`204385` archive carried no `.aegisignore` (the Dec-15 `79f9c5` archive did) or the deployed build did not
read in-tree ignore files; the sandbox has no S3 access, so which one it was stays open. The packager
exclusion makes the question moot going forward.

## Finding-by-finding

### No change — false positives (each verified against the code)

| Finding(s) | Location | Why it is not a defect |
|---|---|---|
| SECRET-001 ×4 (**critical**) | `tests/test_audit_2026_12_15_core.py:818-849` | `AKIA…EXAMPLE` (the AWS docs placeholder access-key id) + the AWS SigV4 *example* signature — AWS's own documented example values, inside `test_core12_scheme_agnostic_authorization`, the fixtures proving redaction catches SigV4 shapes. Assembled from parts in source so the hardlinker secret gate stays clean (runtime values unchanged). Not live; nothing to rotate. The summary's "rotate if real" is answered: they are not real. |
| LLM-001 ×2, asyncpg-sqli ×2, sqlalchemy-raw ×3 (the summary's "fix these first") | `budgets.py:972`, `routes_team_leader.py:671`, `routes_admin.py:1696`, `routes_enroll.py:1315` | The two LLM-001 lines are **docstrings**. The real sites interpolate only fixed internal literals (`{limit_col}`/`{table}`/`{sum_col}` from hardcoded tuples; column names from fixed tuples) with every *value* parameterized `$N`; `group_by` is whitelisted (`USAGE_GROUP_BYS`). No injection anywhere. |
| SAST-015 ×9 + LLM-010 ×4 "hardcoded credential" | 12-10 doc findings 7-14, verbatim | Names, not secrets — the recurring class (`API_KEY_HEADER`, `VIA_TOKEN_SHADOW`, `token_shadow_key_name`, header names, SQL statements, the 503 message) + `hardlinker.py:129` (`SECRET_SCAN_NAME = "secret_scan.sh"`, a filename) + test fixtures. |
| SECRET-009 ×3 | `partition_ledger.py:393` + 2 test fixtures | The DSN is built from `PCAI_LLM_DB_*` env vars — nothing committed (12-10 finding 5; its optional percent-encode follow-up remains open). The other two are redaction test fixtures. |
| LLM-002 ×2, LLM-003, LLM-005 | `test_admin_ui_inspector.py`, `routes_enroll.py:84`, `test_admin_ui.py:417` | JS `RegExp`/`exec` inside node test harnesses; the redeem throttle dict **is** bounded (10k-IP cap + stale pruning, `routes_enroll.py:84-89`) — the "unbounded" finding is stale; temp-JS test file. |
| useless-inner-function ×15 (**high**) | `app.py` handlers, `toolrelay._bounded_call`, +2 in `documentation/history/` | FastAPI routes registered via decorators and `async for`-consumed generators — the rule cannot see registration/consumption. Two sit in `documentation/history/` (archived snapshots, never shipped). |
| python-logger-credential-disclosure ×16 (medium) | `approval.py`, `routes_proxy.py`, `identity.py`, `upstream_auth.py`, … | Spot-checked: the logged values are names and exception types (`token.id`, exc type/name, env-var name), never credential values. |
| string-concat-in-list ×10, is-function-without-parentheses ×7, useless-ternary ×4, unsafe-dynamic-method ×5, missing-template-string ×5 | mostly `documentation/history/` + lint hits in src | Correctness/style lint, not security; the history-snapshot ones never ship. |
| importlib py3.7-compat (high) | `app.py:430` | The project targets py311 (`pyproject.toml`). |
| dangerous-subprocess-use-audit (high) | `scripts/check_memory_feed.py:44` | `subprocess.run` with a fixed argv list, no shell. |
| regex_dos (medium) | `tracing.py:165` | Traceparent regex: disjoint char classes, anchored, header-sized input — bounded. |
| hashicorp-tf-password ×2 (info) | `enroll_memory.py:97`, this audit trail itself | A header name (12-10 finding 13) and the 12-10 triage doc quoting it — the scanner now flags its own disposition record. |
| XFF throttle (LLM, medium) | `routes_enroll.py:195` | The documented trade-off: the 32-byte code entropy is the brute-force defense; the throttle exists to make spraying loud. |

### The one class worth a deliberate look (optional, not urgent)

`insecure-document-method` ×4: `innerHTML` assignments in `ui/index.html`, `ui/team_leader.html`,
`ui/admin.html` (+ a design doc). The consoles render server-provided strings (key names, MCP server
names/URLs); if any render path is unescaped, a malicious name could XSS the console — and the admin key
lives in `sessionStorage`. Admin-gated surface, and the scanner's signal is generic (it flags every
`innerHTML` assignment), so this is a targeted-review candidate, not a scan-driven action.

### Noise accounting — why 874 findings is not 874 problems

751 of the 874 are `ai.generic.detect-generic-ai-*` / `ai.typescript.detect-openai|anthropic` info rules —
AI-SDK **inventory**, not security. The secret + llm_code prongs contributed 20 findings in total, and
exactly one is actionable (the `helm/local` item). The remaining ~100 opengrep hits are the FP classes
tabulated above. The expanded ruleset turned this scan into a mostly-inventory report.

## AEGIS-side observations (the scanner is also this team's project)

1. `filter_findings` **is** wired: `orchestrator.drop_ignored_findings` runs it over every staged finding.
   This scan's `ignored_findings: 0` is therefore about the spec having no rules, not dead code.
2. **The gitleaks rules run under opengrep and do not mask**: the secret prong masks (`ef9a...037b
   (len=48)`), but `generic.secrets.gitleaks.*` findings carry full values in `location.snippet`. Even a
   perfect ignore cannot un-leak a snippet once written — worth masking opengrep secret-rule snippets the
   way `secrets.py` does.
3. The `204385` archive could not be retrieved from the sandbox (no S3 creds), so "was `.aegisignore` in
   it?" stays open — the packager exclusion makes it moot.

## For the next scan

Everything in the FP table above will recur — point the triage here and at
[AEGIS-SCAN-2026-12-10.md](AEGIS-SCAN-2026-12-10.md). New recurring classes this wave:
useless-inner-function (decorator-registered handlers), `ai.generic.detect-*` (inventory),
python-logger-credential-disclosure (names/exception types). Suppression belongs on the scanner side
(rule tuning), never in renaming constants or weakening the redaction tests.
