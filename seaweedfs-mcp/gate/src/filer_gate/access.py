"""Per-request access control for the filer gate — bucket/prefix isolation.

The shared identity policy (:mod:`filer_gate.identity_policy`) answers one
question: *may these groups touch this one target?*  This module turns a whole
HTTP request into that question.  It extracts every caller-controlled target
path the request carries, applies the request-level rules (admin, read-only, the
landing page, the gate's own bucket page, the static allowlist) and returns one
:class:`AccessDecision` the app acts on.

Design rules:

* **Pure functions, no I/O.**  Loading and caching the policy belongs to the
  caller (``PolicyCache``); keeping this module free of files, sockets and
  logging is what makes every rule here testable without a server.
* **Fail closed.**  A request that names no recognisable target is refused; an
  unparseable target poisons the whole request (one bad candidate is enough to
  deny, because the upstream may parse it differently than we did).
* **The gate's own pages first.**  ``/`` is a redirect and ``/buckets`` is a
  gate-rendered page, so those are decided before target extraction.
* **The admin key is not handled here.**  Break-glass bypasses the policy
  entirely, one layer up in :mod:`filer_gate.app`; ``admins`` groups are the
  policy's own unrestricted identities.

Every extracted path is normalised by :func:`filer_gate.identity_policy.normalize_target`
(repeated percent-decoding, backslash folding, ``..``/NUL/CR/LF refusal) before it
is matched, so the matcher and the gate agree on what the upstream will see.
"""

from __future__ import annotations

import html
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, quote

from filer_gate.identity_policy import (
    Policy,
    allows,
    is_admin,
    may_write,
    normalize_target,
    visible_paths,
)

#: URL prefix of the filer's bucket browser (the surface a policy user browses).
BUCKETS_ROOT = "/buckets"
BUCKETS_PREFIX = "/buckets/"
#: The first path segment of a filer path that addresses data (``/dir/buckets/...``).
BUCKETS_SEGMENT = "buckets"
#: The filer's raw upload/mkdir/listing surface — its target is a full filer path.
DIR_PREFIX = "/dir/"
#: Query parameter used by the filer's listing endpoint for the browsed path.
PATH_QUERY_KEY = "path"
#: Static assets every admitted user may fetch, beside ``policy.ui_paths``.
UI_STATIC_PREFIX = "/seaweedfsstatic/"
UI_STATIC_FILES = ("/favicon.ico", "/robots.txt")

ROOT_PATH = "/"

#: Machine-readable decision reasons (logs, JSON denials, the denial page).
REASON_ADMIN = "admin"
REASON_ALLOWED = "allowed"
REASON_BUCKETS_PAGE = "buckets-page"
REASON_LANDING = "landing"
REASON_STATIC = "static"
REASON_READ_ONLY = "read-only"
REASON_NO_BUCKETS = "no-buckets"
REASON_NO_TARGET = "no-target"
REASON_BAD_TARGET = "bad-target"
REASON_DENIED = "denied"

#: Methods whose body the gate renders itself (``/buckets`` is a page).
READ_METHODS = frozenset({"GET", "HEAD"})


@dataclass(frozen=True)
class AccessDecision:
    """The outcome of one access check (never carries a secret).

    ``status`` is the status to send on a denial (always 403 today) or 200;
    ``redirect`` is set for the landing redirect (``status`` is then 302).
    """

    allowed: bool
    reason: str
    status: int = 200
    redirect: str | None = None
    #: Every normalised target the request carried (for logs and tests).
    targets: tuple[str, ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------
# Target extraction
# ---------------------------------------------------------------------------


def _query_bytes(query: str | bytes | None) -> bytes:
    """The raw query string as bytes (the ASGI form), whatever the caller has."""
    if not query:
        return b""
    if isinstance(query, bytes):
        return query
    return query.encode("latin-1", "replace")


def _bucket_target(raw: str, *, bucket_path: bool) -> tuple[str | None, bool]:
    """One candidate -> ``(bucket/rest, unusable)``.

    ``(None, False)`` means "nothing to check here"; ``(_, True)`` means the
    candidate was present but cannot be normalised, which DENIES the whole
    request — a path the upstream might parse differently than we did must never
    be allowed to slip past by being dropped from the target set.

    ``bucket_path`` marks a candidate that came from a ``/buckets/<target>`` URL,
    where the ``buckets/`` segment is the URL prefix itself.  Every other source
    (``/dir/<target>``, ``?path=``) names a FILER path, so it must start with the
    ``buckets/`` segment — anything else is not bucket-scoped and is ignored.
    """
    normalised = normalize_target(raw)
    if normalised is None:
        # An empty candidate is simply absent; a non-empty one that will not
        # normalise is an attack (or a bug) and denies the whole request.
        return None, bool(raw)
    if bucket_path:
        return normalised, False
    if not normalised.startswith(BUCKETS_SEGMENT + "/"):
        # A filer path that does not address the bucket tree.  DROPPING it would
        # let a request name a granted path in one field and an arbitrary path in
        # another, so it denies the whole request instead.
        return None, True
    return normalised[len(BUCKETS_SEGMENT) + 1 :], False


def _scan(scope_like: Mapping[str, object]) -> tuple[list[str], bool]:
    """``(targets, unusable)`` for one scope-like mapping (an ASGI scope or a dict).

    Reads the three places the filer UI addresses data: the URL path under
    ``/buckets/...``, the URL path under ``/dir/<target>``, and every ``path=``
    query parameter.  Targets keep first-seen order and are de-duplicated.
    """
    path = scope_like.get("path")
    if not isinstance(path, str) or not path:
        path = ROOT_PATH
    candidates: list[tuple[str, bool]] = []
    if path.startswith(BUCKETS_PREFIX):
        candidates.append((path[len(BUCKETS_PREFIX) :], True))
    elif path.startswith(DIR_PREFIX):
        candidates.append((path[len(DIR_PREFIX) :], False))
    query_string = _query_bytes(scope_like.get("query_string"))  # type: ignore[arg-type]
    for key, value in parse_qsl(query_string.decode("latin-1"), keep_blank_values=True):
        if key == PATH_QUERY_KEY:
            candidates.append((value, False))
    targets: list[str] = []
    unusable = False
    for raw, bucket_path in candidates:
        target, bad = _bucket_target(raw, bucket_path=bucket_path)
        if bad:
            unusable = True
            continue
        if target is None or target in targets:
            continue
        targets.append(target)
    return targets, unusable


def extract_targets(scope_like: Mapping[str, object]) -> list[str]:
    """Every caller-controlled target path in one request, normalised.

    Accepts a mapping with ASGI scope keys (``path``, ``query_string``) — a real
    scope, or a test dict.  Returns the ``bucket/rest`` form, in first-seen
    order, de-duplicated; a candidate that cannot be normalised (a ``..``
    segment, a NUL, ...) is dropped HERE (the request is still refused by
    :func:`decide`, which sees it as unusable) so this helper never returns
    something the matcher could misread.
    """
    return _scan(scope_like)[0]


# ---------------------------------------------------------------------------
# The decision
# ---------------------------------------------------------------------------


def _is_static(policy: Policy, path: str) -> bool:
    """True for the static allowlist: ``ui_paths`` plus the built-in assets.

    A configured path ending in ``/`` is a PREFIX (``/seaweedfsstatic/``); any
    other entry is an exact path.  Without this every admitted user would get a
    403 for the filer's own CSS/JS and the UI would render unstyled.

    ``"/"`` and the empty string are IGNORED: a whole-site allowlist entry would
    silently turn the policy into "allow everything", which is exactly the
    failure a typo in ``uiPaths`` must not be able to cause.
    """
    # The upstream client performs RFC-3986 dot-segment removal, so a path the
    # gate allowed as "static" can arrive at the filer as something else
    # ("/seaweedfsstatic/../buckets/other/x" -> "/buckets/other/x").  Only a
    # path that is ALREADY canonical may take this branch; anything that
    # normalisation would rewrite must go through the target check below.
    canonical = normalize_target(path)
    if canonical is None:
        return False
    if path not in (ROOT_PATH + canonical, ROOT_PATH + canonical + ROOT_PATH):
        return False
    if canonical == BUCKETS_SEGMENT or canonical.startswith(BUCKETS_SEGMENT + "/"):
        return False
    if canonical == "dir" or canonical.startswith(DIR_PREFIX.lstrip("/")):
        return False
    for candidate in (*policy.ui_paths, UI_STATIC_PREFIX, *UI_STATIC_FILES):
        if candidate in ("", "/"):
            continue
        # Defence in depth: even a hand-written ConfigMap cannot widen the
        # allowlist over the data surface (parse_policy refuses these too).
        if candidate.startswith((BUCKETS_ROOT, "/dir")):
            continue
        if candidate.endswith("/"):
            if path.startswith(candidate):
                return True
        elif path == candidate:
            return True
    return False


def _glob_free_prefix(grant: str) -> str:
    """The concrete leading path of a grant (``""`` when it names none).

    ``shared/team-a*`` -> ``shared/team-a``; a bucket-level glob (``data-*``)
    names no concrete bucket and yields ``""``.  Used only for the landing
    redirect of a caller whose grants are all globs (documentation/IDENTITY.md
    § 3), and only after :func:`allows` confirms the path is really granted.
    """
    bucket, sep, rest = grant.partition("/")
    if not sep or any(char in bucket for char in "*?["):
        return ""
    for marker in ("*", "?", "["):
        rest = rest.split(marker, 1)[0]
    rest = rest.rstrip("/")
    return f"{bucket}/{rest}" if rest else ""


def _landing_path(policy: Policy, groups: tuple[str, ...], visible: tuple[str, ...]) -> str:
    """Where ``/`` sends a policy user: their first browseable path.

    A concrete grant is the normal case.  A caller whose only grants are globs
    has nothing the ``/buckets`` page can list, but the glob's own concrete
    prefix is still a place to start — as long as the policy allows it, so the
    landing can never redirect into a 403.
    """
    if visible:
        return f"{BUCKETS_ROOT}/{quote(visible[0], safe='/')}/"
    for grant in policy.grants_for(groups):
        prefix = _glob_free_prefix(grant)
        if prefix and allows(policy, groups, prefix):
            return f"{BUCKETS_ROOT}/{quote(prefix, safe='/')}/"
    return BUCKETS_PREFIX


def decide(
    policy: Policy,
    groups: Iterable[str],
    method: str,
    path: str,
    query: str | bytes | None = None,
) -> AccessDecision:
    """Decide one request against *policy* for a caller carrying *groups*.

    Rules, in order (documentation/IDENTITY.md § 2):

    1. an ``admins`` group sees everything (it also wins over ``readonly``);
    2. a ``readonly`` group may only use READ_METHODS -> 403 ``read-only``;
    3. no grants at all -> 403 ``no-buckets``;
    4. ``/`` -> 302 to the caller's first browseable bucket;
    5. ``/buckets`` -> 200, the gate renders its own page;
    6. the static allowlist -> allowed;
    7. otherwise every extracted target must be allowed, and at least one must
       exist (403 ``no-target`` / ``bad-target`` / ``denied``).
    """
    group_tuple = tuple(groups)
    method = (method or "GET").upper()
    path = path or ROOT_PATH
    targets, unusable = _scan({"path": path, "query_string": _query_bytes(query)})
    frozen = tuple(targets)
    if is_admin(policy, group_tuple):
        return AccessDecision(True, REASON_ADMIN, targets=frozen)
    if not may_write(policy, group_tuple, method):
        return AccessDecision(False, REASON_READ_ONLY, 403, targets=frozen)
    if not policy.grants_for(group_tuple):
        return AccessDecision(False, REASON_NO_BUCKETS, 403, targets=frozen)
    if path == ROOT_PATH:
        visible = visible_paths(policy, group_tuple)
        return AccessDecision(
            True,
            REASON_LANDING,
            302,
            redirect=_landing_path(policy, group_tuple, visible),
            targets=frozen,
        )
    if path in (BUCKETS_ROOT, BUCKETS_PREFIX) and method in READ_METHODS:
        return AccessDecision(True, REASON_BUCKETS_PAGE, targets=frozen)
    # The upstream client removes RFC-3986 dot segments, so a request path that
    # normalisation would REWRITE can reach the filer as a different path than
    # the one decided here.  Refuse it outright, whatever branch would follow:
    # this is what stops "/seaweedfsstatic/../buckets/other/x" from being read as
    # a static asset and delivered as another tenant's object.
    canonical_path = normalize_target(path)
    if canonical_path is None or path not in (
        ROOT_PATH + canonical_path,
        ROOT_PATH + canonical_path + ROOT_PATH,
    ):
        return AccessDecision(False, REASON_BAD_TARGET, 403, targets=frozen)
    if _is_static(policy, path):
        return AccessDecision(True, REASON_STATIC, targets=frozen)
    if unusable:
        return AccessDecision(False, REASON_BAD_TARGET, 403, targets=frozen)
    if not frozen:
        return AccessDecision(False, REASON_NO_TARGET, 403)
    for target in frozen:
        if not allows(policy, group_tuple, target):
            return AccessDecision(False, REASON_DENIED, 403, targets=frozen)
    return AccessDecision(True, REASON_ALLOWED, targets=frozen)


# ---------------------------------------------------------------------------
# The bucket page (the one HTML the gate renders for a policy user)
# ---------------------------------------------------------------------------

#: Inline CSS — the page is self-contained (no external request, no CSP hole).
_PAGE_STYLE = (
    "body{margin:0;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
    "background:#f6f7f8;color:#1a1a1a;display:flex;align-items:center;justify-content:center;"
    "min-height:100vh}main{max-width:640px;width:100%;padding:32px;background:#fff;"
    "border-top:4px solid #01A982;border-radius:6px;box-shadow:0 1px 4px rgba(0,0,0,.12)}"
    "h1{font-size:20px;margin:0 0 12px}p{line-height:1.5;margin:8px 0}"
    "code{background:#f0f1f2;padding:1px 4px;border-radius:3px}"
    "ul{list-style:none;margin:16px 0;padding:0}"
    "li{margin:0}li a{display:block;padding:10px 12px;border:1px solid #e3e5e7;border-radius:6px;"
    "margin:6px 0;color:#01A982;font-weight:600;text-decoration:none}"
    "li a:hover{background:#f4fbf9}a{color:#01A982;font-weight:600}"
)


def render_buckets_page(identity: str, groups: Iterable[str], visible: Iterable[str]) -> str:
    """The ``/buckets`` landing page: the caller's identity and granted paths.

    Self-contained (inline CSS, no external request).  Every interpolated value
    is HTML-escaped — the identity and the group names come from the IdP, and
    the paths from an operator's policy document, so none of them is trusted.
    A glob grant is deliberately absent: it is enforced, not enumerable.
    """
    group_list = [group for group in groups if group]
    identity_html = html.escape(identity or "unknown")
    groups_html = html.escape(", ".join(group_list)) if group_list else "(none)"
    items: list[str] = []
    for path in visible:
        href = f"{BUCKETS_ROOT}/{quote(path, safe='/')}/"
        items.append(f'<li><a href="{html.escape(href, quote=True)}">{html.escape(path)}</a></li>')
    listing = (
        "<ul>" + "".join(items) + "</ul>" if items else "<p>No browseable buckets are granted to your groups yet.</p>"
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Buckets — filer-gate</title>"
        f"<style>{_PAGE_STYLE}</style></head>"
        "<body><main><h1>Buckets</h1>"
        f"<p>Signed in as <code>{identity_html}</code></p>"
        f"<p>Groups: <code>{groups_html}</code></p>"
        f"{listing}"
        '<p><a href="/__gate/logout">Sign out</a></p>'
        "</main></body></html>"
    )
