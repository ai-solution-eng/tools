---
name: release-verify
description: Use when asked "is my fix actually deployed?", when releasing or deploying a versioned service, when verifying a deployed tag/digest/version, or when a fix "should be live but isn't". Covers the layer-by-layer verification chain and the ways a deployed image silently lies. NOT for generic cluster breakage (cluster-triage) or GPU serving config (gpu-serving-change).
---

# Release-verify — is my fix ACTUALLY live?

A deployed tag is a **claim**, not evidence. Verify layer by layer, top down; stop at the first mismatch.
Each check below has lied before.

Deployment values (registry, image, namespace, label selector, version file) are **not** universal — read
them from the project's own build script, chart values, or release. See **Deployment values to resolve locally** at the
end for one concrete set.

## The verification chain (run in order)

| # | Layer | Check | A mismatch means |
|---|---|---|---|
| 1 | **Working tree** | Is the fix in the source tree right now? | Nothing else matters yet. Build scripts typically build from the **working tree**, so uncommitted work DOES ship — and a build fired before your edits land bakes the OLD code. Sequence matters. |
| 2 | **Version bump** | Grep the app's version constant (e.g. `__version__` in the package `__init__.py`). | The bump did not run after the fix, or ran before it. |
| 3 | **Image content** | Compare the pushed image's **build time** vs the last source edit (`ls -l --time-style=full-iso <path>`). | The tag predates your fix — a mutable tag can point at an older build. Mutable tags drift; never trust a tag name alone. |
| 4 | **Registry** | `GET https://<registry>/token?scope=repository:<org>/<image>:pull&service=<registry>` then `GET /v2/<org>/<image>/manifests/<tag>` → read `docker-content-digest`. | Token **200** = anonymously pullable; any non-200 = not public. Expect 401/403 — a **nonexistent** package returns 403 in testing, so treat any non-200 as "not public", not specifically 401. |
| 5 | **Deployed object** | `kubectl get pod -n <namespace> -l <selector> -o jsonpath='{range .items[*]}{.metadata.name}{"  "}{.status.containerStatuses[0].imageID}{"\n"}{end}'` | Pod `imageID` digest ≠ the registry digest for that tag → **the pods are running something else** (see IfNotPresent below). Read `<namespace>`/`<selector>` from the release or chart values. |
| 6 | **In-cluster version** | Read the version constant from inside the running container (`cat /app/<pkg>/__init__.py`). | In-image version ≠ the version you think you shipped. This is the fastest in-cluster truth. |
| 7 | **Overlay pin** | Grep the **gitignored** values overlay actually deployed for its `image.tag`. | The overlay pins a different tag than the one you pushed — the deploy renders the OLD image while your release looks green. |

Only when 1–7 all agree is the fix live.

### Read the right container before trusting a read
Pods often carry an `istio-proxy` sidecar as the **first** container: `kubectl logs deploy/X` and a bare `exec` can read the sidecar, not the app — read **every** pod and name the container (`-c <app>`). An empty log or a failed helper (e.g. no kubeconfig) is **not** evidence of absence: the check did not run.

### Exec-tool caveat
A hardened exec tool may **hard-deny interpreters** (e.g. `python3` — "interpreters make the allowlist
meaningless"). The classic `python3 -c "import <pkg>; print(<pkg>.__version__)"` then **cannot** run through it —
use `cat` on the version file instead, or the one-liner via real `kubectl exec` outside the allowlist. Check the
tool's allowlist before assuming a command will run.

### Do NOT assume a health endpoint exists, or that it reports a version
Read the server's **actual route table** (grep the app for its health route) rather than assuming `/health`:
- A health path may exist **only as an entry in an auth allowlist** — an exemption string, not a route.
- A real health route may return `{"status":"ok"}` with **no version at all**, and `/docs`/OpenAPI may be
  disabled once auth is on. The version constant read from the container is the reliable surface.
- A probe of a guarded path may return a **redirect (302)**, not JSON — a 302 is not evidence the endpoint exists.

## Failure modes that have actually lied

- **A release can ship the bug it was meant to fix.** `./automation.sh 0.6.0` ran at 14:45; the console-keying
  edits landed at 14:49–14:52, so the 0.6.0 archive shipped the unauthenticated default and the fix needed a
  0.6.1 re-release. Build order is bump → gate → build/push → package → prune: anything edited after the package
  step is in the tree but not the archive. The archive/image build must be **newer than the fix**: compare the
  fix's file/commit time against the archive mtime, the `Chart.yaml` version inside it
  (`tar -xzOf <archive> <chart>/Chart.yaml`) and the in-container version (chain 1–3, 6) — never the tag alone.
- **Packaged artifact vs tree (byte-identity gate).** Some repos assert the committed chart archive is
  byte-identical to the tree (`test_packaged_artifact_matches_the_tree`): editing a chart template without
  re-packaging fails that test, and an archive built before the last template edit ships old templates while
  the tree looks right. Packaging belongs to the user's `helm-p`/`automation.sh` — never hand-build, rename,
  chmod or delete a chart archive (`pcai-helm-port`, `pcai-app-import`).
- **A generated EzAppConfig goes stale every release.** Fleet repos with `make_ezappconfig.py` (`deploy/ezapp/`
  in Aegis, `ezapp/` in MooncakePCAI) embed the chart version + full values in the CR; `automation.sh`
  regenerates it and `--force` refreshes `values-override.yaml` (re-apply site edits before importing). An
  un-regenerated CR imports the previous chart.
- **`imagePullPolicy: IfNotPresent`**: re-pushing the **same tag never reaches pods** — the node cache wins.
  Worse, once a tag is pushed with wrong content it is **poisoned**. **Always version-bump; never re-push a
  released tag.**
- **Gitignored overlays** pin `image.tag` and are invisible to `git status`. A bump script may rewrite
  top-level `tag:` lines in tracked and local values files — but nested tags often move **only** when the
  nearest `repository:` names a first-party image. Third-party pins are deliberately never moved. Re-check
  any tag you added by hand.
- **Chart/image tag mismatch**: a chart pinning `0.8.0` against an image tagged `v0.8.0` → ErrImagePull; a
  chart pinning a never-pushed tag. **Check the `v` prefix and that the tag exists.**
- **Restrictive file modes under the source tree** (e.g. 600/711) crash a **non-root container**. Run
  `find <src> -type f ! -perm -0044` before building. A build-time `chmod -R a+rX` helps but is not your
  only guard. **These modes travel via hardlinks** — see the `shared-file-propagation` skill.
- **Proxy interference**: a lab/VPN SOCKS proxy must NOT route registry or Docker Hub traffic, or the build
  hangs at base-image metadata. Check `docker info | grep -i proxy` and the shell environment.

## The release path (shape)

1. **Bump FIRST** and make the bump idempotent. The image must build from the already-bumped tree for its
   baked-in version constant to match the release.
2. **Release gate (some repos).** PCAI_LLM's `automation.sh` runs ruff, mypy
   (`--disable-error-code=annotation-unchecked`), pytest and the agent-eval baseline before any build; a red
   gate stops the release before an image is pushed.
3. Build and push the image, tagged `v${VERSION}`.
4. Package the chart(s) with `helm-p` — the host-only wrapper at `~/.local/bin/helm-p` (not in the agent
   sandbox): it writes `<chart>-<version>.tar.gz`, mode 775, and purges the archive it replaces. PCAI's Linux
   import path wants `.tar.gz`, not plain `helm package`'s `.tgz`. Never edit the `Chart.yaml`
   version/appVersion fields that `bump_version.sh` sets. If the repo generates an EzAppConfig, refresh it now.
5. Prune stale chart archives:
   - **In repo** — `automation.sh` ends with `python prune_charts.py` (pcai_utils, repo root): keeps only the
     newest archive per chart, ranks a plain release above its prerelease (`2.2.1` beats `2.2.1-rc1`), and
     only touches archives directly in the root.
   - **ChartMuseum storage dir** (host-side maintenance) — POSIX `sh` + `awk` SemVer comparator, **not
     `sort -V`**: `sort -V` ranks `0.4.12-1` above `0.4.12` and keeps the wrong archive. Match by exact
     `<chart>-<semver>` prefix, never a glob — `case-rag` collides with `case-rag-jobs` / `case-rag-sso`.
     Preview by default (`--delete`/`yes` required), abort on unparseable `.tgz` names without deleting, and
     leave `index-cache.yaml` alone: ChartMuseum rebuilds its index on its `CACHE_INTERVAL` tick (~5 min), so
     confirm via the API. Never hand-delete archives from an agent shell.

Run those only *after* the verification chain fails; verification is this skill's point, not the release.
Read the real commands from the project's build script.

## Values-paste / managed-platform reality

If deploys go through a platform UI rather than helm/kubectl:
- Deploys are **import-chart → edit values**; end users have no helm/kubectl.
- Only a documented subset of variables is substituted (often just `${DOMAIN_NAME}`).
- **A values re-apply only takes effect on chart re-apply** — a rollout restart re-renders nothing. After
  chart edits, **re-package the archive** for import (with `helm-p`, step 4 above).
- Hotfix images need a **NEW tag every time**.

## Handoff

Stale image confirmed → the fix is a release, not a cluster repair. Cause genuinely unknown →
`cluster-triage`. A shared file was involved → `shared-file-propagation` (two channels must both move).

## Deployment values to resolve locally

One deployment's concrete values — re-derive locally, do not copy:

- Build scripts: `./automation.sh <version>` — 16 fleet-wide (9 top-level app dirs + 7 `mcp_servers/*`),
  recipe **not uniform**: each bumps first (`bump_version.sh`; inline for SeaweedFS), then builds/pushes
  (`docker buildx … --push`; MooncakePCAI has no image step), packages with `helm-p` (SeaweedFS runs
  `helm package` itself, renames to `.tar.gz`, chmod 775), then prunes (`prune_charts.py` or inline). PCAI_LLM
  runs a release gate before building. Read the repo's script; never run it from an agent shell — docker is
  absent and the tree is bumped before the run fails.
- `helm-p`: host-only at `~/.local/bin/helm-p`; writes `.tar.gz`, mode 775.
- Registry/image: `ghcr.io/ai-solution-eng/multimodal-rag-mcp`; token scope
  `repository:ai-solution-eng/multimodal-rag-mcp:pull`.
- Namespace `mm-rag`, selector `app=rag-mcp-server`; in-image version file
  `/app/src/multimodal_rag/__init__.py`; version constant `__version__`.
- The project's routes: `/healthz` (no version), `/api/admin/health` (no version), `/` — **no `/health`
  route**; `/health` appears only in `utils/mcp_auth.py` `DEFAULT_PUBLIC_PATHS`. `/api-status` does not
  exist (it appears only in `automation.sh` comments).
- Local overlays: `helm*/local/values*.yaml` (gitignored; `.values*.yaml`, `helm*/local/*`). The active
  deploy values are `helm*/local/values.g2.yaml` — for RAG that is ONLY `helm-scale-large/local/values.g2.yaml`.
- Chart/image mismatch precedents: ModelDownloader (`0.8.0` vs `v0.8.0`), SQLhandler (never-pushed `v0.4.0`).
- Auth/TLS: endpoints in `ModelBenchmarker/src/model_benchmarker/utils/pcai_models.py`;
  `REMOTE_CA_BUNDLE=$DSH_HOME/hpe-private-ssl-ca.pem` for self-signed ingress.
