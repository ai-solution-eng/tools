# Active Sessions folder — setup and verification

This directory is the `@local/dsh-active-sessions` bundle plus the DSH source
patch it needs. It was built for the running DSH 0.3.0-rc.4 checkout:

- `ui-workspace-virtual-sections.patch` — a DSH source patch adding a small
  virtual-section contribution point to `packages/client/ui-workspace`.
- `dsh-active-sessions` files (`package.json`, `client.js`, `index.js`, the
  patch row, locale metadata, icon, tests) — the bundle that registers the
  Active Sessions folder through that extension point.
- `apply-and-build.sh` — applies the patch (idempotently) and runs the DSH
  build from the host checkout.
- `README.md` — the bundle's behavior, requirements, and limits.

## Design agreed for this build

- **Mirror, don't move.** Active Sessions is a computed view: rows stay in
  their Workspace groups and also appear in the folder. The folder order is
  computed, so its rows are not drag-reorderable; all normal row actions still
  work.
- **Bucket by the row's primary dot.** Spinner = running (or running child)
  without a pending interaction; yellow = pending interaction; red = unread
  failure; green = other unread completion. A running Session that is waiting
  for the user is yellow, matching its row.
- **Grouped views only.** The folder is hidden in the flat list, during
  search, and in the archived-only view. An empty folder is omitted.
- **Defaults.** Expanded by default; the collapsed flag persists with the
  browser's other view state. Within a bucket: pinned first, then newest
  activity, then Session id.
- **Red failures are included** between yellow and green, as recommended.

## What was changed in DSH

`packages/client/ui-workspace` now has:

- `WorkspaceSection` / `WorkspaceSectionContext` types in
  `src/client/sections.ts`.
- `ctx.uiWorkspace.registerSection(section)` returning an idempotent disposer;
  registrations are published to the browser in `(order, registration)`
  order.
- Browser rendering of registered sections above the Workspace groups, using
  the existing `SessionNodeItem` rows and all existing row actions. Sections
  are hidden in the flat list, search, and archived-only view, and empty
  sections are omitted.
- Section-scoped row keys (`section:<id>` and `section:<id>:<sessionId>`) so
  mirrored rows do not collide with the Workspace-group rows.
- Section expansion stored under `section:<id>` in the existing
  `groupExpansion` map, defaulting to expanded; the existing
  `retainAccountKeys` pruning keeps registered section keys.
- A `rowKey` override and `dragEnabled` switch on the row components, used by
  section rows to get unique DOM keys and no drag affordance.
- Tests for the selector/candidate derivation, browser rendering, expansion
  persistence, hidden states, and service ordering/disposal, plus README
  documentation and the re-recorded bilingual README pairing hashes.

No Host service, tool, prompt, session event, or persisted file format was
added.

## Apply and build

The DSH checkout is read-only inside this agent sandbox, so the patch and
build have not been applied to the live checkout. Run this on the host:

```fish
cd /home/andrew/Projects/deepseek-harness
git apply --check /home/andrew/Code/HPE/pcai-solutions/tools/deepseek-harness/custom-plugins/dsh-active-sessions/ui-workspace-virtual-sections.patch
git apply /home/andrew/Code/HPE/pcai-solutions/tools/deepseek-harness/custom-plugins/dsh-active-sessions/ui-workspace-virtual-sections.patch
pnpm run build
```

Or, from any shell:

```sh
bash /home/andrew/Code/HPE/pcai-solutions/tools/deepseek-harness/custom-plugins/dsh-active-sessions/apply-and-build.sh
```

`pnpm run build` rebuilds the Host, Client packages, and Web shell; the
repository reports that it can take several minutes. Restart the DSH server
after the build so the running Web client serves the rebuilt
`ui-workspace` bundle.

The patch becomes an uncommitted working-tree change in the DSH checkout. A
later DSH update may overwrite or conflict with it; re-check the patch after
updating DSH and bump the bundle's `engines.dsh` range when the extension point
has been validated on the new version.

## Install the bundle

After the restart, install the local bundle:

1. Open **Plugins** and use **Add plugin** with the directory
   `/home/andrew/Code/HPE/pcai-solutions/tools/deepseek-harness/custom-plugins/dsh-active-sessions`.
2. Reload the Web page.

The bundle is a local directory; `plugin_manager install_bundle` with the same
absolute directory as the target is the equivalent tool action. The bundle's
`engines.dsh` range is `^0.3.0-rc.4`, matching the running build.

The plugin can be installed before the rebuild: until the patched
`ui-workspace` is live, its browser half logs that
`uiWorkspace.registerSection` is unavailable and stays inert.

An install attempt from this agent session was refused before changing
anything: `plugin_manager install_bundle` hit `ERR_PNPM_LOCKFILE_RENAME_FILE`
and `EBUSY` renaming the profile's `package.json` / `pnpm-lock.yaml`, which are
read-only inside the agent sandbox. The profile still has no
`dsh-active-sessions` entry; install it from the user's own shell or the
Plugins UI.

## Verification

Performed in an isolated writable copy of the DSH 0.3.0-rc.4 checkout. The
original 0.2.3-alpha.4 patch was rebased onto this tree: the source changes
still apply cleanly, and only the upstream-changed `README.i18n.yaml` pairing
was re-recorded against the 0.3.0 documentation.

- `./node_modules/.bin/vitest run packages/client/ui-workspace/tests` —
  18 files, 603 tests passed.
- `./node_modules/.bin/tsc -p tsconfig.client.json --pretty false` — passed
  (includes client tests).
- `./node_modules/.bin/oxlint -c .oxlintrc.json ...` on the changed files —
  0 warnings, 0 errors.
- `packages/client/ui-workspace` `tsdown` — built `lib/client.js` successfully
  with the new `registerSection` API present.
- `./node_modules/.bin/tsx scripts/verify-export-jsdoc.ts`,
  `scripts/verify-client-package-consumer-types.ts`,
  `scripts/verify-md-wrap.ts`, `scripts/verify-package-readme-summaries.ts`,
  and `scripts/verify-translation-pairing.ts` — passed.
- `dsh-active-sessions/test/section-check.mjs` and
  `dsh-active-sessions/test/manifest-check.mjs` — passed.
- `git apply --check` against the current 0.3.0-rc.4 checkout — passed.
- The plugin's `engines.dsh` range is now `^0.3.0-rc.4`, which accepts
  0.3.0-rc.4 and the 0.3.0 final release.

Live browser verification has **not** been done: the sandbox cannot write the
DSH checkout or restart the running Host. After applying the patch, rebuilding,
restarting, installing the bundle, and reloading, the expected visible result
is an `Active Sessions` folder above the first Workspace group containing the
current running/waiting/unread Sessions in the explained order.

## Rollback

1. Disable or remove the bundle in **Plugins**.
2. On the host checkout:

```fish
cd /home/andrew/Projects/deepseek-harness
git apply -R /home/andrew/Code/HPE/pcai-solutions/tools/deepseek-harness/custom-plugins/dsh-active-sessions/ui-workspace-virtual-sections.patch
pnpm run build
```

3. Restart DSH.
