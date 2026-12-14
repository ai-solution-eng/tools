/**
 * Account launcher — browser half.
 *
 * Takes the sidebar account seat (`settings.launcher`) and renders this
 * deployment's own menu: Settings / Feedback / Sign in, where Sign in is a
 * plain link to `loginUrl` instead of the DeepSeek cloud sign-in flow.
 *
 * Why the seat is taken rather than extended
 * ------------------------------------------
 * `settings.launcher` is a SINGLE slot: one registration renders and the rest
 * are dropped. There is no per-item extension point for the shipped menu, so
 * changing one entry's behaviour means owning the menu. The shipped occupant
 * registers at priority 0; the slot core sorts participants ascending by
 * priority and renders the first, so registering at -1 takes the seat. Lower
 * wins — this is deliberate, not a typo.
 *
 * The rest of the account feature is untouched: `settings.section`, the quota
 * notice, the models sign-in choice and the onboarding surfaces still come
 * from `ui-settings-account`. The `settings.launcher.notifications` child is
 * re-declared below so `dsh-client-ui-account-notifications` keeps a seat.
 *
 * Row config (see cordis.patch.yml):
 *   loginUrl        where the Sign in entry goes
 *   contactFormUrl  where the Feedback entry goes
 * Both are validated as http(s) and fall back to the defaults shipped in this
 * file, so a malformed patch value cannot turn a menu entry into a dead click.
 */
window.__ModuleLoader__.load({
  id: '@local/dsh-account-launcher',
  factory(require) {
    const React = require('react')
    const h = React.createElement

    /** Locale namespace owned by this plugin. */
    const NS = 'account-launcher'

    /** Fallbacks for an omitted or malformed row config. */
    const DEFAULTS = {
      loginUrl: 'https://deepseekharness.{DOMAIN}',
      contactFormUrl: 'https://github.com/ai-solution-eng/tools/tree/main/deepseek-harness',
    }

    const EN = {
      'trigger.label': 'More',
      'trigger.hint': 'Account menu',
      'settings.label': 'Settings',
      'feedback.label': 'Feedback',
      'feedback.hint': 'Open the feedback page in a new tab',
      'login.label': 'Sign in',
      'login.hint': 'Open DeepSeek Harness in a new tab',
    }

    const ZH = {
      'trigger.label': '更多',
      'trigger.hint': '账号菜单',
      'settings.label': '设置',
      'feedback.label': '意见反馈',
      'feedback.hint': '在新标签页中打开发反馈页面',
      'login.label': '登录',
      'login.hint': '在新标签页中打开 DeepSeek Harness',
    }

    /**
     * Accept only a usable absolute http(s) URL.
     *
     * `new URL()` is far too permissive for a deployment whose values are
     * templated: it accepts `https://deepseekharness.{domain}` and
     * `https://deepseekharness.${DOMAIN_NAME}` verbatim, because the platform
     * ships `${DOMAIN_NAME}` as a literal placeholder. A placeholder that
     * survives into the menu is a dead link, so a host still carrying template
     * syntax (`$`, `{`, `}`) is treated as unusable and the fallback wins.
     *
     * @param {unknown} value - candidate from the row config.
     * @param {string} fallback - value to use when `value` is unusable.
     * @returns {string} an absolute URL.
     */
    function httpUrl(value, fallback) {
      if (typeof value !== 'string' || value.trim() === '') return fallback
      try {
        const parsed = new URL(value.trim())
        if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return fallback
        if (parsed.hostname === '') return fallback
        if (/[$%{}]/.test(parsed.hostname)) return fallback
        return parsed.href
      } catch (_error) {
        /* fall through to the fallback */
      }
      return fallback
    }

    /**
     * The Feedback URL as configured on `ui-settings-account`.
     *
     * That plugin's Host half publishes its resolved `contactFormUrl` on a page
     * global for its own Client half, so both menus read one value. Returns
     * `undefined` when the plugin is absent or the global is unusable, which
     * lets the caller fall back to this bundle's own default.
     *
     * @returns {unknown} the shared feedback URL, or `undefined`.
     */
    function sharedContactFormUrl() {
      const shared = globalThis.__DSH_CONTACT_CONFIG__
      if (shared === null || typeof shared !== 'object') return undefined
      return shared.contactFormUrl
    }

    /** Stroke weight of the "medium" icon variant in the shipped set. */
    const STROKE = 1.3

    /**
     * Shared icon frame: 16px viewBox, `currentColor` stroke, no fill.
     *
     * @param {{ size?: number, children: any }} props - frame.
     */
    function Glyph(props) {
      const size = props.size === undefined ? 16 : props.size
      return h('svg', {
        viewBox: '0 0 16 16',
        width: size,
        height: size,
        fill: 'none',
        strokeWidth: STROKE,
        'aria-hidden': true,
        focusable: false,
      }, props.children)
    }

    /** Exact path data from the shipped 'settings-outline' glyph. */
    const SETTINGS_PATHS = [
      { d: 'M8 9.75012C8.9665 9.75012 9.75 8.96662 9.75 8.00012C9.75 7.03362 8.9665 6.25012 8 6.25012C7.0335 6.25012 6.25 7.03362 6.25 8.00012C6.25 8.96662 7.0335 9.75012 8 9.75012Z' },
      { d: 'M13.0107 7.79377C12.9505 7.89401 12.9205 7.94413 12.9205 7.99951C12.9205 8.0549 12.9505 8.10502 13.0106 8.20528L13.9849 9.83006C14.045 9.93029 14.0751 9.9804 14.0751 10.0358C14.0751 10.0911 14.045 10.1413 13.9849 10.2415L13.0037 11.8777C12.9468 11.9726 12.9184 12.0201 12.8725 12.0461C12.8267 12.072 12.7713 12.072 12.6607 12.072H10.6704C10.5598 12.072 10.5045 12.072 10.4586 12.098C10.4128 12.1239 10.3843 12.1714 10.3274 12.2662L9.33825 13.9142C9.28133 14.009 9.25287 14.0564 9.20703 14.0823C9.16118 14.1083 9.10588 14.1083 8.99529 14.1083H7.00486C6.89426 14.1083 6.83896 14.1083 6.79312 14.0823C6.74727 14.0564 6.71881 14.009 6.6619 13.9142L5.67273 12.2662C5.61581 12.1714 5.58735 12.1239 5.54151 12.098C5.49566 12.072 5.44036 12.072 5.32977 12.072H3.33945C3.2288 12.072 3.17347 12.072 3.12761 12.0461C3.08176 12.0201 3.0533 11.9726 2.9964 11.8777L2.0152 10.2415C1.9551 10.1413 1.92505 10.0911 1.92505 10.0358C1.92505 9.9804 1.9551 9.93029 2.0152 9.83006L2.98951 8.20528C3.04963 8.10502 3.07969 8.0549 3.07969 7.99951C3.07968 7.94413 3.04961 7.89401 2.98946 7.79377L2.01529 6.17011C1.95514 6.06987 1.92507 6.01975 1.92507 5.96437C1.92506 5.90899 1.95512 5.85886 2.01524 5.7586L2.9964 4.1224C3.0533 4.0275 3.08176 3.98005 3.12761 3.95408C3.17347 3.92811 3.2288 3.92811 3.33945 3.92811H5.32977C5.44036 3.92811 5.49566 3.92811 5.54151 3.90216C5.58735 3.87621 5.61581 3.82879 5.67273 3.73397L6.6619 2.08599C6.71881 1.99116 6.74727 1.94375 6.79312 1.9178C6.83896 1.89185 6.89426 1.89185 7.00486 1.89185H8.99529C9.10588 1.89185 9.16118 1.89185 9.20703 1.9178C9.25287 1.94375 9.28133 1.99116 9.33825 2.08599L10.3274 3.73397C10.3843 3.82879 10.4128 3.87621 10.4586 3.90216C10.5045 3.92811 10.5598 3.92811 10.6704 3.92811H12.6607C12.7713 3.92811 12.8267 3.92811 12.8725 3.95408C12.9184 3.98005 12.9468 4.0275 13.0037 4.1224L13.9849 5.7586C14.045 5.85886 14.0751 5.90899 14.0751 5.96437C14.0751 6.01975 14.045 6.06987 13.9849 6.17011L13.0107 7.79377Z', strokeMiterlimit: 10 },
    ]

    /** Exact path data from the shipped 'paper-plane-outline' glyph. */
    const FEEDBACK_PATHS = [
      { d: 'M4.74024 9.11029L1.82882 7.79865C1.75022 7.76323 1.75026 7.65161 1.82889 7.61626L12.9665 2.60943C13.0354 2.57846 13.1125 2.63213 13.1073 2.70749L12.3914 13.1388C12.3864 13.2117 12.3073 13.2548 12.2433 13.2194L6.12677 9.83657' },
      { d: 'M8.44336 11.0825L6.2832 13.2843C6.22048 13.3482 6.11182 13.3038 6.11182 13.2143V9.86772C6.11182 9.84165 6.122 9.8166 6.1402 9.79793L12.972 2.78748' },
    ]

    /** Exact path data from the shipped 'user-outline' glyph. */
    const LOGIN_PATHS = [
      { d: 'M8 8.25C9.51878 8.25 10.75 7.01878 10.75 5.5C10.75 3.98122 9.51878 2.75 8 2.75C6.48122 2.75 5.25 3.98122 5.25 5.5C5.25 7.01878 6.48122 8.25 8 8.25Z' },
      { d: 'M2.5 14.5C2.5 11.5 5.25 10.25 8 10.25C10.75 10.25 13.5 11.5 13.5 14.5' },
    ]

    /**
     * Render a path list through the shared frame.
     *
     * @param {{ paths: Array<object>, size?: number }} props - paths and size.
     */
    function StrokedGlyph(props) {
      return h(Glyph, { size: props.size },
        props.paths.map((entry, index) =>
          h('path', { key: index, d: entry.d, stroke: 'currentColor', strokeMiterlimit: entry.strokeMiterlimit })),
      )
    }

    /** Settings glyph. */
    function SettingsGlyph() {
      return h(StrokedGlyph, { paths: SETTINGS_PATHS })
    }

    /** Feedback glyph. */
    function FeedbackGlyph() {
      return h(StrokedGlyph, { paths: FEEDBACK_PATHS })
    }

    /** Sign in glyph, matching the icon the shipped account menu used for it. */
    function LoginGlyph() {
      return h(StrokedGlyph, { paths: LOGIN_PATHS })
    }

    /**
     * Ellipsis glyph: three `r=1` dots at x 3/8/13, exactly the shipped
     * `ellipsis-outline` geometry, so the trigger matches the icon set.
     */
    function MoreGlyph() {
      return h('svg', {
        viewBox: '0 0 16 16',
        width: 16,
        height: 16,
        'aria-hidden': true,
        focusable: false,
      },
        h('circle', { cx: 3, cy: 8, r: 1, fill: 'currentColor' }),
        h('circle', { cx: 8, cy: 8, r: 1, fill: 'currentColor' }),
        h('circle', { cx: 13, cy: 8, r: 1, fill: 'currentColor' }),
      )
    }

    const CSS = [
      '.dsh-account-launcher{display:flex;align-items:center;gap:2px;width:100%;box-sizing:border-box;min-width:0}',
      '.dsh-account-launcher__trigger{display:flex;align-items:center;gap:8px;box-sizing:border-box;',
      'flex:1 1 auto;justify-content:flex-start;',
      'border:0;background:transparent;border-radius:var(--dsw-radius-md,8px);',
      'color:var(--dsw-alias-label-primary);font:inherit;font-size:14px;line-height:22px;',
      'cursor:pointer;min-height:34px;padding:6px 8px;margin:0 2px;min-width:0;',
      'transition:background .15s ease}',
      '.dsh-account-launcher__trigger:hover{background:var(--dsw-alias-bg-layer-2)}',
      '.dsh-account-launcher__trigger:focus-visible{outline:2px solid var(--dsw-alias-brand-primary);outline-offset:-2px}',
      '.dsh-account-launcher__trigger[data-collapsed=true]{flex:0 0 auto;width:36px;height:36px;justify-content:center;padding:0;margin:0}',
      '.dsh-account-launcher__label{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}',
      '.dsh-account-launcher__glyph{display:inline-flex;align-items:center;justify-content:center;flex:none}',
      '.dsh-account-launcher__menu{position:fixed;z-index:1100;box-sizing:border-box;min-width:208px;',
      'max-width:calc(100vw - 24px);padding:6px;margin:0;list-style:none;',
      'border-radius:var(--dsw-radius-lg,12px);background:var(--dsw-specific-menu,var(--dsw-alias-bg-layer-2));',
      'box-shadow:var(--dsw-elevation-prominent)}',
      '.dsh-account-launcher__item{display:flex;align-items:center;gap:10px;width:100%;box-sizing:border-box;',
      'border:0;background:transparent;border-radius:var(--dsw-radius-md,8px);',
      'color:var(--dsw-alias-label-primary);font:inherit;font-size:14px;line-height:22px;',
      'text-align:left;cursor:pointer;padding:6px 8px}',
      '.dsh-account-launcher__item:hover{background:var(--dsw-alias-interactive-bg-hover)}',
      '.dsh-account-launcher__item:focus-visible{outline:2px solid var(--dsw-alias-brand-primary);outline-offset:-2px}',
      '.dsh-account-launcher__shortcut{margin-left:auto;color:var(--dsw-alias-label-tertiary);',
      'font-size:12px;font-variant-numeric:tabular-nums}',
    ].join('')

    /**
     * One menu row.
     *
     * @param {{ label: string, hint?: string, Glyph: Function, shortcut?: string, onSelect: Function }} props - row.
     */
    function Row(props) {
      return h('li', { role: 'none' },
        h('button', {
          type: 'button',
          role: 'menuitem',
          className: 'dsh-account-launcher__item',
          title: props.hint,
          onClick: props.onSelect,
        },
          h('span', { className: 'dsh-account-launcher__glyph' }, h(props.Glyph)),
          h('span', null, props.label),
          props.shortcut === undefined
            ? null
            : h('span', { className: 'dsh-account-launcher__shortcut' }, props.shortcut),
        ),
      )
    }

    /**
     * The launcher row plus its popup menu.
     *
     * The menu is positioned `fixed` from the trigger's viewport rect: the
     * sidebar clips its own overflow, and a portal is not needed because a
     * fixed box escapes that clipping on its own.
     *
     * @param {object} props - slot props.
     */
    function AccountLauncher(props) {
      const t = typeof props.t === 'function' ? props.t : (key) => key
      const wide = props.wide !== false
      const urls = props.urls
      const rootRef = React.useRef(null)
      const triggerRef = React.useRef(null)
      const [open, setOpen] = React.useState(false)
      const [anchor, setAnchor] = React.useState(null)

      const close = React.useCallback((returnFocus) => {
        setOpen(false)
        setAnchor(null)
        if (returnFocus === true) triggerRef.current?.focus()
      }, [])

      const toggle = React.useCallback(() => {
        const element = triggerRef.current
        if (element === null) return
        if (open) {
          close(true)
          return
        }
        const rect = element.getBoundingClientRect()
        const width = 208
        setAnchor({
          left: Math.max(8, Math.min(rect.left, window.innerWidth - width - 8)),
          bottom: Math.max(8, window.innerHeight - rect.top + 8),
        })
        setOpen(true)
      }, [open, close])

      React.useEffect(() => {
        if (!open) return undefined
        const onPointerDown = (event) => {
          const target = event.target
          if (rootRef.current?.contains(target) === true) return
          if (target instanceof Element && target.closest('.dsh-account-launcher__menu') !== null) return
          close(false)
        }
        const onKeyDown = (event) => {
          if (event.key === 'Escape') {
            event.preventDefault()
            close(true)
          }
        }
        const dismiss = () => close(false)
        document.addEventListener('pointerdown', onPointerDown, true)
        document.addEventListener('keydown', onKeyDown)
        window.addEventListener('resize', dismiss)
        window.addEventListener('scroll', dismiss, true)
        return () => {
          document.removeEventListener('pointerdown', onPointerDown, true)
          document.removeEventListener('keydown', onKeyDown)
          window.removeEventListener('resize', dismiss)
          window.removeEventListener('scroll', dismiss, true)
        }
      }, [open, close])

      const openExternal = React.useCallback((url) => {
        close(false)
        window.open(url, '_blank', 'noopener,noreferrer')
      }, [close])

      const shortcut = props.settingsShortcut
      const shortcutLabel = Array.isArray(shortcut?.keys) ? shortcut.keys.join('+') : undefined

      return h(React.Fragment, null,
        h('style', { key: 'css' }, CSS),
        wide
          ? props.renderSlot('settings.launcher.notifications', {
            active: true,
            openAccount: () => props.openSettings?.('account'),
          })
          : null,
        h('div', { key: 'row', className: 'dsh-account-launcher', ref: rootRef },
          h('button', {
            ref: triggerRef,
            type: 'button',
            className: 'dsh-account-launcher__trigger',
            'data-collapsed': !wide,
            'aria-label': t('trigger.hint'),
            'aria-haspopup': 'menu',
            'aria-expanded': open,
            title: t('trigger.hint'),
            onClick: toggle,
          },
            h('span', { className: 'dsh-account-launcher__glyph' }, h(MoreGlyph)),
            wide ? h('span', { className: 'dsh-account-launcher__label' }, t('trigger.label')) : null,
          ),
        ),
        open && anchor !== null
          ? h('ul', {
            key: 'menu',
            role: 'menu',
            className: 'dsh-account-launcher__menu',
            'aria-label': t('trigger.hint'),
            style: { left: anchor.left, bottom: anchor.bottom },
          },
            h(Row, {
              key: 'settings',
              label: t('settings.label'),
              Glyph: SettingsGlyph,
              shortcut: shortcutLabel,
              onSelect: () => {
                close(false)
                props.openSettings?.()
              },
            }),
            h(Row, {
              key: 'feedback',
              label: t('feedback.label'),
              hint: t('feedback.hint'),
              Glyph: FeedbackGlyph,
              onSelect: () => openExternal(urls.contactFormUrl),
            }),
            h(Row, {
              key: 'login',
              label: t('login.label'),
              hint: t('login.hint'),
              Glyph: LoginGlyph,
              onSelect: () => openExternal(urls.loginUrl),
            }),
          )
          : null,
      )
    }

    return {
      inject: ['slots', 'locale'],
      apply(ctx, config = {}) {
        const urls = {
          loginUrl: httpUrl(config.loginUrl, DEFAULTS.loginUrl),
          // The Feedback URL is owned by `ui-settings-account.config.contactFormUrl`,
          // which the Host publishes on this global for its own Client half. Reading
          // it here keeps ONE source of truth: change that row and both menus follow.
          // A value on this row still wins, for a deliberate divergence.
          contactFormUrl: httpUrl(
            config.contactFormUrl,
            httpUrl(sharedContactFormUrl(), DEFAULTS.contactFormUrl),
          ),
        }
        ctx.effect(() => ctx.locale.register(NS, { en: EN, zh: ZH }), 'account-launcher: dictionaries')
        ctx.slots.inject('settings.launcher', () => ctx.slots.register({
          name: 'settings.launcher',
          // Lower priority wins a single slot; the shipped occupant sits at 0.
          priority: -1,
          locale: NS,
          // Re-declared so the notifications bell keeps a seat under this menu.
          children: {
            'settings.launcher.notifications': { kind: 'single', scope: 'root' },
          },
          inject: () => ({ urls }),
        }, AccountLauncher))
      },
    }
  },
})
