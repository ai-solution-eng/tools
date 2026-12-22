---
name: harness-update
description: Use when updating or upgrading the DeepSeek Harness deployment (git pull, rebuild, host restart), when an update failed or left the host unhealthy, or before rolling back a bad update. Covers the preflight backup, targeted build, preset-drift check, and out-of-session restart discipline. NOT for harness source changes (normal dev flow) or releasing a deployed image (release-verify).
---

# harness-update (DeepSeek Harness update discipline)

Running deployment (verified 2026-12-21): **0.3.0-rc.4**, checkout at HEAD `bbca4fdb02` on branch `update/0.3.0-rc.4` (= tag `dsh-v0.3.0-rc.4` + relay-line commit), build marker built 2026-12-17 16:00:07 at that HEAD. The live checkout is NOT clean: 15 uncommitted paths under `packages/client/ui-workspace/` (the ui-workspace WIP) - never reset/clean/checkout over them. Profile files are read-only from agent shells.

## Why this hurts (the failure model)

The host runs FROM the working repo (`apps/cli/lib/bin.js`), not from an installed artifact — so an "update" is a live code swap under a running process that owns every session, including the agent doing the update. The pain is structural:

1. **Restart kills the updater.** The host hosts this session; restarting it mid-turn ends the conversation. Every restart step runs from the HOST SHELL, never inside a session.
2. **Presets drift.** Plugin schema changes invalidate preset rows silently at mount — a preset that booted yesterday can fail or silently drop tools today. (Reference incident 2026-10-04→09: a schema change retired an entire preset; a tool row's `search: true` default started failing every call after a provider row was disabled.)
3. **lib/ goes stale against src/.** Profile packages are SYMLINKS into the repo; the host loads `lib/index.js` per process. Editing src without rebuilding + restarting changes nothing (or worse, mixes old and new).
4. **Partial-update corpses.** Reference day 2026-10-04 left FOUR `$DSH_HOME/.dsh_update_bak_*` directories — three failed attempts before one landed. Backup-before-every-step is what makes attempt #4 the cheap one.

## The procedure (in order, no steps skipped)

### 0. Preflight (inside a session is fine)

- **Repo state**: `git -C $DSH_REPO status --porcelain`. Dirty files are EITHER the user's uncommitted work (read `guard-uncommitted-work` — never stash/discard) OR agent edits awaiting commit. A pull with both = conflict pain; surface, don't auto-resolve.
- **Snapshot `$DSH_HOME`**: `cp -a ~/.dsh ~/.dsh_update_bak_$(date +%Y%m%d-%H%M%S)` — EXCLUDE nothing; sessions and storages are small relative to the cost of losing them. This is the rollback artifact. (The bak dirs are the convention; keep the name pattern.) Record the old HEAD and `cat $DSH_HOME/.dsh_update_build_marker`.
- **Record the running host**: PID + start time (`ps -eo pid,lstart,cmd | grep 'bin.js web'`).
- **Note the running sessions** worth preserving: durable teammates survive restarts via `session-persistence`; anonymous background children do NOT. Collect or note them as lost.

### 1. Pull

**This deployment's practice (2026-12-21):** the last hops used staging kits under `~/Projects/dsh-update-<tag>/` (latest `dsh-update-rc4/`), not a plain in-place `git pull --ff-only` in the live checkout. The live checkout is a read-only mount in agent shells, sits on a local `update/0.3.0-rc.4` branch, and currently carries 15 uncommitted `packages/client/ui-workspace/` WIP paths; park WIP before touching it and never `reset --hard`/`clean` over it. Rollback target for the current release: `9cdf75daa43bc86a9b829c27da8690ce2cabb030` in `dsh-update-rc4/pre-update-HEAD.txt`.

`git -C $DSH_REPO pull --ff-only`. A non-fast-forward means local commits — resolve deliberately (rebase user commits onto origin), never with merge-blind defaults. If the lockfile changed, run `pnpm install` in the repo BEFORE building. Check for repo migration notes (`docs/`, upgrade guides, session-format bumps) — a session-format version change means sessions need the migration script BEFORE the new host reads them.

### 2. Build (web host)

Use the repo's own gate graph; do not hand-roll the legs:

    pnpm run build            # complete: artifacts + aggregate checks (what the updater runs)
    pnpm run build:artifacts  # artifacts only: native, host, desktop, client bundles, web

At 0.2.3-alpha.4 the graph lives in `scripts/build.ts`: native -> host compiler -> host bundle -> desktop -> client compiler -> client bundle -> web, plus the host/client aggregate checks (verified 2026-12-17). `build:lib:host` alone is `compile-referenced-projects.ts host-libraries` -> `tsc -p tsconfig.host.json` -> desktop bundle, so a hand-rolled `tsc -b` + tsdown pair silently skips native, the client bundles and the Web shell — i.e. the whole GUI.

Verify freshness per package you care about: compare `src/*.ts` mtime vs `lib/index.js` mtime. Stale lib means the leg was skipped or killed (exit code -2 = sandbox signal); re-run that leg alone.

### 2b. Replaying the local relay line: two breakages to expect

Both come from upstream reshuffling exports, and both surface only at the build:

1. **A runtime function placed in `src/types.ts`.** Package entries re-export that module with `export type * from './types.ts'`, so a `function` there reaches other packages as a TYPE and fails TS1362 at the consumer. Keep runtime code in its own module and export it as a value (0.2.3-alpha.4: `isDisplayToolCall` lives in `packages/llm/llm/src/display.ts`).
2. **Branded id constructors called as values in tests.** A file that imports `{ type ToolCallId }` and then calls `ToolCallId('x')` fails TS1361 once the entry types the name. Use `brandString<ToolCallId>('x')`, the idiom upstream's own tests use.

Pre-check both before the first build of a hop:

    grep -rn '^export function' packages/*/*/src/types.ts
    grep -rn 'ToolCallId(' packages/*/*/tests | grep -v brandString
    grep -rn 'SessionId(' packages/*/*/tests | grep -v brandString

### 2c. Build fails with tsc errors in files `git status` calls untracked? Check for stale refactor leftovers

Reference incident 2026-12-11: `pnpm run build` failed both aggregate checks with hundreds of TS2693/TS6133/TS6307/TS2339 errors in untracked test specs. Root cause: 33 untracked files were leftovers from a `reset`/branch switch after refactors already committed in HEAD (`git status --short` had ZERO modified tracked files). Fix, in order (memory 8e1e65b2):

1. For each untracked path, `git log -1 --format=%H -- <path>` and check that commit is an ancestor of HEAD; verify the file against the parent commit (`git show <c>^:<path> | diff - path`).
2. Archive all of them (`tar` + `paths.txt`) outside the repo before deleting anything.
3. Only when every path is stale residue and no tracked file is modified, `git clean -fd`; both tsc checks then exited 0 and the full build passed all 10 gates. Never run `git clean` on anything that could be the user's work (see `guard-uncommitted-work`).

### 3. Update-side-effect checks (before restart, while rollback is still free)

- **Preset drift**: run the deployment's preset drift check (reference: `$DSH_HOME/.dsh_update_preset_check.mjs` — diffs user agent-presets against shipped bases and validates rows against CURRENT plugin schemas). Fix flagged rows BEFORE restart; a broken row can fail the whole preset at mount.
- **Heal probe**: run the deployment's heal/post-update probe (reference: `$DSH_HOME/.dsh_update_heal.mjs`).
- **Renamed/moved packages**: preset rows referencing a moved plugin id fail at mount; grep user presets for each id the release notes renamed.
- **Profile writes are the user's job.** In agent sessions `$DSH_HOME/profiles/<name>/package.json`, `pnpm-lock.yaml`, and `cordis.patch.yml` are read-only bind mounts: `pnpm install`, plugin installs, and cordis edits fail (`EBUSY` / `ERR_PNPM_LOCKFILE_RENAME_FILE`). Hand the exact command to the user; do not work around the mounts. Do NOT remove the pnpm store pin (`profiles/web/pnpm-workspace.yaml` → `storeDir: /home/andrew/.dsh/.pnpm-store`): without it pnpm resolves another store and fails `ERR_PNPM_UNEXPECTED_STORE`.

### 4. Restart (HOST SHELL ONLY — never from inside a session)

From a terminal OUTSIDE the harness (this kills every session, including the one you were in):

    <your sandboxed launcher> web        # bubblewrap-sandboxed (the normal one)
    # or: <your unsandboxed launcher> web   # no sandbox, same env

The launchers own: CA bundle env (`NODE_EXTRA_CA_CERTS`), the Python env, `DSH_HOME`, and the task-board stale-lock check. If the start refuses with "task-board lock held by running pid", the old host is still alive — kill it first rather than forcing with `DSH_NO_TASKBOARD_LOCK_CHECK=1` (two writers on one ledger = corruption).

### 5. Post-restart verification (new session)

In order, each step a real probe, not an assumption:

1. New host PID and start time (must be post-restart, not the recorded preflight PID).
2. The profile loaded: no preset-mount errors in the host output; the session's tool catalog contains the expected tools (probe the ONE tool you most recently changed, e.g. `list_agents({})` for team work).
3. Session continuity: prior sessions listed, newest messages readable (proves persistence format compatibility).
4. Version/build sanity: the repo HEAD you pulled is what runs (`build marker` / git log match).

### 6. Skills and drift cleanup

- If the update changed tool surfaces, update the affected skills the SAME DAY while the diff is fresh (reference: the 2026-10-10 teammate-routing fix required same-session skill edits, and the skills deliberately stayed one restart behind the code to avoid documenting unavailable capability).
- Delete the update backup dir ONLY after the post-restart verification passes AND a day of real use. Until then it is the rollback.

## Rollback

`git -C $DSH_REPO reset --hard <previous-HEAD>` (record the previous HEAD in the preflight step) + rebuild (step 2) + restore `$DSH_HOME` from the backup dir + restart. If sessions fail to load after rollback, it is usually a session-format version skew — restore the sessions dir from the SAME backup as the rest of `$DSH_HOME`, not selectively.

## Deployment values to resolve locally

Resolve your own equivalents — nothing here is a default:

- Repo: your checkout of `github.com/deepseek-ai/deepseek-harness` (`$DSH_REPO`); the host runs `apps/cli/lib/bin.js web` from the repo working tree. Reference deployment (verified 2026-12-21): 0.3.0-rc.4, HEAD `bbca4fdb02` (built 2026-12-17 16:00:07).
- `$DSH_HOME` is your harness home (commonly `~/.dsh`); the profile is `$DSH_PROFILE_DIR` (`$DSH_HOME/profiles/<name>`). Its `node_modules/@deepseek-ai/*` entries are symlinks INTO the repo, so repo rebuilds flow through with no install step.
- Launchers: two wrapper scripts — one sandboxed (bwrap), one not. Each must export `NODE_EXTRA_CA_CERTS=$DSH_HOME/certs/dsh-trust-bundle.pem`, activate your Python env, set `DSH_HOME`, and run the task-board stale-lock check.
- Update probes: `$DSH_HOME/.dsh_update_preset_check.mjs` (read-only; exits 0 with `preset-drift:` lines), `$DSH_HOME/.dsh_update_heal.mjs`; build marker: `$DSH_HOME/.dsh_update_build_marker` (hash + built-at + HEAD).
- Session-format migration: `pnpm run migrate:sessions-to-v4` (only when the release bumps the format; check release notes).
- Why the backup rule is non-negotiable: a preset schema change can retire an entire preset, and a one-day-old update backup dir was the only rollback that existed.
