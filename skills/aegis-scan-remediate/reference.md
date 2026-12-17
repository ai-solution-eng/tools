# AEGIS loop reference

Companion lookups for `aegis-scan-remediate`: the tool-name map, the form-field mapping, the
S3/bundle layout, the packaging and object-store traps, and the failure cheat-sheet. Verified
against the v0.6.0 repo (`/home/andrew/Code/HPE/Aegis`) and the live G2 deployment on
2026-12-17 unless a memory id says otherwise.

## Tool names (the words people use vs the tools)

| What you want | MCP tool | Notes |
|---|---|---|
| submit the job (same as the New-scan form) | `submit_scan` | returns `scan_id` = the job id. Relay: `aegis__submit_scan`. By default the result is **parked** for an admin: `status: awaiting_approval`, `approval_required: true`, `approval_id`, `message` |
| check status | `get_scan` | poll it; `get_events(scan_id, since=<cursor>)` streams progress; terminal = `completed` / `failed` / `cancelled`; `awaiting_approval` is a HUMAN gate - stop and report it. A `scan_request` gate means the admin must confirm/reject the submission on the Approvals page; after approval the scan moves to `running`; a rejection makes it `cancelled` with `error: submission rejected by <admin>[: <rationale>]` |
| is a scan already running? | `list_scans` | never stack two scans of the same target |
| read the findings | `list_findings` (sort=`priority`), `get_finding` | evidence, priority factors, drafted remediation |
| re-score findings | `prioritise` | factor breakdown; preview by default, `persist=true` writes the new scores |
| pair static + live findings | `correlate` | a live-DAST confirmation promotes the static finding to high confidence; preview unless `persist=true` |
| the report | `get_report` (`md` \| `json`) | same bytes the S3 export ships |
| the phase ledger | `get_phases`, `record_phase` | durable coverage: ran / skipped / failed / undecided; `record_phase` refuses an undecided prerequisite |
| pending gates | `list_pending_approvals` | read-only; there is deliberately no `decide_approval` tool |
| engines available | `list_scanners` | what will actually run, with versions/fallbacks; `run_scanner` runs ONE deterministic engine against an existing scan's tree (`dast` is refused - it needs the live authorization gate) |
| agent roster | `get_agents`, `get_agent` | per-agent status, summary and token usage; `get_agent(run_id)` includes the transcript |
| VEX | `get_vex` | `openvex` default, or `cyclonedx` |
| cancel | `cancel_scan` | only for a scan you started; a terminal scan is refused |

Full 18-tool set: `cancel_scan, correlate, get_agent, get_agents, get_events, get_finding,
get_phases, get_report, get_scan, get_vex, list_findings, list_pending_approvals, list_scanners,
list_scans, prioritise, record_phase, run_scanner, submit_scan`. On a DSH relay:
`pcai_tools({action:"list", server:"aegis"})` shows the granted tools;
`pcai_tools({action:"describe", server:"aegis"})` promotes them so `aegis__submit_scan(...)` etc.
are callable. If the relay is not mounted, the local MCP client
(`mcp__pcai-llm-gateway__mcp_catalog` / `mcp__pcai-llm-gateway__mcp_call`, inside `run_code`) calls
the same tools; never wrap a relay name in `run_code`. If `submit_scan` is not in the grant, say
so and stop - do not silently fall back to the unauthenticated REST API (`POST /api/scans`) except
as the deliberate stale-pin/validation step below.

There is no tool called `submit_job` or `check_status`: those are the **steps** - submit the job
is `submit_scan`, the status check is `get_scan`/`get_events`.

## Same payload as the New-scan form (form field -> `submit_scan` argument)

| Form field | `submit_scan` argument |
|---|---|
| Mode (Code / Live / Joint) | `mode`: `code` \| `live` \| `joint` |
| Code location: S3 object / Git URL / Container image / Local path | `target.kind` = `s3` + `target.s3_uri` \| `repo_url` + `target.repo_url` (+ `ref`, `subdir`; top-level `git_token` for private HTTPS) \| `image` + `target.image` \| `local_path` + `target.path` |
| Upload archive (browser upload) | first `POST /api/sources/upload` (multipart) -> `archive` id, then `target.kind: "upload"`, `target.archive: "arc_..."` |
| Live target: Base URL / Authorized / Authorized by / Scope allowlist / Request headers | `target.base_url`, `target.authorized`, `target.authorized_by`, `target.scope_allowlist` (`host[:port]` list), `target.auth_headers` (object) |
| Configure: SCA / SAST / Secrets / LLM review / DAST / Sandbox / Auto-draft fixes / Auto-apply fixes / Require approval | `config.run_sca`, `run_sast`, `run_secrets`, `run_llm_review`, `run_dast`, `sandbox_deploy`, `auto_remediate`, `auto_apply_fixes`, `require_approval` |
| DAST engine / intensity / max pages / model / ignore paths / ignore files / budget | `config.dast_engine` (`auto` \| `builtin` \| `artex` \| `both`, v0.6.0), `config.dast_intensity` (`low`/`medium`/`high`), `dast_max_pages`, `llm_model`, `ignore` (list), `ignore_files` (list), `timeout_s` (seconds; `0` = no budget) |

`submit_scan` takes `mode`, `target`, `config`, optional `title`, optional top-level
`git_token`. Unknown config fields are refused by name against the `ScanConfig` model, so a
`dast_engine` refusal on a build that predates ARTEX means "omit the option"; `auto` is the
built-in prober.

## Scope: `ignore` and `ignore_files`

- `config.ignore` is a list of gitignore-style patterns excluded from every source-tree walker,
  engine and agent; a file-located finding under an ignored path is dropped. `config.ignore_files`
  names ignore files read from the target root, in order, added to the deployment's
  `AEGIS_IGNORE_FILES`.
- Default `ignore_files` = `.aegisignore, .dockerignore, .gitignore`. **Pass
  `[".aegisignore", ".gitignore"]` instead**: `.dockerignore` silently hides source from scans
  (measured: PCAI_LLM 288 files hidden / 215 code; MultimodalRAG 225 / 165; SQLhandler 180 / 166; 85bbfe59).
- Rule order: the deployment default, then the scan's `ignore`/`ignore_files`, then the ignore
  files found at the target root; inline rules come last so an operator pattern wins. Rules are
  evaluated top to bottom and **the last matching rule wins**. A `!` re-include in
  `.aegisignore` therefore loses to a later file's match (9cf51ee6, 85bbfe59); a path inside an ignored directory
  stays ignored unless a later `!` re-includes it.
- Write only rules that match real in-tree artifacts: dead / shadowed / typo rules do nothing.
  Validate `.aegisignore` against the real tree before trusting it.
- The scan log records every rule in force, and the external engines get the same list. An ignore
  file inside an untrusted repository is attacker-controlled; `AEGIS_IGNORE_FILES=""` disables
  in-tree files entirely.
- The packager's defaults already exclude `helm*/local`, `.env*`, `.scratch*`, nested archives
  and caches, and never exclude lockfiles/manifests (the SCA prong reads them). `pcai_models.py`
  is not a default exclude - pass `--exclude 'pcai_models.py'` where that file holds live
  values (it held 13-14 cluster-issued service-account JWTs in one repo; 85bbfe59).

## Packaging and intake traps

- `_extract_tar` refuses **both** symlink and hardlink members. A link member aborts extraction
  part-way; SCA then never parses the manifests and reports **zero** findings - the scan looks
  clean-ish and is not. Observed: 0 link members -> 8 SCA findings from 48 deps across 4
  manifests; with links, "no SCA findings to analyse" (29845998, 35c79e4f). The packager runs
  `tar -ch --hard-dereference` (both flags are needed: `-h` alone still emits hardlinks).
- After a scan, verify the SCA phase reports findings from parsed manifests; zero SCA findings
  means re-check the archive members for links before believing the result.
- Odd member names: a file literally named `]*` (bracket-star) in one repo broke extraction
  validation ("invalid-argument error during source extraction", no findings; 53146eeb, 651ac413). Pre-check
  `tar -tzf <archive>`; rename or exclude pathological names before upload.
- Archive shape: one top-level directory (AEGIS flattens it), a key ending `.tar.gz`/`.zip`/
  `.tar`, <= `AEGIS_S3_INTAKE_MAX_MB` (1024 MB on G2) and <= 50,000 members. The packager's own
  cap defaults to **512 MB** (`AEGIS_INTAKE_MAX_MB`): set `AEGIS_INTAKE_MAX_MB=1024` to match G2,
  or use `--slim` (observed: a 956 MB SQLhandler archive hit the 512 MB cap; 85bbfe59, 29845998).
- `tar-for-aegis.sh` prints `archive:`, `sha256:`, `intake key:`, `upload it:`, `scan target:`.
  `pack-and-scan.sh <repo>` runs pack -> upload -> size/sha256 verify in one go, and with
  `--scan URL` submits a code scan and fails unless it completes with zero `demo/` findings.
- Agent-shell `/tmp` is isolated per shell / `run_code` call: an archive written under `/tmp`
  vanishes for the next step. Keep the archive and bundle under a workspace path such as
  `.scratch/aegis-intake/` (651ac413, 53146eeb).

## Object-store (SeaweedFS) traps

- **`seaweedfs__list_objects` fails on a trailing-slash prefix**: `prefix="sweep/"` ->
  "Error executing tool list_objects" (04402444). Use `prefix:"in"` (or `prefix:"scans"`) with
  `delimiter:""`, no trailing slash.
- **S3 LIST lags PUTs**: `rclone ls` / list_objects can show nothing right after a PUT while
  HEAD/GET on the same key succeeds immediately. Verify an upload with
  `seaweedfs__stat_object` (HEAD) or `as3 lsjson --stat`; never conclude "missing" from an
  empty listing (3d22e7dc).
- **`rclone copy` has directory semantics**: `rclone copy file dest/key.tar.gz` creates
  `dest/key.tar.gz/key.tar.gz`. Upload to the directory (`s3://aegis/in/<sha256>/`, trailing
  slash) or use `copyto`. The nested key surfaces later as "S3 object does not exist" or a
  size mismatch (3d22e7dc).
- **Presign leg (no as3/rclone/aws on the host)**: `seaweedfs__presign_put({bucket:"aegis",
  key:"in/<sha256>/<name>.tar.gz", content_type:"application/gzip", endpoint:"public",
  ttl_seconds:3600})` -> `{url, method:"PUT", headers, expires_in}`; then
  `curl -sS --cacert "$CA" -X PUT -H 'Content-Type: application/gzip' --data-binary @<archive> '<url>'`
  and `stat_object` the key. `CA="${DSH_HOME:-$HOME/.dsh}/certs/pcai-aie-root-ca.crt"`.
- **Screen markers**: a presign URL can trip the gateway's result screener
  (`[pcai:tool-result-screen server=... families=exfiltration ...]`). It is a warning, not a
  block. Strip `[pcai:...]` lines before parsing JSON. MCP results can nest
  (`jsonrpc` -> gateway wrapper -> payload): unwrap `content[0].text`, strip the marker, then
  `JSON.parse`; for `presign_put` take the `.url` field (651ac413, 53146eeb, c7e5311c).
- **`seaweedfs read_text` caps at 64 KiB** and appends a truncation marker. `findings.json` on a
  real scan is ~120 KB, so a truncated read parses as broken JSON. Use `presign_get` + curl or
  `pull-scan-bundle.py`; `read_text` is fine for `report.md`/`README.md`.

## Export path, bundle layout and fix artifacts

- Export prefix per scan: `<AEGIS_S3_PREFIX>/scans/<scan_id>` (default `AEGIS_S3_PREFIX=aegis`;
  empty prefix gives `scans/<scan_id>`). The export response carries `bucket`, `prefix`,
  `keys`/`keys_count`; on G2 (bucket `aegis`, prefix `aegis`) the bundle URI is
  `s3://aegis/aegis/scans/<scan_id>/bundle/`. Always read the response rather than hardcoding.
- Bundle objects: `README.md`, `report.md`, `report.json`, `findings.json`, `approvals.json`,
  `vex-*.json`, `agent-logs/`, `manifest.json` (size + sha256 of every entry), plus
  `fixes/<fix_id>/` and `unified/` when fix attempts exist.
- `POST /api/scans/<id>/export/s3` uploads the bundle now (ignores `s3_auto_export`);
  `GET` on the same path lists objects + manifest. `configured: false` means S3 export is off;
  direct downloads: `GET /api/scans/<id>/report?format=md|json`, `/agents/archive`,
  `/fixes/archive`, `/fixes/unified`, `/fixes/unified/patch`.
- `GET /api/scans/<id>/fixes/archive` -> `fixes.zip`: `README.md`, `report.md`, `findings.json`,
  `fixes/<fix_id>/{README.md, fix.json, remediation.patch?, tree.zip?}`,
  `unified/{README.md, unified.json, unified.patch?, tree.zip?}` when mergeable, and
  `manifest.json` (verify size + sha256).
- `GET /api/scans/<id>/fixes/unified` -> `unified-tree.zip` (every mergeable fix applied) or
  `.../fixes/unified/patch` -> one text diff. A 409 lists why nothing merges; report it, never
  force the merge.
- A finding's drafted patch is `remediation.diff` on `get_finding` / `findings.json`, with
  `remediation.test_commands`, `files_changed`, `risk`, `strategy`, `verified`. No diff yet:
  `POST /api/findings/<finding_id>/remediation` or `POST /api/scans/<id>/fixes/draft-all`.

## Failure cheat-sheet

| Symptom | Meaning | Do |
|---|---|---|
| `submit_scan` not in the relay grant | MCP submit not enabled for this key / gateway | report it; do not silently switch to REST |
| refused: `its definition changed since this grant approved it (approved fingerprint 2bdbd6a80faa39d9, current 855074962da9b3d9)` | **stale tool pin**: `submit_scan` is granted by name, but the gateway's approved schema fingerprint predates the current tool definition | an admin re-approves the pin (7 pins were cleared via a one-shot psql job in `pcai-llm`), or submit the SAME payload over REST `POST /api/scans` (422 names the field). Do not loop on the relay call (04402444, 007381bd, 1390ae70, 651ac413) |
| refused: `s3://` URI blocked by the gateway arg-policy | gateway `enforce` arg-policy rejects non-http schemes in tool arguments | fixed by `PCAI_LLM_MCP_ARG_POLICY_EXEMPT=aegis.submit_scan` on the gateway deployment; a fresh gateway without it refuses every S3 submit - escalate, do not reshape the URI (007381bd) |
| refusal: `upstream call failed: ExceptionGroup` | AEGIS answered with a JSON-RPC error the gateway flattened (older build) | validate the same payload against `POST /api/scans` -> 422 message; fix the named field |
| refusal: `no cached listing ... to verify the current definition` | pinned tool on a cold gateway | one `pcai_tools({action:"list", server:"aegis"})` / describe call to warm the listing cache, then retry once |
| refused: `denied: key is not granted ...` | key ACL | report; an operator grants it in the gateway |
| refused: `unknown config field(s) ['dast_engine']` | the running AEGIS predates the ARTEX option | omit `dast_engine` (auto = built-in prober); report the version drift |
| `awaiting_approval` | a human gate waits (`scan_request` = the submission itself; `live_scan` / `sandbox_deploy` / `apply_fix` / `accept_risk` = an in-run gate) | `list_pending_approvals`, tell the human which gate/approval id, STOP; after an admin confirms, poll again |
| refused: `refusing to park another scan request: ... nothing was created` | pending `scan_request` queue at the cap (`AEGIS_MCP_SUBMIT_MAX_PENDING`, default 3) | wait for an admin to confirm or reject a pending request on the Approvals page; do not resubmit |
| scan `cancelled`, `error: submission rejected by ...` | an admin rejected the submission on the Approvals page | report the rationale; do not resubmit the same request |
| SCA reports zero findings / "no SCA findings to analyse" | archive had a symlink/hardlink member (extraction aborted before manifests), or an odd member name | re-pack with the packager (`tar -ch --hard-dereference`); check `tar -tzf` named members; verify SCA parsed manifests (29845998, 35c79e4f) |
| scan failed with invalid-argument / acquisition error on a repo with odd filenames | a member name like `]*` broke extraction validation | rename or exclude the member, repack, resubmit (53146eeb, 651ac413) |
| `export/s3` -> `configured: false` | S3 export is off on the deployment | use the direct download routes and say so |
| bundle directory empty after export | export failed best-effort (S3 unreachable?) | `GET .../export/s3` for the error; direct downloads still work |
| `findings.json` fails to parse after `read_text` | 64 KiB `read_text` cap added a truncation marker | re-download via `presign_get` + curl / `pull-scan-bundle.py` |
| `seaweedfs__list_objects` errors, or listing is empty right after upload | trailing-slash prefix; S3 LIST lags PUTs | use `prefix:"in"` + `delimiter:""`; HEAD the key with `stat_object` (04402444, 3d22e7dc) |
| "S3 object does not exist" right after "successful" rclone upload | `rclone copy file dest/key.tar.gz` nested the key | fix the destination (trailing-slash dir or `copyto`); confirm key with `stat_object` (3d22e7dc) |
| archive/bundle missing in the next step | agent-shell `/tmp` is isolated per call | keep archive/bundle under a workspace path (`.scratch/aegis-intake/`; 651ac413, 53146eeb) |
| `git apply --check` rejects the patch | the tree moved under the finding | report the rejection text; re-scan or re-draft; never hand-edit the patch |
| a `# nosemgrep` annotation did not suppress the rule | annotation was 2-4 lines above the match | put it on the flagged line or the line IMMEDIATELY above; re-run the check (db6701c5, 1fe61391) |
| AEGIS says the fix's tests fail | the fixer sandbox can fail to import the app's dependencies | run the same command locally/ in a worktree (2,413 tests passed locally while every sandbox fix "failed"; e58ee075, 2aa752cb) |
| `coverage.degraded` says "no LLM configured" but LLM review ran | coverage reconstruction from the executive summary (summary-parsing artifact) | trust `get_phases` and `get_agents`; report the ledger, not the banner (c7e5311c) |
| `import/s3` refuses "object key outside ..." | key not under this scan's prefix | list the scan first and copy the exact key |
