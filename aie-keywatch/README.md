# aie-keywatch

Notifies the **owner of each project** before the API keys of their HPE AI Essentials (AIE) model
endpoints expire, on **Microsoft Teams** (no password needed) and/or by email. Keys generated with
*Gen AI > Model Endpoints > model > Generate API Token* expire silently; when they do, every
application using them starts getting `401`s.

## How it works

Each run (a daily CronJob, or by hand) does this, all with one AIE user's bearer token:

1. `GET mlis.<domain>/api/v1/deployments`: which models exist (name, namespace, project, status).
2. For each deployment, `GET home.<domain>/api/v1/inference-services/<ns>/<name>/api-token`: its keys
   and expiry (epoch ms).
3. Days left are computed. A key crossing a threshold (default **5, 3, 1 days**, and **expired**) is due.
4. `GET api.<domain>/api/v1/projects/<project>` gives the project **owner**, and
   `GET api.<domain>/api/v1/users` gives the owner's **email**.
5. **One message per owner**, listing only that owner's keys:
   - **Teams:** posted through a Workflows webhook; the owner is **@mentioned by that email**.
   - **Email:** optional, over SMTP.
   A project with no user owner, or an owner without an email, goes to `FALLBACK_TO` (the message
   says why). With no fallback it is reported as a failure and retried on the next run.
6. What was already announced is saved (key name and threshold only), so nobody is told twice. If no
   channel delivered, nothing is recorded and the next run retries.

Everything is held in memory during a run. The token is read fresh from the cluster each run (AIE
refreshes it about every 30 minutes).

## Teams setup (one time, no passwords)

The app never holds a Microsoft credential. A Teams **Workflow** does the posting, and its URL is the
only secret.

**Mode `channel` (default, standard template):**
1. In Teams, open the channel that should receive alerts (e.g. an "AIE admins" channel).
2. `...` next to the channel name > **Workflows** > search **"Post to a channel when a webhook
   request is received"** > choose the team and channel > create.
3. Copy the webhook URL it shows. It goes into the Kubernetes Secret as `KEYWATCH_TEAMS_WEBHOOK_URL`.

The message @mentions the owner (matched by email), so they get a Teams notification. Everyone in the
channel can read the messages (key names and expiry only, never the keys). The mention works when the
owner's AIE email equals their Teams sign-in name (UPN), which is usually the case.

**Mode `direct` (private chat to each owner):** build a flow in Power Automate with the trigger
*When a Teams webhook request is received* and the action *Post card in a chat or channel* (Post as
*Flow bot*, Post in *Chat with Flow bot*), with **Recipient** = `recipient` from the request body and
the card = `attachments[0].content`. Set `TEAMS_MODE=direct`; the app then adds `"recipient": "<email>"`
to every request. (Not verified by the author: it needs a Power Automate/Teams tenant.)

**Treat the webhook URL like a password:** anyone holding it can post to that flow.

## Status page and AIE Import Framework

The chart follows the AIE Import Framework conventions like the other imported apps: an `ezua` values block
(`${DOMAIN_NAME}` is filled in by AIE), an Istio `VirtualService` on `istio-system/ezaf-gateway`, and the
`hpe-ezua/app` / `hpe-ezua/type` pod labels. The VirtualService publishes a small **read-only status page**
(`aie-keywatch serve`, JSON at `/api/status`): last check time, keys watched, soonest expiry, due, expired,
errors. If the last check is older than `STATUS_STALE_HOURS` (36) it shows **STALE**, so a broken watcher is visible.

- It runs as a separate pod with its own ServiceAccount that may only read the state ConfigMap: it never sees the
  AIE token or any secret, and never calls AIE.
- **There is no SSO in front of it yet.** By default it shows totals only. `STATUS_DETAIL=true` adds a per-key table
  (model, project, days left); do not enable that while the page is open to the network. Never shown: emails, tokens.
- Turn it off with `--set ezua.virtualService.enabled=false` (route only) or `--set web.enabled=false` (whole pod).

## Security notes

- **Identity.** The watcher acts as the AIE user in `AIE_USER`. That user must be an **admin** to see
  every user's keys, deployments and project owners. A non-admin sees less (not verified).
- **MLIS leaks deployment environment variables** (users put `HF_TOKEN`s there). The client copies four
  fields out of each deployment and never keeps or logs the rest (covered by a test).
- Tokens, webhook URLs, SMTP passwords and email addresses are never logged in full: logs and dry-run
  output show masked addresses (`n***@example.com`); error messages hold only status codes and URL paths.
- The key *values* are never read, only their metadata.

## Commands

```
aie-keywatch list                     # all keys with expiry, owner and where the message would go
aie-keywatch check [--dry-run]        # send due messages; --dry-run shows them and sends/saves nothing
aie-keywatch test-notify --to a@b.c   # send a test to every configured channel (Teams @mentions that email)
aie-keywatch serve                    # the read-only status page (the chart runs this as its own pod)
```
Exit codes: `0` ok, `1` a delivery or lookup failed, `2` configuration, cluster or API error.

**Test safely first:** `KEYWATCH_REDIRECT_TO=you@example.com aie-keywatch check` addresses every
message to you instead of the owners (the message says who it was meant for).

## Install on the cluster

See [RUNBOOK.md](RUNBOOK.md) (build on a laptop, push to Docker Hub, `helm install`).
**Permissions** the chart creates, and nothing else: `get` on the single Secret `access-token` in
`project-user-<AIE_USER>`, and `create`/`get`/`update` on the one ConfigMap `aie-keywatch-state` in its
own namespace. An admin installs the chart once. The pod runs non-root, read-only root filesystem.

## Configuration (env vars, prefix `KEYWATCH_`; Helm: `config.<NAME>`)

| Variable | Default | Meaning |
|---|---|---|
| `DOMAIN` | required | AIE domain; gives `mlis.`, `home.`, `api.` URLs. Override with `MLIS_URL`, `HOME_URL`, `API_URL` |
| `AIE_USER` | required | whose token is used (an admin). Or `TOKEN_FILE` outside a cluster |
| `THRESHOLDS_DAYS` | `5,3,1,0` | notify at these days-left values; `0` = expired |
| `PROJECTS` / `MODELS` | all | comma-separated globs on the AIE project / deployment name |
| `TEAMS_WEBHOOK_URL` | | Workflows webhook URL (**secret**) |
| `TEAMS_MODE` | `channel` | `channel` (@mention) or `direct` (adds `recipient`) |
| `SMTP_HOST`, `SMTP_PORT` (587), `SMTP_SECURITY` (`starttls`/`ssl`/`none`), `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM` | | optional email |
| `FALLBACK_TO` | | recipient when no owner email is found |
| `REDIRECT_TO` | | testing: address everything to this email |
| `TIMEZONE` | `UTC` | for dates in messages |
| `EXPIRED_GRACE_HOURS` | `24` | keys expired longer ago are ignored (AIE never deletes them) |
| `CA_BUNDLE` / `INSECURE_SKIP_VERIFY` | | private CA file for the AIE hosts / last-resort TLS off |
| `STATE_BACKEND` | `configmap` | or `file` with `STATE_FILE` |
| `STATUS_DETAIL` / `STATUS_STALE_HOURS` / `WEB_PORT` | `false` / `36` / `8080` | status page: per-key rows / staleness limit / port |

The run time is the Helm value `schedule` (cron, cluster time zone, default `0 7 * * *`).

## Things to know

- **Owner is not creator.** AIE does not record who generated a key. The message goes to the owner of
  the key's *project*; for a shared project (e.g. `models`) that is whoever created the project.
- Keys of deleted deployments are not seen (nothing serves them any more). Paused deployments are
  included; the message shows the status.
- If the watcher itself breaks, nobody is told. Check `kubectl get jobs -n aie-keywatch`.

## Development

`make test`, `make lint` (ruff + mypy strict), `make helm-lint`. The Makefile keeps uv's cache and venv in
`/tmp` (the AIE notebook filesystem has no flock). Images are built where Docker exists.
