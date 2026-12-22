"""Benchmark run management for the webapp: target validation, parameter
validation, argv building and the subprocess run registry.

Security posture (the webapp is a load generator behind an API-key gate):

* Targets are FREE TEXT from the user (any http(s) URL -- the point of the
  universal benchmarker), validated to scheme+host and rejected when they
  embed credentials (use the API-key field / headers instead, so the value
  is redacted from artifacts). Cloud-metadata / link-local targets are
  additionally refused (SSRF guard); loopback and private ranges stay
  allowed because in-cluster model servers and the test suite use them.
* ONE benchmark per endpoint at a time -- THE contention rule: a second run
  against the same endpoint ORIGIN is refused (HTTP 409) while one is in
  flight, because concurrent sweeps against the same backend would
  contaminate each other's measurements (and load it unpredictably).
* A launch may name a FUTURE start time instead of starting now. The request
  is accepted immediately, held by THIS process until its time comes, and then
  admitted exactly like an immediate launch (same contention rule, same
  artifacts). Nothing is reserved while it waits -- an immediate run may take
  the target first, in which case the scheduled run waits for the free slot
  inside a bounded grace window. The pending launch is memory-only (its argv
  carries the endpoint API key, which never reaches the PVC): a pod restart
  marks it "interrupted" instead of reviving a subprocess hours later.
* Every client-supplied value is validated against a whitelist and handed
  to the bench CLIs as argv elements (subprocess list form, never a shell).
* Target API keys travel per-process env (PCAI_API_KEY) or headers, never
  argv, and are redacted from everything the API serves back.

The bench engines themselves are unchanged: a run is exactly the documented
CLI invocation (python -m model_benchmarker.benchmark_chat /
...endpoint_benchmarker) writing its artifacts into a per-run directory.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import workload_profiles as wp

ENDPOINT_KEYS_ENV = "BENCH_ENDPOINT_API_KEYS"  # JSON object: target URL -> key
TARGET_SUGGESTIONS_ENV = "BENCH_TARGET_SUGGESTIONS"  # JSON list: curated targets for the combobox
CATALOG_PATH_ENV = "BENCH_CATALOG_PATH"  # optional: explicit seed_catalog.json location
PROM_URL_ENV = "BENCH_PROM_URL"
MAX_CONCURRENT_ENV = "BENCH_MAX_CONCURRENT_RUNS"
MAX_RUN_SECONDS_ENV = "BENCH_MAX_RUN_SECONDS"

KINDS = ("chat", "endpoint")

# limits: one place, so the API 400 messages and the values.yaml comments agree
MAX_LEVELS = 8
MAX_USERS = 512
MAX_QUERIES = 500
MAX_HEADERS = 16
MAX_NOTES = 5
MAX_MODELS = 500  # /api/models answer cap (a gateway may advertise thousands)
DEFAULT_RUN_TIMEOUT_S = 7200.0
DEFAULT_MAX_CONCURRENT = 2

# Scheduling (a launch may name a future start time instead of "now"). The
# waiter is a thread in THIS process -- a convenience for landing a load run
# in a quiet window, not a durable job queue (see the module docstring).
SCHEDULED_STATUS = "scheduled"  # accepted, waiting for its start time
# statuses with no finished artifact yet: they own no measurement rows, so the
# results listing shows them as their own entry and never folds them into a
# fused/compare group
UNFINISHED_STATUSES = ("running", SCHEDULED_STATUS)
SCHEDULER_TICK_S = 1.0  # how often a pending start is reconsidered
SCHEDULE_GRACE_ENV = "BENCH_SCHEDULE_GRACE_SECONDS"  # how long a late start waits
DEFAULT_SCHEDULE_GRACE_S = 900.0  # ... for a busy target, then fail with the reason
SCHEDULE_MAX_AHEAD_S = 30 * 86400.0  # a named start time must be within 30 days
MAX_SCHEDULED = 100  # queued starts a deployment holds at once (they hold no slot)

# Results-page page management: ids hidden from the run list. This is NOT
# deletion -- the artifacts stay on the PVC and stay comparable by id; it only
# keeps the shared list readable. Persisted beside the runs so every viewer
# sees the same page.
HIDDEN_FILE = "hidden.json"
MAX_HIDDEN = 5000
HIDDEN_ID_MAX = 200

_INT_RE = re.compile(r"^[0-9]+$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_ARG_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9-]+$")
_PCT_RE = re.compile(r"^[0-9]+(\.[0-9]+)?(,[0-9]+(\.[0-9]+)?)*$")
_GOODPUT_RE = re.compile(r"^[A-Za-z0-9<>=,._ \-]{0,200}$")
_SELECTOR_RE = re.compile(r"^[A-Za-z0-9_=\"',.(){}~|!<>=+\- ]{1,300}$")
# The served-model id the chat builder accepts (and the dropdown may offer):
# gateway ids can be HF-style (org/name) or contain @,+,~ -- no spaces/quotes.
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9_.:@+~/-]{1,200}")

CHAT_TASKS = ("coding", "creative", "mixed", "custom")
CHAT_PROFILES = tuple(wp.PROFILES) + tuple(wp.ALIASES)


class BenchError(Exception):
    """Client-facing validation error -> HTTP 400."""


class BusyEndpointError(BenchError):
    """The endpoint already has a run in flight -> HTTP 409."""

    def __init__(self, endpoint: str, run_id: str) -> None:
        super().__init__(
            f"endpoint {endpoint} already has a benchmark running ({run_id}) -- one benchmark per endpoint at a time"
        )
        self.endpoint = endpoint
        self.run_id = run_id


class MaxRunsError(BenchError):
    """The deployment-wide concurrent-run cap is reached -> HTTP 429."""


# ---------------------------------------------------------------------------
# target validation (free text from the user) + operator config
# ---------------------------------------------------------------------------

TARGET_MAX_LEN = 2048

# Cloud-metadata / link-local targets the webapp must never reach (SSRF
# guard, AEGIS-LLM-005): a load generator pointed at the instance-metadata
# endpoints could exfiltrate instance identity, and the app runs on clouds
# where those endpoints exist. Loopback and RFC1918 hosts are deliberately
# NOT blocked: the app benchmarks in-cluster / local model servers, and the
# test suite launches runs against http://127.0.0.1:<port>.
_METADATA_NET_V4 = ipaddress.ip_network("169.254.0.0/16")  # AWS/Azure metadata + link-local
_METADATA_ADDR_V4 = ipaddress.ip_address("100.100.100.200")  # Alibaba metadata (not link-local)
_METADATA_ADDR_V6 = ipaddress.ip_address("fd00:ec2::254")  # Azure metadata (IPv6)
_METADATA_NET_V6 = ipaddress.ip_network("fe80::/10")  # IPv6 link-local
_METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata.goog", "instance-data", "kubernetes.default.svc"})


def _address_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address *host* denotes, or None when it is a name -- all WITHOUT DNS.

    ``ipaddress`` alone is not enough: libc (and every browser) also accepts a
    bare 32-bit integer, per-part hex/octal, and 2-4 part forms, so
    ``http://2852039166/``, ``http://0xa9fea9fe/`` and
    ``http://0251.0376.0251.0376/`` all reach 169.254.169.254 while
    ``ipaddress`` rejects every one of them. That rewrite was the bypass found
    by the cross-validation wave of 2026-12-10. ``inet_aton`` is the libc
    parser WITHOUT the resolver, so it canonicalizes exactly the shapes a
    browser would accept; a name makes it raise, which is the permissive
    return below -- by design.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def _blocked_target_reason(host: str) -> str | None:
    """Why a target host is refused, or None when it is allowed.

    The blocklist is cloud-metadata and link-local ONLY: addresses in
    169.254.0.0/16 (including the decimal / hex / octal / 32-bit-integer
    rewrites that reach it), 100.100.100.200, fd00:ec2::254, IPv6 link-local
    (fe80::/10), the IPv4-mapped IPv6 forms of the IPv4 entries, and the
    well-known metadata DNS names (exact match, trailing dot ignored).
    Anything else is allowed: arbitrary hosts are by design for a universal
    benchmarker. A NAME that RESOLVES to a blocked address is not caught here
    (this runs before any resolution), so the guard is an address-class guard,
    not a DNS guard.
    """
    if host in _METADATA_HOSTS:
        return "names a blocked cloud-metadata host"
    ip = _address_literal(host)
    if ip is None:
        return None  # a name: only the exact names above are blocked
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped  # catch the IPv4-mapped forms of the IPv4 entries
    if isinstance(ip, ipaddress.IPv6Address):
        blocked = ip in _METADATA_NET_V6 or ip == _METADATA_ADDR_V6
    else:
        blocked = ip in _METADATA_NET_V4 or ip == _METADATA_ADDR_V4
    if blocked:
        return "is a blocked cloud-metadata or link-local address"
    return None


def validate_target(url: str) -> str:
    """Validate a free-text benchmark target. Returns the cleaned URL.

    Rules: http(s) only; a hostname required; no embedded credentials (they
    would land UNREDACTED in artifacts -- the API-key field and headers are
    the supported, redacted channels); length-capped; no whitespace or
    control characters anywhere in the URL.

    Arbitrary hosts are BY DESIGN (any http(s) endpoint the operator wants
    to load-test); the one hard refusal is cloud-metadata / link-local
    targets (see _blocked_target_reason) -- benchmarking them would turn a
    load generator into an SSRF. Loopback and private ranges stay allowed.
    """
    u = str(url or "").strip()
    if not u:
        raise BenchError("target URL is required")
    if len(u) > TARGET_MAX_LEN:
        raise BenchError(f"target URL is limited to {TARGET_MAX_LEN} characters")
    if any(ch.isspace() or ord(ch) < 32 for ch in u):
        raise BenchError("target URL contains whitespace or control characters")
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError as exc:
        # Python 3.14 urlsplit raises for a bracketed host that is not a strict
        # IPv6 literal (http://[example.com]/, http://[0x1]/). Uncaught it was a
        # 500 on the launch/probe routes for a key-holder paste typo; a bad
        # target is a BenchError (400), never a server error.
        raise BenchError(f"target URL is not a valid URL: {exc}") from None
    if parsed.scheme not in ("http", "https"):
        raise BenchError("target URL must start with http:// or https://")
    if not parsed.hostname:
        raise BenchError("target URL needs a hostname")
    # A trailing dot is the fully-qualified spelling of the same name
    # (metadata.google.internal. resolves identically), so canonicalize before
    # the name set is consulted.
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise BenchError("target URL needs a hostname")
    if (reason := _blocked_target_reason(host)) is not None:
        raise BenchError(
            f"target host {host!r} {reason} -- refused: the webapp does not benchmark "
            "cloud-metadata or link-local targets (169.254.0.0/16, 100.100.100.200, "
            "fd00:ec2::254 or their metadata DNS names)"
        )
    if parsed.username is not None or parsed.password is not None:
        raise BenchError(
            "target URL must not embed credentials (user:pass@host) -- put them "
            "in the API-key field or headers so they are redacted from artifacts"
        )
    return u


def origin_of(url: str) -> str:
    """The contention identity of a target: scheme://host:port (lowercased
    host, explicit default port). Two paths on the same server contend for
    the same backend -- the lock is per ORIGIN, not per full URL."""
    parsed = urllib.parse.urlsplit(validate_target(url))
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    host = (parsed.hostname or "").lower()
    return f"{parsed.scheme}://{host}:{port}"


@dataclass(frozen=True)
class TargetSuggestion:
    name: str
    url: str
    kind: str  # chat | endpoint | any


def load_target_suggestions() -> list[TargetSuggestion]:
    """Operator-curated targets for the UI's searchable combobox (from the
    chart's bench.suggestions). ADVICE ONLY -- a user can always type any
    http(s) URL; suggestions never restrict what can be benchmarked. Invalid
    entries are skipped loudly and never block the page."""
    raw = (os.environ.get(TARGET_SUGGESTIONS_ENV) or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        print(
            f"[webapp] ERROR: {TARGET_SUGGESTIONS_ENV} is not valid JSON -- suggestions ignored",
            file=sys.stderr,
            flush=True,
        )
        return []
    if not isinstance(data, list):
        print(
            f"[webapp] ERROR: {TARGET_SUGGESTIONS_ENV} must be a JSON list -- suggestions ignored",
            file=sys.stderr,
            flush=True,
        )
        return []
    out: list[TargetSuggestion] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("name") or not item.get("url"):
            print(
                f"[webapp] ERROR: {TARGET_SUGGESTIONS_ENV} entry needs name+url: {item!r} -- skipped",
                file=sys.stderr,
                flush=True,
            )
            continue
        name = str(item["name"]).strip()
        url = str(item["url"]).strip()
        kind = str(item.get("kind") or "any").strip().lower()
        try:
            validate_target(url)
        except BenchError as exc:
            print(
                f"[webapp] ERROR: {TARGET_SUGGESTIONS_ENV} entry {name!r}: {exc} -- skipped",
                file=sys.stderr,
                flush=True,
            )
            continue
        if not re.match(r"^[A-Za-z0-9_. ()/-]{1,64}$", name):
            print(
                f"[webapp] ERROR: {TARGET_SUGGESTIONS_ENV} entry {name!r}: invalid name -- skipped",
                file=sys.stderr,
                flush=True,
            )
            continue
        out.append(TargetSuggestion(name=name, url=url, kind=kind if kind in ("chat", "endpoint", "any") else "any"))
    return out


def convert_remote_url_to_local(path: str) -> str:
    """Rewrite a remote PCAI serving URL to its in-cluster form -- the exact
    rule of utils/pcai_model_classes.BaseModel._convert_remote_url_to_local:
    only URLs containing the '.serving.' marker are rewritten (https->http
    plus the .svc.cluster.local suffix); anything else passes through
    unchanged, never mangled. A non-serving https endpoint (a public
    OpenAI-compatible API, say) must keep its TLS scheme -- downgrading it
    would break the run."""
    marker = path.find(".serving.")
    if marker == -1:
        return path
    head = path[:marker]
    if head.startswith("https://"):
        head = "http://" + head[len("https://") :]
    return head + ".svc.cluster.local"


def _usage_is_local(params: dict) -> bool:
    """The LOCAL/REMOTE toggle's state: true only for an explicit 'local'."""
    usage = str(params.get("target_usage") or params.get("model_usage") or "remote").strip().lower()
    return usage == "local"


def _usage_is_remote(params: dict) -> bool:
    """The toggle's REMOTE half: true only for an explicit 'remote'.

    An ABSENT toggle is not remote: the chat engine's default (no --remote) is
    local, so omitting target_usage must keep the historical local behavior
    (apply_target_usage's own default is about the URL rewrite, not the
    client -- see build_chat_argv).
    """
    usage = str(params.get("target_usage") or params.get("model_usage") or "").strip().lower()
    return usage == "remote"


def apply_target_usage(url: str, params: dict) -> str:
    """Resolve the LOCAL/REMOTE toggle (the pcai-model-classes behavior, one
    press in the UI): usage=local rewrites '.serving.' URLs to their
    in-cluster .svc.cluster.local form; usage=remote (default) keeps the
    URL the user gave. Non-serving URLs are returned unchanged either way.

    Trailing slashes are stripped: the engines append '/v1' (chat) or path
    templates (endpoint) to the URL, so a pasted 'http://host:8000/' would
    otherwise become '//v1' and 404. One normalised form also lets the model
    probe hit exactly the URL a run will.
    """
    if _usage_is_local(params):
        url = convert_remote_url_to_local(url)
    return url.rstrip("/")


def target_aliases(url: str) -> list[str]:
    """Every URL form that refers to the SAME backend: the input as typed,
    its remote/local rewrite, and both stripped to scheme://host:port. The
    MB-E resume suggester matches a user-typed target against run records —
    records store the RESOLVED url (local origin), users type the SERVING
    url from the combobox; exact-string matching silently never fires
    (observed live: the resume suggestion pre-check never appeared)."""
    forms = [url]
    local = convert_remote_url_to_local(url)
    if local != url:
        forms.append(local)
    # LEGACY (matching only): before the non-serving-URL fix, a local-usage
    # launch downgraded every https URL to http, so records from then store
    # that form. Keep it as an alias -- never as a launch/probe target -- so
    # their resume suggestion still fires.
    if url.startswith("https://"):
        forms.append("http://" + url[len("https://") :])
    out: list[str] = []
    for f in forms:
        try:
            out.append(origin_of(f))
        except BenchError:
            continue
        out.append(f.rstrip("/"))
    # dedupe, preserve order
    seen: set[str] = set()
    deduped: list[str] = []
    for f in out:
        if f not in seen:
            seen.add(f)
            deduped.append(f)
    return deduped


def _clean_api_key(raw: str) -> str:
    """The endpoint key as pasted: trim, and drop a pasted 'Bearer ' prefix --
    the clients add the scheme themselves, so a doubled scheme is a 401."""
    key = str(raw or "").strip()
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    return key


def endpoint_api_keys() -> dict[str, str]:
    """Target API keys: JSON object of exact target URL -> key (from a
    Secret). When a run's target matches exactly, the key is injected into
    the bench subprocess (PCAI_API_KEY / Bearer) -- never served back."""
    raw = (os.environ.get(ENDPOINT_KEYS_ENV) or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        print(
            f"[webapp] ERROR: {ENDPOINT_KEYS_ENV} is not valid JSON -- endpoint keys ignored",
            file=sys.stderr,
            flush=True,
        )
        return {}
    if not isinstance(data, dict):
        print(
            f"[webapp] ERROR: {ENDPOINT_KEYS_ENV} must be a JSON object -- endpoint keys ignored",
            file=sys.stderr,
            flush=True,
        )
        return {}
    return {str(k).rstrip("/"): _clean_api_key(str(v)) for k, v in data.items()}


def list_models_for_target(target_url: str, params: dict, api_key: str = "") -> dict:
    """Model ids an OpenAI-compatible endpoint advertises -- the chat page's
    Model dropdown (POST /api/models).

    The target is resolved EXACTLY like a chat run: validated, then the
    LOCAL/REMOTE toggle applied -- local (also the default when the toggle is
    absent) rewrites .serving. URLs in-cluster and uses the system-TLS client;
    remote keeps the URL as typed and uses the engine's remote client
    (TLS-unverified by default, REMOTE_CA_BUNDLE when pinned). The probe then calls ``GET {resolved}/v1/models`` with the
    run's auth precedence (client-supplied key, else the operator map for the
    typed URL). That matters because the dropdown must list what the
    benchmark will see -- probing a different URL form or TLS posture could
    list the wrong models, or none, while the run succeeds.

    Fails SOFT, like auto-discovery: an unreachable endpoint returns
    ``models=[]`` plus ``error`` instead of raising, because typing the id by
    hand (or leaving the field empty) must keep working. Only an invalid
    target raises :class:`BenchError` (HTTP 400), matching /api/runs.
    """
    target = validate_target(target_url)
    # Resolve EXACTLY like the chat launch: the toggle picks the URL form AND
    # the client. local -> in-cluster rewrite + system-TLS client; remote ->
    # the URL as typed + the engine's remote client (TLS-unverified by
    # default, REMOTE_CA_BUNDLE when the operator pins the platform CA).
    # build_chat_argv passes --remote for the same reason.
    remote = _usage_is_remote(params)
    resolved = apply_target_usage(target, params)
    if not remote:
        # absent toggle == the engine's local default: its url_local rewrite
        # still applies even though apply_target_usage left the URL as typed
        resolved = convert_remote_url_to_local(resolved)
    base = resolved + "/v1"
    key = _clean_api_key(api_key) or endpoint_api_keys().get(target.rstrip("/"), "")
    # The discovery probe is shared with the bench engines (same client, TLS
    # posture and auth header); imported lazily so webapp startup does not
    # pull the PCAI model stack in.
    from ..utils.pcai_model_classes import discover_model_ids

    ids, error = discover_model_ids(base, key, remote=remote)
    # one bounded line: the UI hint is small and httpx errors carry a docs URL
    error = " ".join((error or "").split())
    if len(key) >= 8:
        error = error.replace(key, "***")  # a malformed header error can echo it
    error = error[:300]
    if error:
        # operational trail: the UI shows it, but the pod log must carry it too
        print(f"[webapp] model list probe failed for {base}: {error}", file=sys.stderr, flush=True)
    # offer only ids the launch would accept (and bound a hostile endpoint's ids)
    unique = [i for i in dict.fromkeys(ids) if _MODEL_ID_RE.fullmatch(i)]
    return {
        "models": unique[:MAX_MODELS],
        "source": base + "/models",
        "target_url": resolved,
        "truncated": len(unique) > MAX_MODELS,
        "error": error or None,
    }


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------


def _int_in(params: dict, key: str, lo: int, hi: int) -> int | None:
    v = params.get(key)
    if v is None or v == "":
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise BenchError(f"{key} must be an integer") from None
    if not lo <= n <= hi:
        raise BenchError(f"{key} must be between {lo} and {hi}")
    return n


def _float_in(params: dict, key: str, lo: float, hi: float) -> float | None:
    v = params.get(key)
    if v is None or v == "":
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise BenchError(f"{key} must be a number") from None
    if not lo <= x <= hi:
        raise BenchError(f"{key} must be between {lo} and {hi}")
    return x


def _one_of(params: dict, key: str, choices: tuple[str, ...]) -> str | None:
    v = params.get(key)
    if v is None or v == "":
        return None
    s = str(v).strip().lower()
    if s not in choices:
        raise BenchError(f"{key} must be one of: {', '.join(choices)}")
    return s


def _int_list(params: dict, key: str, lo: int, hi: int) -> list[int] | None:
    v = params.get(key)
    if v is None or str(v).strip() == "":
        return None
    parts = [p.strip() for p in str(v).split(",") if p.strip()]
    if not parts or len(parts) > MAX_LEVELS:
        raise BenchError(f"{key} must be up to {MAX_LEVELS} comma-separated integers")
    out = []
    for p in parts:
        if not _INT_RE.match(p):
            raise BenchError(f"{key} must be comma-separated integers (got {p!r})")
        n = int(p)
        if not lo <= n <= hi:
            raise BenchError(f"{key} values must be between {lo} and {hi} (got {n})")
        out.append(n)
    return out


def _kv_dict(params: dict, key: str, value_max: int = 8192, name_re: re.Pattern[str] | None = None) -> dict[str, str]:
    v = params.get(key)
    if not v:
        return {}
    if not isinstance(v, dict):
        raise BenchError(f"{key} must be an object of name: value pairs")
    if len(v) > MAX_HEADERS:
        raise BenchError(f"{key} allows at most {MAX_HEADERS} entries")
    name_pattern = name_re or _HEADER_RE
    out: dict[str, str] = {}
    for k, val in v.items():
        k = str(k).strip()
        if not name_pattern.match(k):
            raise BenchError(f"{key}: invalid name {k!r}")
        sval = str(val)
        if len(sval) > value_max or any(c in sval for c in "\r\n\x00"):
            raise BenchError(f"{key}.{k}: value too long or contains control characters")
        out[k] = sval
    return out


def _match_str(params: dict, key: str, pattern: re.Pattern[str], label: str, cap: int = 300) -> str | None:
    v = params.get(key)
    if v is None or str(v).strip() == "":
        return None
    s = str(v).strip()
    if len(s) > cap or not pattern.match(s):
        raise BenchError(f"{key}: {label}")
    return s


def _capped_str(params: dict, key: str, cap: int) -> str | None:
    v = params.get(key)
    if v is None or v == "":
        return None
    s = str(v)
    if len(s) > cap:
        raise BenchError(f"{key} is limited to {cap} characters")
    return s.strip()


def _str_list(params: dict, key: str, item_cap: int, count_cap: int) -> list[str] | None:
    v = params.get(key)
    if v is None or v == "":
        return None
    if not isinstance(v, list):
        raise BenchError(f"{key} must be a list of strings")
    if len(v) > count_cap:
        raise BenchError(f"{key} allows at most {count_cap} entries")
    out = []
    for item in v:
        s = str(item)
        if not s.strip() or len(s) > item_cap:
            raise BenchError(f"{key}: entries must be non-empty and under {item_cap} characters")
        out.append(s)
    return out


def _flag(params: dict, key: str) -> bool:
    v = params.get(key)
    return bool(v) and v not in ("false", "0", "no")


def _redact(params: dict) -> dict:
    """Copy of params safe to serve back: header values and keys masked."""
    out: dict[str, Any] = dict(params)
    if isinstance(out.get("headers"), dict):
        out["headers"] = {
            k: (v[:3] + "...(redacted)" if len(v) > 3 else "(redacted)") for k, v in out["headers"].items()
        }
    if isinstance(out.get("args"), dict):
        out["args"] = {
            k: ("...(redacted)" if "key" in k.lower() or "token" in k.lower() else v) for k, v in out["args"].items()
        }
    out.pop("api_key", None)
    out.pop("_resume_src", None)  # launch()-internal resolved path, never served
    return out


def _now() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# scheduling: a launch may name the moment it starts
# ---------------------------------------------------------------------------


def parse_scheduled_at(raw: str, *, now: datetime | None = None) -> datetime:
    """Parse a launch's requested start time into an aware UTC datetime.

    The value MUST carry a timezone (an ISO-8601 offset or a trailing Z).
    A naive timestamp is refused rather than guessed: reinterpreting "02:00"
    in the server's timezone is exactly the bug that makes a scheduled run
    start hours off, and the browser always has an offset to send. Raises
    BenchError with a user-facing reason, so the API answers 400."""
    text = str(raw or "").strip()
    if not text:
        raise BenchError("scheduled_at is empty")
    if len(text) > 64:
        raise BenchError("scheduled_at is too long")
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        raise BenchError(
            "scheduled_at must be an ISO-8601 timestamp with a timezone offset, "
            "e.g. 2026-12-13T02:00:00Z (in a browser: new Date(picked).toISOString())"
        ) from None
    if when.tzinfo is None:
        raise BenchError(
            "scheduled_at must include a timezone offset (a trailing Z or +hh:mm) -- "
            "a naive local time would be reinterpreted in the server's timezone"
        )
    when = when.astimezone(UTC)
    reference = (now or datetime.now(UTC)).astimezone(UTC)
    if when <= reference:
        raise BenchError("scheduled_at must be in the future")
    ahead = (when - reference).total_seconds()
    if ahead > SCHEDULE_MAX_AHEAD_S:
        raise BenchError(f"scheduled_at is too far in the future (max {int(SCHEDULE_MAX_AHEAD_S // 86400)} days)")
    return when


# ---------------------------------------------------------------------------
# compare-view helpers (pure: redacted params -> config subset; the params
# LABEL lives in webapp/compare.py::params_label -- one tested implementation).
# The config subset is built here because RunManager owns what may leave the
# run directory (row PARSING/merging lives in webapp/compare.py, imported
# lazily inside compare_data so a parser change can never break run launching)
# ---------------------------------------------------------------------------

_SENSITIVE_KEY_PARTS = ("key", "token", "secret", "password", "authorization", "credential")


_MODEL_BULLET_RE = re.compile(r"- Model: \S+ name='([^']*)'")


def _report_model_identity(report_text: str | None, params: dict) -> str | None:
    """Model identity for a chat run, best-effort, in priority order: the
    report's own "- Model: ... name='...'" header bullet (the engine stamps
    it on every report.md rewrite; empty name='' does NOT count), then
    params.model (already redacted at read time like every params consumer).
    None when neither applies — callers render the run id, never a guess."""
    if report_text:
        m = _MODEL_BULLET_RE.search(report_text)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return str(params.get("model") or "").strip() or None


def _flatten_config_subset(params: dict) -> dict[str, Any]:
    """Flat key/value subset of a run's params, safe for a public payload:
    scalars and short lists only; dict values collapse to entry counts; long
    strings are truncated; header/arg maps are dropped entirely (values were
    redacted at write time, but the subset should not echo them at all)."""
    out: dict[str, Any] = {}
    for k in sorted(params or {}):
        kl = str(k).lower()
        if kl in ("headers", "args"):
            continue
        if any(s in kl for s in _SENSITIVE_KEY_PARTS):
            continue  # api_key etc: name itself stays out of the subset
        v = params[k]
        if isinstance(v, dict):
            if v:
                out[k] = f"{len(v)} entries"
            continue
        if isinstance(v, list):
            if not v:
                continue
            if len(v) <= 8 and all(isinstance(x, (str, int, float, bool)) for x in v):
                joined = ",".join(str(x) for x in v)
                out[k] = joined if len(joined) <= 120 else f"{len(v)} entries"
            else:
                out[k] = f"{len(v)} entries"
            continue
        if v in (None, ""):
            continue
        s = str(v)
        if len(s) > 120:
            out[k] = s[:117] + "..."
            continue
        out[k] = v
    return out


def _endpoint_params_label(params: dict) -> str:
    """Delegate to compare.params_label (one tested implementation)."""
    from .compare import params_label

    return params_label("endpoint", params)


def _chat_params_label(params: dict) -> str:
    """Delegate to compare.params_label (one tested implementation)."""
    from .compare import params_label

    return params_label("chat", params)


def _package_pythonpath() -> str:
    """PYTHONPATH entry that makes model_benchmarker importable in the bench
    subprocess: the package's parent (src/ in a dev tree, site-packages when
    pip-installed). Prepended to any inherited PYTHONPATH."""
    parent = str(Path(__file__).resolve().parents[2])
    existing = os.environ.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    if parent not in parts:
        parts.insert(0, parent)
    return os.pathsep.join(parts)


# ---------------------------------------------------------------------------
# argv builders (pure: validated params -> argv + per-process env extras)
# ---------------------------------------------------------------------------


def build_chat_argv(
    target_url: str, params: dict, run_dir: Path, prom_url: str | None = None
) -> tuple[list[str], dict[str, str], dict]:
    """Validate chat-bench params and build the benchmark_chat invocation."""
    del prom_url  # chat bench has no telemetry join (yet)
    original_url = target_url
    target_url = apply_target_usage(target_url, params)
    # MB-E resume: seed this run's report from a previous artifact's completed
    # levels. Two client shapes: resume_output (an explicit artifact path,
    # kept for parity with the engine's --resume-from) or resume_run (a prior
    # RUN ID — resolved to that run's report.md by launch() BEFORE this
    # builder runs, so the client never supplies a path). The engine copies
    # the source's measurements into the NEW run's own report.md before
    # running the missing levels; guardrails (model/url/run-shape stamps)
    # refuse mismatches inside the engine, at run start.
    resume_from = ""
    if _flag(params, "resume"):
        resume_run = _capped_str(params, "resume_run", 128)
        resume_output = _capped_str(params, "resume_output", 512)
        if resume_run and resume_output:
            raise BenchError("resume: give resume_run OR resume_output, not both")
        if resume_run:
            # launch() resolves this to the resolved-resume path (key
            # "_resume_src") before the builder is invoked; its absence here
            # means the launch path skipped resolution — refuse loudly.
            resume_from = _capped_str(params, "_resume_src", 1024) or ""
            if not resume_from:
                raise BenchError(
                    "resume_run: could not be resolved to a report artifact (unknown run id or no report.md)"
                )
        elif resume_output:
            resume_from = resume_output
        else:
            raise BenchError("resume: provide resume_run (a prior run id) or resume_output (an artifact path)")
    output_path = str(run_dir / "report.md")
    argv = [
        sys.executable,
        "-m",
        "model_benchmarker.benchmark_chat",
        "--url",
        target_url,
        # per-request progress prints run on the event loop and distort
        # TTFT/ITL when stdout is a pipe (the module's own --quiet guidance)
        "--quiet",
        "--output",
        output_path,
    ]
    profile_raw = _one_of(params, "profile", CHAT_PROFILES)
    profile = wp.canonical_name(profile_raw) if profile_raw else None
    slo_gate = _flag(params, "slo_gate")
    if profile:
        argv += ["--profile", profile]
        if slo_gate:
            argv.append("--slo-gate")
    if resume_from:
        argv += ["--resume-from", resume_from]
    if _usage_is_remote(params):
        # The toggle's REMOTE half: benchmark_chat's --remote switches the model
        # to its ingress URL and the TLS-unverified (or REMOTE_CA_BUNDLE-pinned)
        # client. Without this flag the engine always uses the in-cluster form
        # and the local client, making the toggle inert for chat runs.
        argv.append("--remote")
    env: dict[str, str] = {}

    api_key = _clean_api_key(_capped_str(params, "api_key", 4096) or "")
    if not api_key:
        api_key = endpoint_api_keys().get(original_url.rstrip("/"), "")
    if api_key:
        env["PCAI_API_KEY"] = api_key  # per-process env, never argv

    users = _int_list(params, "number_users", 1, MAX_USERS) or [1]
    argv += ["--number_users", ",".join(str(u) for u in users)]

    model_id = _capped_str(params, "model", 200)
    if model_id:
        # wider than _TOKEN_RE: gateway ids may be HF-style (org/name) or
        # contain @,+,~ — anything but whitespace/control chars and quotes
        if not _MODEL_ID_RE.fullmatch(model_id):
            raise BenchError("model: use the model id as the endpoint serves it (e.g. qwen3-32b)")
        argv += ["--model", model_id]

    rpu = _int_in(params, "requests_per_user", 1, 100)
    if rpu is not None and not profile:
        # A profile owns its turn count (agentic=10); a stale UI field must not
        # silently override it.
        argv += ["--requests_per_user", str(rpu)]

    contexts = _int_list(params, "context_length", 0, 1_000_000)
    if contexts and not profile:
        argv += ["--context_length", ",".join(str(c) for c in contexts)]

    tasks_raw = params.get("tasks")
    if tasks_raw and not profile:
        tasks = [t.strip().lower() for t in str(tasks_raw).split(",") if t.strip()]
        if not tasks or len(tasks) > 4:
            raise BenchError("tasks: choose 1-4 of coding, creative, mixed, custom")
        for t in tasks:
            if t not in CHAT_TASKS or not _TOKEN_RE.match(t):
                raise BenchError(f"unknown task {t!r} -- available: {', '.join(CHAT_TASKS)}")
        argv += ["--tasks", ",".join(tasks)]

    arrival = _one_of(params, "arrival_mode", ("closed", "open"))
    if profile and arrival == "open":
        raise BenchError("profiles are closed-loop only; use arrival_mode=closed with a profile")
    if arrival and not profile:
        argv += ["--arrival_mode", arrival]
    if arrival == "open" and not profile:
        rate = _float_in(params, "request_rate", 0.01, 1000.0)
        if rate is None:
            raise BenchError("request_rate is required with arrival_mode=open")
        argv += ["--request_rate", str(rate)]
        level = _float_in(params, "level_duration", 1.0, 3600.0)
        if level is not None:
            argv += ["--level_duration", str(level)]
        burst = _float_in(params, "burstiness", 0.01, 100.0)
        if burst is not None:
            argv += ["--burstiness", str(burst)]

    goodput = _capped_str(params, "goodput", 200)
    if goodput:
        if not _GOODPUT_RE.match(goodput):
            raise BenchError("goodput: use e.g. 'ttft<=2000,tpot<=50'")
        argv += ["--goodput", goodput]

    max_tokens = _int_in(params, "max_tokens", 1, 65536)
    if max_tokens is not None and not profile:
        # --max_tokens is rejected with --profile; the profile OSL wins.
        argv += ["--max_tokens", str(max_tokens)]
    temperature = _float_in(params, "temperature", 0.0, 2.0)
    if temperature is not None:
        argv += ["--temperature", str(temperature)]
    top_p = _float_in(params, "top_p", 0.0, 1.0)
    if top_p is not None:
        argv += ["--top_p", str(top_p)]

    thinking = _one_of(params, "thinking", ("enable", "disable"))
    if thinking == "enable":
        argv.append("--enable_thinking")
    elif thinking == "disable":
        argv.append("--disable_thinking")
    tlevel = _one_of(params, "thinking_level", ("off", "low", "medium", "high", "x-high"))
    if tlevel:
        argv += ["--thinking_level", tlevel]

    if _flag(params, "multiturn") and not profile:
        argv.append("--multiturn")
    if _flag(params, "no_nonce") and not profile:
        argv.append("--no-nonce")
    if _flag(params, "prewarm"):
        argv.append("--prewarm")
    if _flag(params, "separate_tasks") and not profile:
        argv.append("--separate_tasks")

    prompt = _capped_str(params, "prompt", 20000)
    if prompt and not profile:
        argv += ["--prompt", prompt]

    seed = _int_in(params, "seed", 0, 2**31 - 1)
    if seed is not None:
        argv += ["--seed", str(seed)]

    return argv, env, _redact(params)


def build_endpoint_argv(
    target_url: str, params: dict, run_dir: Path, prom_url: str | None = None
) -> tuple[list[str], dict[str, str], dict]:
    """Validate universal-bench params and build the endpoint_benchmarker run."""
    mode = _one_of(params, "mode", ("rest", "mcp")) or "rest"
    original_url = target_url
    target_url = apply_target_usage(target_url, params)
    argv = [
        sys.executable,
        "-m",
        "model_benchmarker.endpoint_benchmarker",
        "--mode",
        mode,
        "--url",
        target_url,
        "--output",
        str(run_dir / "run.json"),
        "--csv",
        str(run_dir / "run.csv"),
        "--md",
        str(run_dir / "report.md"),
        "--html",
        str(run_dir / "report.html"),
    ]
    env: dict[str, str] = {}

    headers = _kv_dict(params, "headers")
    api_key = _clean_api_key(_capped_str(params, "api_key", 4096) or "") or endpoint_api_keys().get(
        original_url.rstrip("/"), ""
    )
    if api_key and not any(h.lower() == "authorization" for h in headers):
        headers["Authorization"] = "Bearer " + api_key
    for k, v in headers.items():
        argv += ["--header", f"{k}={v}"]

    if _flag(params, "insecure"):
        argv.append("--insecure")

    dataset = _capped_str(params, "dataset", 128)
    if dataset:
        if not _TOKEN_RE.match(dataset):
            raise BenchError("dataset: unexpected characters")
        argv += ["--dataset", dataset]

    if mode == "rest":
        method = _one_of(params, "method", ("get", "post", "put", "patch", "delete", "head"))
        if method:
            argv += ["--method", method.upper()]
        req_path = _capped_str(params, "path", 300)
        if req_path:
            if not req_path.startswith("/"):
                raise BenchError("path must start with '/'")
            argv += ["--path", req_path]
        query_param = _capped_str(params, "query_param", 64)
        if query_param is not None:
            argv += ["--query-param", query_param]
        for k, v in _kv_dict(params, "params").items():
            argv += ["--param", f"{k}={v}"]
        body = _capped_str(params, "body", 20000)
        if body:
            probe = body.replace("{query}", "x").replace("{dataset}", "ds")
            try:
                json.loads(probe)
            except ValueError:
                raise BenchError("body must be a JSON template (checked with {query}/{dataset} filled)") from None
            argv += ["--body", body]
        health = _capped_str(params, "health_path", 200)
        if health is not None:
            argv += ["--health-path", health]
    else:
        transport = _one_of(params, "transport", ("streamable-http", "sse"))
        if transport:
            argv += ["--transport", transport]
        tool = _capped_str(params, "tool", 128)
        if tool:
            if not _TOKEN_RE.match(tool):
                raise BenchError("tool: unexpected characters")
            argv += ["--tool", tool]
        for k, v in _kv_dict(params, "args", name_re=_ARG_NAME_RE).items():
            argv += ["--arg", f"{k}={v}"]
        query_arg = _capped_str(params, "query_arg", 64)
        if query_arg:
            if not _TOKEN_RE.match(query_arg):
                raise BenchError("query_arg: unexpected characters")
            argv += ["--query-arg", query_arg]

    n = _int_in(params, "N", 1, MAX_USERS)
    sweep = _int_list(params, "sweep", 1, MAX_USERS)
    if sweep:
        argv += ["--sweep", ",".join(str(x) for x in sweep)]
    elif n is not None:
        argv += ["-N", str(n)]

    duration = _float_in(params, "duration", 0.1, 3600.0)
    if duration is not None:
        argv += ["--duration", str(duration)]
    ramp = _float_in(params, "ramp_up", 0.0, 600.0)
    if ramp is not None:
        argv += ["--ramp-up", str(ramp)]
    warmup = _int_in(params, "warmup_rounds", 0, 10)
    if warmup is not None:
        argv += ["--warmup-rounds", str(warmup)]
    settle = _float_in(params, "settle", 0.0, 600.0)
    if settle is not None:
        argv += ["--settle", str(settle)]
    call_timeout = _float_in(params, "call_timeout", 1.0, 1800.0)
    if call_timeout is not None:
        argv += ["--call-timeout", str(call_timeout)]
    seed = _int_in(params, "seed", 0, 2**31 - 1)
    if seed is not None:
        argv += ["--seed", str(seed)]

    queries = _str_list(params, "queries", 4000, MAX_QUERIES)
    if queries:
        qfile = run_dir / "queries.txt"
        qfile.write_text("\n".join(queries) + "\n", encoding="utf-8")
        argv += ["--queries-file", str(qfile)]
    query_set = _one_of(params, "query_set", ("generic", "vlm", "mixed"))
    if query_set:
        argv += ["--query-set", query_set]

    # Telemetry: the Prometheus URL is OPERATOR-CONFIGURED (env) -- a client
    # never points the server at an arbitrary scrape target. The selector
    # (which GPUs to attribute) is the user-facing knob.
    if prom_url:
        argv += ["--prom-url", prom_url]
        selector = _match_str(params, "prom_selector", _SELECTOR_RE, "invalid PromQL selector characters")
        if selector:
            argv += ["--prom-selector", selector]
        step = _capped_str(params, "prom_step", 16)
        if step and _INT_RE.match(step.rstrip("smh")):
            argv += ["--prom-step", step]
        baseline = _float_in(params, "baseline_duration", 0.0, 600.0)
        if baseline:
            argv += ["--baseline-duration", str(baseline)]
        for name, promql in _kv_dict(params, "extra_range_queries", value_max=300).items():
            if not _TOKEN_RE.match(name):
                raise BenchError(f"extra_range_queries: invalid name {name!r}")
            argv += ["--extra-range-query", f"{name}={promql}"]

    percentiles = _capped_str(params, "percentiles", 64)
    if percentiles:
        if not _PCT_RE.match(percentiles):
            raise BenchError("percentiles must be e.g. 50,95,99")
        argv += ["--percentiles", percentiles]
    knee = _float_in(params, "knee_factor", 1.0, 100.0)
    if knee is not None:
        argv += ["--knee-factor", str(knee)]
    notes = _str_list(params, "notes", 200, MAX_NOTES) or []
    for note in notes:
        argv += ["--note", note.replace("\n", " ")]

    return argv, env, _redact(params)


BUILDERS = {"chat": build_chat_argv, "endpoint": build_endpoint_argv}


# ---------------------------------------------------------------------------
# run registry
# ---------------------------------------------------------------------------


@dataclass
class RunRecord:
    run_id: str
    kind: str
    endpoint: str  # the contention ORIGIN (scheme://host:port)
    target_url: str
    params: dict
    started_utc: str  # when the subprocess actually started ("" while scheduled)
    # when the launch was accepted: set by launch()/_scan_workdir; "" only on a
    # hand-built record (sorting falls back to started_utc)
    created_utc: str = ""
    scheduled_for: str | None = None  # requested start time (ISO UTC); None = immediate
    # scheduled|running|success|failed|cancelled|timeout|interrupted
    status: str = "running"
    exit_code: int | None = None
    finished_utc: str | None = None
    pid: int | None = None
    cancel: bool = False
    deadline: float = 0.0
    meta: dict = field(default_factory=dict)


META_FIELDS = (
    "run_id",
    "kind",
    "endpoint",
    "target_url",
    "params",
    "created_utc",
    "started_utc",
    "scheduled_for",
    "status",
    "exit_code",
    "finished_utc",
)


@dataclass
class _PendingLaunch:
    """The in-memory half of a scheduled run: what an immediate launch would
    have started with, held until the requested time. It carries argv, which
    may hold the endpoint API key -- that is why it is never persisted."""

    argv: list[str]
    env_extra: dict[str, str]
    due: datetime
    max_run_seconds: float
    max_concurrent: int
    grace_seconds: float


class RunManager:
    """Owns every run: subprocess supervision, per-origin single-flight,
    artifact + log access, and crash-safe metadata in the run directory."""

    def __init__(self, work_dir: Path) -> None:
        self.work_dir = Path(work_dir)
        self.runs_dir = self.work_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._runs: dict[str, RunRecord] = {}
        self._busy: dict[str, str] = {}
        # scheduled starts waiting for their time: memory-only (argv carries
        # the endpoint key), guarded by _lock like the rest of the registry
        self._pending: dict[str, _PendingLaunch] = {}
        self._lock = threading.Lock()
        # the waiter thread starts on demand and stands down when nothing is
        # pending, so a deployment that never schedules pays no thread
        self._sched_lock = threading.Lock()
        self._sched_thread: threading.Thread | None = None
        self._scan_workdir()

    # -- persistence ---------------------------------------------------------

    def _write_meta(self, rec: RunRecord) -> None:
        meta = {k: getattr(rec, k) for k in META_FIELDS}
        target = self.runs_dir / rec.run_id / "run_meta.json"
        tmp = target.with_name("run_meta.json.partial")
        tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        os.replace(tmp, target)

    def _scan_workdir(self) -> None:
        """Adopt run directories written by previous processes (the in-memory
        registry is per-process by design; the artifacts on the PVC are the
        record). A 'running' entry from a dead process becomes 'interrupted',
        and so does a SCHEDULED one: its argv/env (which carry the endpoint
        key) lived only in the dead process, so it cannot be revived -- better
        an honest 'interrupted' than a subprocess starting hours later, or a
        silent no-op."""
        for meta_path in sorted(self.runs_dir.glob("*/run_meta.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rec = RunRecord(
                run_id=str(meta.get("run_id") or meta_path.parent.name),
                kind=str(meta.get("kind") or "endpoint"),
                endpoint=str(meta.get("endpoint") or "?"),
                target_url=str(meta.get("target_url") or ""),
                params=meta.get("params") or {},
                # runs written before created_utc existed: the accept time
                # WAS the start time then, so the fallback keeps them sorted
                created_utc=str(meta.get("created_utc") or meta.get("started_utc") or ""),
                started_utc=str(meta.get("started_utc") or ""),
                scheduled_for=(str(meta["scheduled_for"]) if meta.get("scheduled_for") else None),
                status=str(meta.get("status") or "failed"),
                exit_code=meta.get("exit_code"),
                finished_utc=meta.get("finished_utc"),
            )
            if rec.status == "running":
                rec.status = "interrupted"
                self._write_meta(rec)
            elif rec.status == SCHEDULED_STATUS:
                # cannot be revived (see the docstring): say why in its log
                rec.status = "interrupted"
                rec.finished_utc = _now()
                self._write_meta(rec)
                self._log_note(
                    rec.run_id,
                    f"never started: the app restarted before its scheduled time {rec.scheduled_for}",
                )
            self._runs[rec.run_id] = rec

    # -- lifecycle -------------------------------------------------------------

    def _active_count(self) -> int:
        return sum(1 for r in self._runs.values() if r.status == "running")

    def launch(
        self,
        kind: str,
        target_url: str,
        params: dict,
        *,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
        max_run_seconds: float = DEFAULT_RUN_TIMEOUT_S,
        scheduled_for: datetime | None = None,
        schedule_grace_seconds: float = DEFAULT_SCHEDULE_GRACE_S,
    ) -> RunRecord:
        """Admit a launch and (for an immediate one) start it. With
        ``scheduled_for`` the run is accepted now as status "scheduled" and
        started by the scheduler thread when the time comes (or when the
        target frees up inside the grace window). Everything a launch can get
        wrong -- target, params, argv -- is still validated NOW, so a broken
        scheduled launch never sits for hours before failing."""
        if kind not in KINDS:
            raise BenchError(f"kind must be one of: {', '.join(KINDS)}")
        url = validate_target(target_url)
        # the contention identity follows the RESOLVED target: a local
        # (.svc.cluster.local) rewrite is a DIFFERENT backend from the remote
        # serving URL, so they never contend with each other
        origin = origin_of(apply_target_usage(url, params))
        run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=False)

        prom_url = (os.environ.get(PROM_URL_ENV) or "").strip() or None
        # MB-E resume: resolve a resume_run id to its artifact BEFORE the
        # builder runs (the builder is pure; only the manager may touch the
        # runs dir). Unknown id / missing report.md / non-chat-kind source ->
        # BenchError -> HTTP 400 with the reason, before any subprocess.
        if _flag(params, "resume") and _capped_str(params, "resume_run", 128):
            rid = _capped_str(params, "resume_run", 128) or ""
            try:
                src_rec = self._require(rid)
            except KeyError:
                shutil.rmtree(run_dir, ignore_errors=True)
                raise BenchError(f"resume_run: unknown run id {rid!r}") from None
            try:
                src = self.artifact_path(rid, "report.md")
            except BenchError:
                src = None
            if src is None or src_rec.kind != "chat":
                shutil.rmtree(run_dir, ignore_errors=True)
                raise BenchError(f"resume_run: run {rid!r} has no chat report.md to resume from")
            params = {**params, "_resume_src": str(src)}
        argv, env_extra, redacted = BUILDERS[kind](url, dict(params), run_dir, prom_url)
        # the record shows what actually gets benchmarked: the resolved URL
        # (local/remote toggle applied); the user's original input stays in
        # params.target_url_input for reference.
        resolved_url = argv[argv.index("--url") + 1]
        redacted = {**redacted, "target_url_input": url}

        # a requested start time turns this launch into a QUEUED record; the
        # argv/env wait in memory and admission happens again at start time
        due = scheduled_for.astimezone(UTC) if scheduled_for is not None else None
        grace = max(0.0, float(schedule_grace_seconds))
        created = _now()
        rec = RunRecord(
            run_id=run_id,
            kind=kind,
            endpoint=origin,
            target_url=resolved_url,
            # note the resolved usage in the record (redacted-safe)
            params={**redacted, "target_usage": str(params.get("target_usage") or "remote")},
            created_utc=created,
            started_utc="" if due is not None else created,
            scheduled_for=due.isoformat() if due is not None else None,
            status=SCHEDULED_STATUS if due is not None else "running",
            deadline=0.0 if due is not None else time.monotonic() + max_run_seconds,
        )
        rec.meta = {"work_dir": str(run_dir)}
        if due is not None:
            # persist BEFORE the record can be seen by the waiter (a tick that
            # started it first would write "running"; this write would then
            # leave a stale "scheduled" meta behind). Deliberately OUTSIDE the
            # registry lock: it is PVC I/O and must not stall every launch.
            self._write_meta(rec)
        with self._lock:
            if due is None:
                busy = self._busy.get(origin)
                if busy:
                    shutil.rmtree(run_dir, ignore_errors=True)
                    raise BusyEndpointError(origin, busy)
                if self._active_count() >= max_concurrent:
                    shutil.rmtree(run_dir, ignore_errors=True)
                    raise MaxRunsError(
                        f"the deployment allows {max_concurrent} concurrent benchmark(s); try again when one finishes"
                    )
            elif len(self._pending) >= MAX_SCHEDULED:
                # a queued launch holds no slot, so BENCH_MAX_CONCURRENT_RUNS
                # never bounds it: the assumption queue needs its own cap
                shutil.rmtree(run_dir, ignore_errors=True)
                raise MaxRunsError(
                    f"{MAX_SCHEDULED} scheduled benchmark starts are already queued; "
                    "wait for one to start or cancel one"
                )
            self._runs[run_id] = rec
            if due is not None:
                # a future start reserves NOTHING: the target stays open to
                # immediate runs, and admission runs again when the time comes
                self._pending[run_id] = _PendingLaunch(
                    argv=argv,
                    env_extra=env_extra,
                    due=due,
                    max_run_seconds=max_run_seconds,
                    max_concurrent=max_concurrent,
                    grace_seconds=grace,
                )
            else:
                self._busy[origin] = run_id

        if due is not None:
            self._log_note(
                run_id,
                f"scheduled for {rec.scheduled_for} (UTC); waiting for the start time "
                f"(waits up to {int(grace)} s for a busy target before giving up)",
            )
            self.ensure_scheduler()
            return rec
        self._write_meta(rec)
        threading.Thread(
            target=self._supervise, args=(rec, argv, env_extra), daemon=True, name=f"bench-{run_id}"
        ).start()
        return rec

    # -- scheduling (a launch that names a future start time) ----------------

    def _scheduled_records(self) -> list[RunRecord]:
        """Runs accepted with a future start time that have not gone yet."""
        with self._lock:
            return [r for r in self._runs.values() if r.status == SCHEDULED_STATUS]

    def ensure_scheduler(self) -> None:
        """Make sure the waiter thread runs while anything is pending.

        Idempotent and cheap: the thread stands itself down when the last
        pending start leaves, so a deployment that never schedules a run
        carries no extra thread."""
        with self._sched_lock:
            if self._sched_thread is not None and self._sched_thread.is_alive():
                return
            self._sched_thread = threading.Thread(target=self._scheduler_loop, daemon=True, name="bench-scheduler")
            self._sched_thread.start()

    def _scheduler_loop(self) -> None:
        while True:
            try:
                self.scheduler_tick()
            except Exception as exc:  # one bad record must never kill the waiter
                print(
                    f"[schedule] tick failed: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            time.sleep(SCHEDULER_TICK_S)
            with self._sched_lock:
                # Re-check under the lock ensure_scheduler() takes: a start
                # registered while we looked is then never stranded without
                # a thread (launch registers the record BEFORE calling
                # ensure_scheduler, so one of the two always sees the other).
                if self._scheduled_records():
                    continue
                self._sched_thread = None
                return

    def scheduler_tick(self, now: datetime | None = None) -> None:
        """Start (or give up on) every pending run whose time has come.

        Public so tests -- and an operator poking a stuck deployment -- can
        advance the clock deterministically instead of sleeping."""
        when = (now or datetime.now(UTC)).astimezone(UTC)
        for rec in self._scheduled_records():
            pending = self._pending.get(rec.run_id)
            if pending is None:
                # no argv in this process (adopted from disk): cannot start it
                self._fail_scheduled(rec, "the pending launch details were lost (app restarted)")
                continue
            if when < pending.due:
                continue
            self._start_scheduled(rec, pending, when)

    def _start_scheduled(self, rec: RunRecord, pending: _PendingLaunch, now: datetime) -> None:
        """Admission at START time: the same rules as an immediate launch,
        except that a busy target or a full slot is WAITED for inside the
        grace window instead of failing the request. Only when the window
        closes does the run fail (with the reason, in its own log)."""
        reason = ""
        started = False
        with self._lock:
            if rec.status != SCHEDULED_STATUS:
                self._pending.pop(rec.run_id, None)  # cancelled meanwhile
                return
            busy = self._busy.get(rec.endpoint)
            if busy:
                reason = f"target {rec.endpoint} is still busy with run {busy}"
            elif self._active_count() >= pending.max_concurrent:
                reason = f"the deployment already runs {pending.max_concurrent} benchmark(s)"
            else:
                self._busy[rec.endpoint] = rec.run_id
                rec.status = "running"
                rec.started_utc = _now()
                rec.deadline = time.monotonic() + pending.max_run_seconds
                self._pending.pop(rec.run_id, None)
                started = True
        if started:
            try:
                self._write_meta(rec)
                threading.Thread(
                    target=self._supervise,
                    args=(rec, pending.argv, pending.env_extra),
                    daemon=True,
                    name=f"bench-{rec.run_id}",
                ).start()
            except Exception as exc:  # PVC full / thread refused: free the slot
                with self._lock:
                    if self._busy.get(rec.endpoint) == rec.run_id:
                        del self._busy[rec.endpoint]
                    rec.status = "failed"
                    rec.finished_utc = _now()
                reason = f"start failed: {type(exc).__name__}: {exc}"
                self._log_note(rec.run_id, reason)
                try:
                    self._write_meta(rec)
                except OSError:  # nothing more we can persist
                    pass
                print(f"[schedule] {rec.run_id}: {reason}", file=sys.stderr, flush=True)
            return
        if (now - pending.due).total_seconds() >= pending.grace_seconds:
            self._fail_scheduled(rec, f"{reason}; gave up {int(pending.grace_seconds)} s after the start time")

    def _fail_scheduled(self, rec: RunRecord, reason: str) -> None:
        """Terminal for a queued run that never reached a subprocess: the
        reason goes into its log (the UI's log tail), so a "failed" row says
        why instead of looking like a silent no-op."""
        with self._lock:
            if rec.status != SCHEDULED_STATUS:
                self._pending.pop(rec.run_id, None)
                return
            rec.status = "failed"
            rec.exit_code = None
            rec.finished_utc = _now()
            self._pending.pop(rec.run_id, None)
        self._log_note(rec.run_id, f"did not start: {reason}")
        self._write_meta(rec)
        print(f"[schedule] {rec.run_id}: did not start ({reason})", file=sys.stderr, flush=True)

    def _log_note(self, run_id: str, text: str) -> None:
        """Append one scheduler line to a run's log (what the UI tails).

        The bench CLI truncates run.log when the run really starts, so these
        notes never pollute a completed run's log -- they exist for the
        queued and never-started cases."""
        try:
            with open(self.runs_dir / run_id / "run.log", "a", encoding="utf-8") as logf:
                logf.write(f"[scheduler {_now()}] {text}\n")
        except OSError:
            pass

    def _supervise(self, rec: RunRecord, argv: list[str], env_extra: dict[str, str]) -> None:
        run_dir = self.runs_dir / rec.run_id
        log_path = run_dir / "run.log"
        try:
            with open(log_path, "wb") as logf:
                proc = subprocess.Popen(
                    argv,
                    stdout=logf,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env={**os.environ, **env_extra, "PYTHONPATH": _package_pythonpath()},
                    cwd=run_dir,
                )
                rec.pid = proc.pid
                while True:
                    try:
                        rc = proc.wait(timeout=2.0)
                        rec.exit_code = rc
                        rec.status = "success" if rc == 0 else "failed"
                        break
                    except subprocess.TimeoutExpired:
                        if rec.cancel or time.monotonic() > rec.deadline:
                            proc.terminate()
                            try:
                                proc.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=10)
                            rec.exit_code = proc.returncode if proc.returncode is not None else -1
                            rec.status = "cancelled" if rec.cancel else "timeout"
                            break
        except Exception as exc:  # launch failure (missing module, bad cwd...)
            rec.status = "failed"
            rec.exit_code = -1
            try:
                log_path.write_text(f"launch error: {type(exc).__name__}: {exc}\n", encoding="utf-8")
            except OSError:
                pass
        finally:
            rec.finished_utc = _now()
            with self._lock:
                if self._busy.get(rec.endpoint) == rec.run_id:
                    del self._busy[rec.endpoint]
            self._write_meta(rec)
            # MB-DB: the run is TERMINAL here (success|failed|cancelled|
            # timeout|interrupted) — the artifact on disk is the final report
            # with ALL levels, so this is the one and only record point.
            # Recording on intermediate level updates would store partial
            # measurements; recording must also stay fire-and-forget: a store
            # failure never breaks run supervision.
            if rec.status != "running":
                recorded = self._record_run_atoms(rec.run_id)
                if recorded is not None:
                    print(f"[store] {rec.run_id}: {recorded[0]} recorded, {recorded[1]} already stored")

    def _store_path(self) -> Path:
        """The measurement store lives beside the runs on the PVC."""
        return self.work_dir / "atoms.db"

    def _record_run_atoms(self, run_id: str) -> tuple[int, int] | None:
        """Decompose a terminal run's artifact into the measurement store.

        Chat runs: report.md; endpoint runs: run.json -- whatever is on disk
        at completion time (the final report with ALL levels; intermediate
        level updates never reach here because recording happens only in
        _supervise's teardown, after _write_meta). Returns (inserted,
        skipped) on success, None when there is nothing to record (unknown
        run id, missing artifact, unknown kind). The WHOLE body is guarded:
        the store is fire-and-forget for run supervision -- any failure is
        logged and swallowed so a store problem can never break teardown.
        """
        try:
            rec = self._require(run_id)
        except KeyError:
            return None
        try:
            meta = {
                "run_id": run_id,
                "status": rec.status,
                "started_utc": rec.started_utc,
                "target_url": rec.target_url,
                "params": rec.params if isinstance(rec.params, dict) else {},
            }
            from model_benchmarker import atomize, store

            if rec.kind == "chat":
                text = self._read_text_artifact(run_id, "report.md")
                if text is None:
                    return None
                atoms = atomize.atomize_chat_report(text, f"runs/{run_id}/report.md", meta)
                source = f"runs/{run_id}/report.md"
            elif rec.kind == "endpoint":
                parsed = self._read_json_artifact(run_id, "run.json")
                if parsed is None:
                    return None
                atoms = atomize.atomize_endpoint_run(parsed, f"runs/{run_id}/run.json", meta)
                source = f"runs/{run_id}/run.json"
            else:
                return None
            return store.record_atoms(self._store_path(), atoms, source=source)
        except Exception as exc:  # store failure must NEVER break supervision
            print(f"[store] {run_id}: recording failed ({type(exc).__name__}: {exc})", file=sys.stderr, flush=True)
            return None

    def cancel(self, run_id: str) -> RunRecord:
        """Cancel a run.

        A SCHEDULED run is cancelled outright -- it has no subprocess yet, so
        its pending start (and the argv waiting in memory) is dropped; a
        RUNNING one takes the cancel flag its supervisor polls."""
        rec = self._require(run_id)
        if rec.status == SCHEDULED_STATUS:
            with self._lock:
                if rec.status != SCHEDULED_STATUS:  # started or ended meanwhile
                    raise BenchError(f"run {run_id} is no longer queued (status: {rec.status})")
                rec.status = "cancelled"
                rec.finished_utc = _now()
                self._pending.pop(run_id, None)
            self._log_note(run_id, f"cancelled before the scheduled start ({rec.scheduled_for})")
            self._write_meta(rec)
            return rec
        if rec.status != "running":
            raise BenchError(f"run {run_id} is not running (status: {rec.status})")
        rec.cancel = True
        return rec

    # -- results-page page management (hide, never delete) -------------------

    def _hidden_path(self) -> Path:
        return self.work_dir / HIDDEN_FILE

    def hidden_ids(self) -> list[str]:
        """Ids hidden from the results list (run ids and ``lib:`` baseline
        ids). A missing or corrupt file reads as "nothing hidden": page
        management must never break the public results surface."""
        try:
            raw = json.loads(self._hidden_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        ids = raw.get("ids") if isinstance(raw, dict) else None
        if not isinstance(ids, list):
            return []
        return [i for i in ids if isinstance(i, str) and i][:MAX_HIDDEN]

    def set_hidden(self, ids: list[str], hidden: bool) -> list[str]:
        """Hide (or unhide) entries from the results list; returns the new
        hidden set. Ids are opaque strings -- a run id or a ``lib:`` baseline
        id -- so an unknown id is harmless and simply never matches. The
        write is atomic (tmp + os.replace) and locked: every /api/results
        request reads this file."""
        clean: list[str] = []
        for i in ids:
            if not isinstance(i, str):
                continue
            i = i.strip()
            if i and len(i) <= HIDDEN_ID_MAX and i not in clean:
                clean.append(i)
        with self._lock:
            current = self.hidden_ids()
            if hidden:
                seen = set(current)
                current.extend(i for i in clean if i not in seen)
            else:
                drop = set(clean)
                current = [i for i in current if i not in drop]
            current = current[-MAX_HIDDEN:]
            path = self._hidden_path()
            tmp = path.with_name(path.name + ".partial")
            tmp.write_text(json.dumps({"ids": current}, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        return current

    # -- reads --------------------------------------------------------------

    def _require(self, run_id: str) -> RunRecord:
        rec = self._runs.get(run_id)
        if rec is None:
            raise KeyError(run_id)
        return rec

    def get(self, run_id: str) -> dict:
        rec = self._require(run_id)
        out = {k: getattr(rec, k) for k in META_FIELDS}
        out["artifacts"] = self.artifacts(run_id)
        out["log_tail"] = self.log_tail(run_id)
        return out

    def list_runs(self, limit: int = 100) -> list[dict]:
        # newest ACCEPTED first: a scheduled run has no start time yet but must
        # still be visible (it is how the next person sees the slot is taken)
        recs = sorted(self._runs.values(), key=lambda r: r.created_utc or r.started_utc, reverse=True)[:limit]
        return [{k: getattr(r, k) for k in META_FIELDS} for r in recs]

    def log_tail(self, run_id: str, max_lines: int = 200) -> str:
        log_path = self.runs_dir / run_id / "run.log"
        if not log_path.is_file():
            return ""
        try:
            with open(log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 16384))
                data = f.read().decode("utf-8", errors="replace")
        except OSError:
            return ""
        return "\n".join(data.splitlines()[-max_lines:])

    def artifacts(self, run_id: str) -> list[dict]:
        run_dir = self.runs_dir / run_id
        if not run_dir.is_dir():
            return []
        out = []
        for p in sorted(run_dir.iterdir()):
            if p.name == "run_meta.json" or not p.is_file():
                continue
            out.append({"name": p.name, "bytes": p.stat().st_size})
        return out

    def artifact_path(self, run_id: str, name: str) -> Path:
        """Validated path to one artifact -- no traversal, no dotfiles."""
        if "/" in name or "\\" in name or name.startswith(".") or name == "run_meta.json":
            raise BenchError("invalid artifact name")
        if not _TOKEN_RE.match(name):
            raise BenchError("invalid artifact name")
        run_dir = (self.runs_dir / run_id).resolve()
        if run_dir.parent != self.runs_dir.resolve():
            raise BenchError("invalid run id")
        target = run_dir / name
        if not target.is_file():
            raise BenchError("no such artifact")
        return target

    def busy_endpoints(self) -> dict[str, str]:
        return dict(self._busy)

    def _fuse_key(self, rec: RunRecord) -> tuple | None:
        """The fusion identity for the results index: same kind + same MODEL
        + the same run-shape fingerprint the ENGINE stamps into report.md
        headers (``_resume_config_fingerprint``: arrival mechanics, task mix,
        requests_per_user, mode flags, and sampling overrides when set).
        Runs differing in any of those are DIFFERENT experiments and never
        fuse.

        The MODEL (not the serving target) is the identity the results page
        compares on: a re-deployment of the same model at a different URL —
        or a resume of an earlier attempt — is the same experiment and must
        collapse into one listing entry whose compare rows are the latest
        measurement per test condition (the compare/atom layer already
        resolves latest-occurrence-wins per (ctx, users, task)). The
        number_users / context_length ROSTERS are deliberately NOT part of
        the key — the engine's own resume gate treats them as sweep progress,
        not identity (a resume of a 1,4,32,64 sweep launched with roster
        32,64 must land in the same group). Model identity follows the same
        priority as compare_data: the report.md "- Model: ... name='...'"
        bullet, else params.model. A run with NO model identity anywhere
        falls back to its resolved target (the previous behavior), so
        anonymous runs still fuse only with themselves. None for endpoint
        runs (they keep per-run rows)."""
        if rec.kind != "chat":
            return None
        p = rec.params if isinstance(rec.params, dict) else {}
        prof = str(p.get("profile") or "").strip().lower()
        sweep: tuple[str, ...]
        if prof:
            # A profile is its own experiment identity: shape, gap, cache arm
            # and seed live in the engine fingerprint; the UI's task/ctx/rpu
            # fields are ignored by the builder and must not split or fuse runs.
            sweep = (
                "profile",
                wp.canonical_name(prof),
                str(bool(p.get("slo_gate"))),
                str(bool(p.get("prewarm"))),
                str(p.get("temperature") or ""),
                str(p.get("top_p") or ""),
                str(p.get("seed") or ""),
            )
        else:
            sweep = (
                str(p.get("arrival_mode") or "closed"),
                str(p.get("requests_per_user") or ""),
                str(p.get("tasks") or ""),
                str(bool(p.get("multiturn"))),
                str(bool(p.get("no_nonce"))),
                str(bool(p.get("separate_tasks"))),
                str(p.get("request_rate") or ""),
                str(p.get("level_duration") or ""),
                str(p.get("max_tokens") or ""),
                str(p.get("temperature") or ""),
                str(p.get("top_p") or ""),
            )
        model = _report_model_identity(self._read_text_artifact(rec.run_id, "report.md"), p)
        if not model:
            model = rec.target_url.rstrip("/")
        return (rec.kind, model, sweep)

    @staticmethod
    def _standalone(rec: RunRecord) -> bool:
        """A record that owns no measurement rows, so it must never be folded
        into a fused/compare group: still running or queued, or one that NEVER
        STARTED (a scheduled launch cancelled/failed before its time or
        adopted after a restart -- it has no started_utc). Fusing such a run
        into a completed one would hide it and inflate that row's count."""
        return rec.status in UNFINISHED_STATUSES or not rec.started_utc

    def _fused_group(self, rec: RunRecord) -> list[RunRecord]:
        """Every run the results listing fuses into ONE entry with rec,
        OLDEST FIRST (latest-occurrence-wins needs chronological order).

        Mirrors public_index's grouping exactly — live (running or scheduled)
        runs stand alone, endpoint runs never fuse — so the compare view reads the
        same set the listing collapsed into that one row.
        """
        key = self._fuse_key(rec)
        if key is None or self._standalone(rec):
            return []
        group = [other for other in self._runs.values() if not self._standalone(other) and self._fuse_key(other) == key]
        group.sort(key=lambda r: r.started_utc or "")
        return group

    def public_index(self, limit: int = 200, fuse: bool = True) -> list[dict]:
        """Public-safe run index for the results page: no params (they can
        carry redacted-but-still-sensitive header names), no log content.
        From the PVC-resident metadata, newest first.

        With ``fuse`` (default) partial runs of the SAME experiment — same
        target + sweep shape, non-running terminal status — collapse into ONE
        listing entry: the run with the most completed test rows represents
        the group (its artifacts/rows win), and the entry carries
        ``fused_from`` (the run ids absorbed) + ``fused_count`` so the UI can
        show "3 runs fused". Completed measurements are additive across the
        group; showing five rows for one experiment was noise. Runs still
        ``running`` or still ``scheduled`` and full-success runs always stand
        alone.

        Additivity is implemented by ``compare_data`` (which reads every
        member of the fused group) — this index carries ids only. Keep the two
        in step: a listing that hides a run the compare view never reads
        silently drops that run's levels.
        """
        # newest ACCEPTED first, then group
        recs = sorted(self._runs.values(), key=lambda x: x.created_utc or x.started_utc, reverse=True)[:limit]
        groups: dict[tuple, list[RunRecord]] = {}
        singles: list[RunRecord] = []
        for r in recs:
            if self._standalone(r):
                singles.append(r)
                continue
            key = self._fuse_key(r) if fuse else None
            if key is None:
                singles.append(r)
                continue
            groups.setdefault(key, []).append(r)

        def _row(r: RunRecord, fused_from: list[str] | None = None) -> dict:
            aliases = []
            if r.target_url:
                try:
                    aliases = target_aliases(r.target_url)
                except Exception:
                    aliases = [r.target_url]
            p = r.params if isinstance(r.params, dict) else {}
            model = None
            if r.kind == "chat":
                model = _report_model_identity(self._read_text_artifact(r.run_id, "report.md"), p)
            if not model:
                model = str(p.get("model") or "") or None
            row = {
                "run_id": r.run_id,
                "kind": r.kind,
                "model": model,
                "target_url": r.target_url,
                "target_aliases": aliases,
                "status": r.status,
                "started_utc": r.started_utc,
                "scheduled_for": r.scheduled_for,
                "finished_utc": r.finished_utc,
                "artifacts": self.artifacts(r.run_id),
                "n": len(self.artifacts(r.run_id)),
            }
            if fused_from:
                row["fused_from"] = fused_from
                row["fused_count"] = len(fused_from) + 1
            return row

        out: list[dict] = []
        for r in singles:
            out.append(_row(r))
        for key, group in groups.items():
            if len(group) == 1:
                out.append(_row(group[0]))
                continue

            # representative = the run with the most completed test rows
            # (report.md table rows); tie-break newest started_utc
            def _completed(rec: RunRecord) -> int:
                text = self._read_text_artifact(rec.run_id, "report.md")
                if not text:
                    return 0
                from model_benchmarker import atomize as _atom

                return len(_atom.atomize_chat_report(text, f"runs/{rec.run_id}/report.md", {}))

            ranked = sorted(group, key=lambda r: (_completed(r), r.started_utc), reverse=True)
            best = ranked[0]
            absorbed = [r.run_id for r in ranked[1:]]
            row = _row(best, absorbed)
            row["status"] = "timeout" if any(r.status == "timeout" for r in group) else best.status
            out.append(row)
        return out

    def atoms_data(self, run_id: str) -> dict:
        """Atomic test records for ONE run (the /api/results/atoms surface).

        Same shape contract as compare_data: read-only, public-safe (params
        are the write-time-redacted ones), path safety identical to
        artifact_path. Chat runs decompose through report.md; endpoint runs
        through run.json. An interrupted run with neither artifact returns
        atoms=[] + an "error" reason."""
        rec = self._require(run_id)
        run_dir = (self.runs_dir / rec.run_id).resolve()
        if run_dir.parent != self.runs_dir.resolve():
            raise BenchError("invalid run id")
        from model_benchmarker import atomize as _atom

        meta = {
            "run_id": rec.run_id,
            "status": rec.status,
            "started_utc": rec.started_utc,
            "target_url": rec.target_url,
            "params": rec.params if isinstance(rec.params, dict) else {},
        }
        out: dict[str, Any] = {
            "run_id": rec.run_id,
            "kind": rec.kind,
            "target_url": rec.target_url,
            "status": rec.status,
            "started_utc": rec.started_utc,
            "atoms": [],
            "error": None,
        }
        if rec.kind == "chat":
            text = self._read_text_artifact(run_id, "report.md")
            if text is None:
                out["error"] = "no machine-readable summary"
                return out
            out["atoms"] = _atom.atomize_chat_report(text, f"runs/{run_id}/report.md", meta)
            return out
        if rec.kind == "endpoint":
            parsed = self._read_json_artifact(run_id, "run.json")
            if parsed is None:
                out["error"] = "no machine-readable summary"
                return out
            out["atoms"] = _atom.atomize_endpoint_run(parsed, f"runs/{run_id}/run.json", meta)
            return out
        out["error"] = f"unknown kind {rec.kind!r}"
        return out

    def compare_data(self, run_id: str) -> dict:
        """Normalized summary for the results page's compare view.

        Read-only and public-safe like the rest of the /results surface:
        kind + status + timestamps from run_meta.json, a short params_label
        and a flattened config subset (re-masked defensively -- params were
        already redacted at write time), plus machine-readable rows parsed
        from run.json (endpoint) or report.md (chat). An interrupted run with
        neither artifact returns rows=[] + an "error" reason instead.

        Path safety stays with the RunManager: the run id is resolved inside
        self.runs_dir exactly like artifact_path (no traversal). A missing
        run_meta means the id is unknown -> KeyError, like get().
        """
        rec = self._require(run_id)
        run_dir = (self.runs_dir / rec.run_id).resolve()
        if run_dir.parent != self.runs_dir.resolve():
            raise BenchError("invalid run id")

        # params from the on-disk record (survives restarts), re-redacted for
        # defense in depth: the params_label and config subset must never
        # carry header values or key material even if a meta file predates
        # the write-time redaction
        params = rec.params if isinstance(rec.params, dict) else {}
        redacted = _redact(params)
        config = _flatten_config_subset(redacted)
        if rec.kind == "endpoint":
            label = _endpoint_params_label(redacted)
        else:
            label = _chat_params_label(redacted)

        # model identity for the compare cards/series: the artifact's own
        # "- Model: ... name='...'" header bullet (same source the atomizer
        # uses); falls back to params.model, else None (the UI renders the
        # run id — it never invents a name)
        model = None
        if rec.kind == "chat":
            model = _report_model_identity(self._read_text_artifact(run_id, "report.md"), redacted)
        if not model:
            model = str(redacted.get("model") or "") or None

        out: dict[str, Any] = {
            "run_id": rec.run_id,
            "kind": rec.kind,
            "target_url": rec.target_url,
            "status": rec.status,
            "started_utc": rec.started_utc,
            "scheduled_for": rec.scheduled_for,
            "params_label": label,
            "model": model,
            "config": config,
            "rows": [],
            "knee": None,
            "error": None,
        }

        if rec.kind == "endpoint":
            parsed = self._read_json_artifact(run_id, "run.json")
            if parsed is None:
                out["error"] = "no machine-readable summary"
                return out
            from . import compare as _cmp

            out["rows"] = _cmp.normalize_endpoint_rows(parsed)
            summary = parsed.get("summary") if isinstance(parsed, dict) else None
            knee = summary.get("knee") if isinstance(summary, dict) else None
            out["knee"] = knee if isinstance(knee, dict) else None
            return out

        if rec.kind == "chat":
            text = self._read_text_artifact(run_id, "report.md")
            if text is None:
                out["error"] = "no machine-readable summary"
                return out
            from . import compare as _cmp

            # A fused listing entry must be ADDITIVE. The roster-split
            # halves of one experiment live in DIFFERENT runs (the listing
            # fuses them on purpose, because a roster is sweep progress
            # rather than identity), so reading only this run's report.md
            # drops the levels only a sibling measured — which is exactly
            # how a cold ctx=0 half silently vanishes from the compare
            # view while the padded ctx=32768 half plots fine.
            group = self._fused_group(rec) or [rec]
            sources = [
                (
                    f"runs/{r.run_id}/report.md",
                    text if r.run_id == run_id else self._read_text_artifact(r.run_id, "report.md"),
                )
                for r in group
            ]
            out["rows"] = _cmp.normalize_chat_rows_multi(sources)
            absorbed = [r.run_id for r in group if r.run_id != run_id]
            if absorbed:
                out["fused_from"] = absorbed
            return out

        out["error"] = f"unknown kind {rec.kind!r}"
        return out

    # -- compare view: artifact readers (validated like artifact_path) --------

    def _read_json_artifact(self, run_id: str, name: str) -> Any:
        try:
            path = self.artifact_path(run_id, name)
        except BenchError:
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _read_text_artifact(self, run_id: str, name: str) -> str | None:
        try:
            path = self.artifact_path(run_id, name)
        except BenchError:
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return None


def manager_from_env(work_dir: str | None = None) -> RunManager:
    wd = Path(work_dir or os.environ.get("BENCH_WORK_DIR") or "/data")
    # Cache HF config.json fetches (the memory page's catalog entries) on the
    # work dir (the PVC): writable where ~/.cache may not be, and persistent.
    if not os.environ.get("HF_HOME"):
        try:
            hf = wd / ".hf-cache"
            hf.mkdir(parents=True, exist_ok=True)
            os.environ["HF_HOME"] = str(hf)
        except OSError:
            pass  # unwritable work dir: huggingface_hub falls back to defaults
    return RunManager(wd)
