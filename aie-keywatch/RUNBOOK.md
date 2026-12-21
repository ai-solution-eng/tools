# RUNBOOK: build on a laptop, push to Docker Hub, deploy on PCAI

Everything below runs on your **laptop (WSL/Linux/macOS)**. The AIE notebook has no Docker.

## 0. What you need on the laptop
`git`, `make`, `docker` (with `buildx`), `helm` (v3 or v4), `kubectl`, and the admin kubeconfig of the
cluster (only for step 4). A Docker Hub account (`nchanduka`). A Teams channel and permission to create a
Workflow in it (see README, "Teams setup").

## 1. Get the code
In the AIE notebook's file browser, download `/mnt/user/aie-keywatch-export/aie-keywatch.bundle`
(a git bundle: the whole repo and history in one file). On the laptop:

```bash
git clone aie-keywatch.bundle aie-keywatch && cd aie-keywatch
git log --oneline          # you should see the commits
```

## 2. Build and push the image
```bash
docker login -u nchanduka                      # use a Docker Hub access token as the password
make push                                      # builds linux/amd64, then pushes docker.io/nchanduka/aie-keywatch:0.2.0
```
- **Build fails with `UnknownIssuer` / certificate errors** (your network re-signs HTTPS):
  `make push BUILD_CA_BUNDLE=/path/to/corporate-ca.pem` (preferred) or `make push BUILD_INSECURE=1`
  (last resort; every package is still hash-verified against `uv.lock`).
- **Check the image:** `docker run --rm docker.io/nchanduka/aie-keywatch:0.2.0 version` prints `0.2.0`.
- **Make the repository public** (Docker Hub > Repositories > aie-keywatch > Settings > Visibility), or the
  cluster cannot pull it without an `imagePullSecret`.
- Changing the code later? Bump `version` in `pyproject.toml` **and** `version`/`appVersion` in
  `deploy/helm/aie-keywatch/Chart.yaml`. A changed image under an unchanged tag is not re-pulled.

## 3. Create the Teams webhook (once)
README > "Teams setup". You end up with a URL. **Do not paste it into chats or commit it.**

## 4. Deploy to the cluster
```bash
export KUBECONFIG=~/path/to/admin-kubeconfig     # admin is needed once: the chart creates a Role in the AIE user's namespace

kubectl create namespace aie-keywatch
# the Teams webhook URL goes into a Secret (type it at the prompt so it stays out of shell history):
read -rs -p "Teams webhook URL: " URL; echo
kubectl -n aie-keywatch create secret generic aie-keywatch-secrets \
  --from-literal=KEYWATCH_TEAMS_WEBHOOK_URL="$URL"; unset URL

helm install aie-keywatch deploy/helm/aie-keywatch -n aie-keywatch \
  --set config.DOMAIN=aie-d1.dmo.ctc.int.hpe.com \
  --set config.AIE_USER=nchanduka \
  --set config.TIMEZONE=Asia/Kolkata \
  --set config.FALLBACK_TO=<admin email> \
  --set config.REDIRECT_TO=<your email> \
  --set existingSecret=aie-keywatch-secrets
```
Dry run first, if you like: add `--dry-run=server` to `helm install`.

While `REDIRECT_TO` is set, every message @mentions **you** instead of the owners.

**Try it now instead of waiting for 07:00:**
```bash
kubectl -n aie-keywatch create job --from=cronjob/aie-keywatch try-1
kubectl -n aie-keywatch wait --for=condition=complete job/try-1 --timeout=120s
kubectl -n aie-keywatch logs job/try-1
```
With the default thresholds nothing is due until a key has 5 days left. To see a message today, run it
once with a larger window: `helm upgrade ... --reuse-values --set config.THRESHOLDS_DAYS="30,5,3,1,0"`,
trigger a job, then set it back.

**Go live:** remove the test redirect so owners are mentioned themselves:
```bash
helm upgrade aie-keywatch deploy/helm/aie-keywatch -n aie-keywatch --reuse-values --set config.REDIRECT_TO=
```
To re-send for testing, delete the memory of what was announced:
`kubectl -n aie-keywatch delete configmap aie-keywatch-state`.

### 4b. Email variant (what was tested: relay `smtp1.hpe.com`, port 25, no login)
No Secret is needed. Skip step 3 and the `kubectl create secret` lines. The ready-made package is
`deploy/aie-keywatch-0.2.0.tgz` (rebuild with `helm package deploy/helm/aie-keywatch -d deploy`).
```bash
cp deploy/values-aie-d1.example.yaml deploy/values-aie-d1.yaml     # git-ignored
# edit it: replace the three CHANGE_ME values (SMTP_FROM, FALLBACK_TO, REDIRECT_TO).
# The chart refuses to install while any CHANGE_ME is left.

helm install aie-keywatch deploy/aie-keywatch-0.2.0.tgz -n aie-keywatch --create-namespace \
  -f deploy/values-aie-d1.yaml --dry-run=server        # look at it first, then run again without --dry-run
```
`REDIRECT_TO` is the test mode: every mail goes to that one address. Clear it for go-live (below).
Then trigger a job and check the logs as above. Before going live, delete the test memory and the
redirect: `kubectl -n aie-keywatch delete configmap aie-keywatch-state` and
`helm upgrade ... --reuse-values --set config.REDIRECT_TO=`.

### 4c. Import through the AIE UI instead of `helm install`
The chart follows the Import Framework conventions (`ezua` block, VirtualService, `hpe-ezua/*` pod labels).
In AIE: *Tools & Frameworks > Import Framework*, upload `deploy/aie-keywatch-0.2.0.tgz`, then in the values editor set
only `config.AIE_USER`, `config.SMTP_*`, `config.FALLBACK_TO`, `config.TIMEZONE` and, **for the first runs,
`config.REDIRECT_TO`**. AIE replaces `${DOMAIN_NAME}` itself (`config.DOMAIN`, `ezua.virtualService.endpoint`).
The app then gets a link to its status page at `https://aie-keywatch.<domain>`.

**Status page:** read-only, totals only (last check, keys watched, soonest expiry, due, errors). It has **no login**
(SSO is not part of the chart yet), so keep `config.STATUS_DETAIL` at `"false"`, or set
`ezua.virtualService.enabled=false` to publish nothing. Its pod can only read one ConfigMap; it cannot see the AIE token.

## 5. Operate
| Task | How |
|---|---|
| Change days / schedule | `helm upgrade ... --reuse-values --set config.THRESHOLDS_DAYS="7,3,1,0" --set schedule="30 3 * * *"` |
| See runs | `kubectl -n aie-keywatch get cronjob,jobs` ; logs: `kubectl -n aie-keywatch logs job/<name>` |
| Pause | `kubectl -n aie-keywatch patch cronjob aie-keywatch -p '{"spec":{"suspend":true}}'` |
| Rotate the webhook | create a new Workflow, replace the Secret, delete the old Workflow |
| Uninstall | `helm uninstall aie-keywatch -n aie-keywatch && kubectl delete namespace aie-keywatch` |

## 6. Troubleshooting
| Symptom | Cause / fix |
|---|---|
| `ImagePullBackOff` | image not pushed, tag mismatch, or repository is private |
| `Kubernetes API error: HTTP 403 ... token Secret` | the chart's Role is missing: `rbac.create=true`, and `AIE_USER` must match `project-user-<name>` |
| `AIE API error: GET /api/v1/deployments: HTTP 401` | the user's token is invalid; check the user exists |
| Few or no keys listed | the user is not an AIE **admin** |
| `no recipient for project X` | project has no user owner or the owner has no email: set `config.FALLBACK_TO` |
| `teams for a***@...: HTTP 400/401/403/404` | the webhook URL is wrong, expired or the Workflow was deleted or turned off |
| `teams ... HTTP 202` but nothing in the channel | the Workflow run failed: Teams > Workflows > your flow > Run history |
| Message arrives but nobody is @mentioned | the owner's AIE email differs from their Teams sign-in name |
| `no notification channel is configured` | set `TEAMS_WEBHOOK_URL` (Secret) or `SMTP_HOST`+`SMTP_FROM` |
| TLS errors from the pod to AIE | private CA: mount it and set `config.CA_BUNDLE` (not needed on this cluster: Let's Encrypt) |
