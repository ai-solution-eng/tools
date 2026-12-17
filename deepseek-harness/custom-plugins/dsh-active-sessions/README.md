# Active Sessions folder

Adds a computed **Active Sessions** folder above the Workspace groups in the
DSH sidebar. It collects every unarchived, non-blank, top-level Session that
currently has a non-idle status, ordered by the same primary status its row
dot already shows:

| Order | Bucket | Row dot | When |
|---|---|---|---|
| 1 | Running | spinner | no pending interaction, and running or has a running child |
| 2 | Waiting | yellow | a pending interaction (approval, plan review, question) |
| 3 | Failed | red | an unread completion that failed |
| 4 | Unread | green | any other unread completion |

Within a bucket, pinned Sessions come first, then newest activity, then
Session id. The folder is a view: selected Sessions also remain in their
Workspace groups, and rows inside the folder are not drag-reorderable. Normal
row actions (open, rename, fork, archive, mark read/unread, hover card, menu)
still work. The browser omits the folder when it has no rows, in the flat
list, while searching, and in the archived-only view. It defaults to expanded
and remembers its collapsed state with the browser's other view preferences.

## Requirements

This bundle needs the `ui-workspace` virtual-sections contribution point. The
shipped DSH 0.3.0-rc.4 sidebar has no section API, so apply
`./ui-workspace-virtual-sections.patch` to the DSH checkout and rebuild the
Web client before using this bundle. On an unpatched build the browser half
logs one console warning and stays inert; it does not take the sidebar down.

## Install

1. Apply the patch and rebuild DSH (see `SETUP.md`).
2. Restart DSH so the rebuilt client is served.
3. In **Plugins**, use **Add plugin** and choose this directory, or install it
   from the host shell with `plugin_manager install_bundle` using the absolute
   directory as the target.
4. Reload the Web page. The folder appears whenever at least one Session is
   running, waiting, or unread.

## Behaviour details

- Primary-status precedence matches the row presentation: pending interaction
  beats running, running beats an unread completion, and a failed unread
  completion is red. A Session that is both running and waiting appears in the
  yellow bucket, not the spinner bucket, because that is what its row dot
  shows.
- "Unread" is the existing Host reading-reminder state (`completionUnread`),
  not a separate plugin state. Opening the Session (while visible and
  focused), archiving it, or marking it read removes it from the green/red
  buckets. Manual "Mark as unread" also puts it back.
- The folder's rows are distinct rows from the Workspace-group rows, with
  section-scoped DOM keys, so the same Session can be shown in both places
  without key collisions.
- Pending interactions, read state, and running state come from DSH itself;
  the plugin owns only the selection and ordering rule. No Host service, tool,
  or session event is added.

## Limits

- Reading state lives in Host memory in DSH 0.3.0-rc.4 and resets on a Host
  restart; this folder inherits that limit, so unread reminders disappear
  after a restart.
- The folder is disabled in the flat list, search results, and the
  archived-only view. It intentionally shows only unarchived Sessions.
- A future ui-workspace change to the candidate fields could require updating
  this plugin; it reads `pendingInteraction`, `running`,
  `runningSubagentCount`, `completed`, `failed`, `pinned`, `blank`, and
  `archived` from `SessionNode`.
- The `engines.dsh` range is pinned to the patched 0.3.0-rc.4 line. Reapply
  the patch and re-check the plugin after a DSH upgrade; if the extension
  point changes, the browser half reports the missing API rather than failing
  silently.

## Checks

Run the offline checks from this directory:

```sh
node test/section-check.mjs
node test/manifest-check.mjs
```

The section check loads the real `client.js`, applies it to a fake Cordis
context, and verifies the bucket order, tie-breaking, pinned ordering,
blank/archived guards, locale labels, disposal, and the missing-API warning.
The manifest check validates the bundle metadata, locale metadata, icon, and
patch row.
