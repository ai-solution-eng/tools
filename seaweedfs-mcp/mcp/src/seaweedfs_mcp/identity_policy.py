"""Identity policy: group -> bucket/prefix grants, shared by both services.

One document, two enforcement points: the filer gate (browser paths) and the
SeaweedFS MCP server (agent tool calls).  The file is rendered by Helm from the
identityPolicy values block, mounted read-only, and re-read per request on an
mtime/size change, so an edit needs no restart.

Document shape (JSON; the chart renders it from values.yaml with toJson)::

    {
      "version": 1,
      "admins":   ["swfs-admins"],
      "readonly": ["swfs-readers"],
      "deny":     ["*-secrets"],
      "groups": {
        "swfs-team-a": ["team-a", "shared/team-a*"],
        "swfs-team-b": ["team-b"]
      },
      "uiPaths": ["/seaweedfsstatic/", "/favicon.ico"]
    }

Semantics (deliberately small - see documentation/IDENTITY.md):

* A grant is "bucket" or "bucket/prefix"; *, ? and [] glob both parts.  A
  grant with no prefix covers the whole bucket.
* "deny" wins over every grant, matched against the bucket AND the full
  target.  Admins are not subject to it (they are the operator).
* A caller's grants are the UNION over the groups it resolved to.
* "admins" see everything; "readonly" callers may not write.
* No matching group => no access (fail closed).
* An unset path => the policy is disabled and callers keep today's behaviour.
* A path that is set but unreadable or invalid => PolicyError; callers MUST
  fail closed (503) and never fall back to "allow everything".

This module is duplicated byte-for-byte into both service packages because the
two images have separate build contexts; tests/test_identity_policy_parity.py
asserts the copies stay identical.
"""

from __future__ import annotations

import fnmatch
import json
import os
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

#: A policy document is small; refuse anything that is not.
MAX_POLICY_BYTES = 262144

POLICY_VERSION = 1

#: HTTP methods that change the store.  A readonly caller may use none of them.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: Methods a readonly caller MAY use.  Deliberately an allowlist, not "not in
#: WRITE_METHODS": the proxy forwards every method, so an unlisted one (MKCOL,
#: MOVE, COPY, PROPPATCH, a future WebDAV verb) must fail closed for a readonly
#: caller rather than be classified as a read.
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_GLOB_CHARS = frozenset("*?[")

_NUL = chr(0)
_BACKSLASH = chr(92)


class PolicyError(Exception):
    """The policy document is unreadable or invalid.  Callers MUST fail closed."""


@dataclass(frozen=True)
class Policy:
    """One parsed identity policy.  Immutable and safe to share across requests."""

    groups: Mapping[str, tuple[str, ...]]
    admins: frozenset[str] = frozenset()
    readonly: frozenset[str] = frozenset()
    deny: tuple[str, ...] = ()
    ui_paths: tuple[str, ...] = ()
    source: str = "<memory>"

    def grants_for(self, groups: Iterable[str]) -> tuple[str, ...]:
        """Union of the grants of every group in *groups*, in first-seen order."""
        out: list[str] = []
        for group in groups:
            for grant in self.groups.get(group, ()):
                if grant not in out:
                    out.append(grant)
        return tuple(out)


def _has_glob(value: str) -> bool:
    return any(ch in value for ch in _GLOB_CHARS)


def _as_str_tuple(value: object, where: str) -> tuple[str, ...]:
    """Normalise an optional string-or-list-of-strings field."""
    if value is None:
        return ()
    if isinstance(value, str):
        items: list[object] = [value]
    elif isinstance(value, list):
        items = list(value)
    else:
        raise PolicyError(f"{where} must be a string or a list of strings")
    out: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise PolicyError(f"{where} contains a non-string or empty entry")
        out.append(item.strip())
    return tuple(out)


def _validate_grant(grant: str, source: str, group: str) -> None:
    if grant.startswith("/"):
        raise PolicyError(f"{source}: groups[{group!r}] grant {grant!r} must not start with '/'")
    if _NUL in grant:
        raise PolicyError(f"{source}: groups[{group!r}] grant {grant!r} contains a NUL")
    if ".." in grant.split("/"):
        raise PolicyError(f"{source}: groups[{group!r}] grant {grant!r} must not contain a '..' segment")


#: URL prefixes that address DATA.  A uiPaths entry must never overlap one of
#: them: the static allowlist is decided before the target check, so an entry
#: like "/buckets/" would silently turn the policy into "allow everything".
_DATA_PATH_PREFIXES = ("/buckets", "/dir")


def _validate_ui_path(entry: str, source: str) -> None:
    if _NUL in entry or ".." in entry.split("/"):
        raise PolicyError(f"{source}: uiPaths entry {entry!r} must not contain NUL or '..'")
    normalised = entry.rstrip("/")
    if not normalised:
        # "/" is ignored at request time (see the gate's static check); it is a
        # mistake, not a policy error, because it cannot widen anything.
        return
    for data in _DATA_PATH_PREFIXES:
        if normalised == data or normalised.startswith(data + "/") or data.startswith(normalised):
            raise PolicyError(
                f"{source}: uiPaths entry {entry!r} overlaps the data surface {data!r}: "
                "the static allowlist is decided before the bucket check, so an entry "
                "covering /buckets or /dir would disable the policy"
            )


def parse_policy(doc: object, *, source: str = "<memory>") -> Policy:
    """Validate one decoded document into a Policy (raises PolicyError)."""
    if not isinstance(doc, dict):
        raise PolicyError(f"{source}: the document must be a JSON object")
    version = doc.get("version", POLICY_VERSION)
    if version != POLICY_VERSION:
        raise PolicyError(f"{source}: unsupported version {version!r} (expected {POLICY_VERSION})")
    raw_groups = doc.get("groups") or {}
    if not isinstance(raw_groups, dict):
        raise PolicyError(f"{source}: 'groups' must be an object of group -> list")
    groups: dict[str, tuple[str, ...]] = {}
    for name, value in raw_groups.items():
        if not isinstance(name, str) or not name.strip():
            raise PolicyError(f"{source}: group names must be non-empty strings")
        grants = _as_str_tuple(value, f"{source}: groups[{name!r}]")
        for grant in grants:
            _validate_grant(grant, source, name)
        groups[name.strip()] = grants
    ui_paths = _as_str_tuple(doc.get("uiPaths"), f"{source}: 'uiPaths'")
    for entry in ui_paths:
        _validate_ui_path(entry, source)
    return Policy(
        groups=groups,
        admins=frozenset(_as_str_tuple(doc.get("admins"), f"{source}: 'admins'")),
        readonly=frozenset(_as_str_tuple(doc.get("readonly"), f"{source}: 'readonly'")),
        deny=_as_str_tuple(doc.get("deny"), f"{source}: 'deny'"),
        ui_paths=ui_paths,
        source=source,
    )


def load_policy(path: str | os.PathLike[str] | None) -> Policy | None:
    """Read and parse the policy file.  An empty path means disabled (None)."""
    if not path:
        return None
    file_path = Path(path)
    try:
        raw = file_path.read_bytes()
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise PolicyError(f"{file_path}: cannot read the identity policy ({reason})") from exc
    if len(raw) > MAX_POLICY_BYTES:
        raise PolicyError(f"{file_path}: larger than {MAX_POLICY_BYTES} bytes")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PolicyError(f"{file_path}: not valid JSON ({exc})") from exc
    return parse_policy(doc, source=str(file_path))


def normalize_target(raw: str | None) -> str | None:
    """Normalise a caller-supplied target path, or None when it is unusable.

    Repeatedly percent-decodes (so %252e%252e cannot smuggle a ".."), folds
    backslashes to separators, drops empty and "." segments, and rejects any
    ".." segment, NUL, CR or LF.  The result has no leading or trailing slash
    and is the "bucket/rest" form the matcher expects.
    """
    if not raw:
        return None
    text = raw
    for _ in range(3):
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    if not text or _NUL in text or chr(10) in text or chr(13) in text:
        return None
    segments: list[str] = []
    for segment in text.replace(_BACKSLASH, "/").split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            return None
        segments.append(segment)
    if not segments:
        return None
    return "/".join(segments)


def grant_matches(grant: str, target: str) -> bool:
    """True when *grant* covers the normalised *target* (bucket/rest)."""
    bucket, _, rest = target.partition("/")
    grant_bucket, sep, grant_prefix = grant.partition("/")
    if not fnmatch.fnmatchcase(bucket, grant_bucket):
        return False
    if not sep or not grant_prefix:
        return True
    if _has_glob(grant_prefix):
        return fnmatch.fnmatchcase(rest, grant_prefix)
    return rest == grant_prefix or rest.startswith(grant_prefix + "/")


def is_denied(policy: Policy, target: str) -> bool:
    """True when a deny pattern covers *target* (matched as bucket and as path)."""
    bucket, _, _ = target.partition("/")
    return any(fnmatch.fnmatchcase(target, pattern) or fnmatch.fnmatchcase(bucket, pattern) for pattern in policy.deny)


def is_admin(policy: Policy, groups: Iterable[str]) -> bool:
    return any(group in policy.admins for group in groups)


def is_readonly(policy: Policy, groups: Iterable[str]) -> bool:
    return any(group in policy.readonly for group in groups)


def may_write(policy: Policy, groups: Iterable[str], method: str) -> bool:
    """True when *method* is allowed for this caller.

    Reads are always allowed.  For a readonly caller every method outside
    READ_METHODS is refused, so a verb nobody thought of fails closed.
    """
    if method.upper() in READ_METHODS:
        return True
    group_list = list(groups)
    if is_admin(policy, group_list):
        return True
    return not is_readonly(policy, group_list)


def allows(policy: Policy, groups: Iterable[str], target: str | None) -> bool:
    """The one decision both surfaces use for a single target path."""
    normalised = normalize_target(target)
    if normalised is None:
        return False
    group_list = list(groups)
    if is_admin(policy, group_list):
        return True
    if is_denied(policy, normalised):
        return False
    return any(grant_matches(grant, normalised) for grant in policy.grants_for(group_list))


def visible_paths(policy: Policy, groups: Iterable[str]) -> tuple[str, ...]:
    """Concrete (glob-free) grants a caller may browse, for the landing page.

    Glob grants are still enforced by allows(); they are simply not enumerable
    without listing the filer, so they do not appear on the page.
    """
    out: list[str] = []
    for grant in policy.grants_for(groups):
        if _has_glob(grant) or is_denied(policy, grant) or grant in out:
            continue
        out.append(grant)
    return tuple(sorted(out))


class PolicyCache:
    """mtime/size-cached policy loader.  Thread-safe; raises on a bad document.

    A document that was valid and then becomes invalid raises from then on (the
    caller fails closed) until the file changes again: a security control that
    silently keeps enforcing a stale policy is worse than a loud 503.
    """

    def __init__(self, path: str | None) -> None:
        self._path = path or None
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._policy: Policy | None = None
        self._error: PolicyError | None = None

    @property
    def path(self) -> str | None:
        return self._path

    def get(self) -> Policy | None:
        if not self._path:
            return None
        try:
            stat = os.stat(self._path)
        except OSError as exc:
            reason = exc.strerror or str(exc)
            raise PolicyError(f"{self._path}: cannot stat the identity policy ({reason})") from exc
        stamp = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if stamp == self._stamp:
                if self._error is not None:
                    raise self._error
                return self._policy
            try:
                policy = load_policy(self._path)
            except PolicyError as exc:
                self._stamp, self._policy, self._error = stamp, None, exc
                raise
            self._stamp, self._policy, self._error = stamp, policy, None
            return policy
