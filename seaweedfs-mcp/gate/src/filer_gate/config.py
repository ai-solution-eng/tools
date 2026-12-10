"""Configuration for filer-gate — the ONE place environment variables are read.

Every knob is documented here and in README.md; the Helm chart wires the same
names.  Nothing else in this package reads ``os.environ``: the two vendored
OIDC modules own their own ``OIDC_*`` / ``OIDC_SSO_*`` names (optionally
prefixed by ``PCAI_OIDC_ENV_PREFIX`` — the chart sets it to ``FILERGATE``).

Design rules:

* **Required means fatal.**  ``UPSTREAM_URL`` has no default:
  :meth:`Settings.from_env` raises, so a misconfigured pod crash-loops with a
  readable error instead of proxying traffic somewhere unintended.
* **Auth fails closed.**  An unknown ``GATE_AUTH_MODE`` is preserved (never
  silently coerced to ``key``) so the app can refuse to serve and scream.
* **Booleans** accept ``1/true/yes/on`` (case-insensitive) — the fleet
  convention for env flags.
* **Sizes/times** are clamped to sane minimums; garbage falls back to the
  default rather than taking the gate down.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

AUTH_MODE_KEY = "key"
AUTH_MODE_OIDC = "oidc"
AUTH_MODES = (AUTH_MODE_KEY, AUTH_MODE_OIDC)

DEFAULT_BRANDING_TITLE = "HPE Private Cloud AI"
DEFAULT_BRANDING_SUBTITLE = "SeaweedFS object storage"
DEFAULT_BRANDING_ACCENT = "#01A982"
DEFAULT_BRANDING_FOOTER = ""
DEFAULT_BRANDING_INJECT_MAX_BYTES = 1_048_576
DEFAULT_OIDC_GROUPS_CLAIM = "groups"
#: Theme injection for the filer UI (the fleet's data-theme contract).
THEME_OFF = "off"
THEME_AUTO = "auto"
THEME_LIGHT = "light"
THEME_DARK = "dark"
BRANDING_THEMES = (THEME_OFF, THEME_AUTO, THEME_LIGHT, THEME_DARK)
DEFAULT_BRANDING_THEME = THEME_AUTO

DEFAULT_KEY_COOKIE_NAME = "filer-gate-key"
DEFAULT_KEY_COOKIE_MAX_AGE = 43_200  # 12 h, like the fleet SSO cookie
#: Failed admin-key attempts from ONE client host inside the throttle window
#: before that host is refused (GATE_LOGIN_MAX_ATTEMPTS).
DEFAULT_LOGIN_MAX_ATTEMPTS = 5
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
DEFAULT_READY_TIMEOUT_SECONDS = 3.0

_TRUE = ("1", "true", "yes", "on")


def env_str(name: str, default: str = "") -> str:
    """Stripped string value of *name*, or *default* when unset/blank."""
    value = os.environ.get(name, "").strip()
    return value or default


def env_flag(name: str) -> bool:
    """True when *name* holds a truthy flag (``1``/``true``/``yes``/``on``)."""
    return os.environ.get(name, "").strip().lower() in _TRUE


def env_flag_default(name: str, default: bool) -> bool:
    """Boolean flag whose DEFAULT is True: unset → *default*, ``0/false/no/off`` → False."""
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in _TRUE


def env_int(name: str, default: int, *, minimum: int = 0) -> int:
    """Integer value of *name*, clamped to *minimum*; garbage → *default*."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, value)


def env_float(name: str, default: float, *, minimum: float = 0.1) -> float:
    """Float value of *name*, clamped to *minimum*; garbage → *default*."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(minimum, value)


def _split_csv(raw: str) -> tuple[str, ...]:
    """Comma-separated *raw* → stripped, non-empty entries (order kept, deduped)."""
    out: list[str] = []
    for chunk in raw.split(","):
        item = chunk.strip()
        if item and item not in out:
            out.append(item)
    return tuple(out)


def env_csv(name: str) -> tuple[str, ...]:
    """Comma-separated value of *name* → stripped, non-empty entries (order kept)."""
    return _split_csv(os.environ.get(name, ""))


# ---------------------------------------------------------------------------
# Fleet OIDC env prefix (``PCAI_OIDC_ENV_PREFIX``)
#
# The vendored ``oidc_identity`` / ``oidc_sso`` modules read this prefix at
# IMPORT time and then only look at ``{PREFIX}_OIDC_*`` names (the chart sets
# ``PCAI_OIDC_ENV_PREFIX=FILERGATE``, giving ``FILERGATE_OIDC_*``).
#
# The gate's OWN two OIDC knobs (the admin-group allowlist and its claim)
# are PRIMARY under the ``GATE_`` namespace, beside ``GATE_AUTH_MODE`` and
# ``GATE_BRANDING_*``: ``GATE_OIDC_ADMIN_GROUPS`` wins when set, and the
# fleet-prefixed ``{PREFIX}_OIDC_ADMIN_GROUPS`` is read as a FALLBACK so an
# operator who sets only the fleet-style name is never silently denied.  The
# two forms are never unioned — one knob, one value.
#
# Read per call (not at import): the value is stable for a real process, and
# reading it here lets a test exercise the prefixed form without re-importing
# the package.
# ---------------------------------------------------------------------------

OIDC_ENV_PREFIX_NAME = "PCAI_OIDC_ENV_PREFIX"


def oidc_env_prefix() -> str:
    """The normalized OIDC env prefix (``FILERGATE_``) or ``""`` when unset."""
    raw = os.environ.get(OIDC_ENV_PREFIX_NAME, "").strip().upper()
    return f"{raw}_" if raw else ""


def oidc_env_name(suffix: str) -> str:
    """The PREFIXED env-var name for *suffix* (``""`` when no prefix is set)."""
    prefix = oidc_env_prefix()
    return f"{prefix}{suffix}" if prefix else ""


#: Pre-rename OIDC env namespace the vendored resolver still reads as a
#: deprecated READ-ONLY alias — only when no fleet prefix is configured.
LEGACY_OIDC_ENV_PREFIX = "RAG_"


def oidc_audience_env_names() -> tuple[str, ...]:
    """The env-var names the VENDORED resolver reads its audience from, in order.

    Mirrors ``oidc_identity._env_str`` exactly: the canonical name
    (``{P}OIDC_AUDIENCE`` when a fleet prefix is configured, else
    ``OIDC_AUDIENCE``), plus — ONLY when no prefix is configured — the
    pre-rename alias ``RAG_OIDC_AUDIENCE``.  A configured prefix disables the
    resolver's legacy fallback, so the gate must not read past it (that would
    let the gate serve while the verifier still sees the shared default).
    """
    canonical = oidc_env_name("OIDC_AUDIENCE")
    if canonical:
        return (canonical,)
    return ("OIDC_AUDIENCE", f"{LEGACY_OIDC_ENV_PREFIX}OIDC_AUDIENCE")


def oidc_audience_env_name() -> str:
    """The PRIMARY env var the resolver reads the expected audience from."""
    return oidc_audience_env_names()[0]


def oidc_audience_value() -> str:
    """The audience the resolver will verify against ("" means its shared default)."""
    for name in oidc_audience_env_names():
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def oidc_knob_str(primary: str, prefixed_suffix: str, default: str = "") -> str:
    """*primary* (``GATE_*``) when set, else ``{PREFIX}<prefixed_suffix>``, else *default*.

    The gate's own names are the PRIMARY source (they sit beside
    ``GATE_AUTH_MODE`` / ``GATE_BRANDING_*``); the fleet-prefixed name is the
    fallback so an operator who sets only ``FILERGATE_OIDC_ADMIN_GROUPS`` is
    never silently denied.  The two are never unioned — one knob, one value.
    """
    value = os.environ.get(primary, "").strip()
    if value:
        return value
    prefixed = oidc_env_name(prefixed_suffix)
    if prefixed:
        return os.environ.get(prefixed, "").strip() or default
    return default


def oidc_knob_csv(primary: str, prefixed_suffix: str) -> tuple[str, ...]:
    """Entries of *primary*, else of ``{PREFIX}<prefixed_suffix>`` (never unioned)."""
    values = _split_csv(os.environ.get(primary, ""))
    if values:
        return values
    prefixed = oidc_env_name(prefixed_suffix)
    if prefixed:
        return _split_csv(os.environ.get(prefixed, ""))
    return ()


def env_label(primary: str, prefixed_suffix: str) -> str:
    """Human-facing name(s) for logs: the primary, plus the prefixed alias."""
    alias = oidc_env_name(prefixed_suffix)
    return f"{primary} (or {alias})" if alias else primary


def _valid_upstream(url: str) -> bool:
    """True for an absolute http(s) URL with a host (the only shapes we proxy to)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


@dataclass(frozen=True)
class Settings:
    """Immutable runtime configuration, normally built by :meth:`from_env`.

    Tests (and the app factory) may construct it directly to exercise a
    deployment shape without touching the process environment.
    """

    #: Base URL of the SeaweedFS filer web UI, e.g.
    #: ``http://seaweedfs-filer-client:8888`` (REQUIRED, no trailing slash needed).
    upstream_url: str
    #: ``key`` (admin key only, the default) or ``oidc`` (browser SSO + admin key
    #: break-glass).  Anything else is kept verbatim and makes the gate refuse
    #: to serve (503) — see :attr:`auth_mode_known`.
    auth_mode: str = AUTH_MODE_KEY
    #: Inline admin key (``GATE_ADMIN_KEY``) — the fallback when no key file is
    #: configured.  Prefer the file: a mounted Secret rotates without a restart.
    admin_key: str = ""
    #: Path to the file holding the admin key (``GATE_ADMIN_KEY_FILE``).  When it
    #: reads, it WINS over :attr:`admin_key` (the fleet ``<VAR>_FILE`` convention).
    admin_key_file: str = ""
    #: Cookie planted by the ``/__gate/login`` form (``GATE_KEY_COOKIE_NAME``).
    #: Its VALUE is a SIGNED SESSION TOKEN (``v1.<issued_at>.<mac>``, HMAC-SHA256
    #: keyed by the admin key) — never the key itself, so a leaked cookie is
    #: useless the moment the key rotates.  HttpOnly, stripped before the filer
    #: ever sees it; there is no server-side session store.
    key_cookie_name: str = DEFAULT_KEY_COOKIE_NAME
    #: ``GATE_KEY_COOKIE_MAX_AGE`` — session-cookie lifetime in seconds.
    key_cookie_max_age: int = DEFAULT_KEY_COOKIE_MAX_AGE
    #: ``GATE_KEY_COOKIE_SECURE`` — ``Secure`` attribute (default ON; set 0 only
    #: for plain-HTTP local development).
    key_cookie_secure: bool = True
    #: ``GATE_ALLOW_QUERY_KEY`` (default ON) — keep honouring the legacy
    #: ``?key=<key>`` channel on GET (documented for automation in
    #: documentation/AUTH.md).  When it is OFF the parameter is ignored
    #: entirely (and still stripped before the filer sees it).  A response
    #: authenticated this way is never cacheable and sends no referrer.
    allow_query_key: bool = True
    #: ``GATE_LOGIN_MAX_ATTEMPTS`` (default 5) — failed admin-key attempts from
    #: ONE client host inside a 60 s window before that host is throttled.
    login_max_attempts: int = DEFAULT_LOGIN_MAX_ATTEMPTS
    #: ``GATE_BREAK_GLASS_USERNAME`` (default EMPTY = any username, the
    #: documented contract).  When set, HTTP Basic break-glass requires this
    #: exact username (constant-time compare) and refuses every other one.
    break_glass_username: str = ""
    #: Groups allowed through in ``oidc`` mode, from ``GATE_OIDC_ADMIN_GROUPS``
    #: (csv); when that is unset, the fleet-prefixed
    #: ``{PCAI_OIDC_ENV_PREFIX}_OIDC_ADMIN_GROUPS`` is read instead.  Empty means
    #: nobody passes the group gate — fail closed.
    oidc_admin_groups: tuple[str, ...] = field(default_factory=tuple)
    #: Claim carrying the caller groups, from ``GATE_OIDC_GROUPS_CLAIM`` (falling
    #: back to ``{PCAI_OIDC_ENV_PREFIX}_OIDC_GROUPS_CLAIM``; default ``groups``).
    oidc_groups_claim: str = DEFAULT_OIDC_GROUPS_CLAIM
    #: Audience the vendored resolver will verify against, from the name IT
    #: reads (``{PCAI_OIDC_ENV_PREFIX}OIDC_AUDIENCE``, else ``OIDC_AUDIENCE``).
    #: EMPTY means the resolver would fall back to the SHARED default ``ua``, so
    #: an ``oidc`` gate REFUSES TO SERVE (503) instead of silently accepting a
    #: token minted for ANY ua-fronted application.
    oidc_audience: str = ""
    #: Path to the shared identity policy (``GATE_IDENTITY_POLICY_FILE``): the one
    #: document that says which buckets/prefixes each group may reach.  EMPTY means
    #: the policy is DISABLED: admission stays the ``adminGroups`` intersection and
    #: the whole filer stays visible (today's behaviour, byte for byte).  When it is
    #: set, admission and every target path are decided by the policy instead
    #: (:mod:`filer_gate.auth` / :mod:`filer_gate.access`); the admin key remains
    #: break-glass and bypasses it.
    identity_policy_file: str = ""
    #: ``GATE_BRANDING_ENABLED`` — inject the HPE top bar into HTML responses.
    branding_enabled: bool = False
    branding_title: str = DEFAULT_BRANDING_TITLE
    branding_subtitle: str = DEFAULT_BRANDING_SUBTITLE
    #: Optional ``<img src>`` for the bar (http(s) URL or same-origin path).
    branding_logo_url: str = ""
    #: Bar accent colour — ``#rgb``/``#rrggbb`` only (anything else → default).
    branding_accent: str = DEFAULT_BRANDING_ACCENT
    #: Right-aligned bar text; empty hides it.
    branding_footer: str = DEFAULT_BRANDING_FOOTER
    #: ``GATE_BRANDING_THEME`` — ``off`` | ``auto`` | ``light`` | ``dark``.
    #: ``off`` means no theme <style>/<script>/buttons at all (byte-identical
    #: to a gate without the feature); anything else injects the fleet's
    #: data-theme contract and defaults a first-time visitor to this value.
    branding_theme: str = DEFAULT_BRANDING_THEME
    #: Raw value of an INVALID ``GATE_BRANDING_THEME`` (drives one startup
    #: warning; empty when the setting was valid or unset).
    branding_theme_invalid: str = ""
    #: Bodies at/above this size are streamed untouched (never buffered).
    branding_inject_max_bytes: int = DEFAULT_BRANDING_INJECT_MAX_BYTES
    #: Upstream connect timeout (streams themselves have NO read/write timeout).
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    #: ``/readyz`` probe timeout.
    ready_timeout_seconds: float = DEFAULT_READY_TIMEOUT_SECONDS

    @property
    def auth_mode_known(self) -> bool:
        """True when ``GATE_AUTH_MODE`` is one of the two supported modes."""
        return self.auth_mode in AUTH_MODES

    @property
    def is_oidc(self) -> bool:
        return self.auth_mode == AUTH_MODE_OIDC

    @property
    def identity_policy_enabled(self) -> bool:
        """True when a policy file is configured (the group -> bucket ACL mode)."""
        return bool(self.identity_policy_file)

    @property
    def theme_injection_enabled(self) -> bool:
        """True when the theme payload and its bar buttons are part of the output.

        The buttons live in the HPE bar, so theming is only ever active when
        branding is; ``GATE_BRANDING_THEME=off`` turns the payload off without
        touching the rest of the branding.
        """
        return self.branding_enabled and self.branding_theme != THEME_OFF

    @property
    def oidc_admin_groups_env(self) -> str:
        """Human-facing name(s) of the allowlist variable (primary, then prefixed alias)."""
        return env_label("GATE_OIDC_ADMIN_GROUPS", "OIDC_ADMIN_GROUPS")

    @property
    def oidc_groups_claim_env(self) -> str:
        """Human-facing name(s) of the groups-claim variable."""
        return env_label("GATE_OIDC_GROUPS_CLAIM", "OIDC_GROUPS_CLAIM")

    @property
    def oidc_audience_env(self) -> str:
        """Human-facing name(s) of the audience variable(s) the resolver reads."""
        names = oidc_audience_env_names()
        if len(names) == 1:
            return names[0]
        return f"{names[0]} (or the legacy {names[1]})"

    @classmethod
    def from_env(cls) -> Settings:
        """Build the settings from the process environment (the production path).

        Raises:
            ValueError: ``UPSTREAM_URL`` is missing or is not an absolute
                http(s) URL — there is nothing sensible to proxy to.
        """
        upstream = env_str("UPSTREAM_URL")
        if not upstream:
            raise ValueError(
                "UPSTREAM_URL is required (e.g. http://seaweedfs-filer-client:8888) — "
                "filer-gate has nothing to proxy to"
            )
        if not _valid_upstream(upstream):
            raise ValueError(f"UPSTREAM_URL must be an absolute http(s) URL, got {upstream!r}")

        mode = env_str("GATE_AUTH_MODE", AUTH_MODE_KEY).lower()
        accent = env_str("GATE_BRANDING_ACCENT", DEFAULT_BRANDING_ACCENT)
        if not _valid_css_color(accent):
            accent = DEFAULT_BRANDING_ACCENT
        theme = env_str("GATE_BRANDING_THEME", DEFAULT_BRANDING_THEME).lower()
        theme_invalid = ""
        if theme not in BRANDING_THEMES:
            theme_invalid, theme = theme, DEFAULT_BRANDING_THEME

        return cls(
            upstream_url=upstream.rstrip("/") or upstream,
            auth_mode=mode,
            admin_key=env_str("GATE_ADMIN_KEY"),
            admin_key_file=env_str("GATE_ADMIN_KEY_FILE"),
            key_cookie_name=_safe_cookie_name(env_str("GATE_KEY_COOKIE_NAME", DEFAULT_KEY_COOKIE_NAME)),
            key_cookie_max_age=env_int("GATE_KEY_COOKIE_MAX_AGE", DEFAULT_KEY_COOKIE_MAX_AGE, minimum=60),
            key_cookie_secure=env_flag_default("GATE_KEY_COOKIE_SECURE", True),
            allow_query_key=env_flag_default("GATE_ALLOW_QUERY_KEY", True),
            login_max_attempts=env_int("GATE_LOGIN_MAX_ATTEMPTS", DEFAULT_LOGIN_MAX_ATTEMPTS, minimum=1),
            break_glass_username=env_str("GATE_BREAK_GLASS_USERNAME"),
            oidc_admin_groups=oidc_knob_csv("GATE_OIDC_ADMIN_GROUPS", "OIDC_ADMIN_GROUPS"),
            oidc_groups_claim=oidc_knob_str("GATE_OIDC_GROUPS_CLAIM", "OIDC_GROUPS_CLAIM", DEFAULT_OIDC_GROUPS_CLAIM),
            oidc_audience=oidc_audience_value(),
            identity_policy_file=env_str("GATE_IDENTITY_POLICY_FILE"),
            branding_enabled=env_flag("GATE_BRANDING_ENABLED"),
            branding_title=env_str("GATE_BRANDING_TITLE", DEFAULT_BRANDING_TITLE),
            branding_subtitle=env_str("GATE_BRANDING_SUBTITLE", DEFAULT_BRANDING_SUBTITLE),
            branding_logo_url=_safe_logo_url(env_str("GATE_BRANDING_LOGO_URL")),
            branding_accent=accent,
            branding_footer=env_str("GATE_BRANDING_FOOTER", DEFAULT_BRANDING_FOOTER),
            branding_theme=theme,
            branding_theme_invalid=theme_invalid,
            branding_inject_max_bytes=env_int("GATE_BRANDING_INJECT_MAX_BYTES", DEFAULT_BRANDING_INJECT_MAX_BYTES),
            connect_timeout_seconds=env_float("GATE_CONNECT_TIMEOUT_SECONDS", DEFAULT_CONNECT_TIMEOUT_SECONDS),
            ready_timeout_seconds=env_float("GATE_READY_TIMEOUT_SECONDS", DEFAULT_READY_TIMEOUT_SECONDS),
        )

    def warnings(self) -> list[str]:
        """Startup warnings that do not need the OIDC modules to evaluate.

        The app factory adds the OIDC-specific ones (see
        :meth:`filer_gate.auth.Authenticator.warnings`) and logs the union as
        one screaming banner.
        """
        out: list[str] = []
        if not self.auth_mode_known:
            out.append(
                f"GATE_AUTH_MODE={self.auth_mode!r} is not one of {AUTH_MODES} — "
                "the gate will refuse to serve (503) until it is fixed"
            )
        if self.auth_mode == AUTH_MODE_KEY and not (self.admin_key or self.admin_key_file):
            out.append(
                "GATE_AUTH_MODE=key but neither GATE_ADMIN_KEY_FILE nor GATE_ADMIN_KEY is set — "
                "the gate will refuse to serve (503); it never fails open"
            )
        if self.branding_theme_invalid:
            out.append(
                f"GATE_BRANDING_THEME={self.branding_theme_invalid!r} is not one of {BRANDING_THEMES} — "
                f"falling back to {DEFAULT_BRANDING_THEME!r}"
            )
        if self.auth_mode == AUTH_MODE_KEY and self.admin_key and not self.admin_key_file:
            out.append(
                "GATE_ADMIN_KEY is set inline (no GATE_ADMIN_KEY_FILE): a Kubernetes Secret "
                "rotation will NOT reach this pod — mount the key as a file and set GATE_ADMIN_KEY_FILE"
            )
        if self.identity_policy_file and self.auth_mode != AUTH_MODE_OIDC:
            out.append(
                f"GATE_IDENTITY_POLICY_FILE is set but GATE_AUTH_MODE={self.auth_mode!r}: the policy is "
                "INERT — key mode carries no group claim, so only the admin key reaches the gate and it "
                "bypasses the policy. Set GATE_AUTH_MODE=oidc or unset the policy file."
            )
        return out


#: RFC 6265 ``token`` characters a cookie name may use (minus alphanumerics).
_COOKIE_NAME_EXTRA = "!#$%&'*+-.^_`|~"


def _safe_cookie_name(value: str) -> str:
    """A cookie name must be an RFC 6265 token; anything else → the default.

    The name is interpolated into ``Set-Cookie``/``Cookie`` headers, so a
    newline or separator smuggled in through an env var must never reach one.
    """
    if not value:
        return DEFAULT_KEY_COOKIE_NAME
    if not all(ch.isascii() and (ch.isalnum() or ch in _COOKIE_NAME_EXTRA) for ch in value):
        return DEFAULT_KEY_COOKIE_NAME
    return value


def _valid_css_color(value: str) -> bool:
    """``#rgb`` or ``#rrggbb`` only — the value is interpolated into a <style>.

    Deliberately narrow: an env var must never be able to inject CSS (or a
    ``</style>`` escape) into every page the gate serves.
    """
    if len(value) not in (4, 7) or not value.startswith("#"):
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in value[1:])


def _safe_logo_url(value: str) -> str:
    """Keep only http(s) URLs and same-origin absolute paths (else drop it).

    The value lands in an ``<img src>``; ``javascript:``/``data:`` and other
    schemes are refused so an operator-set env cannot smuggle a script URL
    into the branded page.
    """
    if not value:
        return ""
    lowered = value.lower()
    if lowered.startswith(("http://", "https://")):
        return value
    if value.startswith("/") and not value.startswith("//"):
        return value
    return ""
