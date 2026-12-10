"""Authentication for filer-gate — the admin key, and the OIDC group gate.

Two credential spaces, evaluated in this order on every request:

1. **The admin key** (both modes).  Accepted as ``Authorization: Bearer
   <key>``, HTTP Basic (password == key; ANY username by default, pinnable
   with ``GATE_BREAK_GLASS_USERNAME``) and — in ``key`` mode only, ``GET``
   only — ``?key=<key>`` (disable with ``GATE_ALLOW_QUERY_KEY``; a response
   authenticated that way is ``Cache-Control: no-store`` and sends no
   referrer).  Compared with :func:`hmac.compare_digest` over SHA-256 digests
   (equal length, no early exit).  The key is read from a FILE when one is
   configured (``GATE_ADMIN_KEY_FILE``) so a mounted Secret rotation reaches a
   running pod on the next request, with no restart — the fleet ``<VAR>_FILE``
   convention from ``mcp_auth.py``.  ``GATE_ADMIN_KEY`` is the fallback and
   is never unioned with the file (env is a process-start snapshot, so a key
   REMOVED from the Secret would otherwise keep authenticating).
   Failed admin-key attempts are throttled per client host
   (``GATE_LOGIN_MAX_ATTEMPTS``, default 5 inside a 60 s window, exponential
   backoff capped at 5 min) on BOTH the login form and the header channels.
   In ``oidc`` mode an accepted admin key is BREAK-GLASS and every accepted
   use logs one INFO line (method, Basic username, client host, path).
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
3. **The gate's own login cookie** (both modes).  ``/__gate/login`` plants a
   STATELESS SIGNED SESSION TOKEN — ``v1.<issued_at>.<mac>`` where the MAC is
   HMAC-SHA256 keyed by the admin key — instead of the key itself.  A leaked
   cookie therefore never hands over the credential, the token expires from
   ``GATE_KEY_COOKIE_MAX_AGE``, and rotating the admin key revokes every live
   session (the key is the MAC key).  There is no server-side session store:
   any replica can validate any token.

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
import math
import os
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, quote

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


#: Version tag inside the signed session token (the login cookie VALUE).  A
#: new format bumps this so old tokens stop verifying instead of half-working.
SESSION_TOKEN_VERSION = "v1"


def _session_mac(admin_key: str, issued_at: int) -> str:
    """base64url(HMAC-SHA256(admin_key, "gate-session|v1|<issued_at>")) without padding."""
    message = f"gate-session|{SESSION_TOKEN_VERSION}|{issued_at}".encode("ascii")
    digest = hmac.new(admin_key.encode("utf-8", "surrogatepass"), message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def session_token(admin_key: str, issued_at: int) -> str:
    """Mint the login cookie's VALUE: ``v1.<issued_at>.<mac>``.

    The admin key is the HMAC key on purpose: the token is STATELESS (no
    server-side store, any replica can verify it), it expires on its own from
    ``GATE_KEY_COOKIE_MAX_AGE``, and it self-revokes when the Secret rotates —
    the one revocation event the gate already guarantees.  No key material is
    recoverable from the token.
    """
    issued = int(issued_at)
    return f"{SESSION_TOKEN_VERSION}.{issued}.{_session_mac(admin_key, issued)}"


def verify_session_token(token: str, admin_key: str, now: int, max_age: int) -> bool:
    """True when *token* is a LIVE session token minted with *admin_key*.

    Fail closed on every malformed shape, on a tampered MAC (constant-time
    compare over equal-length digests), on a token minted with a DIFFERENT
    admin key (a rotation revokes every live session), and on expiry:
    ``issued_at`` may be at most *max_age* seconds old and is never accepted
    from the future (so a cookie cannot buy more than ``max_age`` of life).
    """
    if not token or not admin_key:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    version, issued_raw, mac = parts
    if version != SESSION_TOKEN_VERSION or not mac:
        return False
    # The minter writes a plain decimal int; accept nothing else.  ``int()``
    # alone would also take "+1700000000" and non-ASCII decimal digits, which
    # are not spellings the minter can produce.
    if not issued_raw.isascii() or not issued_raw.isdigit() or len(issued_raw) > 11:
        return False
    issued_at = int(issued_raw)
    age = now - issued_at
    if age < 0 or age > max_age:
        return False
    return _compare_digest(_digest(_session_mac(admin_key, issued_at)), _digest(mac))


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
    #: ``Retry-After`` seconds to send with a 429 (throttled) denial.
    retry_after: int | None = None
    #: True when the legacy ``?key=`` channel authenticated this request: the
    #: response then sends ``Cache-Control: no-store`` and
    #: ``Referrer-Policy: no-referrer`` so the URL cannot leak the credential.
    via_query_key: bool = False


@dataclass(frozen=True)
class KeyCandidate:
    """One unverified credential envelope, with the context the audit needs.

    ``method`` is the label that becomes ``AuthDecision.method`` (so an
    operator sees WHICH channel authenticated a request); ``source`` is the
    envelope itself (``bearer`` / ``basic`` / ``cookie`` / ``query``);
    ``username`` is the supplied HTTP Basic username and ``None`` for every
    other envelope (never a secret — the password half is ``value``).
    """

    value: str
    method: str
    source: str
    username: str | None = None


@dataclass(frozen=True)
class PresentedCredentials:
    """Credential envelopes found on a request (unverified values)."""

    bearer: tuple[str, ...] = field(default_factory=tuple)
    #: ``(username, password)`` pairs from HTTP Basic headers.
    basic: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    #: Raw value of the gate's own login cookie (``GATE_KEY_COOKIE_NAME``).  It
    #: is a SIGNED SESSION TOKEN, not a key candidate: it is verified as a
    #: token in :class:`Authenticator`, never compared against the admin key.
    cookie: tuple[str, ...] = field(default_factory=tuple)
    query: tuple[str, ...] = field(default_factory=tuple)

    def key_candidates(self, *, include_query: bool) -> tuple[KeyCandidate, ...]:
        """Candidates in credential priority order; the cookie is NOT one.

        Order: Bearer, Basic, the login cookie, ``?key=`` — strongest/most
        explicit envelope first.  The cookie slot is kept in the table because
        it is still evaluated after Basic, but its value is a session token
        that only :func:`verify_session_token` can accept.
        """
        candidates = [KeyCandidate(value, METHOD_ADMIN_KEY, "bearer") for value in self.bearer]
        candidates += [KeyCandidate(password, METHOD_ADMIN_KEY, "basic", username) for username, password in self.basic]
        candidates += [KeyCandidate(value, METHOD_ADMIN_KEY_COOKIE, "cookie") for value in self.cookie]
        if include_query:
            candidates += [KeyCandidate(value, METHOD_ADMIN_KEY, "query") for value in self.query]
        return tuple(candidates)


def _decode_basic(value: str) -> tuple[str, str] | None:
    """``(username, password)`` of an HTTP Basic header (username may be empty).

    The username is normally ignored (the key IS the credential); it is
    carried anyway so ``GATE_BREAK_GLASS_USERNAME`` can pin it and the audit
    line can name who claimed to be signing in.
    """
    try:
        raw = base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError):
        return None
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    username, sep, password = decoded.partition(":")
    if not sep or not password:
        return None
    return username, password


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
    basic: list[tuple[str, str]] = []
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
            decoded = _decode_basic(payload)
            if decoded:
                basic.append(decoded)
    query: list[str] = []
    if method.upper() == "GET" and query_string:
        for key, value in parse_qsl(query_string.decode("latin-1"), keep_blank_values=True):
            if key == "key" and value:
                query.append(value)
    cookie: list[str] = []
    if cookies and key_cookie_name:
        # The cookie carries a SIGNED SESSION TOKEN (`v1.<issued_at>.<mac>`),
        # never the key: it is kept verbatim (no percent-decoding, so two
        # encodings can never map to one accepted value) and is verified as a
        # token in Authenticator, not compared with the admin key.
        value = cookies.get(key_cookie_name, "")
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
        #: Paths whose group/other-readable mode has already been reported.
        self._permission_warned: set[str] = set()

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

    def _warn_permissions_once(self, path: str, mode: int) -> None:
        """Warn ONCE when a key file is group/other-readable — never fail closed.

        A Kubernetes Secret mount is 0444/0644 by default, so failing here
        would take the gate down on every normal deployment.  The warning still
        matters for a key written by hand or copied into an emptyDir: anything
        in the pod (or a sidecar) could read the break-glass credential.
        """
        with self._lock:
            first = path not in self._permission_warned
            self._permission_warned.add(path)
        if first:
            logger.warning(
                "GATE_ADMIN_KEY_FILE %r is readable by group/other (mode %04o) — a Kubernetes "
                "Secret mount is 0444 by default, so this is expected there; for any other source "
                "restrict it to the gate's uid (0600) so nothing else in the pod can read the key",
                path,
                mode & 0o777,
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
        if stat.st_mode & 0o077:
            self._warn_permissions_once(path, stat.st_mode)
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


@dataclass
class _AttemptWindow:
    """Failures seen for one client host inside the current throttle window."""

    started: float
    failures: int = 0
    blocked_until: float = 0.0


class LoginThrottle:
    """Per-client-host failed-attempt throttle for the admin-key channels.

    The login form, ``Authorization: Bearer``, HTTP Basic and ``?key=`` all
    guess the SAME break-glass secret, so they share one table: five failures
    from one address inside :attr:`WINDOW` seconds (``GATE_LOGIN_MAX_ATTEMPTS``)
    refuse that address for :attr:`WINDOW` seconds, and every further failure
    doubles the refusal up to :attr:`MAX_BACKOFF`.  A success clears the host.

    In-process and BOUNDED on purpose: the gate is stateless (one worker per
    pod), the key is a high-entropy Secret, and the throttle only has to make
    online guessing slow — not to be a cluster-wide lockout service.  A burst
    spread over replicas is therefore bounded per replica.  Times are
    ``time.monotonic()`` so a wall-clock jump cannot unlock a host.
    """

    #: Failure window (seconds); also the first refusal delay.
    WINDOW = 60.0
    #: Longest refusal (seconds).
    MAX_BACKOFF = 300.0
    #: Hard cap on remembered hosts (bounded memory under a spoofed-source flood).
    MAX_ENTRIES = 4_096

    def __init__(self, max_attempts: int) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self._lock = threading.Lock()
        self._entries: dict[str, _AttemptWindow] = {}

    @property
    def tracked_hosts(self) -> int:
        """Hosts currently remembered (bounded by :attr:`MAX_ENTRIES`)."""
        with self._lock:
            return len(self._entries)

    def _prune(self, now: float) -> None:
        """Drop expired windows, then the oldest entries if the table is full."""
        for host, entry in list(self._entries.items()):
            if entry.blocked_until <= now and now - entry.started > self.WINDOW:
                self._entries.pop(host, None)
        while len(self._entries) >= self.MAX_ENTRIES:
            oldest = min(self._entries, key=lambda host: self._entries[host].started)
            self._entries.pop(oldest, None)

    def retry_after(self, host: str, now: float | None = None) -> int:
        """Seconds *host* must wait, or 0 when it may attempt now."""
        current = time.monotonic() if now is None else now
        with self._lock:
            entry = self._entries.get(host)
            if entry is None:
                return 0
            remaining = entry.blocked_until - current
        return max(1, math.ceil(remaining)) if remaining > 0 else 0

    def record_failure(self, host: str, now: float | None = None) -> None:
        """Count one failed attempt from *host*; arm the backoff at the threshold."""
        current = time.monotonic() if now is None else now
        with self._lock:
            self._prune(current)
            entry = self._entries.get(host)
            if entry is None or current - entry.started > self.WINDOW:
                entry = _AttemptWindow(started=current)
                self._entries[host] = entry
            entry.failures += 1
            if entry.failures >= self.max_attempts:
                excess = entry.failures - self.max_attempts
                delay = min(self.WINDOW * (2**excess), self.MAX_BACKOFF)
                entry.blocked_until = current + delay

    def record_success(self, host: str) -> None:
        """A correct credential clears this host's failures (and any backoff)."""
        with self._lock:
            self._entries.pop(host, None)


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


def _looks_like_a_jwt(value: str) -> bool:
    """True for a STRUCTURALLY JWT-shaped value (an injected OAuth token).

    oauth2-proxy rewrites EVERY request's ``Authorization`` header to
    ``Bearer <id_token>``, so a browser's assets arrive with a non-matching
    JWT-shaped credential.  Counting that as a failed admin-key guess would
    throttle a legitimate session after five assets; an admin key is an opaque
    Secret value, never a JWT.

    The shape test is deliberately NARROW: three dot-separated segments AND a
    header that starts with ``eyJ`` (the base64url of ``{"``, which every JWT
    header starts with).  A bare two-dots test would be attacker-controllable:
    a wrong guess written as ``a.b.c`` would never arm the throttle, so a key
    that itself contains two dots could be brute-forced without one.
    """
    return value.count(".") == 2 and value.startswith("eyJ")


def _counts_as_admin_key_guess(candidate: KeyCandidate) -> bool:
    """True when *candidate* is a guess at the admin key (so it may throttle).

    A session cookie is a signed token, not a guess; a structurally JWT-shaped
    bearer is the platform proxy's injected id_token (see :func:`_looks_like_a_jwt`).
    Everything else (Bearer, Basic, ``?key=``) is a guess and feeds the
    failed-attempt throttle.
    """
    return candidate.method != METHOD_ADMIN_KEY_COOKIE and not _looks_like_a_jwt(candidate.value)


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
        # ONE throttle table for every channel that guesses the admin key, so a
        # fresh app (in a test) starts with fresh state.
        self.login_throttle = LoginThrottle(settings.login_max_attempts)
        self._audience_lock = threading.Lock()
        self._audience_logged = False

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

    @property
    def oidc_audience_missing(self) -> bool:
        """True when ``oidc`` mode would verify against the SHARED default audience.

        An empty audience lets the vendored resolver fall back to
        ``oidc_identity.DEFAULT_AUDIENCE`` (``ua``, the shared platform SSO
        client): a token minted for ANY other ua-fronted application would then
        authenticate here.  Deployed charts render
        ``filerGate.auth.oidc.audience`` explicitly, so this only fires on a raw
        deployment that forgot it — where refusing to serve is the safe answer.
        """
        return self.settings.is_oidc and not self.settings.oidc_audience

    def _log_audience_refusal(self) -> None:
        """One ERROR line per process (never per request) naming the risk + fix."""
        with self._audience_lock:
            if self._audience_logged:
                return
            self._audience_logged = True
        logger.error(
            "GATE_AUTH_MODE=oidc but %s is EMPTY — the verifier falls back to the SHARED "
            "platform audience %r, so a token minted for ANY ua-fronted application would "
            "authenticate here. REFUSING TO SERVE (503); set this deployment's own client id "
            "(Helm: filerGate.auth.oidc.audience).",
            self.settings.oidc_audience_env,
            oidc_identity.DEFAULT_AUDIENCE,
        )

    def configured(self) -> bool:
        """False → the gate refuses to serve (503); it never fails open."""
        if not self.settings.auth_mode_known:
            # An unknown GATE_AUTH_MODE is a configuration error, not a licence
            # to fall back to key mode: refuse to serve until it is fixed.
            return False
        if self.oidc_audience_missing:
            # Checked BEFORE the admin key: a deployment that would accept any
            # ua-fronted app's token is misconfigured even if break-glass works.
            self._log_audience_refusal()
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
            if self.oidc_audience_missing:
                out.append(
                    f"GATE_AUTH_MODE=oidc but {self.settings.oidc_audience_env} is EMPTY — the verifier "
                    f"falls back to the SHARED default audience {oidc_identity.DEFAULT_AUDIENCE!r}, so a "
                    "token minted for ANY ua-fronted application also authenticates here. filer-gate "
                    "REFUSES TO SERVE (503) until this deployment's own client id is set "
                    "(Helm: filerGate.auth.oidc.audience)."
                )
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

    # -- admin-key / break-glass helpers ------------------------------------

    def _session_cookie_valid(self, token: str, now: int) -> bool:
        """True when *token* is a live login-cookie token for the CURRENT key."""
        return verify_session_token(token, self.admin_keys.key(), now, self.settings.key_cookie_max_age)

    def _break_glass_username_ok(self, username: str) -> bool:
        """True when *username* may pair with the admin key (constant time).

        An empty ``GATE_BREAK_GLASS_USERNAME`` keeps the documented contract
        (ANY username); when it is set, only that exact username is accepted.
        """
        expected = self.settings.break_glass_username
        if not expected:
            return True
        return _compare_digest(_digest(expected), _digest(username))

    def _audit_admin_key_use(self, candidate: KeyCandidate, client_host: str, path: str) -> None:
        """One line per ACCEPTED admin-key credential — never the key itself.

        Break-glass use in ``oidc`` mode is INFO: it bypasses the IdP, so every
        use must be visible to an operator.  In ``key`` mode the SAME key is the
        primary credential and authenticates every proxied request, so the line
        is DEBUG there — an INFO line per asset would bury the log an operator
        actually reads.
        """
        level = logging.INFO if self.settings.auth_mode == AUTH_MODE_OIDC else logging.DEBUG
        logger.log(
            level,
            "admin-key credential accepted: method=%s username=%s client=%s path=%s",
            candidate.method,
            repr(candidate.username) if candidate.username is not None else "-",
            client_host,
            path,
        )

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
        client_host: str = "unknown",
    ) -> AuthDecision:
        """Authenticate one request (BLOCKING: may read the key file or JWKS).

        The ASGI middleware runs this in a worker thread — the key-file read
        and the OIDC JWKS fetch are blocking I/O and must never sit on the
        event loop (a degraded IdP would otherwise freeze the pod).

        ``client_host`` keys the failed-attempt throttle; it is the ASGI peer
        address, never a client-supplied header (X-Forwarded-For is forgeable).
        """
        if self.oidc_audience_missing:
            self._log_audience_refusal()
            return AuthDecision(False, status=503, reason="audience-missing")
        if not self.configured():
            return AuthDecision(False, status=503, reason="unconfigured")

        client_host = client_host or "unknown"
        creds = extract_credentials(
            headers,
            method,
            query_string,
            cookies=cookies,
            key_cookie_name=self.settings.key_cookie_name,
        )
        candidates = creds.key_candidates(
            include_query=self.settings.auth_mode == AUTH_MODE_KEY and self.settings.allow_query_key
        )
        now = int(time.time())
        for candidate in candidates:
            if candidate.method == METHOD_ADMIN_KEY_COOKIE and self._session_cookie_valid(candidate.value, now):
                # A LIVE SESSION TOKEN IS NOT A GUESS: it is unforgeable without
                # the admin key, so it is honoured even while the host is
                # throttled.  Without this fast path one unauthenticated client
                # could arm the throttle from a shared ingress address and take
                # every already-signed-in browser down with it.  It does NOT
                # clear the throttle: that tracks guesses at the KEY only.
                self._audit_admin_key_use(candidate, client_host, path)
                return AuthDecision(
                    True,
                    status=200,
                    method=candidate.method,
                    identity=ADMIN_IDENTITY,
                    reason="admin-key",
                )

        # Only a real GUESS can be throttled: a session cookie is a signed token and
        # a JWT-shaped bearer is the proxy's injected id_token.  Gating on candidate
        # presence instead would let a stale key cookie turn a valid SSO session
        # into a 429 (every pre-upgrade break-glass user carries one).
        guesses = [candidate for candidate in candidates if _counts_as_admin_key_guess(candidate)]
        if guesses:
            retry_after = self.login_throttle.retry_after(client_host)
            if retry_after:
                logger.warning(
                    "admin-key attempts from %s are throttled — answering 429 (retry after %ss)",
                    client_host,
                    retry_after,
                )
                return AuthDecision(False, status=429, reason="throttled", retry_after=retry_after)

        failed = False
        for candidate in candidates:
            if candidate.method == METHOD_ADMIN_KEY_COOKIE:
                # The live-token case returned above; an expired/invalid one is
                # an ordinary stale session, not a guess at the secret, so it
                # does NOT feed the throttle.
                continue
            if candidate.username is not None and not self._break_glass_username_ok(candidate.username):
                logger.warning(
                    "admin-key Basic sign-in refused from %s: username %r is not GATE_BREAK_GLASS_USERNAME",
                    client_host,
                    candidate.username,
                )
                failed = True
                continue
            if self.admin_keys.matches(candidate.value):
                self.login_throttle.record_success(client_host)
                self._audit_admin_key_use(candidate, client_host, path)
                return AuthDecision(
                    True,
                    status=200,
                    method=candidate.method,
                    identity=ADMIN_IDENTITY,
                    reason="admin-key",
                    via_query_key=candidate.source == "query",
                )
            if _counts_as_admin_key_guess(candidate):
                failed = True
        if failed:
            self.login_throttle.record_failure(client_host)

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
