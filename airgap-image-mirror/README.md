# mirror.sh -> mirror Helm chart images into Harbor for air-gapped installs

`mirror.sh` finds every container image a Helm chart uses, then pulls, re-tags and pushes each one into a Harbor project. Use it to prepare frameworks from the [ai-solution-eng/frameworks](https://github.com/ai-solution-eng/frameworks) repo (Langfuse, LiteLLM, Open WebUI, ClickHouse operator, …) for an airgapped PCAI cluster.

Each image keeps its original path under your Harbor project:

```
ghcr.io/berriai/litellm:v1.112.3
  -> harbor.pcai01.customer.com/frameworks/berriai/litellm:v1.112.3

docker.io/library/postgres:18
  -> harbor.pcai01.customer.com/frameworks/library/postgres:18
```

---

## Requirements

| Tool | Why | Notes |
|---|---|---|
| bash | runs the script | Linux, macOS, WSL, or **Git Bash** on Windows. It does not run in CMD or PowerShell. |
| docker | pull / tag / push | Docker Desktop must be running. In WSL, enable *Settings → Resources → WSL Integration*. |
| helm *(recommended)* | accurate image list | `winget install Helm.Helm` on Windows. Without helm, the script falls back to a best-guess scan of `values.yaml`. |
| Internet + Harbor access | — | The machine must reach both the public registries and Harbor. If it can't, see [No machine reaches both](#no-machine-reaches-both). |

The Harbor **project must exist before you push**: *Harbor UI → Projects → New Project*. `docker push` does not create projects.

---

## Quick start

```bash
export HARBOR_HOST=harbor.pcai01.customer.com      # your Harbor hostname

# 1. List the images only, without pulling or pushing
DRY_RUN=1 ./mirror.sh litellm-helm/litellm-helm-0.4.12-main-v1.83.14-stable.tgz

# 2. Review the generated list
cat images-litellm-helm-0.4.12-main-v1.83.14-stable.txt

# 3. Mirror
./mirror.sh litellm-helm/litellm-helm-0.4.12-main-v1.83.14-stable.tgz
```

The script asks for your Harbor login once, mirrors each image, and ends with a summary of any failures. It exits non-zero if an image failed.

---

## Usage

```bash
./mirror.sh <chart.tgz | chart-dir> [values-override.yaml ...]
./mirror.sh --from-file images.txt
```

| Form | What it does |
|---|---|
| `./mirror.sh chart.tgz` | Finds the images, writes `images-<chart>.txt`, mirrors them |
| `./mirror.sh chart.tgz my-values.yaml` | Same, but renders the chart with your values, so only enabled components are listed |
| `./mirror.sh --from-file list.txt` | Mirrors exactly the images in `list.txt`, one per line (`#` lines are ignored) |

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `HARBOR_HOST` | *(required)* | Harbor hostname only, e.g. `harbor.pcai01.customer.com`: no `https://`, no project. The script stops if it is missing or contains `/`. |
| `HARBOR_PROJECT` | `frameworks` | Harbor project to push into. Must match the project name in Harbor exactly. |
| `PLATFORM` | `linux/amd64` | Image architecture to pull; must match your cluster nodes |
| `DRY_RUN` | `0` | `1` = only write the image list |
| `EXTRA_IMAGES` | — | Space-separated extra images to add to the list |
| `SKIP_LOGIN` | `0` | `1` = skip `docker login` |
| `BITNAMI_LEGACY` | `1` | Pull versioned `docker.io/bitnami/*` images from `docker.io/bitnamilegacy/*` instead (see [Bitnami images](#bitnami-images)). `0` = leave them unchanged. |
| `SKIP_PULL` | `0` | `1` = don't pull; push images already in the local cache (after `docker load`) |

Example:

```bash
HARBOR_HOST=harbor.pcai01.customer.com HARBOR_PROJECT=frameworks \
  ./mirror.sh langfuse/langfuse-2.2.4-v4.75.0.tgz
```

---

## How images are found

1. **With helm (accurate).** The script runs `helm template` on the chart with your values and reads every image in the rendered manifests. That covers both forms:
   - `image: repo/name:tag`
   - the block form `image: {registry, repository, tag}` used by operator custom resources (e.g. `ClickHouseCluster`, `KeeperCluster`)

   Only images of components enabled in your values are listed.

2. **Without helm, or if `helm template` fails (best guess).** The script scans `values.yaml` of the chart and of every bundled sub-chart. An empty tag falls back to that chart's `appVersion`. This **over-lists**:
   - images of components that are disabled by default (metrics exporters, gateways, …)
   - sub-chart defaults that the parent chart overrides (e.g. `valkey:9.0.2` when Langfuse uses `valkey:8.0`)

   A warning is printed. Edit the list file, then push with `--from-file`.

References are normalised: `postgres:18` becomes `docker.io/library/postgres:18`, and an image without a tag gets `:latest`.

> **Operators can start images the chart never names.** If a framework's pods later show `ImagePullBackOff` for an image not in the list, add it with `EXTRA_IMAGES` and run the script again.

---

## Point the chart at Harbor after mirroring

Charts take image paths in one of two forms. Getting this wrong is the most common cause of `ImagePullBackOff`.

**Form A: full path in `repository`** (Langfuse web/worker, ClickHouse/Keeper CRs, LiteLLM, ClickHouse operator):

```yaml
image:
  repository: harbor.pcai01.customer.com/frameworks/berriai/litellm
  tag: "v1.112.3"
```

**Form B: separate `registry` + `repository`** (groundhog2k postgres, valkey, seaweedfs, Bitnami charts). The chart joins them as `registry/repository:tag`:

```yaml
image:
  registry: harbor.pcai01.customer.com
  repository: frameworks/library/postgres
  tag: "18"
```

If you put the full path in `repository` on a Form B chart, the chart adds its default registry in front, and the pod tries to pull `docker.io/harbor.pcai01.customer.com/...`. That image does not exist.

**Bitnami sub-charts** (e.g. LiteLLM's PostgreSQL) also refuse to render a non-Bitnami registry unless you set:

```yaml
postgresql:
  global:
    security:
      allowInsecureImages: true
```

**Avoid `global.imageRegistry`** unless your Harbor paths include the source registry. It *prefixes* the full original path, e.g. `harbor…/ghcr.io/clickhouse/clickhouse-operator`.

To check the result before installing:

```bash
helm template test <chart> -f values.yaml | grep -E 'image:|repository:' | sort -u
```

To check a running namespace:

```bash
kubectl get pods -n <ns> -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.containers[*].image}{"\n"}{end}'
```

If the Harbor project is **private**, either make it public (*Project → Configuration → Public*) or create a pull secret in each namespace:

```bash
kubectl create secret docker-registry harbor-pull -n <ns> \
  --docker-server=harbor.pcai01.customer.com --docker-username=<user> --docker-password=<pw>
```

---

## Bitnami images

In 2025 Bitnami removed versioned tags (e.g. `postgresql:17.3.0-debian-12-r1`) from `docker.io/bitnami`. Only `:latest` is still published there; the old versioned tags live on, frozen, in `docker.io/bitnamilegacy`.

By default (`BITNAMI_LEGACY=1`) the script rewrites every versioned `docker.io/bitnami/<name>:<tag>` (and `registry-1.docker.io/bitnami/...`) to `docker.io/bitnamilegacy/<name>:<tag>`, both in the generated list and when pushing with `--from-file`. `:latest` images are left under `bitnami/`.

The Harbor path follows the source, so these land under `<project>/bitnamilegacy/...`. Point the chart at that path, e.g.:

```yaml
postgresql:
  image:
    registry: harbor.pcai01.customer.com
    repository: frameworks/bitnamilegacy/postgresql
```

Bitnami charts also need `global.security.allowInsecureImages: true` for non-Bitnami registries (see above).

---

## Windows setup (VS Code)

1. Install Git for Windows: https://git-scm.com/download/win
2. In VS Code, run *Ctrl+Shift+P → Terminal: Select Default Profile → Git Bash*, or add this to `settings.json`:
   ```json
   "terminal.integrated.profiles.windows": {
     "Git Bash": { "path": "C:\\Program Files\\Git\\bin\\bash.exe" }
   },
   "terminal.integrated.defaultProfile.windows": "Git Bash",
   "files.eol": "\n"
   ```
3. Open a new terminal. `D:\PCAI` is `/d/PCAI` in Git Bash, or `/mnt/d/PCAI` in WSL.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `'chmod' is not recognized` / `'HARBOR_HOST' is not recognized` | Running in CMD or PowerShell | Use Git Bash or WSL |
| `/usr/bin/env: 'bash\r': No such file or directory` | File saved with Windows (CRLF) line endings | `sed -i 's/\r$//' mirror.sh`, or switch CRLF → LF in VS Code's status bar |
| `docker: command not found` (WSL) | Docker Desktop not shared with WSL | Enable *Settings → Resources → WSL Integration* |
| `x509: certificate signed by unknown authority` | Harbor uses a private CA | Linux: copy `ca.crt` to `/etc/docker/certs.d/<harbor-host>/`. Docker Desktop: add `"insecure-registries": ["<harbor-host>"]` under *Settings → Docker Engine* |
| `project … not found` on push | Project name wrong or not created | Create it in Harbor; set `HARBOR_PROJECT` to its exact name |
| `toomanyrequests` from Docker Hub | Anonymous pull rate limit | `docker login` to Docker Hub first |
| `exec format error` on the cluster | Pulled the wrong architecture (e.g. arm64 on a Mac) | Keep `PLATFORM=linux/amd64` |
| Harbor UI shows `frameworks/berriai/litellm` | Normal: Harbor shows the project as the first part of every repository name | Nothing to fix. The pull path is `harbor…/frameworks/berriai/litellm:<tag>` |
| Pod pulls `docker.io/harbor…/…` | Full path put in `repository` on a Form B chart | See [Point the chart at Harbor](#point-the-chart-at-harbor-after-mirroring) |

---

## No machine reaches both

If no single machine can reach both the internet and Harbor, split the job in two:

```bash
# Online machine
DRY_RUN=1 ./mirror.sh <chart.tgz>                 # produces images-<chart>.txt
xargs -n1 docker pull --platform linux/amd64 < images-<chart>.txt
docker save $(cat images-<chart>.txt) -o images.tar

# Carry images.tar and images-<chart>.txt across, then on a machine that can reach Harbor:
docker load -i images.tar
SKIP_PULL=1 ./mirror.sh --from-file images-<chart>.txt    # tag + push only, no pull
```

---

## Notes

- The script never deletes images, locally or in Harbor.
- The image list file is plain text: keep it with the chart for audits and repeat mirroring.
- Floating tags such as `:latest` (e.g. Bitnami images) change upstream over time; the Harbor copy stays at whatever was pushed.
