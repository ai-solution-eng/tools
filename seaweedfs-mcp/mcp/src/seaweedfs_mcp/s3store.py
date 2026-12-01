"""S3 access layer for the SeaweedFS MCP server — boto3 factory, presigning, bounded text reads.

This module owns EVERYTHING that talks to the object store. It deliberately has
no MCP imports: the whole surface is unit-testable with botocore's Stubber (see
tests/test_s3store.py) and reusable by any other Python caller.

Product contract (the reason this server exists):

* No bytes in the model context. Nothing here returns object bytes. read_text
  returns decoded, size-capped TEXT plus explicit truncation metadata; every
  other read returns metadata only. Binary content is reachable exclusively
  through presign_get URLs that the caller fetches itself (curl/wget) — which
  is also the only way to land a file on the caller's own disk without paying
  context tokens for it.
* Deterministic, cache-friendly responses. Fixed key order, sorted lists,
  ISO-8601 UTC timestamps, and no wall-clock ("generated_at"/"now") fields, so
  two identical calls produce byte-identical JSON.
* Presigned URLs are host-bound. SigV4 folds the Host header into the
  signature, so a URL signed for the cluster endpoint fails with
  SignatureDoesNotMatch on the public host (and vice versa). presign_* therefore
  builds/uses one client PER endpoint and signs against that endpoint's host.

Per-caller scope (multi-team deployments):

* A caller's identity group (resolved from its bearer key by the server, see
  groupkeys.py) becomes a ``CallerScope``: the concrete bucket/prefix grants the
  shared identity policy (identity_policy.py) gives that group.  Every tool path
  enforces it: ``_bucket`` refuses a bucket the caller cannot see, each method
  refuses a target outside the scope, and list_buckets/list_objects filter their
  results.
* Matching is never re-implemented here: ``identity_policy.allows`` makes every
  single-target decision (globs, deny patterns, admin membership) and
  ``visible_paths`` supplies the enumerable grants.
* No policy document, or a caller whose key is not a group key (the deployment /
  break-glass key), means a LEGACY scope: the behaviour is exactly the
  pre-groups one, ``MCP_ALLOWED_BUCKETS`` and nothing else.  An active group scope
  with no grants denies everything - an empty allowlist must never mean "every
  bucket" for a scoped caller.

Configuration is env-only (the Helm chart wires exactly these names); see
S3Config.from_env and the README env-var table.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ProxyConnectionError,
    ReadTimeoutError,
    SSLError,
)

from . import identity_policy

__all__ = [
    "DEFAULT_MAX_READ_BYTES",
    "DEFAULT_PRESIGN_MAX_TTL",
    "DEFAULT_PRESIGN_TTL",
    "DEFAULT_PUT_CONTENT_TYPE",
    "DEFAULT_READY_TIMEOUT_SECONDS",
    "DEFAULT_REGION",
    "ENDPOINT_CHOICES",
    "HARD_MAX_PRESIGN_TTL",
    "HARD_MAX_READ_BYTES",
    "MAX_LIST_LIMIT",
    "MAX_PUT_TEXT_BYTES",
    "MAX_SEARCH_SCAN",
    "BinaryContentError",
    "BucketNotAllowedError",
    "CallerScope",
    "S3AccessDeniedError",
    "S3Config",
    "S3ConfigError",
    "S3NotFoundError",
    "S3Store",
    "S3StoreError",
    "S3UnreachableError",
    "ScopeNotAllowedError",
    "WriteDisabledError",
    "botocore_config",
    "build_s3_client",
    "scope_for_group",
    "short_reason",
    "tls_verify_setting",
]

# ---------------------------------------------------------------------------
# Bounds (the "never blow up the context window" numbers)
# ---------------------------------------------------------------------------

#: Default hard ceiling for one read_text call (bytes read from S3).
DEFAULT_MAX_READ_BYTES = 65536

#: Absolute ceiling for MCP_MAX_READ_BYTES — 1 MiB of text is already a lot of
#: tokens, far more than any agent should pull in one tool result. The env var
#: is clamped to this no matter what the chart says.
HARD_MAX_READ_BYTES = 1048576

#: Default presigned-URL lifetime (seconds) and its operator ceiling.
DEFAULT_PRESIGN_TTL = 900
DEFAULT_PRESIGN_MAX_TTL = 3600

#: SigV4's own presign ceiling: X-Amz-Expires > 7 days is rejected by S3.
HARD_MAX_PRESIGN_TTL = 604800

#: list_objects page cap (S3 list_objects_v2 MaxKeys maximum).
MAX_LIST_LIMIT = 1000

#: search_objects scans at most this many keys before it stops and says so.
MAX_SEARCH_SCAN = 5000

#: put_text input cap (UTF-8 bytes). Anything bigger goes through presign_put.
MAX_PUT_TEXT_BYTES = 65536

DEFAULT_REGION = "us-east-1"
DEFAULT_PUT_CONTENT_TYPE = "text/plain; charset=utf-8"

#: presign_get/presign_put endpoint selector values.
ENDPOINT_CHOICES = ("auto", "cluster", "public")

#: Required env vars — startup fails loud when one is missing.
REQUIRED_ENV_VARS = ("S3_ENDPOINT", "S3_ACCESS_KEY", "S3_SECRET_KEY")

#: Readiness probe (/readyz) budget: ONE cheap S3 call with ZERO retries, so a
#: probe answers inside its deadline instead of stacking connection attempts.
DEFAULT_READY_TIMEOUT_SECONDS = 2.0
MIN_READY_TIMEOUT_SECONDS = 0.1
MAX_READY_TIMEOUT_SECONDS = 60.0

#: Content types treated as text without sniffing (bare media type, lowercase).
TEXT_CONTENT_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/yaml",
        "application/x-yaml",
        "application/ndjson",
        "application/x-ndjson",
        "application/javascript",
        "application/x-sh",
        "application/sql",
    }
)

TEXT_CONTENT_TYPE_PREFIXES = ("text/",)
TEXT_CONTENT_TYPE_SUFFIXES = ("+json", "+xml", "+yaml", "+ndjson")

#: Appended to a truncated read_text result. Deterministic: no timestamps.
_TRUNCATION_MARKER = (
    "\n\n[... truncated: bytes {offset}-{next_offset} of {total_size} returned;"
    " call read_text with offset={next_offset} to continue ...]"
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class S3StoreError(Exception):
    """Expected, operator-actionable failure talking to the object store.

    The MCP layer turns these into tool errors carrying this message (never a
    traceback), so the text is written for an agent/operator to act on.
    """


class S3ConfigError(S3StoreError):
    """The server is misconfigured (missing/invalid env vars)."""


class S3NotFoundError(S3StoreError):
    """The bucket or object does not exist."""


class S3AccessDeniedError(S3StoreError):
    """The credentials are wrong or lack permission for the operation."""


class BucketNotAllowedError(S3StoreError):
    """The bucket is outside MCP_ALLOWED_BUCKETS."""


class BinaryContentError(S3StoreError):
    """read_text was pointed at non-text content — use presign_get instead."""


class S3UnreachableError(S3StoreError):
    """The endpoint could not be reached (connection, proxy or TLS failure)."""


class WriteDisabledError(S3StoreError):
    """A write operation was attempted while MCP_ALLOW_WRITE is off."""


class ScopeNotAllowedError(S3StoreError):
    """The target is outside the caller's group scope (bucket, prefix or read-only).

    Separate from BucketNotAllowedError on purpose: that one is the deployment
    allowlist (MCP_ALLOWED_BUCKETS), this one is the per-team identity policy.
    Both name ONLY the requested target - never the scope's other buckets or
    prefixes, which belong to other teams.
    """


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _env_text(environ: Mapping[str, str], name: str) -> str:
    """Env value, stripped, with unset/blank both mapping to ''."""
    return str(environ.get(name, "") or "").strip()


def _env_flag(environ: Mapping[str, str], name: str, default: bool) -> bool:
    """Truthy/falsy env flag ('0', 'false', 'no', 'off' are false)."""
    raw = _env_text(environ, name).lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def _env_int(
    environ: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Integer env value, clamped into [minimum, maximum] (bounds inclusive)."""
    raw = _env_text(environ, name)
    if raw:
        try:
            value = int(raw)
        except ValueError as exc:
            raise S3ConfigError(f"{name} must be an integer (got {raw!r})") from exc
    else:
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _env_float(
    environ: Mapping[str, str],
    name: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    """Float env value, clamped into [minimum, maximum] (bounds inclusive)."""
    raw = _env_text(environ, name)
    if raw:
        try:
            value = float(raw)
        except ValueError as exc:
            raise S3ConfigError(f"{name} must be a number (got {raw!r})") from exc
    else:
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _etag(value: Any) -> str | None:
    """S3 ETags arrive quoted; return the bare value for stable JSON."""
    if value is None:
        return None
    text = str(value)
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        return text[1:-1]
    return text


def _isoformat(value: Any) -> str | None:
    """botocore datetime -> 'YYYY-MM-DDTHH:MM:SSZ' (UTC); strings pass through.

    Fixed precision, always UTC: no local time, no microseconds, no
    'generated_at' — the same object always renders the same string.
    """
    if value is None:
        return None
    moment: Any = value
    if isinstance(moment, str):
        # Some S3-compatible gateways hand botocore a string instead of a
        # datetime; normalize it when it parses, otherwise pass it through.
        try:
            # Python 3.11+ accepts the trailing "Z" directly.
            moment = datetime.fromisoformat(moment.strip())
        except ValueError:
            return value
    if isinstance(moment, datetime):
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(moment)


def _object_summary(item: Mapping[str, Any]) -> dict[str, Any]:
    """One S3 object listing entry -> the server's stable object shape."""
    return {
        "key": str(item.get("Key", "")),
        "size": int(item.get("Size", 0) or 0),
        "etag": _etag(item.get("ETag")),
        "last_modified": _isoformat(item.get("LastModified")),
    }


def _is_text_content_type(content_type: str) -> bool:
    """True when the declared content type is one this server will decode as text."""
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if not ctype:
        return False
    if ctype in TEXT_CONTENT_TYPES:
        return True
    if ctype.startswith(TEXT_CONTENT_TYPE_PREFIXES):
        return True
    return ctype.endswith(TEXT_CONTENT_TYPE_SUFFIXES)


def _decode_utf8_prefix(raw: bytes) -> tuple[str | None, int]:
    """Decode as much of raw as is valid UTF-8, without splitting a character.

    Returns (text, bytes_consumed) — bytes_consumed may be smaller than
    len(raw) when the read window cut a multi-byte character in half (the
    normal case), so the caller's next_offset resumes on a character boundary.
    Returns (None, 0) when raw is not UTF-8 at all (binary).
    """
    if not raw:
        return "", 0
    for trim in range(4):
        candidate = raw[: len(raw) - trim] if trim else raw
        if not candidate:
            break
        try:
            return candidate.decode("utf-8"), len(candidate)
        except UnicodeDecodeError:
            continue
    return None, 0


def short_reason(exc: BaseException, limit: int = 160) -> str:
    """One-line, length-capped failure reason for probe bodies.

    Configuration VALUES are never interpolated into these messages (the
    errors carry env-var NAMES at most), and the cap keeps a noisy botocore
    message from bloating a probe response.
    """
    text = " ".join(str(exc).split()) or exc.__class__.__name__
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


def _readiness_reason(exc: S3StoreError) -> str:
    """Short, publishable reason for a failed readiness probe.

    Deliberately generic for the auth case: a probe body is world-readable to
    anyone who can reach the pod, so it must not echo credential env-var names,
    bucket policy details, or configuration values.
    """
    if isinstance(exc, S3AccessDeniedError):
        return "access denied (credentials or bucket policy rejected the probe)"
    if isinstance(exc, S3NotFoundError):
        return "bucket not found"
    if isinstance(exc, S3ConfigError):
        return "server not configured"
    if isinstance(exc, S3UnreachableError):
        # The underlying botocore message embeds the endpoint URL; a probe body
        # is reachable without a key, so keep it generic here.
        return "object store unreachable (connection or TLS failure)"
    return short_reason(exc)


def _binary_message(bucket: str, key: str, content_type: str) -> str:
    """The refusal text: always tells the caller how to get the bytes instead."""
    return (
        f"{bucket}/{key} is binary content (content type: {content_type or 'unknown'}); "
        "this server never returns object bytes. Call presign_get(bucket, key) to get a "
        "time-limited URL, download the object to your own disk (curl/wget), and read it "
        "locally."
    )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class S3Config:
    """Resolved server configuration (env-only, read once at startup)."""

    endpoint: str
    public_endpoint: str | None
    region: str
    access_key: str
    secret_key: str
    allowed_buckets: tuple[str, ...] = ()
    max_read_bytes: int = DEFAULT_MAX_READ_BYTES
    presign_ttl: int = DEFAULT_PRESIGN_TTL
    presign_max_ttl: int = DEFAULT_PRESIGN_MAX_TTL
    presign_endpoint: str = "auto"
    ready_timeout_seconds: float = DEFAULT_READY_TIMEOUT_SECONDS
    allow_write: bool = False
    tls_verify: bool = True
    tls_ca_file: str | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> S3Config:
        """Build the config from environment variables (see the README table).

        Raises S3ConfigError with a message naming the offending variable — a
        misconfigured pod must fail loud at startup, not on the first tool call.
        """
        env = os.environ if environ is None else environ

        missing = [name for name in REQUIRED_ENV_VARS if not _env_text(env, name)]
        if missing:
            raise S3ConfigError(
                "missing required environment variable(s): "
                + ", ".join(missing)
                + " (the server needs S3_ENDPOINT, S3_ACCESS_KEY and S3_SECRET_KEY — see the README)"
            )

        endpoint = _env_text(env, "S3_ENDPOINT").rstrip("/")
        if not endpoint.startswith(("http://", "https://")):
            raise S3ConfigError(f"S3_ENDPOINT must start with http:// or https:// (got {endpoint!r})")

        public_endpoint = _env_text(env, "S3_PUBLIC_ENDPOINT").rstrip("/") or None
        if public_endpoint is not None and not public_endpoint.startswith(("http://", "https://")):
            raise S3ConfigError(f"S3_PUBLIC_ENDPOINT must start with http:// or https:// (got {public_endpoint!r})")

        # Presign lifetime: the operator ceiling first, then the default clamped
        # into it (so lowering the ceiling also lowers the default).
        presign_max_ttl = _env_int(
            env,
            "MCP_PRESIGN_MAX_TTL",
            DEFAULT_PRESIGN_MAX_TTL,
            minimum=1,
            maximum=HARD_MAX_PRESIGN_TTL,
        )
        presign_ttl = _env_int(
            env,
            "MCP_PRESIGN_TTL",
            DEFAULT_PRESIGN_TTL,
            minimum=1,
            maximum=presign_max_ttl,
        )

        # Default endpoint choice for presigning (MCP_PRESIGN_ENDPOINT): the
        # per-call "auto" selector resolves through this operator setting, so a
        # chart can pin every presigned URL to the cluster or the public host.
        # Validated here so an unknown value fails the pod at startup.
        presign_endpoint = _env_text(env, "MCP_PRESIGN_ENDPOINT").lower() or "auto"
        if presign_endpoint not in ENDPOINT_CHOICES:
            raise S3ConfigError(
                f"MCP_PRESIGN_ENDPOINT must be one of {', '.join(ENDPOINT_CHOICES)} (got {presign_endpoint!r})"
            )
        if presign_endpoint == "public" and public_endpoint is None:
            raise S3ConfigError("MCP_PRESIGN_ENDPOINT=public requires S3_PUBLIC_ENDPOINT to be set")

        # Read ceiling: MCP_MAX_READ_BYTES wins over the fleet-standard alias
        # MCP_FILE_BYTES_MAX when both are set.
        raw_read_bytes = _env_text(env, "MCP_MAX_READ_BYTES") or _env_text(env, "MCP_FILE_BYTES_MAX")
        if raw_read_bytes:
            try:
                max_read_bytes = int(raw_read_bytes)
            except ValueError as exc:
                raise S3ConfigError(
                    f"MCP_MAX_READ_BYTES / MCP_FILE_BYTES_MAX must be an integer (got {raw_read_bytes!r})"
                ) from exc
        else:
            max_read_bytes = DEFAULT_MAX_READ_BYTES
        max_read_bytes = min(max(1, max_read_bytes), HARD_MAX_READ_BYTES)

        allowed_buckets = tuple(
            sorted({chunk.strip() for chunk in _env_text(env, "MCP_ALLOWED_BUCKETS").split(",") if chunk.strip()})
        )

        tls_ca_file = _env_text(env, "MCP_TLS_CA_FILE") or None
        if tls_ca_file is not None and not os.path.isfile(tls_ca_file):
            raise S3ConfigError(f"MCP_TLS_CA_FILE is set but not a readable file: {tls_ca_file!r}")

        # /readyz budget: a probe must answer inside its deadline, so the call
        # gets one short timeout and zero retries (see S3Store.readiness).
        ready_timeout_seconds = _env_float(
            env,
            "MCP_READY_TIMEOUT_SECONDS",
            DEFAULT_READY_TIMEOUT_SECONDS,
            minimum=MIN_READY_TIMEOUT_SECONDS,
            maximum=MAX_READY_TIMEOUT_SECONDS,
        )

        return cls(
            endpoint=endpoint,
            public_endpoint=public_endpoint,
            region=_env_text(env, "S3_REGION") or DEFAULT_REGION,
            access_key=_env_text(env, "S3_ACCESS_KEY"),
            secret_key=_env_text(env, "S3_SECRET_KEY"),
            allowed_buckets=allowed_buckets,
            max_read_bytes=max_read_bytes,
            presign_ttl=presign_ttl,
            presign_max_ttl=presign_max_ttl,
            presign_endpoint=presign_endpoint,
            ready_timeout_seconds=ready_timeout_seconds,
            allow_write=_env_flag(env, "MCP_ALLOW_WRITE", False),
            tls_verify=_env_flag(env, "MCP_TLS_VERIFY", True),
            tls_ca_file=tls_ca_file,
        )


# ---------------------------------------------------------------------------
# boto3 client factory
# ---------------------------------------------------------------------------


def botocore_config(
    *,
    connect_timeout: float = 5.0,
    read_timeout: float = 30.0,
    max_attempts: int = 3,
) -> Config:
    """The ONE botocore config every client uses.

    * signature_version="s3v4" — SigV4, which SeaweedFS and every
      S3-compatible gateway expects (and what presigned URLs must use).
    * s3={"addressing_style": "path"} — path-style addressing, mandatory for
      SeaweedFS and for any in-cluster endpoint with no wildcard DNS:
      http://seaweedfs-s3:8333/bucket/key, never
      bucket.seaweedfs-s3:8333/key.

    The three timeout/retry knobs exist for the readiness-probe client, which
    runs with MCP_READY_TIMEOUT_SECONDS and ZERO retries so /readyz answers
    inside its deadline instead of stacking connection attempts.
    """
    return Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        retries={"max_attempts": max_attempts, "mode": "standard"},
        max_pool_connections=16,
    )


def tls_verify_setting(config: S3Config) -> bool | str:
    """The verify= value for boto3: False, a CA-bundle path, or True.

    MCP_TLS_CA_FILE carries the PCAI internal CA when the public endpoint is
    served by the platform's TLS terminator.
    """
    if not config.tls_verify:
        return False
    return config.tls_ca_file or True


def build_s3_client(
    config: S3Config,
    endpoint: str,
    *,
    connect_timeout: float = 5.0,
    read_timeout: float = 30.0,
    max_attempts: int = 3,
) -> Any:
    """A boto3 S3 client bound to ONE endpoint host.

    Presigned URLs are host-bound, so a client is never reused across the
    cluster and public endpoints (see S3Store._client_for). The timeout/retry
    overrides are for the short-budget readiness-probe client.
    """
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=config.region,
        aws_access_key_id=config.access_key,
        aws_secret_access_key=config.secret_key,
        config=botocore_config(
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            max_attempts=max_attempts,
        ),
        verify=tls_verify_setting(config),
    )


def _translate_client_error(operation: str, exc: ClientError) -> S3StoreError:
    """S3 error -> the server's actionable error type (message written for a human)."""
    error = exc.response.get("Error") or {}
    code = str(error.get("Code") or "")
    message = str(error.get("Message") or "")
    status = (exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    detail = code or (str(status) if status else "unknown error")
    if message:
        detail = f"{detail}: {message}"
    if code == "NoSuchBucket":
        return S3NotFoundError(f"{operation}: bucket not found ({detail})")
    if code in ("NoSuchKey", "NotFound", "404") or status == 404:
        return S3NotFoundError(f"{operation}: object not found ({detail})")
    if code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "403") or status == 403:
        return S3AccessDeniedError(
            f"{operation}: access denied — check S3_ACCESS_KEY/S3_SECRET_KEY and the bucket policy ({detail})"
        )
    return S3StoreError(f"{operation} failed ({detail})")


# ---------------------------------------------------------------------------
# Per-caller scope
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CallerScope:
    """What ONE caller may touch - the bucket/prefix grants of its identity group.

    ``group`` is None for a LEGACY caller: the deployment (break-glass) key, any
    caller while no identity policy is configured, or a stdio session.  A legacy
    caller keeps the pre-groups behaviour, which is the deployment-wide
    ``MCP_ALLOWED_BUCKETS`` allowlist and nothing else.

    The scope is a thin, immutable view over the shared identity policy: it
    never re-implements matching.  ``visible_paths`` supplies the concrete
    (glob-free) grants enumeration uses, and ``identity_policy.allows`` makes
    every single-target decision, so globs, deny patterns and admin membership
    behave exactly as they do on the gate's browser paths.
    """

    group: str | None = None
    policy: identity_policy.Policy | None = None

    @property
    def legacy(self) -> bool:
        """True when this caller keeps the deployment-wide (pre-groups) behaviour."""
        return self.policy is None or self.group is None

    @property
    def admin(self) -> bool:
        """True when the group is listed in the policy's admins (sees everything)."""
        policy, group = self.policy, self.group
        if policy is None or group is None:
            return False
        return identity_policy.is_admin(policy, [group])

    @property
    def readonly(self) -> bool:
        """True when the group is listed in the policy's readonly set."""
        policy, group = self.policy, self.group
        if policy is None or group is None:
            return False
        return identity_policy.is_readonly(policy, [group])

    def allows(self, target: str | None) -> bool:
        """True when the policy lets this caller touch ``target`` ("bucket/rest")."""
        policy, group = self.policy, self.group
        if policy is None or group is None:
            return True
        return identity_policy.allows(policy, [group], target)

    def may_write(self) -> bool:
        """True when the policy lets this caller write (admins and non-readonly do)."""
        policy, group = self.policy, self.group
        if policy is None or group is None:
            return True
        return identity_policy.may_write(policy, [group], "PUT")

    def visible_paths(self) -> tuple[str, ...]:
        """The caller's concrete (glob-free) grants, sorted; empty when legacy."""
        policy, group = self.policy, self.group
        if policy is None or group is None:
            return ()
        return identity_policy.visible_paths(policy, [group])

    def buckets(self) -> tuple[str, ...]:
        """The buckets the caller may browse, sorted (the bucket half of a grant)."""
        names: list[str] = []
        for path in self.visible_paths():
            name = path.partition("/")[0]
            if name and name not in names:
                names.append(name)
        return tuple(sorted(names))

    def prefixes(self) -> tuple[str, ...]:
        """The caller's "bucket/prefix" grants (sorted; whole-bucket grants excluded)."""
        return tuple(path for path in self.visible_paths() if "/" in path)

    def bucket_visible(self, bucket: str) -> bool:
        """True when the caller may enumerate ``bucket`` at all.

        Either the bucket appears in a concrete grant, or a whole-bucket glob
        grant covers it (which the policy's own matcher decides - no glob logic
        is duplicated here).
        """
        if self.legacy:
            return True
        if bucket in self.buckets():
            return True
        return self.allows(bucket)


#: The scope of a caller that resolved to no group: today's behaviour, exactly.
LEGACY_SCOPE = CallerScope()


def scope_for_group(
    policy: identity_policy.Policy | None,
    group: str | None,
) -> CallerScope:
    """Build the caller scope for a resolved group.

    A group with no policy document, or a caller with no group, is legacy: there
    is no scope to enforce, so the deployment-wide behaviour applies (the server
    warns loudly at startup when that pairing is half-configured).  A group that
    the policy does not mention gets an EMPTY scope, which denies everything -
    fail closed, never "unknown group sees all".
    """
    if policy is None or not group:
        return LEGACY_SCOPE
    return CallerScope(group=group, policy=policy)


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


class S3Store:
    """Synchronous S3 access with the server's no-bytes-in-context contract.

    Sync on purpose: boto3 is blocking, and the MCP SDK runs synchronous tools
    on a worker thread, so the event loop is never blocked. One instance per
    process (server.get_store()); clients are created lazily per endpoint and
    cached.
    """

    def __init__(self, config: S3Config, clients: Mapping[str, Any] | None = None) -> None:
        self.config = config
        #: endpoint kind ("cluster"/"public") -> boto3 client. clients is a test
        #: seam: tests inject Stubber-wrapped clients here.
        self._clients: dict[str, Any] = dict(clients or {})
        self._lock = threading.Lock()

    # -- client plumbing ---------------------------------------------------

    def _endpoint_url(self, endpoint_kind: str) -> str:
        if endpoint_kind == "public":
            if not self.config.public_endpoint:
                raise S3ConfigError("endpoint='public' was requested but S3_PUBLIC_ENDPOINT is not configured")
            return self.config.public_endpoint
        return self.config.endpoint

    def _client_for(self, endpoint_kind: str) -> Any:
        """Cached client for one endpoint kind (the host the URL is signed for).

        "ready" is a SEPARATE client with the short readiness timeout and zero
        retries, used only by the /readyz probe.
        """
        with self._lock:
            client = self._clients.get(endpoint_kind)
            if client is None:
                if endpoint_kind == "ready":
                    timeout = self.config.ready_timeout_seconds
                    client = build_s3_client(
                        self.config,
                        self.config.endpoint,
                        connect_timeout=min(2.0, timeout),
                        read_timeout=timeout,
                        max_attempts=0,
                    )
                else:
                    client = build_s3_client(self.config, self._endpoint_url(endpoint_kind))
                self._clients[endpoint_kind] = client
            return client

    def _invoke(self, operation: str, call: Callable[..., Any], /, **kwargs: Any) -> Any:
        """Call one S3 API and translate its errors into S3StoreError subclasses."""
        try:
            return call(**kwargs)
        except ClientError as exc:
            raise _translate_client_error(operation, exc) from exc
        except (
            EndpointConnectionError,
            ConnectTimeoutError,
            ReadTimeoutError,
            ConnectionClosedError,
            ProxyConnectionError,
            SSLError,
        ) as exc:
            # Connection/TLS failures carry the endpoint URL in their message;
            # keep them as their own type so probe bodies can stay generic.
            raise S3UnreachableError(f"{operation} failed: {exc}") from exc
        except BotoCoreError as exc:
            raise S3StoreError(f"{operation} failed: {exc}") from exc

    # -- validation --------------------------------------------------------

    def _bucket(self, bucket: str, scope: CallerScope | None = None) -> str:
        """Validate a bucket name and enforce both bucket boundaries.

        Two independent gates, in this order:

        * the CALLER's group scope - a bucket the caller cannot see is refused,
          and an ACTIVE scope with no grants refuses every bucket (fail closed:
          an empty allowlist must never mean "every bucket" for a scoped team);
        * the DEPLOYMENT allowlist (``MCP_ALLOWED_BUCKETS``), which applies to
          every caller, legacy and admin included.

        The message names only the bucket that was requested.  Echoing the
        allowlist here would hand one team the names of every other team's
        buckets, which is exactly what the per-caller scope exists to hide.
        """
        name = (bucket or "").strip()
        if not name:
            raise S3StoreError("bucket must be a non-empty string")
        if scope is not None and not scope.legacy and not scope.bucket_visible(name):
            raise ScopeNotAllowedError(
                f"bucket {name!r} is outside this caller's scope (group {scope.group!r}); "
                "call whoami to see the buckets this key may use"
            )
        if self.config.allowed_buckets and name not in self.config.allowed_buckets:
            raise BucketNotAllowedError(f"bucket {name!r} is not in MCP_ALLOWED_BUCKETS")
        return name

    @staticmethod
    def _is_canonical(target: str, *, allow_trailing_slash: bool = False) -> bool:
        """True when ``identity_policy.normalize_target`` leaves *target* unchanged.

        The policy DECIDES on the normalised form while S3 operates on the
        LITERAL key, so any target that normalisation would rewrite is a scope
        escape waiting to happen: for a caller granted ``bucket/logs``, the keys
        ``/logs/x``, ``./logs/x`` and ``//logs/x`` all normalise to
        ``bucket/logs/x`` (allowed) while S3 stores/reads a different key.  The
        MCP path therefore refuses to reinterpret: a target must already be
        canonical.  (The gate keeps its lenient normalisation - it addresses the
        filer by URL, where decoding is the transport's job.)

        ``allow_trailing_slash`` exists for LISTED COMMON PREFIXES, which S3
        always returns with a trailing ``/`` ("logs/sub/") while the decision
        strips it; a requested key or prefix is checked strictly.
        """
        candidate = target.rstrip("/") if allow_trailing_slash else target
        return identity_policy.normalize_target(target) == candidate

    def _deny_target(self, scope: CallerScope | None, bucket: str, key: str | None = None) -> None:
        """Refuse a target that is outside the caller's scope, or not canonical.

        Two refusals, both fail closed: the target must be canonical (see
        ``_is_canonical``) and the policy must allow it.  ``key`` may be a
        listing/search PREFIX, so the message talks about keys and prefixes.
        """
        if scope is None or scope.legacy:
            return
        target = bucket if not key else f"{bucket}/{key}"
        if not self._is_canonical(target):
            raise ScopeNotAllowedError(
                f"{target!r} is not a canonical object path for bucket {bucket!r}; "
                "pass the exact key or prefix (no leading '/', no '.' or '..' segment, "
                "no '//', no trailing '/')"
            )
        if not scope.allows(target):
            raise ScopeNotAllowedError(
                f"{target!r} is outside this caller's scope (group {scope.group!r}); "
                "call whoami to see the buckets and prefixes this key may use"
            )

    def _visible(self, scope: CallerScope | None, bucket: str, name: str, *, is_prefix: bool = False) -> bool:
        """True when a listed key/prefix is inside the caller's scope.

        Same rule as ``_deny_target``: a listed entry that is not canonical is
        not shown, so a gateway that returns an odd key cannot widen what the
        caller sees.  Common prefixes are allowed their trailing ``/`` (S3
        always sends it); a KEY is not.
        """
        if scope is None or scope.legacy:
            return True
        target = f"{bucket}/{name}" if name else bucket
        if not self._is_canonical(target, allow_trailing_slash=is_prefix):
            return False
        return scope.allows(target)

    def _key(self, key: str) -> str:
        if not isinstance(key, str) or not key:
            raise S3StoreError("key must be a non-empty string")
        if not key.strip():
            raise S3StoreError("key must not be blank")
        if chr(0) in key:
            raise S3StoreError("key must not contain NUL bytes")
        return key

    def _require_write(self, scope: CallerScope | None = None) -> None:
        """Refuse a write the caller or the deployment does not allow.

        Two independent gates: the identity policy's ``readonly`` verdict for the
        caller's group, and the process-wide MCP_ALLOW_WRITE switch.  A readonly
        group is refused even when the write tools exist.
        """
        self._require_scope_write(scope)
        if not self.config.allow_write:
            raise WriteDisabledError("write operations are disabled (MCP_ALLOW_WRITE is not 1)")

    def _require_scope_write(self, scope: CallerScope | None = None) -> None:
        """Refuse a write for a readonly group (the policy's read-only verdict)."""
        if scope is None or scope.legacy:
            return
        if not scope.may_write():
            raise ScopeNotAllowedError(
                f"write operations are not permitted for group {scope.group!r} (read-only in the identity policy)"
            )

    @staticmethod
    def _limit(limit: int) -> int:
        try:
            value = int(limit)
        except (TypeError, ValueError) as exc:
            raise S3StoreError(f"limit must be an integer (got {limit!r})") from exc
        if value < 1:
            raise S3StoreError("limit must be >= 1")
        return min(value, MAX_LIST_LIMIT)

    def _resolve_ttl(self, ttl_seconds: int | None) -> int:
        raw = self.config.presign_ttl if ttl_seconds is None else ttl_seconds
        try:
            ttl = int(raw)
        except (TypeError, ValueError) as exc:
            raise S3StoreError(f"ttl_seconds must be an integer (got {raw!r})") from exc
        if ttl < 1:
            raise S3StoreError("ttl_seconds must be >= 1")
        return min(ttl, self.config.presign_max_ttl)

    def _select_endpoint(self, endpoint: str) -> tuple[str, str]:
        """Resolve a per-call selector -> (endpoint kind, base URL).

        "auto" (the per-call default) resolves through MCP_PRESIGN_ENDPOINT, so
        the operator can pin every presigned URL to the cluster or the public
        host, or leave the choice to whether S3_PUBLIC_ENDPOINT is configured.
        An explicit per-call "cluster"/"public" always wins.
        """
        choice = (endpoint or "auto").strip().lower()
        if choice not in ENDPOINT_CHOICES:
            raise S3StoreError(f"endpoint must be one of {', '.join(ENDPOINT_CHOICES)} (got {endpoint!r})")
        if choice == "auto":
            choice = self.config.presign_endpoint
            if choice == "auto":
                choice = "public" if self.config.public_endpoint else "cluster"
        return choice, self._endpoint_url(choice)

    def presign_endpoint_default(self) -> str:
        """The endpoint kind an "auto" presign resolves to under this config."""
        if self.config.presign_endpoint == "auto":
            return "public" if self.config.public_endpoint else "cluster"
        return self.config.presign_endpoint

    # -- read-only surface -------------------------------------------------

    def list_buckets(self, scope: CallerScope | None = None) -> dict[str, Any]:
        """Buckets visible to this caller, filtered by its scope and MCP_ALLOWED_BUCKETS."""
        response = self._invoke("list_buckets", self._client_for("cluster").list_buckets)
        allowed = set(self.config.allowed_buckets)
        buckets: list[dict[str, Any]] = []
        for item in response.get("Buckets") or []:
            name = str(item.get("Name", ""))
            if not name or (allowed and name not in allowed):
                continue
            if scope is not None and not scope.legacy and not scope.bucket_visible(name):
                continue
            buckets.append({"name": name, "creation_date": _isoformat(item.get("CreationDate"))})
        buckets.sort(key=lambda bucket: bucket["name"])
        return {"buckets": buckets}

    def list_objects(
        self,
        bucket: str,
        prefix: str = "",
        delimiter: str = "/",
        limit: int = 200,
        continuation_token: str | None = None,
        scope: CallerScope | None = None,
    ) -> dict[str, Any]:
        """One page of a bucket listing (delimiter='/' gives directory-style prefixes).

        A scoped caller may only list INSIDE its own grants: a prefix outside the
        scope is refused (including the bucket root when the grant is a prefix),
        and every returned key and common prefix is filtered through the scope
        again - a gateway that ignores the Prefix parameter must not widen the
        result.
        """
        bucket = self._bucket(bucket, scope)
        self._deny_target(scope, bucket, prefix or None)
        page_size = self._limit(limit)
        kwargs: dict[str, Any] = {"Bucket": bucket, "MaxKeys": page_size}
        if prefix:
            kwargs["Prefix"] = prefix
        if delimiter:
            kwargs["Delimiter"] = delimiter
        if continuation_token:
            kwargs["ContinuationToken"] = continuation_token
        response = self._invoke("list_objects_v2", self._client_for("cluster").list_objects_v2, **kwargs)
        objects = sorted(
            (_object_summary(item) for item in response.get("Contents") or []),
            key=lambda obj: obj["key"],
        )
        prefixes = sorted(
            str(item.get("Prefix", "")) for item in response.get("CommonPrefixes") or [] if item.get("Prefix")
        )
        if scope is not None and not scope.legacy:
            objects = [obj for obj in objects if self._visible(scope, bucket, obj["key"])]
            prefixes = [name for name in prefixes if self._visible(scope, bucket, name, is_prefix=True)]
        next_token = response.get("NextContinuationToken") if response.get("IsTruncated") else None
        return {
            "objects": objects,
            "prefixes": prefixes,
            "next_continuation_token": next_token or None,
        }

    def stat_object(self, bucket: str, key: str, scope: CallerScope | None = None) -> dict[str, Any]:
        """Object metadata (HEAD) — size, type, etag, last-modified, user metadata."""
        bucket = self._bucket(bucket, scope)
        key = self._key(key)
        self._deny_target(scope, bucket, key)
        head = self._invoke("head_object", self._client_for("cluster").head_object, Bucket=bucket, Key=key)
        metadata = {str(name): str(value) for name, value in sorted((head.get("Metadata") or {}).items())}
        return {
            "bucket": bucket,
            "key": key,
            "size": int(head.get("ContentLength", 0) or 0),
            "content_type": str(head.get("ContentType") or ""),
            "etag": _etag(head.get("ETag")),
            "last_modified": _isoformat(head.get("LastModified")),
            "metadata": metadata,
        }

    def search_objects(
        self,
        bucket: str,
        query: str,
        prefix: str = "",
        limit: int = 100,
        scope: CallerScope | None = None,
    ) -> dict[str, Any]:
        """Case-insensitive substring search over KEY NAMES, bounded by MAX_SEARCH_SCAN.

        Key names only — object bodies are never fetched. scanned reports how
        many keys were actually examined so the caller knows the answer was
        bounded, and truncated says whether the scan/limit stopped early.
        """
        bucket = self._bucket(bucket, scope)
        self._deny_target(scope, bucket, prefix or None)
        needle = (query or "").strip().lower()
        if not needle:
            raise S3StoreError("query must be a non-empty string")
        limit = self._limit(limit)
        client = self._client_for("cluster")
        matches: list[dict[str, Any]] = []
        scanned = 0
        truncated = False
        token: str | None = None
        while True:
            page_size = min(MAX_LIST_LIMIT, MAX_SEARCH_SCAN - scanned)
            kwargs: dict[str, Any] = {"Bucket": bucket, "MaxKeys": page_size}
            if prefix:
                kwargs["Prefix"] = prefix
            if token:
                kwargs["ContinuationToken"] = token
            response = self._invoke("list_objects_v2", client.list_objects_v2, **kwargs)
            contents = response.get("Contents") or []
            scanned += len(contents)
            for item in contents:
                key_name = str(item.get("Key", ""))
                if not self._visible(scope, bucket, key_name):
                    continue
                if needle in key_name.lower():
                    matches.append(_object_summary(item))
                    if len(matches) >= limit:
                        truncated = True
                        break
            if truncated:
                break
            if not response.get("IsTruncated"):
                break  # store exhausted — nothing left to scan
            if scanned >= MAX_SEARCH_SCAN:
                truncated = True  # scan budget spent while the store still had keys
                break
            token = response.get("NextContinuationToken")
            if not token:
                truncated = True  # truncated without a continuation token: cannot continue
                break
        matches.sort(key=lambda obj: obj["key"])
        return {
            "query": query,
            "bucket": bucket,
            "prefix": prefix,
            "scanned": scanned,
            "matched": len(matches),
            "limit": limit,
            "truncated": truncated,
            "objects": matches,
        }

    def read_text(
        self,
        bucket: str,
        key: str,
        offset: int = 0,
        max_bytes: int | None = None,
        scope: CallerScope | None = None,
    ) -> dict[str, Any]:
        """A bounded, decoded slice of a TEXT object (never binary bytes).

        * Declared text-ish content types (text/*, JSON, XML, YAML, NDJSON, ...)
          are read as UTF-8; invalid bytes are replaced, never raised.
        * An empty/absent content type is sniffed: the window must decode as
          UTF-8, otherwise the call is refused.
        * Anything declared binary is refused BEFORE the body is fetched, with
          a message pointing at presign_get.
        * The window is min(max_bytes or ceiling, MCP_MAX_READ_BYTES) bytes; a
          truncated result carries an explicit marker in text plus
          truncated/next_offset so the caller can page.
        """
        bucket = self._bucket(bucket, scope)
        key = self._key(key)
        self._deny_target(scope, bucket, key)
        try:
            offset = int(offset)
        except (TypeError, ValueError) as exc:
            raise S3StoreError(f"offset must be an integer (got {offset!r})") from exc
        if offset < 0:
            raise S3StoreError("offset must be >= 0")
        if max_bytes is None:
            window = self.config.max_read_bytes
        else:
            try:
                window = int(max_bytes)
            except (TypeError, ValueError) as exc:
                raise S3StoreError(f"max_bytes must be an integer or null (got {max_bytes!r})") from exc
            if window < 1:
                raise S3StoreError("max_bytes must be >= 1 (omit it to use the server ceiling)")
        window = min(window, self.config.max_read_bytes)

        client = self._client_for("cluster")
        head = self._invoke("head_object", client.head_object, Bucket=bucket, Key=key)
        total_size = int(head.get("ContentLength", 0) or 0)
        content_type = str(head.get("ContentType") or "")
        declared_text = _is_text_content_type(content_type)
        if content_type and not declared_text:
            raise BinaryContentError(_binary_message(bucket, key, content_type))

        if offset >= total_size:
            return {
                "text": "",
                "offset": offset,
                "bytes_returned": 0,
                "truncated": False,
                "next_offset": None,
                "content_type": content_type,
                "total_size": total_size,
                "untrusted_content_notice": True,
            }

        end = min(offset + window, total_size) - 1
        response = self._invoke(
            "get_object",
            client.get_object,
            Bucket=bucket,
            Key=key,
            Range=f"bytes={offset}-{end}",
        )
        body = response.get("Body")
        raw = body.read(window) if body is not None else b""
        text, consumed = _decode_utf8_prefix(raw)
        if text is None:
            if not declared_text:
                raise BinaryContentError(_binary_message(bucket, key, content_type or "unknown (not valid UTF-8)"))
            text = raw.decode("utf-8", errors="replace")
            consumed = len(raw)
        next_offset = offset + consumed
        truncated = next_offset < total_size
        if truncated:
            text += _TRUNCATION_MARKER.format(offset=offset, next_offset=next_offset, total_size=total_size)
        return {
            "text": text,
            "offset": offset,
            "bytes_returned": consumed,
            "truncated": truncated,
            "next_offset": next_offset if truncated else None,
            "content_type": content_type,
            "total_size": total_size,
            "untrusted_content_notice": True,
        }

    # -- presigning --------------------------------------------------------

    def presign_get(
        self,
        bucket: str,
        key: str,
        ttl_seconds: int | None = None,
        endpoint: str = "auto",
        scope: CallerScope | None = None,
    ) -> dict[str, Any]:
        """A time-limited GET URL, signed for the selected endpoint's own host."""
        bucket = self._bucket(bucket, scope)
        key = self._key(key)
        self._deny_target(scope, bucket, key)
        endpoint_kind, _endpoint_url = self._select_endpoint(endpoint)
        ttl = self._resolve_ttl(ttl_seconds)
        client = self._client_for(endpoint_kind)
        try:
            url = client.generate_presigned_url(
                "get_object",
                Params={"Bucket": bucket, "Key": key},
                ExpiresIn=ttl,
                HttpMethod="GET",
            )
        except (BotoCoreError, ClientError) as exc:
            raise S3StoreError(f"presign_get failed: {exc}") from exc
        return {
            "url": url,
            "download_url": url,
            "method": "GET",
            "expires_in": ttl,
            "expires_in_seconds": ttl,
            "endpoint_used": endpoint_kind,
        }

    def presign_put(
        self,
        bucket: str,
        key: str,
        ttl_seconds: int | None = None,
        endpoint: str = "auto",
        content_type: str | None = None,
        scope: CallerScope | None = None,
    ) -> dict[str, Any]:
        """A time-limited PUT URL plus the headers the caller MUST send verbatim.

        When content_type is given it is folded into the signature, so the
        upload has to send exactly that Content-Type header or S3 answers
        SignatureDoesNotMatch.

        Registration is NOT gated by MCP_ALLOW_WRITE (the tool mints a URL and
        mutates nothing itself), but the CALLER is: a readonly group is refused
        here, and a scoped group can only presign a key inside its own grants.
        """
        bucket = self._bucket(bucket, scope)
        key = self._key(key)
        self._deny_target(scope, bucket, key)
        self._require_scope_write(scope)
        endpoint_kind, _endpoint_url = self._select_endpoint(endpoint)
        ttl = self._resolve_ttl(ttl_seconds)
        params: dict[str, Any] = {"Bucket": bucket, "Key": key}
        headers: dict[str, str] = {}
        if content_type:
            params["ContentType"] = content_type
            headers["Content-Type"] = content_type
        client = self._client_for(endpoint_kind)
        try:
            url = client.generate_presigned_url(
                "put_object",
                Params=params,
                ExpiresIn=ttl,
                HttpMethod="PUT",
            )
        except (BotoCoreError, ClientError) as exc:
            raise S3StoreError(f"presign_put failed: {exc}") from exc
        return {
            "url": url,
            "download_url": url,
            "method": "PUT",
            "expires_in": ttl,
            "expires_in_seconds": ttl,
            "headers": headers,
            "endpoint_used": endpoint_kind,
        }

    # -- whoami ------------------------------------------------------------

    def whoami(self, scope: CallerScope | None = None) -> dict[str, Any]:
        """Effective server configuration (no secrets, no network call).

        A LEGACY caller (no group scope) gets exactly the pre-groups payload, so
        an existing client sees no change.  A scoped caller additionally learns
        its group, whether that group is admin/readonly, and the buckets and
        prefixes it may use - which is the fastest way for an agent to explain a
        "not in scope" error without guessing.  Key material never appears here.
        """
        info: dict[str, Any] = {
            "endpoint_cluster": self.config.endpoint,
            "endpoint_public": self.config.public_endpoint,
            "buckets_allowed": list(self.config.allowed_buckets),
            "write_enabled": bool(self.config.allow_write),
            "max_read_bytes": self.config.max_read_bytes,
            "presign_max_ttl": self.config.presign_max_ttl,
            "presign_endpoint": self.config.presign_endpoint,
            "presign_endpoint_default": self.presign_endpoint_default(),
        }
        if scope is not None and not scope.legacy:
            info["group"] = scope.group
            info["admin"] = scope.admin
            info["readonly"] = scope.readonly
            info["buckets"] = list(scope.buckets())
            info["prefixes"] = list(scope.prefixes())
        return info

    # -- readiness probe ---------------------------------------------------

    def readiness(self) -> tuple[bool, str]:
        """Cheap, bounded S3 reachability + credential check for the /readyz probe.

        ONE call with the MCP_READY_TIMEOUT_SECONDS timeout and ZERO retries:
        head_bucket on the first allowlisted bucket when MCP_ALLOWED_BUCKETS is
        set (cheap, and it also proves the configured target exists), otherwise
        list_buckets (proves reachability AND ListBucket). Returns (ok, reason);
        the reason is a short one-liner that is safe to publish in a probe body
        (no configuration values, no credentials).
        """
        client = self._client_for("ready")
        try:
            if self.config.allowed_buckets:
                self._invoke("head_bucket", client.head_bucket, Bucket=self.config.allowed_buckets[0])
            else:
                self._invoke("list_buckets", client.list_buckets)
        except S3StoreError as exc:
            return False, _readiness_reason(exc)
        return True, "ok"

    # -- write surface (server registers these only when MCP_ALLOW_WRITE=1) --

    def put_text(
        self,
        bucket: str,
        key: str,
        text: str,
        content_type: str = DEFAULT_PUT_CONTENT_TYPE,
        scope: CallerScope | None = None,
    ) -> dict[str, Any]:
        """Write one small TEXT object (input capped at MAX_PUT_TEXT_BYTES)."""
        self._require_write(scope)
        bucket = self._bucket(bucket, scope)
        key = self._key(key)
        self._deny_target(scope, bucket, key)
        if not isinstance(text, str):
            raise S3StoreError("text must be a string")
        data = text.encode("utf-8")
        if len(data) > MAX_PUT_TEXT_BYTES:
            raise S3StoreError(
                f"text is {len(data)} bytes; put_text is capped at {MAX_PUT_TEXT_BYTES} bytes (64 KiB). "
                "For larger payloads call presign_put and upload the object yourself."
            )
        response = self._invoke(
            "put_object",
            self._client_for("cluster").put_object,
            Bucket=bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )
        return {"etag": _etag(response.get("ETag")), "size": len(data)}

    def delete_object(self, bucket: str, key: str, scope: CallerScope | None = None) -> dict[str, Any]:
        """Delete one object (idempotent: S3 delete of a missing key succeeds)."""
        self._require_write(scope)
        bucket = self._bucket(bucket, scope)
        key = self._key(key)
        self._deny_target(scope, bucket, key)
        self._invoke("delete_object", self._client_for("cluster").delete_object, Bucket=bucket, Key=key)
        return {"deleted": True}
