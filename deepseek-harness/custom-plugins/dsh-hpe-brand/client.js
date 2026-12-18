/**
 * HPE brand — browser half.
 *
 * Restyles the Harness Web UI in HPE terms, using the HPE operations UI
 * (the Prometheus MCP "Ops Timeline" page) as the design reference:
 *
 *   accent        HPE green replaces the neutral accent and the DeepSeek blue:
 *                 the primary button, switches, checkboxes, the spinner, focus
 *                 rings, links, the selection wash, the slot caret and the dock
 *                 drop hint. Fills use #01a982 (the reference UI's `--hpe`);
 *                 anything that carries or sits under text uses the text-grade
 *                 step #017a5e, and dark mode uses the brighter #02c99a.
 *   brand mark    The HPE element — a sheared parallelogram, the same geometry
 *                 the reference UI draws with clip-path — replaces the fish in
 *                 the sidebar brand row (expanded and collapsed rail) and
 *                 before the blank-session headline.
 *   wordmark      "AI Agent Harness" with the product word in HPE green,
 *                 mirroring the reference header's `<b>Product</b>` treatment.
 *
 * Three mechanisms, all sanctioned extension points:
 *
 *   1. `ctx.theme.overrideTokens(source, tokens)` stacks a *token layer* over
 *      the active theme. Only the tokens named below change; the base light and
 *      dark palettes stay untouched, the layer composes with other layers
 *      (later wins per token) and removing it restores what it covered. Each
 *      token carries its own light and dark value, so no scheme sniffing.
 *   2. `sidebar.brand.mark` / `sidebar.brand.name` / `conversation.hero.brand.mark`
 *      are SINGLE slots declared by the sidebar and conversation packages for
 *      exactly this purpose. A single slot renders one occupant and the first
 *      registration wins; replacing it leaves the surrounding chrome (the
 *      new-session button, the collapsed rail, the hero layout) alone.
 *   3. Styles ride along as a `<style>` element inside the rendered component,
 *      so unmounting the occupant removes them; colours come from
 *      `--dsw-alias-*` tokens, so light/dark and theme changes follow.
 *
 * The tab icon and tab title are two small, disposable document-head effects:
 *
 *   favicon       every `<link rel="icon">` is pointed at the HPE element.
 *   tab title     DSH bakes its product title into the client bundle at build
 *                 time (`process.env.DSH_CLIENT_TITLE`, compiled to
 *                 `DeepSeek Harness` here); this deployed image is immutable,
 *                 so the plugin rewrites the trailing product title in
 *                 `document.title` at runtime and observes `<head>` so a later
 *                 DocumentTitle render is branded too. Session titles keep
 *                 their prefix (`<session> — AI Agent Harness`). If a future
 *                 build sets `DSH_CLIENT_TITLE=AI Agent Harness`, the rewrite
 *                 is a no-op. The compile-time setting is the durable upstream
 *                 route; this is the no-rebuild/no-restamp route.
 *
 * The wordmark words are proper nouns and stay untranslated in every locale,
 * which is why this module registers no locale dictionary — the Plugin Manager
 * metadata in `locale/*.json` is separate from runtime text.
 *
 * Outside the component, the only DOM writes are the document's favicon link
 * and its title; no app root or another plugin's markup is touched.
 */
window.__ModuleLoader__.load({
  id: '@local/dsh-hpe-brand',
  factory(require) {
    const React = require('react')
    const h = React.createElement

    /** Package id, reused as the theme-layer source name. */
    const PACKAGE = '@local/dsh-hpe-brand'

    /**
     * HPE brand greens, taken from the reference operations UI: `--hpe` and
     * `--accent` are #01a982, `--accent-2` is #02c99a. #017a5e is the
     * text-grade step of the same hue — #01a982 reaches only 3:1 on white,
     * which is fine for a fill, a ring or a graphic but thin for lettering and
     * for a white label on top of it, so anything that carries or sits under
     * text uses the deeper step (5.3:1). #e6f7f1 / #123a30 are the pale and
     * dark tints of the same green, used for the "business" selection wash.
     */
    const GREEN = '#01a982'
    const GREEN_BRIGHT = '#02c99a'
    const GREEN_INK = '#017a5e'
    const GREEN_WASH = '#e6f7f1'
    const GREEN_WASH_DARK = '#123a30'

    /**
     * The accent tokens, each with its light and dark value.
     *
     * - `brand-primary` is the bright brand green: the brand mark, switches,
     *   checkbox accent and the loading spinner.
     * - `brand-primary-new-colorprimary-new-color` is the blue accent used by
     *   the slot caret and the dock drop hint; left alone it would reintroduce
     *   a second accent colour.
     * - `brand-text` is the palette's brand-coloured-text alias, used by the
     *   wordmark, so lettering carries the deeper green.
     * - `button-primary-fill` is the primary button's fill. It is overridden
     *   *separately* from `brand-primary` because its label is white: the
     *   bright green under white is 3:1, the text-grade green is 5.3:1, and
     *   the shared `label-primary-foreground` token cannot be flipped to dark
     *   ink without also inverting the contrast button.
     * - `button-primary-hover` must move with the fill, or the hover state
     *   falls back to the neutral palette and the button turns grey.
     * - `state-business-primary` is the focus ring and the interactive accent
     *   (it paints ~90 focus outlines and the border/colour of selected
     *   controls), so leaving it blue would leave the app half-rebranded.
     * - `link` colours every link.
     * - `state-business-tertiary` is the pale selection wash behind the hero
     *   badge and selected rows.
     */
    const TOKENS = {
      '--dsw-alias-brand-primary': { light: GREEN, dark: GREEN_BRIGHT },
      '--dsw-alias-brand-primary-new-colorprimary-new-color': { light: GREEN, dark: GREEN_BRIGHT },
      '--dsw-alias-brand-text': { light: GREEN_INK, dark: GREEN_BRIGHT },
      '--dsw-alias-button-primary-fill': { light: GREEN_INK, dark: GREEN_BRIGHT },
      '--dsw-alias-button-primary-hover': { light: GREEN, dark: GREEN },
      '--dsw-alias-state-business-primary': { light: GREEN_INK, dark: GREEN_BRIGHT },
      '--dsw-alias-link': { light: GREEN_INK, dark: GREEN_BRIGHT },
      '--dsw-alias-state-business-tertiary': { light: GREEN_WASH, dark: GREEN_WASH_DARK },
    }

    const CSS = [
      /* The wordmark sits inside the sidebar's 24px brand-name box, which
         already supplies 18px/600 type; only the two-tone colouring, the
         inline rhythm and the overflow behaviour are ours.

         "AI Agent Harness" is longer than the shipped wordmark, so BOTH words
         carry `min-width:0` and ellipsise on their own. Without that, the
         neutral span keeps `min-width:auto`, refuses to shrink, and the host's
         own `overflow:hidden` cuts it mid-glyph once the accent word has
         collapsed — the one ugly case. Now the two spans share the squeeze
         proportionally and each end in an ellipsis, so a narrow sidebar
         degrades instead of clipping. The seat is hidden entirely in the
         collapsed rail, so this is only the 264px-and-narrower case. */
      '.dsh-hpe-brand{display:inline-flex;align-items:center;gap:.28em;min-width:0;white-space:nowrap}',
      '.dsh-hpe-brand__product{color:var(--dsw-alias-label-primary);min-width:0;',
      'overflow:hidden;text-overflow:ellipsis}',
      '.dsh-hpe-brand__accent{color:var(--dsw-alias-brand-text);min-width:0;',
      'overflow:hidden;text-overflow:ellipsis}',
    ].join('')

    /* --- the tab icon ----------------------------------------------------
       The browser fetches the favicon from the page's own <link rel="icon">;
       a client plugin can swap it because it runs in the document. The icon
       is the same HPE element the sidebar mark draws (same geometry, same
       HPE green), as an inline SVG data URI so it needs no asset route. */
    const FAVICON_MARK = 'M6.9 1 H22.1 L17.1 23 H1.9 Z'
    const FAVICON_HREF = 'data:image/svg+xml,' + encodeURIComponent(
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">' +
      '<path d="' + FAVICON_MARK + '" fill="' + GREEN + '"/></svg>')

    /**
     * Point every <link rel="icon"> at the HPE element, returning a disposer
     * that puts the shipped favicons back. If the page has no icon link yet,
     * one is created and removed again on dispose.
     */
    function installFavicon() {
      if (typeof document === 'undefined' || !document.head) return () => {}
      const links = Array.from(document.head.querySelectorAll('link[rel~="icon"]'))
      const saved = links.map((link) => link.getAttribute('href'))
      if (links.length === 0) {
        const link = document.createElement('link')
        link.setAttribute('rel', 'icon')
        link.setAttribute('type', 'image/svg+xml')
        link.setAttribute('href', FAVICON_HREF)
        document.head.appendChild(link)
        return () => { if (link.parentNode) link.parentNode.removeChild(link) }
      }
      for (const link of links) {
        link.setAttribute('type', 'image/svg+xml')
        link.setAttribute('href', FAVICON_HREF)
      }
      return () => {
        links.forEach((link, i) => {
          if (saved[i] === null) link.removeAttribute('href')
          else link.setAttribute('href', saved[i])
          link.setAttribute('type', 'image/x-icon')
        })
      }
    }

    /* --- the tab title ----------------------------------------------------
       DSH's DocumentTitle renders `productTitle` or `<session> — productTitle`.
       The product title is a build-time string in the shipped client bundle
       (`DeepSeek Harness` in this image), not a slot or a locale key. Rewrite
       only the trailing product title, so a session prefix survives and a
       future build that already names the product "AI Agent Harness" is left
       alone. The DSH local-build fallback is covered too. */
    const BRAND_TITLE = 'AI Agent Harness'
    const SHIPPED_TITLES = ['DeepSeek Harness', 'DSH Local Build']

    /**
     * @param {string} title - current document.title.
     * @returns {string} the title with a shipped product suffix branded.
     */
    function retitle(title) {
      for (const shipped of SHIPPED_TITLES) {
        if (title.endsWith(shipped)) return title.slice(0, -shipped.length) + BRAND_TITLE
      }
      return title
    }

    /**
     * Brand `document.title` and keep it branded across DocumentTitle renders.
     * The observer watches `<head>` (text and child changes), ignores our own
     * write, and is disconnected on dispose; disposing restores the last raw
     * title when it is still the one we wrote.
     * @returns {() => void} disposer.
     */
    function installTitle() {
      if (typeof document === 'undefined' || !document.head || typeof document.title !== 'string') return () => {}
      let lastRaw = document.title
      let lastApplied = null
      let disposed = false
      const enforce = () => {
        if (disposed) return
        const current = document.title
        // Our own document.title write surfaces as a head mutation; do not
        // treat the branded string as the new raw value.
        if (lastApplied !== null && current === lastApplied) return
        lastRaw = current
        const next = retitle(current)
        if (next === current) {
          lastApplied = null
          return
        }
        lastApplied = next
        document.title = next
      }
      enforce()
      let observer = null
      if (typeof MutationObserver === 'function') {
        observer = new MutationObserver(enforce)
        observer.observe(document.head, { childList: true, subtree: true, characterData: true })
      }
      return () => {
        disposed = true
        if (observer !== null) observer.disconnect()
        if (lastApplied !== null && document.title === lastApplied) document.title = lastRaw
      }
    }

    /**
     * The HPE element: a parallelogram with the top edge shifted right by a
     * quarter of its width. Geometry is the reference UI's clip-path
     * (`polygon(25% 0%, 100% 0%, 75% 100%, 0% 100%)`) expressed on a 24-unit
     * viewBox, so one drawing serves every requested size.
     *
     * The ink is inset one unit: the fish it replaces carries its own margins
     * inside the 24px seat, and a full-bleed slab would read larger than the
     * mark beside it.
     *
     * The fill is set as a *style* property, not the `fill` presentation
     * attribute: a presentation attribute does not parse `var()`, so
     * `fill="var(--x)"` paints black, while `style="fill:var(--x)"` resolves.
     *
     * @param {{ size?: number, className?: string }} props - slot owner props:
     *   `size` is the requested square edge, `className` the host's own
     *   geometry class (the hero passes one; the sidebar passes none).
     */
    function HpeMark(props) {
      const edge = typeof props.size === 'number' && props.size > 0 ? props.size : 24
      return h('svg', {
        className: props.className,
        viewBox: '0 0 24 24',
        width: edge,
        height: edge,
        'aria-hidden': true,
        focusable: false,
        style: { display: 'block', flex: 'none', overflow: 'visible' },
      }, h('path', {
        d: 'M6.9 1 H22.1 L17.1 23 H1.9 Z',
        style: { fill: 'var(--dsw-alias-brand-primary)' },
      }))
    }

    /**
     * The product wordmark beside the sidebar mark.
     *
     * The sidebar declares the seat and supplies the type (18px/600, 24px
     * line); this only splits the product name into a neutral lead — the
     * "AI Agent" qualifier — and an HPE-green product word, the way the
     * reference header sets its product line. It is not interactive — the
     * surrounding brand row is the new-session button and keeps its own
     * behaviour.
     */
    function HpeWordmark() {
      return h(React.Fragment, null,
        h('style', { key: 'css' }, CSS),
        h('span', { key: 'wordmark', className: 'dsh-hpe-brand' },
          h('span', { className: 'dsh-hpe-brand__product' }, 'AI Agent'),
          h('span', { className: 'dsh-hpe-brand__accent' }, 'Harness'),
        ),
      )
    }

    return {
      /* `slots` is the hard dependency. The theme service is looked up at
         apply time instead of being declared here: a hard `theme` entry leaves
         the whole plugin pending — and therefore silent — if the service is
         missing or later than this row. */
      inject: ['slots'],
      apply(ctx) {
        /* Register the seats FIRST, so nothing that follows can keep them off
           the page. */
        ctx.slots.inject('sidebar.brand.mark', () =>
          ctx.slots.register({ name: 'sidebar.brand.mark' }, HpeMark))

        ctx.slots.inject('sidebar.brand.name', () =>
          ctx.slots.register({ name: 'sidebar.brand.name' }, HpeWordmark))

        ctx.slots.inject('conversation.hero.brand.mark', () =>
          ctx.slots.register({ name: 'conversation.hero.brand.mark' }, HpeMark))

        /* The tab icon and tab title. Labelled and disposable like the accent
           layer: an unload (or HMR reload) restores the favicons and the raw
           title that shipped. */
        if (typeof document !== 'undefined' && document.head) {
          ctx.effect(() => installFavicon(), 'hpe-brand: favicon')
          if (typeof document.title === 'string') {
            ctx.effect(() => installTitle(), 'hpe-brand: document title')
          }
        }

        /* The accent layer, attached last and without a throw path: the service
           is read straight off the context, and only a service that actually
           implements overrideTokens installs the layer. Disposing the effect —
           plugin unload, or a reload through HMR — restores the palette
           underneath. */
        const attach = (theme) => {
          if (theme === undefined || theme === null || typeof theme.overrideTokens !== 'function') return
          ctx.effect(() => theme.overrideTokens(PACKAGE, TOKENS), 'hpe-brand: accent tokens')
        }
        const theme = typeof ctx.get === 'function' ? ctx.get('theme') : undefined
        if (theme !== undefined) {
          attach(theme)
        } else if (typeof ctx.inject === 'function') {
          ctx.inject(['theme'], (themed) => attach(themed.theme))
        }
      },
    }
  },
})
