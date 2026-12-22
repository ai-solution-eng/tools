# Tests

Run with the repo's app sources importable (no package install needed):

    PYTHONPATH=src python3 -m pytest tests/ -q

- `test_helm_render.py` — renders the chart with `helm template` and asserts
  the provenance manifest step / revision env appear when `provenance.enabled`
  (default) and disappear entirely when it is false; embedded python compiles;
  the post-download completion gate accepts `config.json` OR the Mistral-native
  `params.json` + `tekken.json` layout (Mistral-Large-3 and the Mistral 5
  preview repos ship no `config.json`).
  It also pins the `mlis.priorityClasses` render: the prefixed
  `model-manager-gpu-*` ladder (7000/10000, `PreemptLowerPriority`,
  `helm.sh/resource-policy: keep`), `create`/`mlis.enabled` gating,
  `--set-json` class overrides, and the read-only
  `scheduling.k8s.io/priorityclasses` RBAC rule.
- `test_storage_markers.py` — the Downloaded-models inventory's S3 model-root
  markers: `config.json` and the Mistral-native `params.json` / `tekken.json` /
  `consolidated.safetensors.index.json` are recognized in the flat S3 layout;
  non-markers and wrong depth are skipped.
- `test_provenance_manifest.py` — extracts the provenance python block from a
  live render and executes it against a synthetic HF cache (blobs + symlinked
  snapshots + refs): revision pinning variants, per-file sha256/size, LFS
  cross-check match/mismatch, license resolution, idempotent re-run.
- `test_provenance_wiring.py` — app-side wiring: `_render` placeholder
  substitution (`JOB_ID`, `SUBMITTED_BY`) and `parse_scan_line` handling of
  the scanner's manifest-presence column (4-column new, 3-column old).
- `test_preflight_quota.py` — MD-B: preflight math (fit / refuse naming
  bytes-needed vs bytes-free / warn-unknown), quota decisions (boundary,
  per-namespace override, warn-vs-refuse), per-namespace usage attribution
  from scanner rows + job annotations/manifests (custom roots included),
  PreflightService TTL caching + usage deltas between scans, and the
  queue.submit gate ordering (refusal before any Job creation; S3 bypass).
- `test_gc_plan.py` — MD-C: the THREE-KEY AND deletion matrix (each key
  missing blocks deletion; each key alone insufficient), AIOLI cross-check
  matching (cache-dir name / repo id in uri — never exact path equality),
  live-job protection semantics, TTL/LRU line, protectedModels globs, and
  the dry-run report shape.
- `test_scanner_columns.py` — the chart ≥ 1.7 scanner contract: six columns
  (adds du-bytes + ModelScan verdict), backward-compatible 3/4-column rows,
  malformed-manifest tolerance of the rendered verdict reader, merge behavior
  for the new fields.
- `test_wave4_render.py` — chart renders for the wave-4 features: gate step
  present/absent with `gate.enabled`, GC CronJob only with `gc.enabled=true`
  (scanner admission pattern verbatim, dryRun default true, python blocks
  compile), the read-only PVC RBAC rule tied to `preflight.enabled`, quota
  env rendering, and the byte-identical all-off render.
- `test_wave4_wiring.py` — app-side wiring: `_parse_quota_map` env format,
  the GC dry-run report shape + AIOLI-unavailable fail-safe, and defaults
  matching values.yaml (needs `psycopg2` — skipped when absent).
- `test_manual_delete_plan.py` — the admin deletion verdict
  (`gc.evaluate_manual_targets`): the TTL line is NOT applied, a missing
  manifest warns rather than blocks, an AIOLI row is a SOFT block, and a live
  job / protected glob / unavailable cross-check are HARD blocks. Also that
  delete Jobs are dropped from the live-job list (a legacy annotated one
  otherwise blocks the whole page).
- `test_manual_delete_wiring.py` — the real FastAPI app: the auth gate (SSO
  admin by username or group, shared key, and the verified-OIDC-token path
  including forged-header refusal), the isolation rule (a target must come from
  the current scan), list vs pin preview modes, single-use `verdict_id`,
  override rules, the form's SSO-derived default namespace, and that the Job is
  created in the namespace that OWNS the PVC.
- `test_delete_targets.py` — the in-pod module: payload decoding, every
  structural refusal (relative, symlink, non-directory, bad basename, outside
  root, traversal), rename-before-delete, vanished-target accounting, tombstone
  contents, and exit codes. Uses the real filesystem, not mocks.
- `test_nim_wiring.py` — NIM profile mirroring, app side: request validation
  (NIM requires enable+bucket+image+NGC key; forces S3 and clears HF fields;
  profile normalization/dedupe), `_render_nim` substitutions + `--profiles`
  append + Job annotations, `create_nim_job` (NGC key Secret + nvcr.io pull
  Secret, rollback on admission denial), the queue path (NIM bypasses the PVC
  preflight and records `s3://<bucket>`), reconciliation from annotations, and
  Secret cleanup on watch/remove. No cluster.
- `test_nim_render.py` — `helm template` for the NIM feature: `job-nim.yaml`
  present/absent with `nim.enabled`, mirror args and bucket fallback,
  deployment `NIM_*` env (and its absence on a PVC-only backend), no GPU
  request, MinIO env + cache volume (emptyDir vs PVC), and chart-level pull
  secrets.
- `test_nim_ui.py` — the source selector / NIM fields / NIM mirrors table
  contract in `index.html`, `app.js` and `style.css`; renders the real page
  and checks the target bucket when `psycopg2` is available.
- `test_job_templates.py` — regression guards for two shipped bugs: every
  optional template key must be mapped in `K8sClient.start()` (a missing one
  made every commit die with "template is missing"), and the delete Job must
  carry no `cache-root` annotation (it pinned the whole PVC, blocking its own
  targets and every later preview). Also that a client with no template
  ConfigMap can still start — the in-pod delete Job does exactly that.
- `test_oidc_vendored.py` — the vendored `pcai_utils` OIDC verifier is
  unmodified (SHA-256 guard: edit it upstream and re-copy, never patch here),
  and the admin gate still calls the shared verifier rather than trusting a
  header.
- `test_mlis_link.py` — the catalog's **Open MLIS** link and push feedback:
  `catalog.mlisUrl` -> `MLIS_URL` env -> a real anchor (new tab, no opener)
  that disappears when the value is empty or an unresolved `${DOMAIN_NAME}`,
  plus the script's progress/outcome status, the disabled push buttons while a
  request is in flight, and the scroll to the result table.
- `test_mlis_api.py` — the MLIS deployment API client: URL resolution
  (empty/whitespace/unsubstituted placeholder/trailing slash), env parsing
  (defaults, overrides, a garbage timeout and tokenSource, and that an unknown
  value cannot open the writes gate), create/update payload building
  (`model_id` wins over `model`, camelCase out, autoscaling completed from the
  fixed-1 defaults, canary 0 preserved, a partial PUT stays partial, an empty
  update refused), tolerant normalization (camelCase, snake_case, nested
  state/secondaryState, bare and object `model`, non-list `failureInfo`,
  traffic falling back to the requested canary, missing fields total) and the
  client over `httpx.MockTransport` (bearer header, both list envelopes,
  401/403 -> `MlisUnauthorized`, 5xx -> 502, MLIS's 4xx detail text, 204 ->
  `{}`, connect error -> 502 with a hint naming `mlis.apiUrl`, writes gate
  refused with no request made, empty token, unconfigured).
  Priority class coverage: create omits a blank `priority_class_name`, update
  sends `""` to clear it and echoes `priorityClassName`/`nodeSelectors`,
  normalization exposes `priority_class_name`, and an explicit priority wins
  over the current value.
- `test_mlis_deploy_wiring.py` — the real FastAPI app with the REAL client over
  an `httpx.MockTransport` (so the writes gate and the error mapping stay in
  the path): `/api/mlis/status` reachable / unreachable / disabled / no-url /
  no-token (token never echoed), the deployments list + catalog join (matched
  by packaged-model name with the `.v<N>` suffix stripped, `""` when
  unmatched, a missing state block still renders), `/api/mlis/models`, the
  POST/PUT/DELETE happy paths with the camelCase body captured upstream
  (canary 0 preserved), the 400s (missing name, non-object body, empty update,
  invalid id), 403 with writes off and no upstream request, 401 without a
  token, 503 unconfigured, 502 on an upstream failure, and the `/deployments`
  page hooks (nav link + the element ids its script binds to).
  Priority coverage: `/api/mlis/priority-classes` returns the client-sorted
  list and passes a Kubernetes 403 through with its detail; create/update
  capture `priorityClassName` upstream (an update echoes the rest of the
  document); and the page carries the deploy-priority select, the row Priority
  modal, and the `priority` sort column.
- `test_packaged_models.py` — the Packaged Models tab, same stubbing style as
  the deployments wiring test but with the AIOLI table faked at `md.aioli_db`
  and its `push_batch` running the REAL `versioning.plan_push`: the list shape
  and the deployment association (by packaged-model id, by the `name.v<N>`
  spelling, and `deployed: null` + `association_known: false` when the
  deployment list is unreadable — unknown is NOT undeployed), `created_at`
  normalisation (datetime / NULL / text), the 502 on a DB read failure, the
  create path (a new name lands as v1, an existing name with a different recipe
  as `max(version)+1`, an identical recipe is a reported skip with nothing
  written, name/image/project validation happens before any database call, and
  the default project stays applied for a create), the edit
  path (a changed row lands as `max(version)+1` with the untouched columns
  carried from the row, an unchanged one is skipped, a description-only edit is
  written in place, name and version are never taken from the body), the delete
  guard (409 before any upstream DELETE, and 409 when the association cannot be
  verified), the `DELETE /api/v1/models/{id}` happy path, bulk delete (per-id
  verdicts, the deleted/blocked/errors counts, the server-side re-check, the
  100-id cap), the write gates (403 writes off, 401 without a token, 503
  unconfigured, verified-SSO-subject when an IdP is configured), and the
  `/packaged-models` page (nav link + every element id the script binds to).
- `test_gpu_count_filter.py` — the catalog's GPU-count min/max window: the
  count is derived from `resource_limit_gpu`/`resource_request_gpu` (limit
  first, numbers and strings both, garbage degrades to 0, `0` is a shared
  configuration), every config node carries it numerically, each GPU class has
  the requested default (1–4 H200/All, 1–2 RTX/L40S) and the window actually
  narrows the seed without hiding it, plus the template/script/API wiring that
  carries the defaults to the browser.

Requires `helm` on PATH and pyyaml/pytest (`pip install pytest pyyaml`).
`test_wave4_wiring.py` additionally imports the app (needs `psycopg2-binary`;
it skips itself when that is not installed).
