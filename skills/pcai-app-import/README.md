# pcai-app-import

> [!WARNING]
> This skill is experimental - use with caution 

Packages an already-ported HPE Private Cloud AI (PCAI) Helm chart into an `EzAppConfig` custom resource (logo, values, install options), then deploys it — chart uploaded to ChartMuseum, CR applied — via the `ezapp-deploy` MCP server. See `SKILL.md` for the full workflow.

## Prerequisites

### Required

- **A PCAI-ported Helm chart.** The chart must already carry the PCAI integration: an `ezua:` block in `values.yaml` and/or a `kind: VirtualService` template. If it is not ported yet, install and run the companion skill **`pcai-helm-port`** first — this skill chains to it automatically.
- **The `ezapp-deploy` MCP server**, reached through the PCAI gateway: relay tools `ezapp-deploy__upload_chart`, `ezapp-deploy__apply_ezappconfig`, `ezapp-deploy__get_ezappconfig`, etc. (run `pcai_tools({action:"describe", server:"ezapp-deploy"})` if they are not yet offered; from a `run_code` program use `mcp__pcai-llm-gateway__mcp_call`). The server's authenticated HTTP endpoints (`/upload`, `/manifest`) use:
  - `EZAPP_DEPLOY_KEY` — bearer token for those endpoints
  - `EZAPP_DEPLOY_URL` — the server's base URL (also used to derive the cluster domain for the final app URL)

  These are the server's credentials and are not preset in agent shells — prefer the MCP tools, and ask the user for the URL/key before a curl path. Without the server the skill stops at the deploy step by design — cluster access is mediated, validated, and ledger-tracked, never hand-rolled.
- **python3** — used by the bundled scripts (`scripts/svg_to_png.py`, `scripts/verify_ezappconfig.py`). Both are standard-library only; no pip packages required.
- **A packaged chart archive** — produced on the host by `helm-p` (host-only wrapper; writes `<chart>-<version>.tar.gz`, mode 775) or by the repo's `./automation.sh <version>`. PCAI's Linux import path wants `.tar.gz`; plain `helm package` writes `.tgz`. The agent never hand-builds, renames or deletes chart archives.
- **curl** — used for payloads over the tool-call size cap (large chart uploads to `/upload`, large CRs staged to `/manifest`).

### Optional

- **An SVG renderer** — only needed to convert a *generated* SVG icon into a PNG. Recommended: `pip install resvg-py` (self-contained wheel, no system libraries). `cairosvg`, `librsvg` (`rsvg-convert`), or ImageMagick also work; on a bare macOS, `cairosvg` additionally needs the cairo system library (`brew install cairo`). Without any renderer the skill falls back to the bundled generic icon (`assets/fallback-icon.png`) — or fetches the app's official logo from the web when a web search tool is available. macOS `qlmanage` is deliberately not used: QuickLook mis-transforms SVG geometry and flattens transparency.

## Notes

- The skill is installed in the DSH user skill root (`~/.dsh/skills/pcai-app-import/`); bundled files are resolved relative to the skill's own directory, wherever it is installed.
- The workflow stops twice for the user: the one-shot questions (category/namespace/label/description) and the review of `values-override.yaml` before anything is packaged or deployed.
- Fleet repos that already ship an EzAppConfig generator (`deploy/ezapp/make_ezappconfig.py` in Aegis, `ezapp/make_ezappconfig.py` in MooncakePCAI) build the CR from the chart + logo; `automation.sh` regenerates it at release and `--force` refreshes `values-override.yaml`.
- Rollbacks (`delete_ezappconfig`, `delete_chart`) only affect objects the `ezapp-deploy` server itself created — its ledger gates both operations.
