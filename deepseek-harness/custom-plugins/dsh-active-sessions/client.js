/**
 * Active Sessions — browser half.
 *
 * Registers one virtual section with the patched ui-workspace browser. The
 * section shows every unarchived, non-blank, top-level Session that currently
 * has a non-idle primary status, ordered spinner -> yellow -> red -> green.
 * The browser supplies the candidates as SessionNodes and renders the rows
 * with its normal Session row component, so opening, renaming, forking,
 * archiving, marking read/unread, hover cards, and the row menu all behave
 * like the rest of the sidebar.
 *
 * Bucketing mirrors the browser's own status precedence so the folder order
 * always agrees with the dot already on each row:
 *   1. spinner  — no pending interaction and running (or a running child)
 *   2. yellow   — a pending interaction (approval, plan review, question)
 *   3. red      — an unread completion that failed
 *   4. green    — any other unread completion
 * Pending wins over running, running wins over an unread completion.
 *
 * The folder is a view, not a move: rows stay in their Workspace groups too.
 * Its order is computed (bucket, pinned, newest activity, id), so rows in it
 * are not drag-reorderable. A section with no rows is omitted by the browser.
 */
window.__ModuleLoader__.load({
  id: '@local/dsh-active-sessions',
  factory() {
    /** Locale namespace owned by this plugin. */
    const NS = 'active-sessions'
    const EN = { 'section.label': 'Active Sessions' }
    const ZH = { 'section.label': '活跃会话' }

    /** Display order of the primary status buckets. */
    const BUCKET = {
      running: 0,
      waiting: 1,
      failed: 2,
      unread: 3,
    }

    /**
     * Primary bucket for one Session row, or undefined when the row is idle.
     * @param {object} session - browser SessionNode.
     * @returns {number | undefined} bucket rank.
     */
    function bucketOf(session) {
      if (session.pendingInteraction !== undefined) return BUCKET.waiting
      if (session.running || session.runningSubagentCount > 0) return BUCKET.running
      if (session.completed) return session.failed ? BUCKET.failed : BUCKET.unread
      return undefined
    }

    /**
     * Select and order the Active Sessions rows.
     * @param {readonly object[]} sessions - candidates supplied by the browser.
     * @returns {string[]} selected Session ids in display order.
     */
    function activeSessions(sessions) {
      const ranked = []
      for (const session of sessions) {
        // The browser already excludes these; the guard keeps a future
        // candidate-set widening from surfacing a blank or archived row here.
        if (session.blank || session.archived) continue
        const bucket = bucketOf(session)
        if (bucket === undefined) continue
        ranked.push({ session, bucket })
      }
      ranked.sort((left, right) =>
        left.bucket - right.bucket
        || Number(right.session.pinned) - Number(left.session.pinned)
        || right.session.updatedAt - left.session.updatedAt
        || (left.session.id < right.session.id ? -1 : left.session.id > right.session.id ? 1 : 0))
      return ranked.map(({ session }) => session.id)
    }

    return {
      inject: ['uiWorkspace', 'locale'],
      apply(ctx) {
        if (typeof ctx.uiWorkspace?.registerSection !== 'function') {
          console.warn('[dsh-active-sessions] this DSH build has no uiWorkspace.registerSection; apply ui-workspace-virtual-sections.patch and rebuild the Web client.')
          return
        }
        ctx.effect(() => ctx.locale.register(NS, { en: EN, zh: ZH }), 'active-sessions: dictionaries')
        const t = ctx.locale.bind(NS)
        ctx.effect(() => ctx.uiWorkspace.registerSection({
          id: 'active-sessions',
          order: -100,
          label: () => t('section.label'),
          select: ({ sessions }) => activeSessions(sessions),
        }), 'active-sessions: virtual section')
      },
    }
  },
})
