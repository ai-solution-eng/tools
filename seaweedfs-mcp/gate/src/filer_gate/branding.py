"""HPE branding for the SeaweedFS filer UI — injected, never forked.

The filer web UI ships as an upstream container image; re-branding it by
patching the image would mean owning a fork of every SeaweedFS release.  So
the gate injects a slim, self-contained top bar into HTML responses on the
way through (``GATE_BRANDING_ENABLED=1``):

* **HTML only, uncompressed only.**  ``GET`` 2xx responses whose
  ``Content-Type`` is ``text/html`` and whose body carries no
  ``Content-Encoding`` (or ``identity``).  A gzip/br body is passed through
  untouched rather than decompressed: re-compressing it would cost CPU on
  every page and risk changing bytes the filer itself compressed.
* **Bounded.**  Bodies at/above ``GATE_BRANDING_INJECT_MAX_BYTES`` (default
  1 MiB) are streamed straight through — the proxy buffers at most that much,
  and only for a response it is allowed to rewrite.
* **Never breaks a page.**  The bar is inserted after the first ``<body...>``
  tag (prepended when there is none); if anything at all fails, the original
  body is returned unchanged.  The bar is inline CSS + inline markup with no
  external requests, so it renders behind any filer CSP that allows inline
  styles and is merely unstyled where one does not.

Theme (``GATE_BRANDING_THEME``, default ``auto``) rides the same seam: one
extra inline ``<style>`` + ``<script>`` block injected immediately before
``</head>`` so the pre-paint resolver runs before the filer stylesheet can
flash the wrong scheme.  The contract is the fleet's, copied from
MultimodalRAG's ``templates/access.html`` (SQLhandler and PCAI_LLM follow it):
``data-theme`` on ``<html>`` with ``auto``/``light``/``dark``, localStorage
key literally ``theme`` (so a choice carries across fleet apps on the same
origin family), ``data-theme-btn`` buttons, and the three-block CSS shape.
"""

from __future__ import annotations

import html
import re

from filer_gate.config import THEME_AUTO, THEME_DARK, THEME_LIGHT, Settings

#: First ``<body ...>`` opening tag — where the bar is inserted.
_BODY_TAG_RE = re.compile(rb"<body\b[^>]*>", re.IGNORECASE)

#: First ``</head>`` (case-insensitive) — where the theme payload is inserted.
_HEAD_END_RE = re.compile(rb"</head\s*>", re.IGNORECASE)

#: Fleet-wide sign-out path (``/__gate/logout`` is the gate-local alias).
LOGOUT_PATH = "/oauth/logout"

#: Statuses whose bodies are never rewritten (no body / partial content).
_UNREWRITABLE_STATUSES = frozenset({204, 205, 206, 304})

#: Theme values a deployment may pin as the first-visit default.
_THEME_DEFAULTS = (THEME_AUTO, THEME_LIGHT, THEME_DARK)

#: The fleet palette + the upstream overrides.
#:
#: Upstream selectors targeted (Bootstrap-3-era SeaweedFS filer UI,
#: ``weed/server/filer_ui/filer.html`` @ 4.55): ``body``/``html``,
#: ``.navbar``/``.navbar-default``/``.navbar-brand``/``.navbar-nav>li>a``/
#: ``.navbar-toggle``, ``table``/``.table``/``thead``/``th``/``td``/``tr``/
#: ``.table-striped>tbody>tr:nth-of-type(odd)``, ``a``/``a:hover``,
#: ``.btn``/``.btn-default``/``.btn-primary``, ``.form-control``/``input``/
#: ``select``/``textarea``, ``pre``/``code``, ``.breadcrumb``,
#: ``.dropdown-menu``, ``.alert``, ``.panel``/``.panel-default``/
#: ``.panel-heading``/``.panel-body``, ``hr``.  Declarations carry
#: ``!important`` so they win over bootstrap's class specificity without
#: reproducing every compound selector; a SeaweedFS bump means re-checking
#: this list against the new markup.
# (A join, not one giant f-string: the CSS has no interpolation and staying
# line-per-rule keeps the selector list reviewable.)
_THEME_CSS = "".join(  # noqa: FLY002
    [
        (
            "/* SeaweedFS filer UI (Bootstrap 3, filer.html @4.55) selectors — re-check on a "
            "SeaweedFS bump. auto = the OS scheme; data-theme is NOT binary. */"
        ),
        (
            ':root,:root[data-theme="light"]{color-scheme:light;--bg:#f4f6f9;--panel:#fff;'
            "--panel-2:#eef0f5;--border:#d1d5db;--fg:#1f2937;--muted:#6b7280;--accent:#01a982;"
            "--accent-hover:#02c99a}"
        ),
        (
            '@media (prefers-color-scheme:dark){:root[data-theme="auto"]{color-scheme:dark;'
            "--bg:#0b0e14;--panel:#161a24;--panel-2:#1e2432;--border:#2a3142;--fg:#e0e4ed;"
            "--muted:#8891a8;--accent:#01a982;--accent-hover:#02c99a}}"
        ),
        (
            ':root[data-theme="dark"]{color-scheme:dark;--bg:#0b0e14;--panel:#161a24;'
            "--panel-2:#1e2432;--border:#2a3142;--fg:#e0e4ed;--muted:#8891a8;--accent:#01a982;"
            "--accent-hover:#02c99a}"
        ),
        "html,body{background:var(--bg)!important;color:var(--fg)!important}",
        (
            ".navbar,.navbar-default,.panel,.panel-default,.panel-heading,.panel-body,"
            ".dropdown-menu,table,.table{background:var(--panel)!important;color:var(--fg)!important;"
            "border-color:var(--border)!important}"
        ),
        ".navbar-brand,.navbar-nav>li>a{color:var(--fg)!important}",
        (
            ".navbar-nav>li>a:hover,.navbar-nav>li>a:focus{background:var(--panel-2)!important;"
            "color:var(--accent)!important}"
        ),
        "a{color:var(--accent)!important}a:hover,a:focus{color:var(--accent-hover)!important}",
        (
            "thead,th,.btn,.btn-default,.breadcrumb,.alert,pre,code{background:var(--panel-2)!important;"
            "color:var(--fg)!important;border-color:var(--border)!important}"
        ),
        "td,tr{border-color:var(--border)!important}",
        ".table-striped>tbody>tr:nth-of-type(odd){background:var(--panel-2)!important}",
        (".btn-primary{background:var(--accent)!important;border-color:var(--accent)!important;color:#fff!important}"),
        (
            ".form-control,input,select,textarea{background:var(--panel)!important;"
            "color:var(--fg)!important;border-color:var(--border)!important}"
        ),
        ".breadcrumb>li>a{color:var(--accent)!important}",
        ".dropdown-menu>li>a{color:var(--fg)!important}",
        (
            ".dropdown-menu>li>a:hover,.dropdown-menu>li>a:focus{background:var(--panel-2)!important;"
            "color:var(--accent)!important}"
        ),
        "hr{border-color:var(--border)!important}",
    ]
)


def render_theme_head(settings: Settings) -> str:
    """The fleet ``data-theme`` payload: ONE inline ``<style>`` + ``<script>``.

    Copied from MultimodalRAG's ``templates/access.html`` (the fleet
    reference; SQLhandler and PCAI_LLM follow it):

    * the script runs in ``<head>`` BEFORE first paint, reads localStorage key
      literally ``theme`` and applies ``document.documentElement[data-theme]``
      — this is what prevents a light flash before the stylesheet paints;
    * ``auto`` is the fallback, and ``GATE_BRANDING_THEME`` becomes the default
      for a visitor with no saved choice;
    * ``[data-theme-btn]`` buttons are wired on DOMContentLoaded, get an
      ``on`` class + ``aria-pressed`` for the active state, and persist the
      choice;
    * a ``prefers-color-scheme`` change listener re-applies while the mode is
      ``auto`` (the palette itself is pure CSS, so nothing else needs a
      re-render);
    * the CSS keeps the reference shape — light on ``:root``/
      ``[data-theme=light]``, dark under a ``prefers-color-scheme: dark``
      media query for ``[data-theme=auto]``, and dark pinned for
      ``[data-theme=dark]``.

    Returns ``""`` when theming is off (``GATE_BRANDING_THEME=off`` or
    branding disabled), so the output stays byte-identical to a gate without
    the feature.  The only interpolated value is the validated default theme —
    one of three literals — so no user-controlled text can reach the payload.
    """
    if not settings.theme_injection_enabled:
        return ""
    default = settings.branding_theme if settings.branding_theme in _THEME_DEFAULTS else THEME_AUTO
    # A join (not an f-string): the script is mostly JS braces, and doubling
    # every one of them would make it unreadable.
    script = "".join(  # noqa: FLY002
        [
            "<script>(function(){var K='theme',DFLT='",
            default,
            "',D=document.documentElement,B;",
            "function norm(t){return t==='light'||t==='dark'?t:'auto'}",
            "function paint(){var v=D.getAttribute('data-theme')||DFLT;if(!B)return;",
            "for(var i=0;i<B.length;i++){var on=B[i].getAttribute('data-theme-btn')===v;",
            "B[i].classList.toggle('on',on);B[i].setAttribute('aria-pressed',on?'true':'false')}}",
            "function apply(t){t=norm(t);D.setAttribute('data-theme',t);",
            "try{localStorage.setItem(K,t)}catch(e){}paint()}",
            "var t=DFLT;try{t=norm(localStorage.getItem(K)||DFLT)}catch(e){}",
            "D.setAttribute('data-theme',t);",
            "document.addEventListener('DOMContentLoaded',function(){",
            "B=document.querySelectorAll('[data-theme-btn]');",
            "for(var i=0;i<B.length;i++){B[i].addEventListener('click',function(){",
            "apply(this.getAttribute('data-theme-btn'))})}paint();",
            "try{window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change',",
            "function(){if((D.getAttribute('data-theme')||DFLT)==='auto')apply('auto')})}catch(e){}})}",
            ")();</script>",
        ]
    )
    return script + f"<style>{_THEME_CSS}</style>"


def render_bar(settings: Settings, *, show_logout: bool, identity: str = "") -> str:
    """The self-contained HPE top bar (inline style, no external requests).

    Every interpolated value is HTML-escaped; the accent colour has already
    been narrowed to ``#rgb``/``#rrggbb`` by :mod:`filer_gate.config`, so it
    cannot escape the stylesheet.  With theming on, the bar follows the page
    palette through the theme CSS variables (falling back to the exact
    pre-theme colours when the variables are absent) and carries the
    ``data-theme-btn`` group next to the sign-out link.

    *identity* (empty by default) is the signed-in user, shown as "Signed in
    as ..." — only an identity-policy deployment passes it, so a policy-off
    deployment's bar is byte-identical to what it was before the feature.
    """
    accent = settings.branding_accent
    themed = settings.theme_injection_enabled
    title = html.escape(settings.branding_title)
    subtitle = html.escape(settings.branding_subtitle)
    footer = html.escape(settings.branding_footer)
    logo = (
        f'<img class="fg-logo" src="{html.escape(settings.branding_logo_url, quote=True)}" alt="">'
        if settings.branding_logo_url
        else ""
    )
    subtitle_html = f'<span class="fg-subtitle">{subtitle}</span>' if subtitle else ""
    footer_html = f'<span class="fg-footer">{footer}</span>' if footer else ""
    logout_html = f'<a class="fg-logout" href="{LOGOUT_PATH}">Logout</a>' if show_logout else ""
    identity_html = f'<span class="fg-identity">Signed in as {html.escape(identity)}</span>' if identity else ""
    theme_html = ""
    if themed:
        theme_html = (
            '<div class="fg-theme" role="group" aria-label="Theme">'
            '<button type="button" data-theme-btn="auto">Auto</button>'
            '<button type="button" data-theme-btn="light">Light</button>'
            '<button type="button" data-theme-btn="dark">Dark</button>'
            "</div>"
        )
    bar_bg = "var(--panel,#fff)" if themed else "#fff"
    bar_fg = "var(--fg,#1a1a1a)" if themed else "#1a1a1a"
    muted_fg = "var(--muted,#555)" if themed else "#555"
    style_parts = [
        (
            "#filer-gate-bar{position:sticky;top:0;z-index:2147483647;display:flex;align-items:center;"
            "justify-content:space-between;gap:16px;box-sizing:border-box;width:100%;margin:0;"
            f"padding:8px 16px;background:{bar_bg};border-bottom:3px solid {accent};"
            'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;'
            f"color:{bar_fg};font-size:14px;line-height:1.3;text-align:left}}"
        ),
        "#filer-gate-bar .fg-left{display:flex;align-items:center;gap:12px;min-width:0}",
        "#filer-gate-bar .fg-logo{height:24px;width:auto;display:block}",
        "#filer-gate-bar .fg-text{display:flex;flex-direction:column;min-width:0}",
        "#filer-gate-bar .fg-title{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}",
        (
            f"#filer-gate-bar .fg-subtitle{{color:{muted_fg};font-size:12px;white-space:nowrap;"
            "overflow:hidden;text-overflow:ellipsis}"
        ),
        "#filer-gate-bar .fg-right{display:flex;align-items:center;gap:16px;white-space:nowrap}",
        f"#filer-gate-bar .fg-footer{{color:{muted_fg};font-size:12px}}",
        (
            f"#filer-gate-bar .fg-logout{{color:{accent};text-decoration:none;font-weight:600;"
            f"border:1px solid {accent};border-radius:4px;padding:2px 10px}}"
        ),
        f"#filer-gate-bar .fg-logout:hover{{background:{accent};color:#fff}}",
        "@media (max-width:640px){#filer-gate-bar .fg-footer{display:none}}",
    ]
    if identity_html:
        style_parts.append(f"#filer-gate-bar .fg-identity{{color:{muted_fg};font-size:12px}}")
        style_parts.append("@media (max-width:640px){#filer-gate-bar .fg-identity{display:none}}")
    if themed:
        style_parts += [
            (
                "#filer-gate-bar .fg-theme{display:inline-flex;border:1px solid var(--border,#d1d5db);"
                "border-radius:4px;overflow:hidden}"
            ),
            (
                "#filer-gate-bar .fg-theme button{border:0;background:transparent;color:var(--muted,#555);"
                "font:inherit;font-size:12px;line-height:1.4;padding:3px 9px;cursor:pointer}"
            ),
            f"#filer-gate-bar .fg-theme button.on{{background:{accent};color:#fff;font-weight:600}}",
            "#filer-gate-bar .fg-theme button:not(.on):hover{color:var(--fg,#1a1a1a)}",
        ]
    style = "\n".join(style_parts)
    return (
        f"<style>{style}</style>"
        '<div id="filer-gate-bar" role="banner">'
        '<div class="fg-left">'
        f"{logo}"
        '<div class="fg-text">'
        f'<span class="fg-title">{title}</span>'
        f"{subtitle_html}"
        "</div></div>"
        '<div class="fg-right">'
        f"{identity_html}"
        f"{footer_html}"
        f"{theme_html}"
        f"{logout_html}"
        "</div></div>"
    )


def is_injectable(
    settings: Settings,
    *,
    method: str,
    status: int,
    content_type: str | None,
    content_encoding: str | None,
    content_length: int | None,
) -> bool:
    """True when this response may be rewritten with the branding bar.

    Called BEFORE any body byte is buffered: a response that is not eligible
    is streamed straight through with its original headers.
    """
    if not settings.branding_enabled:
        return False
    if method.upper() != "GET":
        return False
    if not 200 <= status < 300 or status in _UNREWRITABLE_STATUSES:
        return False
    if (content_type or "").split(";", 1)[0].strip().lower() != "text/html":
        return False
    if (content_encoding or "").strip().lower() not in ("", "identity"):
        return False
    return content_length is None or content_length < settings.branding_inject_max_bytes


def inject(body: bytes, bar: str, head: str = "") -> bytes:
    """Insert *head* before ``</head>`` and *bar* after the first ``<body...>``.

    *head* (the theme payload) goes immediately before the first ``</head>``,
    case-insensitive, so its early script runs before the body is parsed and
    before the filer's stylesheet can paint.  A document with NO ``</head>``
    keeps the payload by prepending it together with the bar, so nothing is
    ever lost.  The bar still goes after the first ``<body...>`` tag
    (prepended when there is none).

    Raises on any failure — the caller (:mod:`filer_gate.app`) catches it and
    falls back to the original bytes, because branding must never break a
    page.
    """
    if not isinstance(body, bytes):
        raise TypeError("body must be bytes")
    encoded_bar = bar.encode("utf-8")
    encoded_head = head.encode("utf-8")
    if encoded_head:
        head_match = _HEAD_END_RE.search(body)
        if head_match is not None:
            body = body[: head_match.start()] + encoded_head + body[head_match.start() :]
        else:
            encoded_bar = encoded_head + encoded_bar
    match = _BODY_TAG_RE.search(body)
    if match is None:
        return encoded_bar + body
    end = match.end()
    return body[:end] + encoded_bar + body[end:]
