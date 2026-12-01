"""Authentication for filer-gate — the admin key, and the OIDC group gate.

Two credential spaces, evaluated in this order on every request:

1. **The admin key** (both modes).  Accepted as ``Authorization: Bearer
   <key>``, HTTP Basic (ANY username, password == key) and — in ``key`` mode
   only, ``GET`` only — ``?key=<key>``.  Compared with
   :func:`hmac.compare_digest` over SHA-256 digests (equal length, no early
   exit).  The key is read from a FILE when one is configured
   (``GATE_ADMIN_KEY_FILE``) so a mounted Secret rotation reaches a running
   pod on the next request, with no restart — the fleet ``<VAR>_FILE``
   convention from ``mcp_auth.py``.  ``GATE_ADMIN_KEY`` is the fallback and
   is never unioned with the file (env is a process-start snapshot, so a key
   REMOVED from the Secret would otherwise keep authenticating).
2. **The OIDC session cookie** (``oidc`` mode only).  The cookie carries the
   access token minted by the authorization-code flow in ``oidc_sso``; the
   token is verified by ``oidc_identity.verify_and_decode`` (RS256/JWKS,
   iss/aud/exp, RFC 9068 ``typ``) — the fleet audit code, never re-implemented
   here — and then its groups claim must intersect ``GATE_OIDC_ADMIN_GROUPS``.
   This is the NEW fleet pattern: group enforcement is a self-contained claim
   check on a token THIS process verified, not a trust in a proxy header.
   Failure is explicit: a verified token whose groups do not intersect is
   **403** (never a silent downgrade to anonymous, never 401-with-challenge
   that a browser would turn into a Basic-auth dialog).

The admin key remains valid in ``oidc`` mode as BREAK-GLASS: automation and a
locked-out operator always have a way in, and the fleet policy that a JWT is
never an admin identity (D21) still holds — the JWT path can only ever grant
what the group gate grants.

Nothing here logs key or token material.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, quote, unquote

from filer_gate import identity_policy, oidc_identity, oidc_sso
from filer_gate.config import AUTH_MODE_KEY, AUTH_MODE_OIDC, Settings

logger = logging.getLogger("filer_gate.auth")

#: ``WWW-Authenticate`` challenge for a key-mode 401 (the browser then shows
#: its native Basic dialog — exactly the "admin key in a Secret" flow).
BASIC_REALM = "SeaweedFS"
BASIC_CHALLENGE = f'Basic realm="{BASIC_REALM}"'

#: Identity reported for an admin-key caller (there is no user behind it).
ADMIN_IDENTITY = "admin"

METHOD_ADMIN_KEY = "admin-key"
#: The admin key presented by the ``/__gate/login`` session cookie (same key,
#: different envelope — labelled distinctly so /__gate/status stays useful).
METHOD_ADMIN_KEY_COOKIE = "admin-key-cookie"
METHOD_OIDC = "oidc"

#: Every way the admin key authenticates.  The admin key is BREAK-GLASS: it is
#: the operator, so it bypasses the identity policy entirely (never the other
#: way round — a policy can never grant more than the key already has).
ADMIN_KEY_METHODS = frozenset({METHOD_ADMIN_KEY, METHOD_ADMIN_KEY_COOKIE})

#: Where an unauthenticated browser is sent in ``oidc`` mode.
LOGIN_PATH = "/oauth/login"

#: The gate's own key-entry page (both modes; ``oidc`` mode shows the SSO
#: button there instead of the password form).
KEY_LOGIN_PATH = "/__gate/login"

#: Gate-owned paths whose denials must be JSON (fetch()/API callers), never a
#: browser redirect.
API_PATH_PREFIX = "/__gate/"

#: Module-level alias so the constant-time primitive is one named seam (tests
#: assert it is the comparison actually on the auth path).
_compare_digest = hmac.compare_digest


def _digest(value: str) -> bytes:
    """SHA-256 of *value* — equal-length inputs keep compare_digest honest.

    Hashing both sides means a length difference cannot leak through
    :func:`hmac.compare_digest` timing (it is documented constant-time only
    for equal-length inputs).
    """
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


@dataclass(frozen=True)
class AuthDecision:
    """The outcome of one authentication attempt (never carries a secret)."""

    allowed: bool
    #: HTTP status to send when ``allowed`` is False (401/403/503), or the
    #: redirect status (302) when :attr:`redirect` is set.
    status: int = 200
    #: ``admin-key`` / ``oidc`` — how the caller proved who they are.
    method: str | None = None
    identity: str | None = None
    groups: tuple[str, ...] = field(default_factory=tuple)
    #: Short machine-readable reason code for logs and the denial page.
    reason: str = ""
    #: ``WWW-Authenticate`` value to send with a 401.
    challenge: str | None = None
    #: Location to redirect to (``oidc`` mode, no session yet).
    redirect: str | None = None


@dataclass(frozen=True)
class PresentedCredentials:
    """Credential envelopes found on a request (unverified values)."""

    bearer: tuple[str, ...] = field(default_factory=tuple)
    basic: tuple[str, ...] = field(default_factory=tuple)
    #: Value of the gate's own login cookie (``GATE_KEY_COOKIE_NAME``).
    cookie: tuple[str, ...] = field(default_factory=tuple)
    query: tuple[str, ...] = field(default_factory=tuple)

    def key_candidates(self, *, include_query: bool) -> tuple[tuple[str, str], ...]:
        """``(value, method)`` pairs in credential priority order.

        Order: Bearer, Basic, the login cookie, ``?key=`` — strongest/most
        explicit envelope first.  The label becomes ``AuthDecision.method`` so
        an operator can see WHICH channel authenticated a request.
        """
        candidates = [(value, METHOD_ADMIN_KEY) for value in self.bearer]
        candidates += [(value, METHOD_ADMIN_KEY) for value in self.basic]
        candidates += [(value, METHOD_ADMIN_KEY_COOKIE) for value in self.cookie]
        if include_query:
            candidates += [(value, METHOD_ADMIN_KEY) for value in self.query]
        return tuple(candidates)


def _decode_basic(value: str) -> str | None:
    """Password half of an HTTP Basic header (ANY username is accepted)."""
    try:
        raw = base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError):
        return None
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    _, sep, password = decoded.partition(":")
    if not sep:
        return None
    return password


def extract_credentials(
    headers: Iterable[tuple[bytes, bytes]],
    method: str,
    query_string: bytes,
    *,
    cookies: Mapping[str, str] | None = None,
    key_cookie_name: str = "",
) -> PresentedCredentials:
    """Collect the credential envelopes a request presents.

    ``Authorization`` may appear more than once (proxies chain it); every
    value is collected so the comparison loop never depends on header order.
    The query-string key is read for ``GET`` only — a URL lands in browser
    history, referrers and access logs, so it is the weakest channel and the
    brief limits it to the one method a plain browser link can use.  The login
    cookie is read last of the header channels and before the query string:
    it is what the gate's own sign-in page plants.
    """
    bearer: list[str] = []
    basic: list[str] = []
    for name, value in headers:
        if name.lower() != b"authorization":
            continue
        try:
            text = value.decode("latin-1").strip()
        except UnicodeDecodeError:  # pragma: no cover - latin-1 cannot fail
            continue
        scheme, _, payload = text.partition(" ")
        payload = payload.strip()
        if not payload:
            continue
        if scheme.lower() == "bearer":
            bearer.append(payload)
        elif scheme.lower() == "basic":
            password = _decode_basic(payload)
            if password:
                basic.append(password)
    query: list[str] = []
    if method.upper() == "GET" and query_string:
        for key, value in parse_qsl(query_string.decode("latin-1"), keep_blank_values=True):
            if key == "key" and value:
                query.append(value)
    cookie: list[str] = []
    if cookies and key_cookie_name:
        # The login form percent-encodes the key into the cookie value (a key
        # may contain cookie-illegal characters); decode it back before it
        # reaches the one comparison.
        value = unquote(cookies.get(key_cookie_name, ""))
        if value:
            cookie.append(value)
    return PresentedCredentials(
        bearer=tuple(bearer),
        basic=tuple(basic),
        cookie=tuple(cookie),
        query=tuple(query),
    )


class AdminKeyProvider:
    """The admin key: ``<FILE>`` when configured and readable, else the env value.

    The file is the LIVE source of truth.  ``os.environ`` does not change when
    a Kubernetes Secret rotates (it is a snapshot taken at process start), so
    an env-only key would stay valid — including one REMOVED from the Secret —
    until the pod restarted.  Reads are cached per path on
    ``(st_mtime_ns, st_size)``: the per-request cost is one ``stat`` and no
    read until the mounted file actually moves.
    """

    def __init__(self, env_key: str = "", file_path: str = "") -> None:
        self._env_key = (env_key or "").strip()
        self._file_path = (file_path or "").strip()
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[int, int, str]] = {}
        self._warned: set[str] = set()

    @property
    def file_path(self) -> str:
        return self._file_path

    def _warn_once(self, path: str, exc: BaseException) -> None:
        with self._lock:
            first = path not in self._warned
            self._warned.add(path)
        if first:
            logger.error(
                "cannot read GATE_ADMIN_KEY_FILE %r (%s: %s) — falling back to the last good "
                "key, or to GATE_ADMIN_KEY when nothing was ever read",
                path,
                type(exc).__name__,
                exc,
            )

    def _from_file(self) -> str:
        path = self._file_path
        if not path:
            return ""
        try:
            stat = os.stat(path)
        except FileNotFoundError:
            with self._lock:
                self._cache.pop(path, None)
            return ""
        except OSError as exc:
            self._warn_once(path, exc)
            with self._lock:
                cached = self._cache.get(path)
            return cached[2] if cached else ""
        with self._lock:
            cached = self._cache.get(path)
            if cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                return cached[2]
        try:
            with open(path, "rb") as handle:
                stamp = os.fstat(handle.fileno())
                key = handle.read(65_536).decode("utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            self._warn_once(path, exc)
            with self._lock:
                cached = self._cache.get(path)
            return cached[2] if cached else ""
        with self._lock:
            self._cache[path] = (stamp.st_mtime_ns, stamp.st_size, key)
        return key

    def key(self) -> str:
        """The effective admin key (``""`` when none is configured)."""
        from_file = self._from_file()
        return from_file or self._env_key

    def configured(self) -> bool:
        return bool(self.key())

    def matches(self, candidate: str) -> bool:
        """Constant-time check of *candidate* against the effective admin key."""
        expected = self.key()
        if not expected or not candidate:
            return False
        return _compare_digest(_digest(expected), _digest(candidate))


def claim_at(claims: Mapping[str, object], path: str) -> object:
    """Resolve a claim by name, or by a dotted path.

    Keycloak puts realm roles one level down (realm_access.roles), so a flat
    claims.get(name) cannot reach them.  A path that does not resolve - a missing
    intermediate, or a non-object where an object was expected - yields None,
    which the caller turns into "no groups" (fail closed).
    """
    current: object = claims
    for part in path.split("."):
        if not isinstance(current, Mapping):
            return None
        current = current.get(part)
    return current


def groups_from_claim(raw: object) -> tuple[str, ...]:
    """Normalise a groups claim to a tuple of names.

    Keycloak emits a list; some IdPs emit one space- or comma-separated
    string.  Both are accepted; anything else yields no groups (fail closed).
    """
    items: list[str] = []
    if isinstance(raw, str):
        items = raw.replace(",", " ").split()
    elif isinstance(raw, (list, tuple, set, frozenset)):
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                items.append(entry.strip())
    out: list[str] = []
    for item in items:
        name = item.strip()
        if name and name not in out:
            out.append(name)
    return tuple(out)


def safe_next_path(raw: str) -> str:
    """Only a same-site absolute path may be a post-login redirect target.

    Refuses absolute URLs (``https://evil.test``), protocol-relative forms
    (``//evil.test``), backslash tricks (a leading slash followed by a
    backslash normalises to ``//`` in some browsers), non-printable values and
    anything not starting with a single ``/`` — all of them become ``/``.  An
    open redirect here would launder the sign-in.
    """
    if not raw or not raw.isprintable():
        return "/"
    if "://" in raw or "\\" in raw:
        return "/"
    if not raw.startswith("/") or raw.startswith("//"):
        return "/"
    return raw


def _accepts_html(headers: Iterable[tuple[bytes, bytes]]) -> bool:
    """True when the client says it can render HTML (i.e. a browser navigation)."""
    for name, value in headers:
        if name.lower() == b"accept":
            return b"text/html" in value.lower()
    return False


class Authenticator:
    """Decides whether a request may reach the filer.

    ``verify_token`` and ``sso`` are injectable so tests (and future IdPs) can
    supply their own verification/flow implementation; the defaults are the
    vendored fleet modules.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        admin_key_provider: AdminKeyProvider | None = None,
        verify_token=None,
        sso=None,
        policy_cache: identity_policy.PolicyCache | None = None,
    ) -> None:
        self.settings = settings
        self.admin_keys = admin_key_provider or AdminKeyProvider(settings.admin_key, settings.admin_key_file)
        self._verify_token = verify_token or oidc_identity.verify_and_decode
        self._sso = sso or oidc_sso
        # The shared identity policy, mtime/size cached.  An empty path means the
        # policy is DISABLED (None) and admission stays the adminGroups gate.
        self._policy_cache = policy_cache or identity_policy.PolicyCache(settings.identity_policy_file)

    # -- configuration state -------------------------------------------------

    @property
    def oidc_verification_enabled(self) -> bool:
        """``oidc`` mode AND the vendored resolver is configured (issuer set)."""
        return self.settings.is_oidc and oidc_identity.oidc_enabled()

    @property
    def oidc_login_enabled(self) -> bool:
        """``oidc`` mode AND the browser flow is fully configured."""
        return self.settings.is_oidc and oidc_sso.sso_enabled()

    @property
    def policy_mode(self) -> bool:
        """True when the identity policy is configured: it decides admission."""
        return self.settings.identity_policy_enabled

    @property
    def policy_cache(self) -> identity_policy.PolicyCache:
        """The policy loader — cached, and it raises ``PolicyError`` (never a fallback)."""
        return self._policy_cache

    def configured(self) -> bool:
        """False → the gate refuses to serve (503); it never fails open."""
        if not self.settings.auth_mode_known:
            # An unknown GATE_AUTH_MODE is a configuration error, not a licence
            # to fall back to key mode: refuse to serve until it is fixed.
            return False
        if self.admin_keys.configured():
            return True
        if not (self.settings.is_oidc and oidc_identity.oidc_enabled()):
            return False
        if self.policy_mode:
            # Admission is the policy's job now: a policy that grants nothing is a
            # fail-closed CONFIGURATION (403 for every user), not an unconfigured
            # gate — and the admin key above stays the way in.
            return True
        return bool(self.settings.oidc_admin_groups)

    def warnings(self) -> list[str]:
        """Every reason this deployment cannot authenticate anyone (or is weak)."""
        out = list(self.settings.warnings())
        if self.settings.is_oidc:
            if not oidc_identity.oidc_enabled():
                out.append(
                    f"GATE_AUTH_MODE=oidc but the OIDC resolver is inert: set {oidc_identity.ENABLED_ENV}=1 "
                    f"and {oidc_identity.ISSUER_ENV}=<issuer> (tokens are verified with it)"
                )
            if not oidc_sso.sso_enabled():
                out.append(
                    "GATE_AUTH_MODE=oidc but browser SSO is inert: set "
                    f"{oidc_sso.ENABLED_ENV}=1, {oidc_sso.CLIENT_SECRET_ENV} and {oidc_sso.REDIRECT_URI_ENV} "
                    "(otherwise /oauth/login 404s and only the admin key works)"
                )
            if not self.policy_mode and not self.settings.oidc_admin_groups:
                out.append(
                    f"{self.settings.oidc_admin_groups_env} is empty — NOBODY passes the OIDC "
                    "group gate (fail closed; only the admin key can get in)"
                )
            if oidc_identity.oidc_status().get("audience") == oidc_identity.DEFAULT_AUDIENCE:
                out.append(
                    f"{oidc_identity.AUDIENCE_ENV} is the SHARED default "
                    f"{oidc_identity.DEFAULT_AUDIENCE!r}: a token minted for ANY ua-fronted app "
                    "also authenticates here. Set it to this deployment's own client id."
                )
        if self.policy_mode:
            out.extend(self._policy_warnings())
        if not self.configured():
            if self.policy_mode:
                out.append(
                    "NO usable credential source is configured — filer-gate will answer 503 to "
                    "everything except /healthz. Set GATE_ADMIN_KEY_FILE (or GATE_ADMIN_KEY), or "
                    f"GATE_AUTH_MODE=oidc with the OIDC_* configuration; the identity policy at "
                    f"{self.settings.identity_policy_file} then decides which users get in."
                )
            else:
                out.append(
                    "NO usable credential source is configured — filer-gate will answer 503 to "
                    "everything except /healthz. Set GATE_ADMIN_KEY_FILE (or GATE_ADMIN_KEY), or "
                    f"GATE_AUTH_MODE=oidc with the OIDC_* + {self.settings.oidc_admin_groups_env} configuration."
                )
        return out

    def _policy_warnings(self) -> list[str]:
        """Why the identity policy cannot admit anyone (loaded once, at boot).

        A broken document is not fatal at STARTUP on purpose: the gate serves a
        503 for it and recovers on the next request once the file is fixed (the
        cache re-stats every call).  Screaming here means an operator sees it in
        the boot log instead of only in a user's browser.
        """
        try:
            policy = self._policy_cache.get()
        except identity_policy.PolicyError as exc:
            return [f"the identity policy is unusable — every request gets 503: {exc}"]
        if policy is None:  # pragma: no cover - a configured path never yields None
            return []
        if not policy.groups and not policy.admins:
            return [
                (
                    "the identity policy grants no group any bucket and names no admin group — "
                    "every OIDC user is refused (403); only the admin key can get in"
                )
            ]
        return []

    # -- group gate ---------------------------------------------------------

    def group_claim_values(self, claims: Mapping[str, object]) -> tuple[str, ...]:
        """The caller groups from the configured claim (string or list).

        The claim name may be a DOTTED PATH: a platform that governs access with
        Keycloak realm roles puts them at realm_access.roles, not at a top-level
        groups claim.  Whatever the path resolves to is normalised by
        groups_from_claim, so both shapes behave identically.
        """
        return groups_from_claim(claim_at(claims, self.settings.oidc_groups_claim))

    def groups_allowed(self, groups: Iterable[str]) -> bool:
        """True when ANY presented group is in the configured allowlist.

        The allowlist comes from ``{PREFIX}_OIDC_ADMIN_GROUPS`` (see
        :attr:`filer_gate.config.Settings.oidc_admin_groups_env`).
        """
        allowed = set(self.settings.oidc_admin_groups)
        return any(group in allowed for group in groups)

    def verify_session_token(self, token: str) -> dict | None:
        """Verify one OIDC access token with the vendored resolver (BLOCKING).

        Public so the callback route can reuse the exact same verification the
        middleware performs — one code path, no second opinion about trust.
        """
        return self._verify_token(token)

    def admin_key_matches(self, candidate: str) -> bool:
        """Constant-time check of one SUBMITTED admin key (the login form).

        Deliberately the same comparison the request path uses: there is
        exactly one place in this process that decides whether a string is the
        admin key, so the form can never drift from the header path.
        """
        return self.admin_keys.matches(candidate)

    def identity_of(self, claims: Mapping[str, object]) -> str:
        """Best display identity for *claims* (never a secret, never a token)."""
        configured = oidc_identity.oidc_status().get("identity_claim")
        names = [configured] if isinstance(configured, str) else []
        names += ["preferred_username", "email", "sub"]
        for name in names:
            value = claims.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return "unknown"

    # -- the decision -------------------------------------------------------

    def _login_redirect(self, next_path: str) -> str:
        return f"{LOGIN_PATH}?next={quote(safe_next_path(next_path), safe='/')}"

    def _key_login_redirect(self, next_path: str) -> str:
        return f"{KEY_LOGIN_PATH}?next={quote(safe_next_path(next_path), safe='/')}"

    def _policy_admission(self, identity: str, groups: tuple[str, ...]) -> AuthDecision:
        """Admit a VERIFIED token by the identity policy, never by ``adminGroups``.

        Admission is the policy's job once it is enabled: a token gets in when one
        of its groups is a policy admin OR carries at least one bucket grant.  WHICH
        path it may then reach is decided per request by :mod:`filer_gate.access`;
        this is only the "may this user use the store at all" question.

        A policy that cannot be loaded is a 503 — fail closed, never a silent
        fall-through to the ``adminGroups`` gate or to "allow everything".
        """
        try:
            policy = self._policy_cache.get()
        except identity_policy.PolicyError as exc:
            logger.error("identity policy is unusable — refusing %r (503): %s", identity, exc)
            return AuthDecision(
                False,
                status=503,
                method=METHOD_OIDC,
                identity=identity,
                groups=groups,
                reason="policy-error",
            )
        if policy is None:  # pragma: no cover - a configured path never yields None
            return AuthDecision(
                False,
                status=503,
                method=METHOD_OIDC,
                identity=identity,
                groups=groups,
                reason="policy-error",
            )
        if identity_policy.is_admin(policy, groups) or policy.grants_for(groups):
            return AuthDecision(
                True,
                status=200,
                method=METHOD_OIDC,
                identity=identity,
                groups=groups,
                reason="policy-admitted",
            )
        logger.warning(
            "OIDC identity %r is authenticated but no group of %s grants bucket access — 403",
            identity,
            list(groups),
        )
        return AuthDecision(
            False,
            status=403,
            method=METHOD_OIDC,
            identity=identity,
            groups=groups,
            reason="no-policy-grant",
        )

    def _no_credential(
        self,
        method: str,
        path: str,
        next_path: str,
        *,
        accepts_html: bool = False,
    ) -> AuthDecision:
        """No usable credential: browser → sign-in page, API/other → 401.

        A browser NAVIGATION (GET/HEAD whose ``Accept`` includes ``text/html``)
        is sent to the gate's own ``/__gate/login`` page instead of the native
        Basic dialog: that dialog asks for a username nobody reads, and a
        platform oauth2-proxy in front may rewrite ``Authorization`` before the
        gate ever sees it.  Every other request keeps the 401 + Basic-challenge
        contract byte-identical (curl, probes, scripts, fetch()).
        """
        if path.startswith(API_PATH_PREFIX):
            return AuthDecision(False, status=401, reason="no-credential", challenge=BASIC_CHALLENGE)
        if method.upper() in ("GET", "HEAD"):
            if accepts_html:
                return AuthDecision(
                    False,
                    status=302,
                    reason="no-credential",
                    redirect=self._key_login_redirect(next_path),
                )
            if self.settings.is_oidc:
                return AuthDecision(
                    False,
                    status=302,
                    reason="no-credential",
                    redirect=self._login_redirect(next_path),
                )
        return AuthDecision(False, status=401, reason="no-credential", challenge=BASIC_CHALLENGE)

    def authenticate(
        self,
        *,
        method: str,
        path: str,
        headers: Iterable[tuple[bytes, bytes]],
        query_string: bytes = b"",
        cookies: Mapping[str, str] | None = None,
        next_path: str | None = None,
    ) -> AuthDecision:
        """Authenticate one request (BLOCKING: may read the key file or JWKS).

        The ASGI middleware runs this in a worker thread — the key-file read
        and the OIDC JWKS fetch are blocking I/O and must never sit on the
        event loop (a degraded IdP would otherwise freeze the pod).
        """
        if not self.configured():
            return AuthDecision(False, status=503, reason="unconfigured")

        creds = extract_credentials(
            headers,
            method,
            query_string,
            cookies=cookies,
            key_cookie_name=self.settings.key_cookie_name,
        )
        candidates = creds.key_candidates(include_query=self.settings.auth_mode == AUTH_MODE_KEY)
        for candidate, candidate_method in candidates:
            if self.admin_keys.matches(candidate):
                return AuthDecision(
                    True,
                    status=200,
                    method=candidate_method,
                    identity=ADMIN_IDENTITY,
                    reason="admin-key",
                )

        if self.settings.auth_mode != AUTH_MODE_OIDC:
            if not candidates:
                return self._no_credential(
                    method,
                    path,
                    next_path or path,
                    accepts_html=_accepts_html(headers),
                )
            # A credential was presented and none matched. Do NOT assume that
            # means a human typed the wrong key: a platform proxy in front may
            # inject its own Authorization header (oauth2-proxy does exactly
            # that - it replaces the client's header with "Bearer <id_token>").
            # Then a browser NEVER arrives without a credential, the
            # "no credential -> sign-in page" rule above can never fire, and the
            # user is stuck on the native Basic dialog that can never succeed.
            # So a browser navigation is sent to the key-entry page here too;
            # every other client keeps the 401 + Basic-challenge contract.
            if method.upper() in ("GET", "HEAD") and not path.startswith(API_PATH_PREFIX) and _accepts_html(headers):
                return AuthDecision(
                    False,
                    status=302,
                    reason="bad-credentials",
                    redirect=self._key_login_redirect(next_path or path),
                )
            return AuthDecision(False, status=401, reason="bad-credentials", challenge=BASIC_CHALLENGE)

        token = (cookies or {}).get(oidc_sso.cookie_name(), "")
        if token:
            claims = self._verify_token(token)
            if claims:
                groups = self.group_claim_values(claims)
                identity = self.identity_of(claims)
                if self.policy_mode:
                    # The policy, not adminGroups, decides who may use the store.
                    return self._policy_admission(identity, groups)
                if self.groups_allowed(groups):
                    return AuthDecision(
                        True,
                        status=200,
                        method=METHOD_OIDC,
                        identity=identity,
                        groups=groups,
                        reason="oidc-admin-group",
                    )
                logger.warning(
                    "OIDC identity %r is authenticated but not in %s — 403",
                    identity,
                    self.settings.oidc_admin_groups_env,
                )
                return AuthDecision(
                    False,
                    status=403,
                    method=METHOD_OIDC,
                    identity=identity,
                    groups=groups,
                    reason="not-in-admin-group",
                )
            logger.info("OIDC session cookie did not verify — treating as no session")
        return self._no_credential(
            method,
            path,
            next_path or path,
            accepts_html=_accepts_html(headers),
        )
