---
name: pcai-app-import
description: 'Use when the user wants a PCAI deployment artifact: packaging a PCAI-ported Helm chart into an EzAppConfig (logo, values, install options) and deploying it via ChartMuseum + ezapp-deploy. Triggers: PCAI artifact/package, EzAppConfig, importing an app into PCAI / AI Essentials, deploying to a PCAI unit. NOT for chart porting (pcai-helm-port) or generic Helm/K8s work.'
---

# Create a PCAI Deployment Artifact (EzAppConfig)

## Goal

Turn a Helm chart that is already ported to HPE Private Cloud AI (PCAI) into a running deployment on a PCAI unit: package the chart into an `EzAppConfig` custom resource (app logo, user-approved values, install options), then deploy it — chart uploaded to ChartMuseum and CR applied — through the `ezapp-deploy` server.

The companion skill `pcai-helm-port` ports charts to PCAI; this skill packages a ported chart and ships it. The workflow stops twice for the user — the one-shot questions and the review of the values — so the deployed artifact always reflects what the user actually approved.

## Paths

This skill bundles helper scripts and assets next to this file. `<skill-dir>` in the commands below means **the directory containing this SKILL.md** (DSH reports it when the skill is loaded; for the user-dsh root that is `~/.dsh/skills/pcai-app-import/`). Resolve bundled files from that location; never reconstruct paths from the project root, since install layouts differ.

## Workflow

### 1. Confirm the chart is ported

A chart is ported when it carries the PCAI integration: an `ezua:` block in `values.yaml` and/or a `kind: VirtualService` template. Locate it in the workspace:
- If the user pointed at a chart directory or a `.tgz`, use it (unpack a `.tgz` first).
- Otherwise search the workspace (e.g. `charts/*/Chart.yaml`, or a root-level `Chart.yaml`). If several match, ask which one.
- Read `values.yaml` and `templates/`. If there is no `ezua` block and no VirtualService, the chart is **not** ported: run the `pcai-helm-port` skill first, then continue here.

Also read `Chart.yaml` now — its `name` and `version` anchor everything that follows.

### 2. Source the icon

The CR's `logoImage` needs a small PNG. Try these in order, keep the chosen file in the workspace, and remember its path (you base64-encode it later):
1. **Existing PNG in the workspace.** Look in the workspace root, the chart directory, and any `assets/` or `images/` dirs. A suitable logo is square-ish, small (≈256px or less), small file size, actually the project's logo — prefer files named `logo` or `icon`; skip screenshots and photos. Downscale if oversized (e.g. `sips -Z 256` on macOS, or ImageMagick).
2. **Web search, if a web search tool is available.** Find the app's official PNG logo, download it into the workspace, use it.
3. **Generate one.** Write a simple SVG resembling what the chart deploys (database cylinder, chat bubble, stylized first letter), then convert: `python3 <skill-dir>/scripts/svg_to_png.py icon.svg logo.png 256`. The script tries resvg-py, cairosvg, rsvg-convert and ImageMagick in turn; if none is installed it copies the bundled `assets/fallback-icon.png`, so it always produces a PNG. **Do not improvise other renderers — macOS `qlmanage` in particular** mis-transforms SVG geometry (shifted/cropped renders) and flattens transparency onto white. When the converter reports the fallback, **offer to install a renderer** in one question call: `pip install resvg-py` (Recommended — self-contained wheel), `brew install librsvg`, or keep the fallback. If accepted, install, re-run and confirm the output names a renderer rather than the fallback (cairosvg can still fail at import on a bare macOS — it needs cairo; then use resvg-py). If declined, keep the fallback icon and say so. Fetching the official logo (source 2) is the other app-faithful path. The bundled `assets/fallback-icon.svg` doubles as a style example. Tell the user which route produced the icon.

### 3. Ask the user the one-shot questions

This step is a required interactive stop — never answer these yourself or silently use defaults. Call the question tool (`ask_user_question` in DSH) exactly once, with a `questions` array containing all four entries (this gives the user one form to confirm in a single keystroke):
1. **category** — options: `dataScience` (Recommended), `dataEngineering`, `analytics`
2. **namespace** — suggested option: the chart name (Recommended); the user can type a different one
3. **label** — suggested option: the humanized chart name, e.g. `Arize Phoenix` for `arize-phoenix` (Recommended); user can type another
4. **description** — suggested option: same text as the label (Recommended); user can type another

If your session has no question tool, ask the same four questions in a plain chat message and end your turn, waiting for the user's reply before continuing. Either way, do not write `values-override.yaml` or start step 4 until the user has answered.

### 4. Write values-override.yaml

Copy the chart's `values.yaml` into `values-override.yaml` at the workspace root **byte-for-byte — no trimming, no reformatting, no "helpful" cleanups**. This file is the user's review surface: they approve exactly what will ship, so anything you silently drop is a value they never saw. This holds even when the chart's values are huge. If a very large values file threatens the tool-call cap later, that is handled at apply time (step 8, HTTP staging) — never by trimming here.

These values end up **only** in the EzAppConfig's `spec.values` — PCAI applies them as overrides on top of the chart's defaults at install time. They never touch the chart package, so editing this file never requires repackaging or re-uploading the chart. Two things matter: keep `${DOMAIN_NAME}` **verbatim** (PCAI substitutes it at import time; replacing it breaks the endpoint), and keep the file valid YAML (the user edits it by hand).

### 5. Pause for the user

Second required interactive stop. End your turn: tell the user that `values-override.yaml` is ready and contains the chart's values, that they should edit anything they want changed, and to say "done" when finished. Never package the CR in the same turn that you wrote the file — the artifact must reflect values the user approved. When the user says they are done, resume at step 6. (If `values-override.yaml` has gone missing when you resume, recreate it from the chart and pause again.)

### 6. Package the EzAppConfig

Read the edited `values-override.yaml` and build the CR in the workspace as `ezappconfig-<chart-name>.yaml`. **Copy the CR skeleton and apply the field rules in `reference.md` beside this skill**: `metadata.name` = `<chart name>-<chart version>-<epoch milliseconds>` (e.g. `arize-phoenix-4.0.17-1769614071004`); `logoImage` = base64 with every newline stripped; `name` = exact chart name from `Chart.yaml`; `chartVersion` from `Chart.yaml`; fixed fields unchanged; no cluster-populated fields; the `values: |-` block scalar is the classic indentation trap (every line indented consistently, relative indentation preserved) — build it and then verify rather than trusting your eyes.

**Fleet repos that already ship a generator.** Aegis has `deploy/ezapp/make_ezappconfig.py`, MooncakePCAI has `ezapp/make_ezappconfig.py`: they build the CR from the chart + logo (`spec.name`/`chartVersion` read from `Chart.yaml`, so they cannot drift). Use the repo's generator, then verify with the bundled verifier (for an `--open-demo`-style CR, `spec.values` differs from `values-override.yaml` by exactly the generator's overrides). `automation.sh` runs the generator at every release, and `--force` refreshes `values-override.yaml` — re-apply site edits before importing. Hand-edits to the CR are dropped by the next regeneration; put opt-ins in the generator.

### 7. Verify

Run the bundled verifier (dependency-free, needs only python3):

```
python3 <skill-dir>/scripts/verify_ezappconfig.py ezappconfig-<chart-name>.yaml values-override.yaml
```

It checks that the YAML parses, every required field is present, `logoImage` is valid base64 decoding to a real PNG, and the `spec.values` block matches `values-override.yaml` exactly. Fix anything it reports and re-run until it prints `OK`.

### 8. Deploy with the ezapp-deploy server (through the gateway)

The point of the artifact is a running app, so finish the job: upload the chart, then apply the CR. **Chart first, CR second** — PCAI's controller pulls the chart from ChartMuseum as soon as it processes the CR.

**Reaching the server.** The gateway exposes the server as relay tools — directly callable top-level names `ezapp-deploy__upload_chart`, `ezapp-deploy__upload_chart_begin/chunk/commit`, `ezapp-deploy__apply_ezappconfig`, `ezapp-deploy__get_ezappconfig`, `ezapp-deploy__delete_chart`, `ezapp-deploy__delete_ezappconfig` (8 tools; they appear only after the server is described for your API key). If they are not in your tool list, run `pcai_tools({action:"describe", server:"ezapp-deploy"})` once; from a run_code program the same tools are reachable through `mcp__pcai-llm-gateway__mcp_call` (`mcp_catalog` / `mcp_call`, two-tool mode). Never call both surfaces for the same effect. Only conclude the server is disconnected if the gateway catalogue has no `ezapp-deploy` server — otherwise tell the user to check the server; never fall back to hand-rolled `kubectl` or direct ChartMuseum calls. The only sanctioned non-tool path is the server's own `/upload` and `/manifest` endpoints (below), which exist so cluster access is mediated, validated and ledger-tracked.

**Choosing among multiple servers.** If more than one `ezapp-deploy*` server is granted/offered (expect names like `ezapp-deploy-lab`, `ezapp-deploy-prod`), **ask the user which one to use** in one question call — the name encodes the target cluster/ChartMuseum and only the user knows where the app belongs. Do not guess. Use that **same server** for every operation in this run — upload, apply, read-back, rollback. Mixing servers splits the ledger: a chart uploaded via one is invisible to the other, deletes get refused, and a CR applied by the other shows up as unmanaged.

1. **Prepare the package.** The chart package and the override values are independent: the archive carries the chart's default values, and the user's edits live only in the CR's `spec.values`, so **do not repackage after the user edits `values-override.yaml`**. The archive is produced on the host by `helm-p` (host-only wrapper at `~/.local/bin/helm-p`; writes `<chart>-<version>.tar.gz`, mode 775, and purges the old archive) or by the repo's `./automation.sh <version>` — never hand-build, rename, chmod or delete a chart archive from the agent shell, and do not substitute plain `helm package`: it writes `.tgz`, not the `.tar.gz` PCAI's Linux import path expects. If a suitable `.tar.gz` already exists (in the workspace, or already in ChartMuseum from an earlier run), use it as-is; if not, or the chart content changed (then bump the version first), ask the user to run `helm-p <chart-dir>` / `automation.sh` on the host. Whichever archive you use, its `Chart.yaml` name/version must match the CR's `spec.name` and `spec.chartVersion`.
2. **Upload the chart (pick by size).** Measure first — `wc -c <archive>` — because tool-call arguments are capped (~43 KB) and base64 inflates by 4/3×:
   - **Under ~30 KB**: call `upload_chart` with the base64 of the archive (`base64 -i <archive> | tr -d '\n'` on macOS, `base64 -w0 <archive>` on GNU) and `filename` (the archive's basename). Leave `force` at `false`. The server sniffs gzip/tar/Chart.yaml content — `.tar.gz` and `.tgz` both pass.
   - **~30 KB or larger — or any sign the base64 path truncated at the cap**: upload the raw file with the shell to the server's own authenticated endpoint, not a bypass: `curl -sS -H "Authorization: Bearer $EZAPP_DEPLOY_KEY" --data-binary @<archive>.tar.gz -w '\n%{http_code}' https://<host>/upload`.
   - **From either path**, confirm the response reports the expected chart name+version (from `Chart.yaml`) and that they match the CR's `spec.name`/`spec.chartVersion`. A mismatch means the wrong package or a stale CR — fix before applying. HTTP `201` = created; `409` = that version already exists: if the chart content is unchanged (the common re-deploy case — only `values-override.yaml` changed), skip ahead and apply the CR; otherwise do **not** reach for `force` — bump the chart version, have the host re-package and upload again. Only retry with `force=true` when this same server uploaded that exact version before (its ledger tracks that); when in doubt, ask the user.
   - **Chunked trio — fallback only** (shell/curl unavailable in a locked-down runtime *and* the archive exceeds the single-shot cap): `upload_chart_begin` → `upload_chart_chunk` (seq `0..N`, each exactly the `chunk_bytes` the server specifies) → `upload_chart_commit`. Measure (`wc -c`) and hash (`sha256sum`, or `shasum -a 256`) first — commit verifies the sha256 before anything reaches ChartMuseum. If the server reports the chunked tools don't exist, chunked upload is disabled (`EZAPP_MCP_CHUNKED_UPLOAD_ENABLED=false`): report that and stop.
3. **Apply the CR (choose by size).** Measure it — `wc -c ezappconfig-<chart-name>.yaml` — a long `spec.values` plus the base64 `logoImage` can push the CR past the ~43 KB tool-call cap:
   - **Under ~30 KB**: `apply_ezappconfig(manifest_yaml=<contents of the CR file>)`.
   - **~30 KB or larger**: stage it over HTTP, then apply the id server-side: `code=$(curl -sS -H "Authorization: Bearer $EZAPP_DEPLOY_KEY" --data-binary @"$CR_YAML" -w '%{http_code}' -o /tmp/manifest.json "$EZAPP_DEPLOY_URL/manifest")`. `200` → read `"manifest_id"` from `/tmp/manifest.json` and call `apply_ezappconfig(manifest_id=<id>)`; staged manifests are **single-use** and **expire after 15 minutes** — apply promptly, re-POST on expiry. `400` → the CR failed validation (wrong kind, missing fields, forbidden namespace): it must be a single YAML document with no `metadata.namespace`; the response states the reason — fix the CR, do not retry unchanged. `413` → exceeds the server cap: reduce it (smaller icon, trimmed values).
   - **Either path**: the CR is applied with field-manager `ezapp-deploy-mcp` and recorded in the ledger. **If apply refuses because a CR with that name exists but is unmanaged — STOP and ask the operator.** Never work around it: no manual `kubectl`, no renaming tricks. `get_ezappconfig` shows what the existing CR holds so the operator can decide (default summary is usually enough). One recognized exception: if the operator just ran a delete and the old CR is still terminating, the refusal is expected — wait for `get_ezappconfig` to return NotFound, then re-apply.
4. **Poll the install with `get_ezappconfig`.** Applying is asynchronous. Pause for 1 minute (`sleep 60`), then call `get_ezappconfig(name=<metadata.name>)` and read its **default summary output**. Do **not** pass `include_values=true` — values plus the base64 logo overrun the tool-result cap; only use it when the values block is known tiny. Still transitional (e.g. `initialized`): wait another minute and poll again. On `error` or `warning`, report the failure reason to the user rather than assuming success.
5. **Rollback / uninstall, if the user asks:**
   - **`delete_ezappconfig(name)`** — one call. When the server *accepts* the delete the ledger entry is cleared immediately, but the operator-side uninstall runs **asynchronously** via the CR's finalizer. Confirm completion by polling `get_ezappconfig(name)` until **NotFound**. Re-applying the same CR name while the old one is terminating is refused — wait for NotFound, then re-apply.
   - **A client-side timeout (`-32001`) on delete does NOT mean failure** — the DELETE was accepted. Re-check with `get_ezappconfig` and continue.
   - **Then `delete_chart(chart_name, chart_version)`** if the chart version should be freed — skip it when you plan to redeploy the same version (the 409 handling makes redeploying over an existing version free). Both operations are ledger-gated — they only work for objects this server created — another reason not to bypass it.

**Curl-path credentials.** `$EZAPP_DEPLOY_KEY` and `$EZAPP_DEPLOY_URL` are the server's endpoint credentials and are not preset in agent shells. Prefer the MCP tools (the gateway holds the credential); for a curl path, ask the user for the base URL and key or have them export the variables — never print the key.

### 9. Final message

Report to the user:
- The artifact path (`ezappconfig-<chart-name>.yaml`) and which icon was used.
- Deployment result: chart `<name>-<version>` uploaded to ChartMuseum (or already present), CR `<metadata.name>` applied, and the final install status from the polling in step 8.
- **The app URL.** Take the endpoint from the CR (`ezua.virtualService.endpoint`, e.g. `openbao.${DOMAIN_NAME}`) and substitute the cluster's real domain. The MCP host shares the cluster domain including subdomains — the app lives at `<app-name>.<domain>` and the MCP server at `<something>.<domain>` (e.g. MCP `https://ezapp-deploy-mcp.pcai-se-ai-application.hst.rdlabs.hpecorp.net`, app `https://openbao.pcai-se-ai-application.hst.rdlabs.hpecorp.net`). So the domain is the MCP hostname minus its first label:

  ```
  python3 - <<'EOF'
  import os, urllib.parse
  host = urllib.parse.urlparse(os.environ["EZAPP_DEPLOY_URL"]).hostname
  domain = host.split(".", 1)[1] if "." in host else host
  endpoint = "openbao.${DOMAIN_NAME}"  # from the CR's ezua.virtualService.endpoint
  print("https://" + endpoint.replace("${DOMAIN_NAME}", domain))
  EOF
  ```

  If the URL env var is unavailable, derive the domain from the endpoint the user confirms. Give the resulting URL, and mention the app also shows up in the PCAI AI Essentials UI under Tools & Frameworks.

Supporting detail: `reference.md` beside this skill has the EzAppConfig CR skeleton and its field rules.
