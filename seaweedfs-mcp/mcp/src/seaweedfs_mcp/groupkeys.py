"""Per-team group keys: which configured key belongs to which identity group.

One MCP deployment serves several teams.  Authentication stays where it was -
the shared ``mcp_auth`` API-key middleware, one key set re-read per request -
and this module adds the AUTHORIZATION half: it maps the key a request actually
presented to a group name, and the shared identity policy
(``identity_policy.py``) turns that group into bucket/prefix grants.

A configured group-key document is the AUTHORITATIVE credential source for the
MCP server: a key listed here authenticates by itself, and a presented key that
is not listed here is refused (401) even when ``MCP_API_KEYS`` would accept it.
That is what makes revocation monotonic - removing a line can only ever take
access away, never hand the caller the deployment-wide fallback - and it is why
the break-glass key has to be listed here too (under the policy's admin group,
so its use is auditable and revocable like any other key).

File format (mounted read-only; re-read per request on an mtime/size change, so
a rotated Secret lands without a pod restart)::

    # one "group: key" per line
    swfs-team-a: 4d1f...c9
    swfs-team-b: 9ab2...01

* blank lines and ``#`` comments are ignored (a comment may trail a line when
  the ``#`` is preceded by whitespace);
* a second line for the SAME group is the rotation window: every listed key
  resolves to that group, so a new key can be added, clients moved over and the
  old line removed with no outage;
* a key may belong to exactly ONE group.  Listing one key under two groups is a
  misconfiguration that would silently hand one team another team's scope, so
  it is refused (``GroupKeysError``) rather than resolved arbitrarily;
* a line carries exactly ONE ``:`` - the delimiter.  A key may not contain one,
  so a group name that accidentally contains a colon is refused instead of
  being silently shortened into a different group;
* an unset path => group keys are disabled (``None``): MCP_API_KEYS remains the
  credential source and every key keeps the legacy/full behaviour, which is what
  a deployment without teams looks like;
* a path that is SET but unreadable, malformed, or parses to ZERO keys =>
  ``GroupKeysError``; the server fails closed (503) instead of falling back to
  "no group".  An existing-but-empty file is an AUTHORITATIVE REVOCATION
  (mirroring mcp_auth's rule for the deployment key file), never a way to
  re-enable the legacy path: emptying the file must revoke every team key, not
  promote every deployment key.

Keys are never logged and never appear in an error message or a return value
except as the comparison operand itself: a leaked key file is a full compromise
of the team scopes, so diagnostics carry line numbers and group names only.

This module is MCP-side only (the gate has no bearer keys), so unlike
identity_policy.py it is NOT duplicated into gate/.
"""

from __future__ import annotations

import hmac
import os
import threading
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

import mcp_auth

__all__ = [
    "MAX_GROUP_KEYS_BYTES",
    "GroupKeyCache",
    "GroupKeysError",
    "load_group_keys",
    "match_group",
    "parse_group_keys",
]

#: A key file is a handful of lines; refuse anything that is not.
MAX_GROUP_KEYS_BYTES = 262144

#: Longest accepted group name.  The shared identity policy puts no limit on a
#: group name, so this only keeps a broken line from becoming a huge dict key.
MAX_GROUP_NAME_LENGTH = 128

_COMMENT = "#"
_COLON = ":"


class GroupKeysError(Exception):
    """The group-key file is unreadable or malformed.  Callers MUST fail closed."""


def _strip_comment(line: str) -> str:
    """Drop a trailing ``#`` comment (one that starts the line or follows whitespace).

    A ``#`` with no whitespace before it stays part of the value, so a key may
    contain one; the rule only has to be unambiguous, and this one is.
    """
    for index, char in enumerate(line):
        if char == _COMMENT and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def _validate_group(name: str, lineno: int) -> str:
    if not name:
        raise GroupKeysError(f"line {lineno}: empty group name")
    if len(name) > MAX_GROUP_NAME_LENGTH:
        raise GroupKeysError(f"line {lineno}: the group name is longer than {MAX_GROUP_NAME_LENGTH} characters")
    if any(not char.isprintable() for char in name):
        raise GroupKeysError(f"line {lineno}: the group name contains a control character")
    return name


def _validate_key(key: str, lineno: int, group: str) -> str:
    # The message names the group and the line, never the key material.
    if not key:
        raise GroupKeysError(f"line {lineno}: empty key for group {group!r}")
    if _COLON in key:
        # A second colon means the group name probably contained one, which the
        # first-colon split would silently shorten into a DIFFERENT group.
        raise GroupKeysError(f"line {lineno}: expected exactly one ':' (group: key)")
    if any(char.isspace() for char in key):
        raise GroupKeysError(f"line {lineno}: the key for group {group!r} must not contain whitespace")
    if any(not char.isprintable() for char in key):
        raise GroupKeysError(f"line {lineno}: the key for group {group!r} contains a control character")
    return key


def parse_group_keys(text: str) -> dict[str, tuple[str, ...]]:
    """Parse the key-file text into ``{group: (key, ...)}`` (raises GroupKeysError).

    Group order and per-group key order follow the file, so a rotation window
    reads exactly like the file.  Exact duplicate keys for one group collapse;
    a key under two different groups is an error (see the module docstring).
    """
    groups: dict[str, list[str]] = {}
    owner: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = _strip_comment(raw).strip()
        if not line:
            continue
        name, sep, key = line.partition(_COLON)
        if not sep:
            raise GroupKeysError(f"line {lineno}: expected 'group: key'")
        group = _validate_group(name.strip(), lineno)
        key = _validate_key(key.strip(), lineno, group)
        other = owner.get(key)
        if other is not None and other != group:
            raise GroupKeysError(f"line {lineno}: the same key is listed under two groups ({other!r} and {group!r})")
        owner[key] = group
        keys = groups.setdefault(group, [])
        if key not in keys:
            keys.append(key)
    return {group: tuple(keys) for group, keys in groups.items()}


def load_group_keys(path: str | os.PathLike[str] | None) -> dict[str, tuple[str, ...]] | None:
    """Read and parse the group-key file.  An empty path means disabled (None).

    A file that EXISTS and parses to zero keys raises: with the document
    configured, "no keys" is the operator's revocation verdict (exactly like an
    emptied MCP_API_KEYS_FILE), so the caller must fail closed rather than fall
    back to the deployment key set.  Unset the variable to disable group keys.
    """
    if not path:
        return None
    file_path = Path(path)
    try:
        raw = file_path.read_bytes()
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise GroupKeysError(f"{file_path}: cannot read the group-key file ({reason})") from exc
    if len(raw) > MAX_GROUP_KEYS_BYTES:
        raise GroupKeysError(f"{file_path}: larger than {MAX_GROUP_KEYS_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GroupKeysError(f"{file_path}: not valid UTF-8 ({exc.reason})") from exc
    try:
        parsed = parse_group_keys(text)
    except GroupKeysError as exc:
        raise GroupKeysError(f"{file_path}: {exc}") from exc
    if not parsed:
        raise GroupKeysError(
            f"{file_path}: contains no group keys (an existing but empty file is an authoritative "
            "revocation, not 'disabled' - unset the variable to disable group keys)"
        )
    return parsed


class GroupKeyCache:
    """mtime/size-cached group-key loader.  Thread-safe; raises on a bad file.

    A file that was valid and then becomes invalid raises from then on (the
    caller fails closed) until the file changes again: silently keeping a stale
    scope is exactly the failure mode this cache must not have.  A GONE file
    raises too - the path is configured, so a missing mount is a
    misconfiguration, not "groups disabled" - and so does a file that reads ZERO
    keys: an emptied document revokes every team key instead of re-enabling the
    deployment fallback (see load_group_keys).
    """

    def __init__(self, path: str | None) -> None:
        self._path = path or None
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._keys: dict[str, tuple[str, ...]] | None = None
        self._error: GroupKeysError | None = None

    @property
    def path(self) -> str | None:
        return self._path

    def get(self) -> dict[str, tuple[str, ...]] | None:
        """The parsed group keys, or None when group keys are disabled."""
        if not self._path:
            return None
        try:
            stat = os.stat(self._path)
        except OSError as exc:
            reason = exc.strerror or str(exc)
            raise GroupKeysError(f"{self._path}: cannot stat the group-key file ({reason})") from exc
        stamp = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if stamp == self._stamp:
                if self._error is not None:
                    raise self._error
                return self._keys
            try:
                keys = load_group_keys(self._path)
            except GroupKeysError as exc:
                self._stamp, self._keys, self._error = stamp, None, exc
                raise
            self._stamp, self._keys, self._error = stamp, keys, None
            return keys


def match_group(
    scope: MutableMapping[str, Any],
    cache: GroupKeyCache,
) -> str | None:
    """The group whose configured key this request presented, or None.

    Header handling is the shared middleware's (``mcp_auth.presented_keys``:
    ``Authorization: Bearer``, ``X-API-Key`` and the proxy-forwarded token), and
    every comparison is constant-time.  The forwarded token is collected only
    from a trusted proxy peer (mcp_auth gates it on MCP_CALLER_TRUSTED_CIDRS by
    default, AEGIS-LLM-007), so a direct caller cannot present it and be mapped
    to a team group.  None means "no group key matched" -
    the document is not configured (legacy behaviour) or the caller presented a
    key it does not list.  With a configured document the middleware refuses
    that key (401) rather than promoting it to the deployment key access:
    revocation must not increase privilege.

    Raises GroupKeysError when the file is configured but unreadable/invalid;
    the caller MUST fail closed.
    """
    keys = cache.get()
    if not keys:
        return None
    candidates = mcp_auth.presented_keys(scope)
    if not candidates:
        return None
    for group, group_keys in keys.items():
        for configured in group_keys:
            expected = configured.encode("utf-8")
            for candidate in candidates:
                if hmac.compare_digest(candidate.encode("utf-8"), expected):
                    return group
    return None
