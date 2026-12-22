"""FastAPI service that serves the Model Manager UI and Job API."""

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath

import psycopg2
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from kubernetes.client.rest import ApiException
from pydantic import BaseModel, field_validator, model_validator

from . import oidc_identity
from .catalog import (
    GPU_COUNT_DEFAULTS,
    TIER_INFO,
    TIER_LABELS,
    TIERS,
    Catalog,
    entry_gpu_count,
    entry_pinned,
    entry_quant,
    entry_unvalidated,
)
from .db import COLUMNS, AioliDB
from .endpoint_tokens import (
    EndpointTokenConfig,
    EndpointTokenError,
    EndpointTokenService,
    resource_name,
)
from .gc import (
    VERDICT_BLOCK,
    VERDICT_DELETABLE,
    VERDICT_SOFT_BLOCK,
    build_gc_plan,
    drop_delete_jobs,
    evaluate_manual_targets,
    parse_aioli_rows,
)
from .k8s import K8sClient
from .mlis_api import (
    MlisClient,
    MlisConfig,
    MlisError,
    MlisNotConfigured,
    MlisUnauthorized,
    MlisWritesDisabled,
    build_create_payload,
    build_update_payload,
    model_name,
    normalize_deployment,
    normalize_model,
    probe_endpoint,
    resolve_models,
)
from .preflight import (
    PreflightConfig,
    PreflightError,
    PreflightService,
    parse_k8s_quantity,
)
from .queue import JobQueue
from .storage import DownloadedModelsCache
from .versioning import config_fingerprint, normalize_project

log = logging.getLogger(__name__)

# ---- OIDC audience isolation ------------------------------------------------
# The vendored resolver (oidc_identity.py is a SHA-pinned pcai_utils copy; see
# tests/test_oidc_vendored.py) falls back to DEFAULT_AUDIENCE "ua" — the shared
# platform SSO client id — when OIDC_AUDIENCE is unset, so a token minted for
# ANY ua-fronted application passes its audience check. The vendored file must
# not be edited here, so this repo-owned gate is the enforcement point: with the
# IdP enabled but no audience named, every verified-token path REFUSES the token
# (fail closed) and the misconfiguration is logged loudly.
# Read once at import like every other setting: a values change is a pod restart.
OIDC_AUDIENCE = (os.environ.get(oidc_identity.AUDIENCE_ENV) or "").strip()
OIDC_AUDIENCE_MISSING = oidc_identity.oidc_enabled() and not OIDC_AUDIENCE
if OIDC_AUDIENCE_MISSING:
    log.error(
        "OIDC is enabled but %s is unset: every admin/API-token request will be refused (fail-closed). "
        'The vendored verifier would otherwise accept the shared platform client id "ua". '
        "Set oidc.audience (env %s) to this deployment's own client id.",
        oidc_identity.AUDIENCE_ENV,
        oidc_identity.AUDIENCE_ENV,
    )

APP_NAMESPACE = os.environ.get("POD_NAMESPACE", "default")
# Namespace pre-filled in the submit form and used for the PVC-owning Jobs. No
# tenant is baked in: an unset/blank value falls back to the pod's own namespace
# and the chart supplies the real project namespace (live site values keep their
# explicit project). A hardcoded project-user-* fallback would silently create
# Jobs in someone else's namespace on a deployment that forgot the value.
DEFAULT_NAMESPACE = os.environ.get("DEFAULT_NAMESPACE", "").strip() or APP_NAMESPACE
JOB_TEMPLATE_CM = os.environ["JOB_TEMPLATE_CONFIGMAP"]
JOB_TEMPLATE_CM_NS = os.environ.get("JOB_TEMPLATE_CONFIGMAP_NAMESPACE", APP_NAMESPACE)
MAX_CONCURRENCY = int(os.environ.get("MAX_CONCURRENCY", "4"))
PVC_NAME = os.environ.get("PVC_NAME", "models-pvc")
CONTAINER_PATH = os.environ.get("CONTAINER_PATH", "/mnt/models")
PVC_SUBPATH = os.environ.get("PVC_SUBPATH", "large-models")
STORAGE_BACKEND = os.environ.get("STORAGE_BACKEND", "both")  # pvc | s3 | both
STORAGE_DEFAULT = os.environ.get("STORAGE_DEFAULT", "pvc")  # pvc | s3
S3_BUCKET = os.environ.get("S3_BUCKET", "")
S3_PREFIX = os.environ.get("S3_PREFIX", "")
# Prefill for the form's S3-destination input (rendered hidden unless s3 is
# the default backend — and hidden inputs are still submitted with the form).
# Must be "" when no bucket is configured: a literal "s3:///" prefill would
# ride along on every PVC-backend submit and be rejected by the s3_path
# validator, which demands a bucket after the scheme.
S3_DEFAULT_PATH = (f"s3://{S3_BUCKET}/" + (f"{S3_PREFIX}/" if S3_PREFIX else "")) if S3_BUCKET else ""
# ---- NVIDIA NIM profile mirroring ------------------------------------------
# The chart wires these only when nim.enabled and the storage backend includes
# s3. NIM_AVAILABLE is the single gate the API and the page context both use.
NIM_ENABLED = os.environ.get("NIM_ENABLED", "false").strip().lower() == "true"
NIM_BUCKET = os.environ.get("NIM_BUCKET", "").strip()
NIM_REGION = os.environ.get("NIM_REGION", "us-east-1").strip()
NIM_AVAILABLE = NIM_ENABLED and bool(NIM_BUCKET) and STORAGE_BACKEND != "pvc"
# Debug pod ("Launch debug pod" in the UI). Requires chart >= 1.2.0, which
# renders the debug-pod.yaml template into the job-template ConfigMap.
# Off by default: a debug pod is a shell with the models PVC mounted, and the
# chart passes debugPod.enabled explicitly — a deployment that forgot the flag
# must not hand that out.
DEBUG_POD_ENABLED = os.environ.get("DEBUG_POD_ENABLED", "false").strip().lower() == "true"
DEBUG_POD_IMAGE = os.environ.get("DEBUG_POD_IMAGE", "")

# Downloaded-models listing configuration
DOWNLOAD_LIST_ENABLED = os.environ.get("DOWNLOAD_LIST_ENABLED", "true").strip().lower() == "true"
S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL", "")
S3_ACCESS_KEY_ID = os.environ.get("S3_ACCESS_KEY_ID", "")
S3_SECRET_ACCESS_KEY = os.environ.get("S3_SECRET_ACCESS_KEY", "")
PVC_SCAN_IMAGE = os.environ.get("PVC_SCAN_IMAGE", DEBUG_POD_IMAGE)
PVC_SCAN_ENABLED = os.environ.get("PVC_SCAN_ENABLED", "false").strip().lower() == "true"
PVC_REFRESH_INTERVAL = int(os.environ.get("PVC_REFRESH_INTERVAL", "60"))

# ---- Catalog fetch endpoint validation (AEGIS-SAST-012 SSRF, AEGIS-LLM-001) --
# The "Refresh from GitHub" URL is deployment configuration, not request input,
# but it is the target of a server-side request: require https, refuse embedded
# credentials and non-443 ports, and refuse loopback / private / link-local /
# metadata hosts unless the operator allowlisted that exact host. The same
# check runs again immediately before the one outbound call, so a later change
# to the constant cannot bypass it.
_METADATA_HOSTNAMES = frozenset(
    {"metadata", "metadata.google.internal", "instance-data", "instance-data.ec2.internal", "metadata.azure.com"}
)


def _validated_catalog_endpoint(raw: str) -> tuple[str, str]:
    """(endpoint, "") when the configured catalog URL is safe, else ("", reason).

    Empty config is not an error: it just leaves the feature disabled. The
    returned reason is operator-facing (it lands in the log and in the refresh
    endpoint's 503), and it never echoes credentials because none are allowed.
    """
    text = (raw or "").strip()
    if not text:
        return "", ""
    if any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        return "", "URL must not contain whitespace or control characters"
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError as e:
        return "", f"URL cannot be parsed ({e})"
    if parts.scheme.lower() != "https":
        return "", "URL must use https"
    if parts.username or parts.password:
        return "", "URL must not embed credentials (userinfo)"
    if port not in (None, 443):
        return "", "URL must use the default https port"
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        return "", "URL has no host"
    if host in CATALOG_GITHUB_ALLOWED_HOSTS:
        return text, ""
    if host == "localhost" or host.endswith(".localhost") or host in _METADATA_HOSTNAMES:
        return "", f"host {host!r} is loopback/metadata; add it to CATALOG_GITHUB_ALLOWED_HOSTS to override"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Legacy IPv4 spellings ("127.1", "0x7f.0.0.1", "2130706433") are parsed
        # by inet_aton without DNS; resolve them to the same range check instead
        # of letting them masquerade as hostnames. Anything that is not a
        # numeric address and not a valid hostname (an IPv6 literal with a zone
        # id, say) is refused rather than handed to the resolver.
        try:
            packed = socket.inet_aton(host)
        except OSError:
            if ":" in host:
                return "", f"host {host!r} is not a usable address"
            # A DNS name: the egress proxy resolves it at fetch time.
            return text, ""
        address = ipaddress.ip_address(socket.inet_ntoa(packed))
    if not address.is_global:
        return "", f"host {host!r} is not a public address; add it to CATALOG_GITHUB_ALLOWED_HOSTS to override"
    return text, ""


CATALOG_PATH = os.environ.get("CATALOG_PATH", "/mnt/catalog/catalog.json")
# Project recorded on a pushed packaged model that names none (chart:
# catalog.defaultProject).  Empty = leave it blank, the historical behaviour.
# The target is MLIS's "project" filter: rows with an empty project only show
# under "All projects".  The value is a project NAME: a PCAI project-* namespace
# is accepted and its project- prefix is stripped before the push (see
# versioning.strip_project_prefix).
CATALOG_DEFAULT_PROJECT = os.environ.get("CATALOG_DEFAULT_PROJECT", "").strip()
# "Refresh from GitHub" button: raw URL of the catalog JSON on GitHub
# (e.g. https://raw.githubusercontent.com/<org>/<repo>/<branch>/seed_catalog.json).
# Read through the validator above; an invalid value disables the feature
# (fail-safe: no fetch) instead of starting the pod with an unsafe target.
_raw_catalog_github_url = os.environ.get("CATALOG_GITHUB_URL", "").strip()
# Comma-separated escape hatch for a loopback/private catalog mirror (e.g. an
# in-cluster artifact server). Public hosts never need an entry.
CATALOG_GITHUB_ALLOWED_HOSTS = [
    h.strip().lower() for h in os.environ.get("CATALOG_GITHUB_ALLOWED_HOSTS", "").split(",") if h.strip()
]
# TLS verification for that fetch. Env-var driven: the chart wires
# CATALOG_GITHUB_VERIFY_TLS from catalog.githubVerifyTls, which defaults to
# verify-on; behind a corporate MITM proxy with an untrusted cert a site sets it
# false explicitly. That escape hatch is kept (the live site needs it) but it is
# never silent: the context builder warns on every unverified fetch.
CATALOG_GITHUB_VERIFY_TLS = os.environ.get("CATALOG_GITHUB_VERIFY_TLS", "true").strip().lower() == "true"
# Preferred MITM fix: path to a PEM CA bundle the fetch should trust (chart:
# catalog.githubCaBundle -> CATALOG_GITHUB_CA_BUNDLE). Verification stays ON
# against the proxy's private CA instead of being disabled. Empty = system store.
CATALOG_GITHUB_CA_BUNDLE = os.environ.get("CATALOG_GITHUB_CA_BUNDLE", "").strip()
CATALOG_GITHUB_URL, CATALOG_GITHUB_URL_ERROR = _validated_catalog_endpoint(_raw_catalog_github_url)
if CATALOG_GITHUB_URL_ERROR:
    log.error(
        "CATALOG_GITHUB_URL %r is invalid (%s) — Refresh from GitHub is disabled until it is fixed",
        _raw_catalog_github_url,
        CATALOG_GITHUB_URL_ERROR,
    )
elif CATALOG_GITHUB_VERIFY_TLS is False:
    log.warning(
        "CATALOG_GITHUB_VERIFY_TLS=false: the catalog GitHub fetch runs WITHOUT certificate verification "
        "(MITM exposure). Prefer CATALOG_GITHUB_CA_BUNDLE / catalog.githubCaBundle."
    )


def _resolve_mlis_url(raw: str) -> str:
    """The MLIS home-page URL, or "" when unset or still an unresolved placeholder.

    The chart default is https://mlis.${DOMAIN_NAME}; PCAI substitutes the
    domain before rendering.  A render outside PCAI leaves the literal
    placeholder, which is not a link -- hide it rather than shipping a dead one.
    """
    url = (raw or "").strip()
    return "" if "${" in url else url


# MLIS home page linked from the catalog (chart: catalog.mlisUrl).  Empty = no
# link: the catalog page hides the button rather than pointing nowhere.
MLIS_URL = _resolve_mlis_url(os.environ.get("MLIS_URL", ""))
# MLIS deployment control (chart: mlis.*).  Read once at import time like every
# other setting here: a values change is a pod restart, and a per-request read
# would let a half-applied rollout disagree with itself.
MLIS = MlisConfig.from_env()

# Per-endpoint API tokens (the PCAI "Generate API Token" flow).  Off by
# default: it hands this app cluster-scoped authority to mint credentials and
# to write authorization policy, which is a bigger step than anything else
# here, so a site opts in deliberately (endpointTokens.enabled).
ENDPOINT_TOKENS = EndpointTokenConfig.from_env()
ENDPOINT_TOKEN_ADMINS = [a.strip() for a in os.environ.get("ENDPOINT_TOKENS_ADMINS", "").split(",") if a.strip()]
ENDPOINT_TOKEN_ADMIN_GROUPS = [
    g.strip() for g in os.environ.get("ENDPOINT_TOKENS_ADMIN_GROUPS", "").split(",") if g.strip()
]
# Namespace dropdown search on the front page: only namespaces with this
# prefix are offered (empty prefix offers every namespace).
NAMESPACE_PREFIX = os.environ.get("NAMESPACE_PREFIX", "project-user-")
AIOLI_DB_HOST = os.environ.get("AIOLI_DB_HOST", "aioli-db-service-hpe-mlis.mlis.svc.cluster.local")
AIOLI_DB_PORT = int(os.environ.get("AIOLI_DB_PORT", "5432"))
AIOLI_DB_NAME = os.environ.get("AIOLI_DB_NAME", "aioli")
AIOLI_DB_USER = os.environ.get("AIOLI_DB_USER", "postgres")
AIOLI_DB_SECRET_NAME = os.environ.get("AIOLI_DB_SECRET_NAME", "aioli-db-password")
AIOLI_DB_SECRET_NS = os.environ.get("AIOLI_DB_SECRET_NS", "mlis")
AIOLI_DB_SECRET_KEY = os.environ.get("AIOLI_DB_SECRET_KEY", "password")

# ---- MD-B preflight + per-namespace quota --------------------------------
# PREFLIGHT_MODE: refuse (default) | warn | off. warn reports the same
# decisions in the response but never refuses; off skips the check entirely.
PREFLIGHT_ENABLED = os.environ.get("PREFLIGHT_ENABLED", "true").strip().lower() == "true"
PREFLIGHT_MODE = os.environ.get("PREFLIGHT_MODE", "refuse")
# Bytes map: "ns1:536870912000,ns2:1099511627776" + a default. Values accept
# plain integers or k8s quantities ("500Gi") for readability.
QUOTA_DEFAULT = os.environ.get("QUOTA_DEFAULT", "")
QUOTA_NAMESPACES = os.environ.get("QUOTA_NAMESPACES", "")
QUOTA_MODE = os.environ.get("QUOTA_MODE", "refuse")  # refuse | warn | off
# Safety margin subtracted from free space before the fit check (headroom for
# growth of in-flight writes the du pass cannot see yet).
PREFLIGHT_SAFETY_MARGIN = int(os.environ.get("PREFLIGHT_SAFETY_MARGIN", "0"))
# TTL for the cached storage census / size estimates (seconds).
PREFLIGHT_USAGE_TTL = int(os.environ.get("PREFLIGHT_USAGE_TTL", "120"))
PREFLIGHT_SIZE_TTL = int(os.environ.get("PREFLIGHT_SIZE_TTL", "300"))

# ---- MD-C TTL/GC -----------------------------------------------------------
# The GC deletion itself runs in the CronJob's pod (it needs the PVC); the
# app exposes the dry-run report (gc.dryRun defaults true — the report lands
# in the UI BEFORE any deletion is ever enabled) and the settings the job
# reads from its own env. GC_REPORT_TTL mirrors the single-flight cache
# pattern of the downloaded-models listing.
GC_ENABLED = os.environ.get("GC_ENABLED", "false").strip().lower() == "true"
GC_TTL_DAYS = float(os.environ.get("GC_TTL_DAYS", "30"))
GC_DRY_RUN = os.environ.get("GC_DRY_RUN", "true").strip().lower() == "true"
GC_PROTECTED = [p for p in os.environ.get("GC_PROTECTED", "").split(",") if p.strip()]
GC_MIN_KEEP = int(os.environ.get("GC_MIN_KEEP", "0"))
GC_REPORT_TTL = int(os.environ.get("GC_REPORT_TTL", "120"))

# ---- Manual deletion (admin-initiated) --------------------------------------
# A different feature from GC: GC is scheduled, TTL-driven and unattended; this
# is an admin selecting exact directories now. It shares gc.py's protection
# signals and nothing else. Disabled by default; the route handlers are always
# registered (decorators run at import) but every one of them refuses with 404
# (page) or 400 (API) when the feature is off, so there is nothing to
# authenticate and nothing to reach.
MANUAL_DELETE_ENABLED = os.environ.get("MANUAL_DELETE_ENABLED", "false").strip().lower() == "true"
MANUAL_DELETE_MAX_TARGETS = int(os.environ.get("MANUAL_DELETE_MAX_TARGETS", "20"))
MANUAL_DELETE_JOB_TTL = int(os.environ.get("MANUAL_DELETE_JOB_TTL", "86400"))
# Hard cap on one delete Job. Generous on purpose: removing tens of GiB over
# network storage takes minutes, and killing the process mid-rmtree is worse
# than waiting. It exists to catch a pod that never schedules.
MANUAL_DELETE_JOB_DEADLINE = int(os.environ.get("MANUAL_DELETE_JOB_DEADLINE", "3600"))
# No fallback to the scanner image on purpose: the Job runs
# "python3 -m app.delete_targets" and imports the kubernetes + psycopg2
# clients, none of which the scanner image carries (see §9.1 of the design
# note). The chart sets this to the app image; an empty value is a
# misconfiguration the commit endpoint refuses rather than guesses at.
MANUAL_DELETE_IMAGE = os.environ.get("MANUAL_DELETE_IMAGE", "")
# How a delete request proves WHO is deleting: secret | sso | oidc.
# The default is the verified-token mode. It used to be "sso", which — with no
# IdP configured — took the caller's identity from a proxy-injected header that
# anything able to reach the Service can forge. The header fallback is now an
# explicit opt-in: MANUAL_DELETE_AUTH_MODE=sso (the chart always wires the mode
# explicitly when the feature is on) or MANUAL_DELETE_ALLOW_HEADER_AUTH=true.
# The mode is read per request (a monkeypatched/settings-updated mode must take
# effect immediately); the extra opt-in flag is deployment configuration.
MANUAL_DELETE_AUTH_MODE = (os.environ.get("MANUAL_DELETE_AUTH_MODE", "").strip().lower()) or "oidc"
MANUAL_DELETE_ALLOW_HEADER_AUTH = os.environ.get("MANUAL_DELETE_ALLOW_HEADER_AUTH", "").strip().lower() == "true"
# Group-based admin authorization has TWO sources and they are NOT equivalent
# (design note §6.5): the "groups" claim of the VERIFIED bearer token, and the
# oauth2-proxy header — which anything in-cluster that can reach the Service can
# forge. The verified claim always wins; the header is added only when header
# trust is itself opted into (mode=sso, e.g. the PCAI g2 posture) or explicitly
# allowed by this flag. Default false: an "oidc" deployment never authorizes an
# admin from a bare header, so a holder of a valid non-admin token cannot stamp
# their own group.
MANUAL_DELETE_ALLOW_HEADER_GROUPS = os.environ.get("MANUAL_DELETE_ALLOW_HEADER_GROUPS", "").strip().lower() == "true"
# Claim the verified groups are read from. Keycloak puts them in "groups";
# oauth2-proxy forwards that same claim as X-Auth-Request-Groups.
MANUAL_DELETE_GROUPS_CLAIM = os.environ.get("MANUAL_DELETE_GROUPS_CLAIM", "groups").strip() or "groups"
MANUAL_DELETE_ADMIN_GROUPS = [g for g in os.environ.get("MANUAL_DELETE_ADMIN_GROUPS", "").split(",") if g.strip()]
MANUAL_DELETE_ADMINS = [a for a in os.environ.get("MANUAL_DELETE_ADMINS", "").split(",") if a.strip()]
MANUAL_DELETE_SECRET_NAME = os.environ.get("MANUAL_DELETE_SECRET_NAME", "model-delete-key")
MANUAL_DELETE_SECRET_NAMESPACE = os.environ.get("MANUAL_DELETE_SECRET_NAMESPACE", APP_NAMESPACE)
MANUAL_DELETE_SECRET_KEY = os.environ.get("MANUAL_DELETE_SECRET_KEY", "token")
# Header names the PCAI oauth2-proxy injects (verified against the live
# oauth2-proxy alpha config). X-Forwarded-User is NOT among them.
SSO_USER_HEADERS = ("X-Auth-Request-Preferred-Username", "kubeflow-userid")
SSO_GROUP_HEADERS = ("X-Auth-Request-Groups", "kubeflow-groups")
# How long a preview's pinned target set stays valid. Must exceed the scanner
# Job timeout (300s) because the clock starts when the preview finishes, not
# when it starts.
MANUAL_DELETE_VERDICT_TTL = int(os.environ.get("MANUAL_DELETE_VERDICT_TTL", "900"))
# Cap on concurrent pinned previews; each one can hold a resolved target list.
_MANUAL_DELETE_MAX_PREVIEWS = 32

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# Content-hash every static asset once at startup so cache-busting query strings
# change whenever a file changes. The old templates hardcoded "?v=0.7.2", which
# never changed across releases, so browsers kept running stale JS (e.g. the one
# that predates the custom download-location field) after an upgrade — silently
# dropping cache_root from submissions. A per-file hash guarantees the browser
# refetches the asset on the next deploy.
ASSET_NAMES = (
    "app.js",
    "style.css",
    "catalog.js",
    "admin_delete.js",
    "deployments.js",
    "packaged_models.js",
    "favicon.jpg",
)


def _static_hashes() -> dict[str, str]:
    hashes = {}
    for name in ASSET_NAMES:
        path = BASE_DIR / "static" / name
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()[:10] if path.is_file() else "0"
    return hashes


STATIC_HASHES = _static_hashes()

k8s_client = K8sClient(
    template_cm=JOB_TEMPLATE_CM,
    template_cm_ns=JOB_TEMPLATE_CM_NS,
    default_debug_image=DEBUG_POD_IMAGE,
)
endpoint_tokens = EndpointTokenService(k8s_client, ENDPOINT_TOKENS)
queue = JobQueue(
    max_concurrency=MAX_CONCURRENCY,
    k8s=k8s_client,
    pvc_name=PVC_NAME,
    container_path=CONTAINER_PATH,
    pvc_subpath=PVC_SUBPATH,
    s3_bucket=S3_BUCKET,
    s3_prefix=S3_PREFIX,
    nim_bucket=NIM_BUCKET,
)
catalog = Catalog(CATALOG_PATH)
aioli_db = AioliDB(
    k8s=k8s_client,
    host=AIOLI_DB_HOST,
    port=AIOLI_DB_PORT,
    dbname=AIOLI_DB_NAME,
    user=AIOLI_DB_USER,
    secret_name=AIOLI_DB_SECRET_NAME,  # secret-scan:allow (k8s Secret NAME constant, not a credential)
    secret_ns=AIOLI_DB_SECRET_NS,
    secret_key=AIOLI_DB_SECRET_KEY,
    default_project=CATALOG_DEFAULT_PROJECT,
)
downloaded_cache = DownloadedModelsCache(pvc_refresh_interval=PVC_REFRESH_INTERVAL)


def _parse_quota_map(spec: str) -> dict[str, int]:
    """``ns:500Gi,ns2:1099511627776`` -> {ns: bytes}.

    Values may be integers or k8s quantities; bad entries are logged and
    skipped (a typo must not zero a namespace's quota into unlimited-by-
    accident — skipping falls back to quota.default, which is the stricter
    default posture).
    """
    from .preflight import parse_k8s_quantity

    quotas: dict[str, int] = {}
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        ns, sep, value = part.partition(":")
        ns = ns.strip()
        value = value.strip()
        if not sep or not ns or not value:
            log.warning("ignoring malformed quota entry %r (want namespace:bytes)", part)
            continue
        parsed = int(value) if value.isdigit() else parse_k8s_quantity(value)
        if parsed is None:
            log.warning("ignoring quota entry with unparseable size %r", part)
            continue
        quotas[ns] = parsed
    return quotas


preflight_service = PreflightService(
    PreflightConfig(
        enabled=PREFLIGHT_ENABLED,
        mode=PREFLIGHT_MODE,
        quota_default_bytes=parse_k8s_quantity(QUOTA_DEFAULT) if QUOTA_DEFAULT else None,
        quota_namespaces=_parse_quota_map(QUOTA_NAMESPACES),
        quota_mode=QUOTA_MODE,
        safety_margin_bytes=PREFLIGHT_SAFETY_MARGIN,
    ),
    k8s=k8s_client,
    usage_ttl=PREFLIGHT_USAGE_TTL,
    size_ttl=PREFLIGHT_SIZE_TTL,
    scan_image=PVC_SCAN_IMAGE,
)

# ---- MD-C GC dry-run report cache (single-flight, DownloadedModelsCache
# pattern): concurrent requests share one build; ?force=1 rebuilds debounced.
gc_report_cache: dict = {"report": None, "built_at": 0.0}
_gc_lock: asyncio.Lock | None = None


async def _gc_lock_or_create() -> asyncio.Lock:
    global _gc_lock
    if _gc_lock is None:
        _gc_lock = asyncio.Lock()
    return _gc_lock


@asynccontextmanager
async def lifespan(app: FastAPI):
    await k8s_client.start()
    await queue.start()
    await queue.reconcile()
    yield


app = FastAPI(title="Model Manager", lifespan=lifespan)

# ---- Submission path policy (AEGIS-LLM-005) --------------------------------
# The download Job mounts the shared models PVC at /mnt and writes to
# /mnt/<PVC_SUBPATH>/<model_name> unless the caller supplied a custom
# cache_root (an absolute path INSIDE that mount). The app pod never mounts the
# volume, so containment is checked lexically against the Job's container
# paths: any '.'/'..' segment is rejected and the joined path must stay under
# its root. (A filesystem resolve() would inspect the app pod's own root, not
# the Job's mount, so it would be both wrong and symlink-attackable.)
PVC_MOUNT_ROOT = PurePosixPath("/mnt")
MODELS_ROOT = PVC_MOUNT_ROOT / PVC_SUBPATH


def _contained(path: PurePosixPath, root: PurePosixPath) -> bool:
    """True when *path* stays under *root* with no '.'/'..' segment."""
    if any(part in (".", "..") for part in path.parts):
        return False
    return path.is_relative_to(root)


class SubmitRequest(BaseModel):
    namespace: str
    source: str = "hf"  # hf | nim
    model_name: str = ""  # required for hf
    hf_token: str = ""  # required for hf
    storage: str = "pvc"
    s3_path: str = ""
    chat_template_path: str = ""
    chat_template_contents: str = ""
    cache_root: str = ""
    nim_image: str = ""  # NIM 2.x image ref, e.g. nvcr.io/nim/meta/...:tag
    nim_profiles: str = ""  # space/comma separated profile ids; empty = default
    ngc_api_key: str = ""  # per-submission NGC key

    @field_validator("namespace")
    @classmethod
    def _valid_namespace(cls, v: str) -> str:
        if not re.match(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", v):
            raise ValueError("invalid namespace")
        return v

    @field_validator("source")
    @classmethod
    def _valid_source(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("hf", "nim"):
            raise ValueError("source must be 'hf' or 'nim'")
        return v

    @field_validator("model_name")
    @classmethod
    def _valid_model(cls, v: str) -> str:
        # Empty is legal for a NIM submission; the model validator requires it
        # for hf and fills it from nim_image for nim.
        if not v:
            return v
        if not re.match(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$", v):
            raise ValueError("model_name must be 'org/Repo-Name'")
        # The alphabet alone would accept '.' and '..' as segments ("../x"
        # matches the regex), and the Job joins the name onto its cache root —
        # so reject dot segments and re-check containment under the models root.
        # The raw split() matters: PurePosixPath silently drops "." segments.
        if any(seg in (".", "..") for seg in v.split("/")):
            raise ValueError("model_name must not contain '.' or '..' path segments")
        if not _contained(MODELS_ROOT / v, MODELS_ROOT):
            raise ValueError("model_name escapes the models directory")
        return v

    @field_validator("nim_image")
    @classmethod
    def _valid_nim_image(cls, v: str) -> str:
        v = v.strip()
        if not v:
            return v
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._\-/:@]*$", v):
            raise ValueError("nim_image must look like [registry/]repo[:tag|@digest]")
        if ":" not in v and "@" not in v:
            raise ValueError("nim_image must pin a tag or digest")
        return v

    @field_validator("nim_profiles")
    @classmethod
    def _valid_nim_profiles(cls, v: str) -> str:
        parts = [p for p in re.split(r"[,\s]+", v.strip()) if p]
        if len(parts) > 50:
            raise ValueError("nim_profiles accepts at most 50 profile ids")
        for p in parts:
            if not re.match(r"^[A-Za-z0-9._\-]+$", p):
                raise ValueError(f"invalid NIM profile id: {p!r}")
        # Dedupe preserving order; the job receives them as one --profiles list.
        return " ".join(dict.fromkeys(parts))

    @field_validator("ngc_api_key")
    @classmethod
    def _valid_ngc_key(cls, v: str) -> str:
        v = v.strip()
        if re.search(r"\s", v):
            raise ValueError("ngc_api_key must not contain whitespace")
        return v

    @field_validator("storage")
    @classmethod
    def _valid_storage(cls, v: str) -> str:
        if v not in ("pvc", "s3"):
            raise ValueError("storage must be 'pvc' or 's3'")
        return v

    @field_validator("s3_path")
    @classmethod
    def _valid_s3_path(cls, v: str) -> str:
        v = v.strip()
        # "s3://" / "s3:///" — scheme but no bucket — is the degenerate prefill
        # older builds rendered when no S3 bucket is configured. It carries no
        # information: treat it as empty (storage='s3' then gets the clearer
        # "s3_path is required" error from the model validator below).
        if v in ("s3://", "s3:///"):
            return ""
        if v and not re.match(r"^s3://[^/\s]+", v):
            raise ValueError("s3_path must start with 's3://<bucket>'")
        return v

    @field_validator("cache_root")
    @classmethod
    def _valid_cache_root(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not v:
            return ""
        if not v.startswith("/") or any(seg in (".", "..") for seg in v.split("/")):
            raise ValueError("cache_root must be an absolute path and must not contain '.' or '..'")
        # The Job mounts the PVC at /mnt, so a cache root outside that mount
        # writes into the container filesystem instead of the shared volume.
        if not _contained(PurePosixPath(v), PVC_MOUNT_ROOT):
            raise ValueError("cache_root must stay under the models volume mount (/mnt)")
        return v

    @model_validator(mode="after")
    def _check_source(self):
        if self.source == "hf":
            if not self.model_name:
                raise ValueError("model_name must be 'org/Repo-Name'")
            if not self.hf_token.strip():
                raise ValueError("hf_token is required")
            return self
        if not NIM_AVAILABLE:
            raise ValueError("NIM downloads are not enabled on this deployment")
        if not self.nim_image:
            raise ValueError("nim_image is required")
        if not self.ngc_api_key:
            raise ValueError("ngc_api_key is required")
        # A NIM mirror is S3-only and has no HF cache/chat-template semantics.
        self.model_name = self.nim_image
        self.hf_token = ""
        self.storage = "s3"
        self.s3_path = ""
        self.cache_root = ""
        self.chat_template_path = ""
        self.chat_template_contents = ""
        return self

    @model_validator(mode="after")
    def _check_s3_path(self):
        if self.source == "nim":
            return self
        if self.storage == "s3" and not self.s3_path:
            raise ValueError("s3_path is required when storage is 's3'")
        return self

    @model_validator(mode="after")
    def _check_chat_template(self):
        if self.source == "nim":
            return self
        if bool(self.chat_template_path) != bool(self.chat_template_contents):
            raise ValueError("chat template path and contents must be provided together")
        return self


class DebugPodRequest(BaseModel):
    namespace: str
    hf_token: str = ""
    image: str = ""  # empty => chart default (debugPod.image)

    @field_validator("namespace")
    @classmethod
    def _valid_namespace(cls, v: str) -> str:
        if not re.match(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", v):
            raise ValueError("invalid namespace")
        return v

    @field_validator("image")
    @classmethod
    def _valid_image(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._\-/:@]*$", v):
            raise ValueError("image must look like [registry/]repo[:tag|@digest]")
        return v


def _storage_allowed(backend: str) -> list[str]:
    if backend == "s3":
        return ["s3"]
    if backend == "pvc":
        return ["pvc"]
    return ["pvc", "s3"]


def _storage_default() -> str:
    default = STORAGE_DEFAULT
    allowed = _storage_allowed(STORAGE_BACKEND)
    return default if default in allowed else allowed[0]


def _download_scan_status() -> str:
    """Status sentence(s) for the "Downloaded models" section, reading exactly:

      * S3 configured    -> "s3 automatic scanning enabled."
      * PVC auto scan on -> "pvc automatic scanning enabled at <N> second cadence."
      * neither          -> "No automatic scanning enabled."

    Both sentences are shown when both sources are enabled.
    """
    parts: list[str] = []
    if S3_BUCKET:
        parts.append("s3 automatic scanning enabled.")
    if PVC_SCAN_ENABLED:
        parts.append(f"pvc automatic scanning enabled at {PVC_REFRESH_INTERVAL} second cadence.")
    return " ".join(parts) if parts else "No automatic scanning enabled."


async def _page_context(request: Request | None = None) -> dict:
    # The namespace field defaults to the caller's own project namespace when
    # SSO tells us who they are and that namespace exists.
    default_namespace = await _resolve_user_namespace(request) if request is not None else DEFAULT_NAMESPACE
    return {
        "max_concurrency": MAX_CONCURRENCY,
        "default_namespace": default_namespace,
        "app_namespace": APP_NAMESPACE,
        "tier_labels": TIER_LABELS,
        "tier_info": TIER_INFO,
        "tiers": TIERS,
        # Per-GPU-class default min/max GPU count, rendered onto the catalog
        # page's filter controls (and onto each class radio, so the browser
        # re-seeds the inputs from the server's numbers instead of its own).
        "gpu_count_defaults": GPU_COUNT_DEFAULTS,
        # MLIS home page linked from the catalog ("" = hide the link).
        "mlis_url": MLIS_URL,
        "storage_backend": STORAGE_BACKEND,
        "storage_default": _storage_default(),
        "storage_options": _storage_allowed(STORAGE_BACKEND),
        "s3_bucket": S3_BUCKET,
        "s3_prefix": S3_PREFIX,
        "s3_default_path": S3_DEFAULT_PATH,
        # NIM profile mirroring (S3-only). Empty when the deployment has no S3
        # backend or nim.enabled is off; the template hides the whole source.
        "nim_enabled": NIM_AVAILABLE,
        "nim_bucket": NIM_BUCKET,
        "nim_region": NIM_REGION,
        "nim_override": f"s3://{NIM_BUCKET}" if NIM_AVAILABLE else "",
        # Job history always populates the table, so the section only depends
        # on the master switch; PVC/S3 scans enrich it when enabled/configured.
        "download_list_enabled": DOWNLOAD_LIST_ENABLED,
        "pvc_scan_enabled": PVC_SCAN_ENABLED,
        "download_scan_status": _download_scan_status(),
        "debug_pods_enabled": DEBUG_POD_ENABLED and k8s_client.debug_pod_available,
        "debug_pod_image": DEBUG_POD_IMAGE,
        "catalog_github_url": CATALOG_GITHUB_URL,
        "gc_enabled": GC_ENABLED,
        "gc_ttl_days": GC_TTL_DAYS,
        "gc_dry_run": GC_DRY_RUN,
        # The third header tab (Manual Deletion) renders only when the feature is
        # on: its route 404s otherwise, so an unconditional tab would be a dead link.
        "manual_delete_enabled": MANUAL_DELETE_ENABLED,
        # The Deployments tab needs an MLIS API to talk to; writes are a separate
        # gate so a read-only site still gets the inventory.  mlis_url above stays
        # the human-facing MLIS link and is unrelated to the API URL.
        "mlis_enabled": MLIS.enabled,
        "mlis_configured": MLIS.configured,
        "mlis_writes_enabled": MLIS.writes_enabled,
        "assets": STATIC_HASHES,
    }


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context=await _page_context(request))


@app.get("/catalog", response_class=HTMLResponse)
async def catalog_page(request: Request):
    return templates.TemplateResponse(request=request, name="catalog.html", context=await _page_context(request))


@app.get("/deployments", response_class=HTMLResponse)
async def deployments_page(request: Request):
    """MLIS deployments: inventory + lifecycle actions.

    Always renders — an unreachable MLIS is a banner on the page, not a 404,
    because "why is my deployment not there" is exactly the question this page
    has to answer.
    """
    return templates.TemplateResponse(request=request, name="deployments.html", context=await _page_context(request))


@app.get("/packaged-models", response_class=HTMLResponse)
async def packaged_models_page(request: Request):
    """The versioned recipes MLIS can deploy — the other half of the pair.

    Deployments are what is running; packaged models are what could run, one row
    per version.  Renders even when MLIS is unreachable, for the same reason the
    deployments page does: the banner is the answer to "why is nothing here".
    """
    return templates.TemplateResponse(
        request=request, name="packaged_models.html", context=await _page_context(request)
    )


@app.post("/api/jobs")
async def submit_job(req: SubmitRequest):
    # MD-B: preflight/quota runs inside queue.submit before Job creation.
    # A refusal raises PreflightError/QuotaExceededError with the exact
    # bytes-needed vs bytes-free / used-vs-quota reason — surfaced as a 4xx
    # detail the UI shows verbatim in the submit error path. Warn decisions
    # ride along in the response so the UI can display them non-fatally.
    try:
        record = await queue.submit(
            req.namespace,
            req.model_name,
            req.hf_token,
            storage=req.storage,
            s3_path=req.s3_path,
            chat_template_path=req.chat_template_path,
            chat_template_contents=req.chat_template_contents,
            cache_root=req.cache_root,
            preflight=preflight_service,
            source=req.source,
            nim_image=req.nim_image,
            nim_profiles=req.nim_profiles,
            ngc_api_key=req.ngc_api_key,
        )
    except PreflightError as e:
        # QuotaExceededError subclasses PreflightError; both carry the exact
        # human-readable refusal (bytes-needed vs bytes-free / used vs quota).
        raise HTTPException(422, e.detail) from e
    return {
        "id": record.id,
        "status": record.status,
        "storage": record.storage,
        "source": record.source,
        "output_url": record.output_url,
    }


@app.get("/api/jobs")
async def list_jobs():
    return [r.to_dict() for r in queue.list_jobs()]


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    r = queue.get(job_id)
    if not r:
        raise HTTPException(status_code=404, detail="job not found")
    return r.to_dict()


@app.get("/api/jobs/{job_id}/logs")
async def get_job_logs(job_id: str):
    r = queue.get(job_id)
    if not r:
        raise HTTPException(status_code=404, detail="job not found")
    logs = await queue.get_logs(job_id)
    return {"logs": logs}


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str):
    err = await queue.remove(job_id)
    if err:
        raise HTTPException(status_code=400, detail=err)
    return {"ok": True}


@app.get("/api/jobs/{job_id}/progress")
async def get_job_progress(job_id: str):
    r = queue.get(job_id)
    if not r:
        raise HTTPException(status_code=404, detail="job not found")
    return await queue.get_progress(job_id)


@app.get("/api/healthz")
async def healthz():
    return {"ok": True, "max_concurrency": MAX_CONCURRENCY}


@app.get("/api/namespaces")
async def list_namespaces():
    """Namespaces for the front-page dropdown search (NAMESPACE_PREFIX-filtered).

    RBAC denial (the pod's service account lacks namespaces/list) surfaces as
    a clean 403 detail — the UI falls back to typing a namespace manually.
    """
    try:
        names = await k8s_client.list_namespaces()
    except ApiException as e:
        raise HTTPException(e.status or 500, _api_error_detail(e)) from e
    return {"namespaces": sorted(n for n in names if n.startswith(NAMESPACE_PREFIX)), "prefix": NAMESPACE_PREFIX}


# ---- Downloaded models listing ----


@app.get("/api/downloaded")
async def list_downloaded(request: Request):
    """Return a deduplicated list of models on storage.

    Job history is always included (in-memory). The S3 listing and the PVC
    scanner Job are cached server-side: automatic polls refresh them only
    after their interval — and the PVC scan only when PVC_SCAN_ENABLED is
    set — while ``?force=1`` (the "Rescan storage" button) refreshes both on
    demand. With the PVC scan disabled this endpoint makes no k8s calls at
    all; with no bucket configured it makes no S3 calls either.
    """
    force = (request.query_params.get("force") or "") in ("1", "true", "yes")
    if not DOWNLOAD_LIST_ENABLED:
        return {"models": [], "scan_status": _download_scan_status()}

    # The scanner Job mounts the PVC at /mnt/ and scans the subpath where
    # downloader Jobs write (matches the __CACHE_ROOT__ default in job.yaml).
    # Automatic PVC scanning is opt-in (PVC_SCAN_ENABLED); an explicit
    # ?force=1 ("Rescan storage") scans on demand regardless — the cache
    # applies its debounce so this stays one scanner Job at a time.
    scan_root = f"/mnt/{PVC_SUBPATH}"
    models = await downloaded_cache.get_models(
        queue.list_jobs(),
        pvc_enabled=PVC_SCAN_ENABLED,
        pvc_namespace=DEFAULT_NAMESPACE,
        pvc_name=PVC_NAME,
        pvc_scan_root=scan_root,
        pvc_image=PVC_SCAN_IMAGE,
        pvc_mount_path="/mnt/",
        k8s=k8s_client,
        s3_bucket=S3_BUCKET,
        s3_prefix=S3_PREFIX,
        s3_endpoint=S3_ENDPOINT_URL,
        s3_access_key=S3_ACCESS_KEY_ID,
        s3_secret_key=S3_SECRET_ACCESS_KEY,
        force=force,
    )
    return {
        "models": [m.to_dict() for m in models],
        # The clean status sentence the UI shows above the table (same text as
        # the page render — one source of truth: _download_scan_status()).
        "scan_status": _download_scan_status(),
        # Why each source contributed what it did — so an empty table is
        # explainable (scan ran and found 0 vs skipped vs error). The UI logs
        # this to the console rather than rendering it.
        "scan": dict(downloaded_cache.last_status),
    }


# ---- MD-C TTL/GC dry-run report -------------------------------------------------


def _require_gc() -> None:
    if not GC_ENABLED:
        raise HTTPException(400, "gc is disabled (gc.enabled=false)")


async def _build_gc_report(force: bool = False) -> dict:
    """The GC dry-run report (no deletion — deletion runs in the GC Job).

    Pipeline (gc.py): scanner/du enumeration -> TTL/LRU line -> AIOLI
    packaged_models cross-check (strictly read-only SELECT) -> live managed
    Job cross-check (annotations) -> three-key AND verdict per cache dir.
    Cached single-flight with a TTL; ?force=1 rebuilds (debounced by the
    same interval, matching the downloaded-listing pattern).

    The report lands in the UI FIRST — gc.dryRun=true is the chart default
    and the GC Job refuses to delete until an operator flips it — so this
    endpoint never performs or triggers a deletion itself.
    """
    lock = await _gc_lock_or_create()
    async with lock:
        fresh = (time.time() - gc_report_cache["built_at"]) < GC_REPORT_TTL
        if gc_report_cache["report"] is not None and fresh and not force:
            return gc_report_cache["report"]

        scan_root = f"/mnt/{PVC_SUBPATH}"
        entries: list[dict] = []
        scan_error = ""
        if PVC_SCAN_IMAGE and PVC_NAME:
            from .storage import scan_pvc_via_job

            models, err = await scan_pvc_via_job(
                k8s_client,
                namespace=DEFAULT_NAMESPACE,
                pvc_name=PVC_NAME,
                scan_root=scan_root,
                image=PVC_SCAN_IMAGE,
                timeout=300,
                mount_path="/mnt/",
            )
            if err:
                scan_error = err
            for m in models:
                entries.append(
                    {
                        "model_name": m.model_name,
                        "cachepath": m.cachepath or "",
                        "mtime": m.last_modified,
                        "bytes": m.bytes,
                        "manifest": m.provenance_manifest,
                        "scanned": m.scanned,
                    }
                )
        else:
            scan_error = "not configured (pvc or pvcScanImage missing)"

        aioli_uris: list[str] = []
        aioli_error = ""
        try:
            aioli_uris = parse_aioli_rows(await aioli_db.fetch_packaged_uris())
        except Exception as e:
            aioli_error = f"{type(e).__name__}: {e}"
            log.warning("GC AIOLI cross-check failed: %s — treating ALL dirs as AIOLI-protected", e)
            # Fail-safe: an unreachable AIOLI must not unprotect anything.
            # Mark every entry as aioli-protected by injecting a catch-all.
            aioli_uris = ["*AIOLI-UNAVAILABLE*"]

        live_jobs: list[dict] = []
        try:
            live_jobs = await k8s_client.list_managed_jobs_by_annotation()
        except Exception as e:
            log.warning("GC live-job cross-check failed: %s", e)

        if aioli_error:
            plan = build_gc_plan(
                entries,
                ttl_days=GC_TTL_DAYS,
                aioli_uris=[],
                live_jobs=live_jobs,
                protected_models=GC_PROTECTED,
                min_keep=GC_MIN_KEEP,
            )
            # Override: without a usable AIOLI read, nothing is deletable.
            for row in plan["rows"]:
                if row["action"] == "delete":
                    row["action"] = "keep"
                    row["reason"] = "AIOLI cross-check unavailable — fail-safe keeps everything"
            plan["summary"]["delete"] = 0
            plan["summary"]["aioli_unavailable"] = True
        else:
            plan = build_gc_plan(
                entries,
                ttl_days=GC_TTL_DAYS,
                aioli_uris=aioli_uris,
                live_jobs=live_jobs,
                protected_models=GC_PROTECTED,
                min_keep=GC_MIN_KEEP,
            )

        report = {
            "generated_at": plan["generated_at"],
            "ttl_days": GC_TTL_DAYS,
            "dry_run": GC_DRY_RUN,
            "enabled": GC_ENABLED,
            "protected_models": GC_PROTECTED,
            "min_keep": GC_MIN_KEEP,
            "scan_error": scan_error,
            "aioli_error": aioli_error,
            "aioli_model_count": len(aioli_uris),
            "live_job_count": len(live_jobs),
            "rows": plan["rows"],
            "summary": plan["summary"],
        }
        gc_report_cache["report"] = report
        gc_report_cache["built_at"] = time.time()
        return report


@app.get("/api/gc/report")
async def gc_report(request: Request):
    """Dry-run GC report for the UI (cached; ?force=1 rebuilds)."""
    _require_gc()
    force = (request.query_params.get("force") or "") in ("1", "true", "yes")
    return await _build_gc_report(force=force)


@app.get("/api/gc/config")
async def gc_config():
    """The GC settings the UI renders (no cluster calls)."""
    return {
        "enabled": GC_ENABLED,
        "ttl_days": GC_TTL_DAYS,
        "dry_run": GC_DRY_RUN,
        "protected_models": GC_PROTECTED,
        "min_keep": GC_MIN_KEEP,
    }


# ---- Manual deletion (admin-initiated) -------------------------------------
#
# Two gates, deliberately independent (see documentation/manual-delete-design.md):
#
#   * auth    -- WHO may delete. An admin identity from the PCAI SSO gate, or a
#                shared key on installs without oauth2-proxy. Never a normal
#                user session.
#   * verdict -- MAY this be deleted. gc.evaluate_manual_targets(), the same
#                logic the preview shows and the Job re-runs in-pod.
#
# The isolation rule is the load-bearing one: the client may only name
# cachepaths that the CURRENT scan returned. Anything else is rejected, never
# normalised or repaired. The Job then receives exactly the resolved set.

# Secret read once per process: rotation of a destructive-action credential
# should require a restart anyway, and re-reading per request would be an API
# call per keystroke.
_delete_key_cache: dict[str, str] = {}
# Pinned previews: verdict_id -> {actor, created, expires_at, rows, targets}.
# In-memory and therefore single-replica (deployment.yaml pins replicas: 1).
_manual_delete_previews: dict[str, dict] = {}
_preview_lock: asyncio.Lock | None = None


class DeletionPreviewRequest(BaseModel):
    targets: list[str] = []


class DeletionCommitRequest(BaseModel):
    verdict_id: str = ""
    confirm: str = ""
    overrides: list[str] = []


def _require_manual_delete() -> None:
    if not MANUAL_DELETE_ENABLED:
        # House convention for a disabled feature: 400 + detail, like _require_gc.
        raise HTTPException(400, "manual delete is disabled (manualDelete.enabled=false)")


async def _expected_delete_key() -> str:
    """The configured shared key, or "" when the feature is unusable."""
    if "value" in _delete_key_cache:
        return _delete_key_cache["value"]
    value = ""
    if MANUAL_DELETE_SECRET_NAME:
        try:
            data = await k8s_client.read_secret(MANUAL_DELETE_SECRET_NAMESPACE, MANUAL_DELETE_SECRET_NAME)
            value = (data.get(MANUAL_DELETE_SECRET_KEY) or "").strip()
        except ApiException as e:
            if e.status != 404:
                log.warning(
                    "manual delete: could not read Secret %s/%s: %s",
                    MANUAL_DELETE_SECRET_NAMESPACE,
                    MANUAL_DELETE_SECRET_NAME,
                    e,
                )
            value = ""
        except Exception as e:  # pragma: no cover - defensive
            log.warning("manual delete: Secret read failed: %s", e)
            value = ""
    if not value:
        # Absent/empty must NEVER mean "no gate": leave it empty so every
        # comparison below fails, and say so in the response. Deliberately NOT
        # cached: a transient API failure must not turn into a permanent
        # lockout until restart, and a key created after startup should start
        # working without one.
        log.warning("manual delete: no usable delete key configured — all requests will be refused")
        return value
    _delete_key_cache["value"] = value
    return value


def _sso_subject(request: Request) -> str:
    """The caller's SSO identity, or "" when no identity header is present.

    oauth2-proxy injects X-Auth-Request-Preferred-Username (claim
    preferred_username) and kubeflow-userid on this cluster; X-Forwarded-User is
    NOT among them. The value is the same string the fleet's OIDC verifier
    resolves (pcai_utils/oidc_identity.py, D21) — its token fixtures use
    andrew-bydlon for both sub and preferred_username.
    """
    for header in SSO_USER_HEADERS:
        candidate = (request.headers.get(header) or "").strip()
        if candidate:
            return candidate
    return ""


# Namespace list cache: one API call per minute rather than one per page render.
_namespace_cache: dict = {"at": 0.0, "names": frozenset()}
_NAMESPACE_CACHE_TTL = 60.0


async def _namespace_names() -> frozenset:
    now = time.time()
    if _namespace_cache["names"] and (now - _namespace_cache["at"]) < _NAMESPACE_CACHE_TTL:
        return _namespace_cache["names"]
    try:
        names = await k8s_client.list_namespaces()
    except Exception as e:
        # Best effort: a denied or failed list must not break page rendering.
        log.debug("namespace list unavailable for the form default: %s", e)
        return _namespace_cache["names"] or frozenset()
    _namespace_cache["at"] = now
    _namespace_cache["names"] = frozenset(names)
    return _namespace_cache["names"]


# Per-namespace "does models-pvc live here" cache, same 60s TTL.
_pvc_ns_cache: dict[str, tuple[float, bool]] = {}


async def _namespace_serves_models_pvc(namespace: str) -> bool:
    """True when PVC_NAME exists in *namespace*.

    A PVC is namespace-scoped, so a download or delete Job created anywhere else
    waits forever on "persistentvolumeclaim not found". A namespace is only a
    valid form default if it actually serves the model volume — otherwise the
    prefill would hand the user a guaranteed-hanging Job.
    """
    now = time.time()
    cached = _pvc_ns_cache.get(namespace)
    if cached and (now - cached[0]) < _NAMESPACE_CACHE_TTL:
        return cached[1]
    ok = False
    try:
        # A successful read (even with unknown capacity) proves the PVC exists;
        # a 404 or an RBAC denial both mean "do not default here".
        await k8s_client.read_pvc_capacity(namespace, PVC_NAME)
        ok = True
    except Exception as e:
        log.debug("models PVC not readable in %s: %s", namespace, e)
    _pvc_ns_cache[namespace] = (now, ok)
    return ok


async def _resolve_user_namespace(request: Request) -> str:
    """project-user-<preferred_username> when that namespace exists, else the default.

    The convention is PCAI's: a user owns project-user-<username>, and
    preferred_username is the claim oauth2-proxy forwards. That is a naming
    convention, not an authorization fact, so it is used ONLY to pre-fill the
    form and is verified against the namespace list the app can already read.
    It also requires that namespace to actually hold the model PVC, because a
    Job elsewhere cannot mount it. Anything unexpected — no identity header, no
    such namespace, no PVC there, a failed list — falls back to the configured
    default rather than guessing.
    """
    subject = _sso_subject(request)
    if not subject:
        return DEFAULT_NAMESPACE
    candidate = f"{NAMESPACE_PREFIX}{subject}"
    if candidate in await _namespace_names() and await _namespace_serves_models_pvc(candidate):
        return candidate
    return DEFAULT_NAMESPACE


async def _verified_claims(request: Request) -> dict:
    """Claims of a VERIFIED OIDC bearer token, or {} when there is none.

    oauth2-proxy injects `Authorization: Bearer <id_token>` alongside the
    identity headers, so the app can verify the token instead of trusting a
    header any pod in the cluster could forge. Verification is the fleet's
    shared pcai_utils module (vendored here): RS256 only, JWKS-cached,
    fail-closed, and it never logs token material.

    The JWKS fetch is blocking, so it runs in a worker thread; the module caches
    keys (and negative-caches failures), so this is cheap after the first call.

    Fail-closed audience enforcement lives here too: OIDC_AUDIENCE_MISSING (see
    the banner at the top of this module) makes every verified-token path refuse
    the caller, because the vendored verifier would otherwise accept the shared
    "ua" platform client id.
    """
    if OIDC_AUDIENCE_MISSING:
        return {}
    header = request.headers.get("Authorization") or ""
    if not header.lower().startswith("bearer "):
        return {}
    token = header[7:].strip()
    if not token:
        return {}
    claims = await asyncio.to_thread(oidc_identity.verify_and_decode, token)
    return claims or {}


def _claim_groups(claims: dict) -> set[str]:
    """Group names from the VERIFIED token's claim (a list or a delimited string)."""
    raw = claims.get(MANUAL_DELETE_GROUPS_CLAIM) if claims else None
    if isinstance(raw, str):
        parts = raw.replace(",", " ").split()
    elif isinstance(raw, list | tuple | set):
        parts = [str(item) for item in raw]
    else:
        return set()
    return {part.strip() for part in parts if part.strip()}


async def _verified_subject(request: Request) -> str:
    """The subject of a VERIFIED OIDC bearer token, or ""."""
    claims = await _verified_claims(request)
    if not claims:
        return ""
    return str(claims.get(oidc_identity.DEFAULT_IDENTITY_CLAIM) or claims.get("sub") or "").strip()


def _require_endpoint_tokens() -> None:
    """The feature gate: 503 so the page can say "not enabled here"."""
    if not ENDPOINT_TOKENS.enabled:
        raise HTTPException(
            503,
            "endpoint API tokens are disabled on this deployment (set endpointTokens.enabled=true)",
        )


async def _endpoint_token_actor(request: Request) -> str:
    """Who is minting a credential. Admin-only, deliberately.

    An endpoint token is a durable credential: PCAI's own page calls the action
    admin-only, and this mirrors it.  The check runs before any Kubernetes call,
    so a non-admin never causes a ServiceAccount to exist.
    """
    _require_oidc_audience()
    if oidc_identity.oidc_enabled():
        user = await _verified_subject(request)
        if not user:
            raise HTTPException(
                403,
                "SSO token missing or not verifiable — generating API tokens requires a valid OIDC bearer token",
            )
    else:
        user = _sso_subject(request)
    if not user:
        raise HTTPException(
            403,
            "no identity header on this request — this deployment is not behind the PCAI oauth2-proxy gate",
        )
    if not ENDPOINT_TOKEN_ADMINS and not ENDPOINT_TOKEN_ADMIN_GROUPS:
        raise HTTPException(
            403,
            "no endpoint-token admins configured — set endpointTokens.admins or endpointTokens.adminGroups",
        )
    if user in ENDPOINT_TOKEN_ADMINS:
        return user
    groups: set[str] = set()
    for header in SSO_GROUP_HEADERS:
        raw = request.headers.get(header) or ""
        for part in raw.replace(",", " ").split():
            part = part.strip()
            if part:
                groups.add(part)
    if groups & set(ENDPOINT_TOKEN_ADMIN_GROUPS):
        return user
    raise HTTPException(403, f"admin required: {user} is not in an endpoint-token admin group")


async def _endpoint_target(request: Request, deployment_id: str) -> tuple[str, str]:
    """(deployment name, namespace) for an id, resolved from MLIS.

    Server-side on purpose: the caller names a deployment, not a predictor
    Service, so a request cannot mint a token for an endpoint this app cannot
    see.
    """
    deployment_id = _deployment_id(deployment_id)
    raw = await _mlis_call(request, lambda client: _raw_deployment(client, deployment_id))
    item = normalize_deployment(raw)
    name, namespace = item["name"], item["namespace"]
    if not name or not namespace:
        raise HTTPException(409, "this deployment has no name/namespace yet — it may still be reconciling")
    return name, namespace


def _require_oidc_audience() -> None:
    """Refuse token-based admin identity when no OIDC audience is configured.

    Without an explicit audience the vendored verifier defaults to the shared
    platform client id "ua", so a token minted for any co-tenant application
    would pass. The vendored module cannot be edited here, so the gate fails
    closed instead (AEGIS-LLM-001 / fnd_bcc07dc46352).
    """
    if OIDC_AUDIENCE_MISSING:
        log.warning(
            "refusing token-based admin action: OIDC is enabled but %s is unset (fail-closed)",
            oidc_identity.AUDIENCE_ENV,
        )
        raise HTTPException(
            403,
            "OIDC_AUDIENCE is unset on this deployment, so a token's audience cannot be isolated "
            '(the shared "ua" platform client id would be accepted). Set oidc.audience to this '
            "deployment's own client id; admin actions are refused until then — or use "
            "manualDelete.auth.mode=secret for a shared-key gate.",
        )


async def _actor_from_sso(request: Request) -> str:
    """The caller's identity, or a 403 that names the misconfiguration.

    Authorization has two inputs and they do not carry the same trust:

    * the caller's NAME — from the verified token when an IdP is configured,
      otherwise from the proxy header after an explicit opt-in;
    * the caller's GROUPS — from the verified token's claim when the token
      carries one (§6.5 of the design note: the claim outranks the header);
      the proxy header is only an additional source when header trust is itself
      opted into (mode=sso) or explicitly allowed (MANUAL_DELETE_ALLOW_HEADER_GROUPS).

    That split is the point: verifying a non-admin's token and then trusting a
    group header they can forge would leave the group path as weak as before.
    """
    _require_oidc_audience()
    verified_groups: set[str] = set()
    if oidc_identity.oidc_enabled():
        # A verified token is REQUIRED when an IdP is configured: a bare header
        # is forgeable by anything that can reach the Service directly.
        claims = await _verified_claims(request)
        user = (
            str(claims.get(oidc_identity.DEFAULT_IDENTITY_CLAIM) or claims.get("sub") or "").strip() if claims else ""
        )
        if not user:
            raise HTTPException(
                403,
                "SSO token missing or not verifiable — admin actions require a valid "
                "OIDC bearer token (set oidc.issuer/audience, or manualDelete.auth.mode=secret)",
            )
        verified_groups = _claim_groups(claims)
    else:
        # No IdP configured: the proxy-injected header is forgeable by anything
        # that can reach the Service, so it is trusted only after an explicit
        # opt-in: the mode is exactly "sso" (what the chart wires when the
        # feature is on), or MANUAL_DELETE_ALLOW_HEADER_AUTH=true. The default
        # "oidc" mode never falls back to the header.
        if MANUAL_DELETE_AUTH_MODE != "sso" and not MANUAL_DELETE_ALLOW_HEADER_AUTH:
            raise HTTPException(
                403,
                "no IdP is configured and the proxy-header identity fallback is not enabled — "
                "a bare identity header is forgeable here. Set manualDelete.auth.mode=sso "
                "(MANUAL_DELETE_ALLOW_HEADER_AUTH=true) only when the Service is reachable solely "
                "through oauth2-proxy, or use manualDelete.auth.mode=secret",
            )
        user = _sso_subject(request)
    if not user:
        raise HTTPException(
            403,
            "no identity header on this request — this deployment is not behind the "
            "PCAI oauth2-proxy gate; set manualDelete.auth.mode=secret",
        )
    if not MANUAL_DELETE_ADMINS and not MANUAL_DELETE_ADMIN_GROUPS:
        raise HTTPException(
            403,
            "no admins configured — set manualDelete.auth.admins or manualDelete.auth.adminGroups",
        )
    if user in MANUAL_DELETE_ADMINS:
        return user
    groups: set[str] = set(verified_groups)
    # Header groups are trusted exactly where header identity is trusted: the
    # explicit mode=sso opt-in, the dedicated group flag, or — with no IdP at
    # all — the header-identity opt-in itself (the header is then the only
    # identity source, so its groups carry the same trust as its username).
    header_groups_allowed = (
        MANUAL_DELETE_AUTH_MODE == "sso"
        or MANUAL_DELETE_ALLOW_HEADER_GROUPS
        or (not oidc_identity.oidc_enabled() and MANUAL_DELETE_ALLOW_HEADER_AUTH)
    )
    if header_groups_allowed:
        for header in SSO_GROUP_HEADERS:
            raw = request.headers.get(header) or ""
            for part in raw.replace(",", " ").split():
                part = part.strip()
                if part:
                    groups.add(part)
    if groups & set(MANUAL_DELETE_ADMIN_GROUPS):
        return user
    hint = ""
    if oidc_identity.oidc_enabled() and not header_groups_allowed:
        hint = (
            f" (groups are read from the verified token's {MANUAL_DELETE_GROUPS_CLAIM!r} claim here; "
            "the proxy header is only used in mode=sso or with MANUAL_DELETE_ALLOW_HEADER_GROUPS=true)"
        )
    raise HTTPException(403, f"admin required: {user} is not in an admin group{hint}")


async def _delete_actor(request: Request) -> str:
    """Resolve the acting admin, or raise. Never returns for a denial."""
    _require_manual_delete()
    if MANUAL_DELETE_AUTH_MODE == "secret":
        presented = (request.headers.get("X-Delete-Key") or "").strip()
        if not presented:
            raise HTTPException(401, "missing X-Delete-Key header")
        expected = await _expected_delete_key()
        if not expected:
            raise HTTPException(
                403, "deletion is not configured on this deployment (delete key Secret missing or empty)"
            )
        # compare_digest on bytes: the "" == "" case above is already excluded
        # by the empty check, and a constant-time compare avoids a timing oracle.
        if not hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(403, "invalid delete key")
        # Fingerprint, never the key, so two keys are distinguishable in audit.
        return "shared-key:" + hashlib.sha256(expected.encode("utf-8")).hexdigest()[:8]
    return await _actor_from_sso(request)


async def _collect_deletion_inputs() -> tuple[list[dict], dict]:
    """Scan once, then the two cross-checks, each with an availability flag.

    Only rows with a cachepath are deletion candidates: a job-history or S3 row
    has no on-disk directory, so it cannot be named as a target.
    """
    scan_root = f"/mnt/{PVC_SUBPATH}"
    models = await downloaded_cache.get_models(
        queue.list_jobs(),
        pvc_enabled=True,
        pvc_namespace=DEFAULT_NAMESPACE,
        pvc_name=PVC_NAME,
        pvc_scan_root=scan_root,
        pvc_image=PVC_SCAN_IMAGE,
        pvc_mount_path="/mnt/",
        k8s=k8s_client,
        s3_bucket="",  # S3 eviction is out of scope: PVC rows only
        s3_prefix="",
        s3_endpoint="",
        s3_access_key="",
        s3_secret_key="",
        # force=False on purpose: this shares the DownloadedModelsCache with
        # /api/downloaded, so the admin page reuses the scan the main page (or a
        # previous preview) already paid for, and only spawns a scanner Job when
        # the cached list is older than PVC_REFRESH_INTERVAL. The safety
        # property does not depend on the preview being seconds old — the Job
        # re-validates every path in-pod before removing it.
        force=False,
    )
    entries = [
        {
            "model_name": m.model_name,
            "cachepath": m.cachepath or "",
            "mtime": m.last_modified,
            "bytes": m.bytes,
            "manifest": m.provenance_manifest,
            "scanned": m.scanned,
        }
        for m in models
        if m.cachepath
    ]

    # Surface why an empty or all-blocked list happened: an empty table with no
    # explanation is the failure mode this app keeps having to fix.
    scan_error = ""
    pvc_status = str((downloaded_cache.last_status or {}).get("pvc") or "")
    if pvc_status.startswith("error"):
        scan_error = pvc_status

    aioli_uris: list[str] = []
    aioli_available = True
    aioli_error = ""
    try:
        aioli_uris = parse_aioli_rows(await aioli_db.fetch_packaged_uris())
    except Exception as e:
        aioli_available = False
        aioli_error = f"{type(e).__name__}: {e}"
        log.warning("manual delete: AIOLI cross-check failed (%s) — refusing all targets", e)

    live_jobs: list[dict] = []
    jobs_available = True
    try:
        live_jobs = drop_delete_jobs(await k8s_client.list_managed_jobs_by_annotation())
    except Exception as e:
        # NOTE: _build_gc_report fails OPEN here (it proceeds with an empty
        # list). The manual path must fail CLOSED, like the GC CronJob: a
        # deletion we cannot prove is safe is not performed.
        jobs_available = False
        log.warning("manual delete: live-jobs cross-check failed (%s) — refusing all targets", e)

    return entries, {
        "aioli_uris": aioli_uris,
        "aioli_available": aioli_available,
        "aioli_error": aioli_error,
        "live_jobs": live_jobs,
        "jobs_available": jobs_available,
        "scan_error": scan_error,
        "scan_root": scan_root,
    }


def _prune_previews() -> None:
    now = time.time()
    for key in [k for k, v in _manual_delete_previews.items() if v["expires_at"] <= now]:
        _manual_delete_previews.pop(key, None)
    while len(_manual_delete_previews) > _MANUAL_DELETE_MAX_PREVIEWS:
        oldest = min(_manual_delete_previews, key=lambda k: _manual_delete_previews[k]["created"])
        _manual_delete_previews.pop(oldest, None)


@app.get("/admin/delete", response_class=HTMLResponse)
async def admin_delete_page(request: Request):
    """The admin deletion page. The route does not exist when disabled."""
    if not MANUAL_DELETE_ENABLED:
        raise HTTPException(404)
    context = await _page_context(request)
    context.update(
        {
            "md_auth_mode": MANUAL_DELETE_AUTH_MODE,
            "md_max_targets": MANUAL_DELETE_MAX_TARGETS,
        }
    )
    return templates.TemplateResponse(request=request, name="admin_delete.html", context=context)


@app.post("/api/admin/deletions/preview")
async def preview_deletions(req: DeletionPreviewRequest, request: Request):
    """Resolve a selection to an exact target set and return per-row verdicts.

    Nothing is deleted here, and the returned verdict_id pins the resolved set
    so the commit call acts on exactly what the operator reviewed.
    """
    actor = await _delete_actor(request)
    # Dedupe before anything else: the same directory named twice must not be
    # resolved, listed, or deleted twice.
    req.targets = list(dict.fromkeys(req.targets))
    # Two modes on purpose:
    #   * no targets -> LIST mode. Every candidate on the scan root with its
    #     verdict, so the page can render the picker. No verdict_id is issued:
    #     a pin requires an explicit selection.
    #   * targets    -> PIN mode. The selection is resolved and stored, and the
    #     commit call may only act on that stored set.
    list_mode = not req.targets
    if len(req.targets) > MANUAL_DELETE_MAX_TARGETS:
        raise HTTPException(422, f"too many targets ({len(req.targets)} > {MANUAL_DELETE_MAX_TARGETS})")

    entries, ctx = await _collect_deletion_inputs()
    by_path = {e["cachepath"]: e for e in entries}
    unknown = [t for t in req.targets if t not in by_path]
    if unknown:
        # The isolation rule: only directories the CURRENT scan returned may be
        # named. A path we did not scan is refused, never repaired.
        raise HTTPException(
            422,
            f"{len(unknown)} target(s) are not in the current scan: {unknown[:3]}" + (" …" if len(unknown) > 3 else ""),
        )

    selected = list(by_path.values()) if list_mode else [by_path[t] for t in req.targets]
    rows = evaluate_manual_targets(
        selected,
        aioli_uris=ctx["aioli_uris"],
        live_jobs=ctx["live_jobs"],
        protected_models=GC_PROTECTED,
        aioli_available=ctx["aioli_available"],
        jobs_available=ctx["jobs_available"],
    )

    verdict_id = ""
    global _preview_lock
    if _preview_lock is None:
        _preview_lock = asyncio.Lock()
    if not list_mode:
        async with _preview_lock:
            _prune_previews()
            verdict_id = uuid.uuid4().hex
            _manual_delete_previews[verdict_id] = {
                "actor": actor,
                "created": time.time(),
                "expires_at": time.time() + MANUAL_DELETE_VERDICT_TTL,
                "rows": rows,
                "scan_root": ctx["scan_root"],
            }

    summary = {
        "deletable": sum(1 for r in rows if r["verdict"] == VERDICT_DELETABLE),
        "soft_block": sum(1 for r in rows if r["verdict"] == VERDICT_SOFT_BLOCK),
        "block": sum(1 for r in rows if r["verdict"] == VERDICT_BLOCK),
        "bytes": sum(int(r["bytes"] or 0) for r in rows if r["verdict"] != VERDICT_BLOCK),
    }
    return {
        "verdict_id": verdict_id,
        "expires_at": int(time.time() + MANUAL_DELETE_VERDICT_TTL) if verdict_id else 0,
        "rows": rows,
        "summary": summary,
        "scan_root": ctx["scan_root"],
        "max_targets": MANUAL_DELETE_MAX_TARGETS,
        # Empty/blocked results must be explainable in the UI, like the GC
        # report's fail-safe banner.
        "scan_error": ctx["scan_error"],
        "aioli_error": ctx["aioli_error"],
        # How old the shared scan is, so the page can say "reused" instead of
        # looking like it is doing work it is not.
        "scan_age_seconds": downloaded_cache.pvc_scan_age,
    }


@app.post("/api/admin/deletions")
async def commit_deletions(req: DeletionCommitRequest, request: Request):
    """Create the Job that deletes exactly the pinned target set."""
    actor = await _delete_actor(request)
    if req.confirm != "DELETE":
        raise HTTPException(422, "confirmation text must be exactly DELETE")

    global _preview_lock
    if _preview_lock is None:
        _preview_lock = asyncio.Lock()
    async with _preview_lock:
        _prune_previews()
        pinned = _manual_delete_previews.get(req.verdict_id)
    if not pinned:
        raise HTTPException(409, "preview expired or unknown — re-run the preview")
    if pinned["actor"] != actor:
        # A verdict_id is bound to the admin who produced it.
        raise HTTPException(403, "this preview belongs to a different caller")

    rows = pinned["rows"]
    by_path = {r["cachepath"]: r for r in rows}
    overrides: set[str] = set()
    for path in req.overrides:
        row = by_path.get(path)
        if row is None:
            raise HTTPException(422, f"override for a target that is not in this preview: {path}")
        if row["verdict"] == VERDICT_BLOCK:
            raise HTTPException(422, f"cannot override a hard block: {path} ({'; '.join(row['blocks'])})")
        if row["verdict"] == VERDICT_SOFT_BLOCK:
            overrides.add(path)

    chosen = [
        {"cachepath": r["cachepath"], "override": r["cachepath"] in overrides}
        for r in rows
        if r["verdict"] == VERDICT_DELETABLE or (r["verdict"] == VERDICT_SOFT_BLOCK and r["cachepath"] in overrides)
    ]
    if not chosen:
        raise HTTPException(409, "no deletable targets in this preview")
    if len(chosen) > MANUAL_DELETE_MAX_TARGETS:
        raise HTTPException(422, f"too many targets ({len(chosen)} > {MANUAL_DELETE_MAX_TARGETS})")

    # Consume the preview: one verdict_id authorises exactly ONE Job. Without
    # this, a replay inside the TTL would spawn duplicate delete Jobs against
    # directories the first one already removed.
    async with _preview_lock:
        if _manual_delete_previews.pop(req.verdict_id, None) is None:
            raise HTTPException(409, "preview already used — re-run the preview")

    # Re-verify against FRESH state immediately before creating the Job. The
    # Job itself no longer re-checks protections (it runs in the PVC's
    # namespace with the default ServiceAccount and therefore has no cluster
    # RBAC, exactly like a download Job) — so this is where the guarantee
    # lives, and it must not trust verdicts the operator may have been looking
    # at for minutes.
    fresh_entries, ctx = await _collect_deletion_inputs()
    fresh_by_path = {e["cachepath"]: e for e in fresh_entries}
    still_present = [c for c in chosen if c["cachepath"] in fresh_by_path]
    vanished = [c["cachepath"] for c in chosen if c["cachepath"] not in fresh_by_path]
    recheck = evaluate_manual_targets(
        [fresh_by_path[c["cachepath"]] for c in still_present],
        aioli_uris=ctx["aioli_uris"],
        live_jobs=ctx["live_jobs"],
        protected_models=GC_PROTECTED,
        aioli_available=ctx["aioli_available"],
        jobs_available=ctx["jobs_available"],
    )
    admitted: list[dict] = []
    refused: list[str] = []
    for row in recheck:
        path = row["cachepath"]
        if row["verdict"] == VERDICT_DELETABLE:
            admitted.append({"cachepath": path, "override": path in overrides, "verdict": row["verdict"]})
        elif row["verdict"] == VERDICT_SOFT_BLOCK and path in overrides:
            admitted.append({"cachepath": path, "override": True, "verdict": row["verdict"]})
        else:
            refused.append(f"{path}: {'; '.join(row['blocks']) or row['verdict']}")
    if not admitted:
        detail = "; ".join((refused + [f"{p}: no longer present" for p in vanished])[:5])
        raise HTTPException(409, f"nothing is still deletable — re-run the preview ({detail})")
    chosen = admitted

    payload = base64.b64encode(json.dumps(chosen).encode("utf-8")).decode("ascii")
    try:
        job_name = await k8s_client.create_delete_job(
            # The namespace that OWNS models-pvc — the same one the scan Job
            # mounts it from and the download Jobs are created in. PVCs are
            # namespace-scoped: naming the app's namespace here left the pod
            # Pending forever with "persistentvolumeclaim not found".
            namespace=DEFAULT_NAMESPACE,
            pvc_name=PVC_NAME,
            scan_root=pinned["scan_root"],
            image=MANUAL_DELETE_IMAGE,
            job_id=uuid.uuid4().hex[:8],
            targets_b64=payload,
            actor=actor,
            job_ttl=MANUAL_DELETE_JOB_TTL,
            job_deadline=MANUAL_DELETE_JOB_DEADLINE,
            mount_path="/mnt/",
        )
    except Exception as e:
        # Nothing was created, so restore the pin: forcing the operator to
        # re-run a preview that can take a 300s scanner Job, over a transient
        # API error, is a worse trade than letting them retry the commit.
        async with _preview_lock:
            _manual_delete_previews.setdefault(req.verdict_id, pinned)
        raise HTTPException(500, f"could not create the delete Job: {e}") from e

    # The listing must stop showing what is about to disappear, and the GC
    # report must not serve a stale verdict for the next two minutes.
    downloaded_cache._last_pvc_scan = 0.0
    gc_report_cache["report"] = None
    gc_report_cache["built_at"] = 0.0

    log.info("manual delete: %s queued %d target(s) in %s", actor, len(chosen), job_name)
    return {
        "job_name": job_name,
        "targets": [c["cachepath"] for c in chosen],
        "overrides": sorted(overrides),
        "job_ttl_seconds": MANUAL_DELETE_JOB_TTL,
    }


@app.get("/api/admin/deletions/{job_name}")
async def deletion_status(job_name: str, request: Request):
    """Status + logs for a delete Job (pod logs, not a queue JobRecord)."""
    await _delete_actor(request)
    try:
        logs = await k8s_client.get_job_logs(APP_NAMESPACE, job_name)
    except ApiException as e:
        if e.status == 404:
            raise HTTPException(404, "job not found") from e
        raise HTTPException(e.status or 500, _api_error_detail(e)) from e
    return {"job_name": job_name, "logs": logs}


# ---- Debug pod ----


def _require_debug_pods() -> None:
    if not DEBUG_POD_ENABLED:
        raise HTTPException(400, "debug pods are disabled (debugPod.enabled=false)")
    if not k8s_client.debug_pod_available:
        raise HTTPException(
            400,
            "debug-job template missing from the job-template ConfigMap; "
            "upgrade the chart (helm upgrade) to enable debug pods",
        )


def _api_error_detail(e: ApiException) -> str:
    """Human-readable message from a k8s API error (RBAC 403, kyverno denials...).

    The apiserver puts the admission/RBAC explanation in the Status body's
    'message' field — that is what the user needs to see in the UI.
    """
    status = e.status or 500
    detail = e.reason or "kubernetes API error"
    body = e.body
    if isinstance(body, bytes | bytearray):
        body = body.decode(errors="replace")
    if body:
        try:
            msg = json.loads(body).get("message")
            if msg:
                detail = str(msg)
        except (ValueError, AttributeError):
            if isinstance(body, str) and body.strip():
                detail = body.strip()[:500]
    return f"k8s API returned {status}: {detail}"


@app.post("/api/debug-pods")
async def launch_debug_pod(req: DebugPodRequest):
    _require_debug_pods()
    try:
        job_name, _secret_name = await k8s_client.create_debug_job(
            req.namespace,
            hf_token=req.hf_token.strip(),
            image=req.image.strip(),
        )
    except ApiException as e:
        # Job creation denied (RBAC / kyverno admission) — surface the real
        # reason instead of an opaque 500.
        raise HTTPException(e.status or 500, _api_error_detail(e))
    # The pod belongs to the job-controller and gets a generated name, so the
    # exec hint resolves it via the job-name label.
    pod_selector = f"-l job-name={job_name}"
    return {
        "name": job_name,
        "namespace": req.namespace,
        "kubectl": (
            f"kubectl exec -it $(kubectl get pods -n {req.namespace} {pod_selector} "
            f"-o jsonpath='{{.items[0].metadata.name}}') -- bash"
        ),
    }


@app.get("/api/debug-pods")
async def list_debug_pods():
    _require_debug_pods()
    return await k8s_client.list_debug_pods()


@app.delete("/api/debug-pods/{namespace}/{pod_name}")
async def delete_debug_pod(namespace: str, pod_name: str):
    _require_debug_pods()
    try:
        await k8s_client.delete_debug_job(namespace, pod_name)
    except ApiException as e:
        raise HTTPException(e.status or 500, _api_error_detail(e))
    return {"ok": True}


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Return JSON for unhandled errors instead of Starlette's plain-text 500.

    The UI parses every API response as JSON; a text/plain 'Internal Server
    Error' made fetch's r.json() throw an opaque SyntaxError and hid the real
    problem. The exception is still re-raised by the server middleware, so
    tracebacks keep landing in the pod logs.
    """
    return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"})


# ---- Model catalog ----


@app.get("/api/catalog")
async def get_catalog():
    # "tiers" stays: the Download page (app.js) and the flat-table fallback
    # still key off it.  "tree" is the lab > model > configuration grouping the
    # catalog page renders, derived server-side so the grouping rules are
    # unit-testable and identical for every client.
    return {
        "tiers": catalog.list_by_tier(),
        "tier_labels": TIER_LABELS,
        "tier_info": TIER_INFO,
        # The catalog page's GPU-count window defaults: one per GPU class plus
        # the "" (All) entry.  Shipped with the tree so a client that reloads
        # the catalog in place keeps the same numbers the template rendered.
        "gpu_count_defaults": GPU_COUNT_DEFAULTS,
        "tree": catalog.tree(),
    }


@app.post("/api/catalog")
async def add_catalog_entry(req: Request):
    entry = await req.json()
    if not entry.get("name") or not entry.get("image"):
        raise HTTPException(400, "name and image are required")
    return catalog.add(entry)


@app.post("/api/catalog/batch")
async def add_catalog_entries(req: Request):
    """Add one entry (JSON object) or many (JSON array) from the direct-JSON textarea.

    Each entry needs name and image.  Entries are deduplicated by catalog_id and
    by name + deployment configuration (versioning.config_fingerprint), so
    re-pasting the same JSON does not create duplicates while a different
    configuration of the same model still can.  Returns per-entry results for
    the UI.
    """
    entries = await req.json()
    if isinstance(entries, dict):
        entries = [entries]  # single {MODEL_CONFIGURATION}
    if not isinstance(entries, list):
        raise HTTPException(400, "expected a JSON object or a JSON array of entries")
    # Identity is name + deployment configuration, not name + version: the
    # catalog stores version 1 for every entry (MLIS assigns the real version at
    # push time), so keying on (name, version) would let the same configuration
    # in twice under two versions while refusing a genuinely different
    # configuration of the same model (vLLM vs SGLang on one GPU class).
    present_ids = {e.get("catalog_id") for e in catalog.all()}
    present_configs = {(e.get("name"), config_fingerprint(e)) for e in catalog.all()}
    added = skipped = 0
    results = []
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else ""
        if not isinstance(entry, dict) or not entry.get("name") or not entry.get("image"):
            skipped += 1
            results.append({"status": "skipped", "name": name or "", "detail": "name and image are required"})
            continue
        if (entry.get("catalog_id") and entry["catalog_id"] in present_ids) or (
            name,
            config_fingerprint(entry),
        ) in present_configs:
            skipped += 1
            results.append(
                {"status": "skipped", "name": name, "detail": "already in catalog (same name and configuration)"}
            )
            continue
        e = catalog.add(entry)
        added += 1
        present_configs.add((e["name"], config_fingerprint(e)))
        results.append({"status": "added", "name": e["name"], "catalog_id": e["catalog_id"]})
    return {"added": added, "skipped": skipped, "results": results}


@app.delete("/api/catalog/{catalog_id}")
async def remove_catalog_entry(catalog_id: str):
    if not catalog.remove(catalog_id):
        raise HTTPException(404, "catalog entry not found")
    return {"ok": True}


def _catalog_tls_context() -> ssl.SSLContext:
    """TLS context for the catalog fetch: CA bundle, then verify-on, then loud off.

    Order matters: a configured private CA (chart: catalog.githubCaBundle ->
    CATALOG_GITHUB_CA_BUNDLE) keeps verification ON while trusting the MITM
    proxy — the correct fix for an interception problem. Disabling verification
    stays possible for a site whose proxy cannot be pinned to a bundle, but it
    is never silent.
    """
    if CATALOG_GITHUB_CA_BUNDLE:
        try:
            return ssl.create_default_context(cafile=CATALOG_GITHUB_CA_BUNDLE)
        except OSError as e:
            log.error(
                "CATALOG_GITHUB_CA_BUNDLE %r could not be loaded (%s) — falling back to the system trust store",
                CATALOG_GITHUB_CA_BUNDLE,
                e,
            )
    if CATALOG_GITHUB_VERIFY_TLS:
        return ssl.create_default_context()
    log.warning(
        "CATALOG_GITHUB_VERIFY_TLS=false: fetching the catalog WITHOUT certificate verification — "
        "an on-path attacker can rewrite it. Set CATALOG_GITHUB_CA_BUNDLE (catalog.githubCaBundle) "
        "to the proxy's CA instead."
    )
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class UnsafeCatalogRedirect(Exception):
    """A catalog fetch redirect target failed the catalog URL validation.

    Raised by _CatalogRedirectHandler and surfaced by the refresh endpoint as a
    502. It is deliberately NOT an HTTPError/URLError: the operator must see
    "refused an unsafe redirect", not "GitHub returned HTTP 302".
    """


class _CatalogRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a catalog redirect ONLY when the target passes the same URL gate.

    urllib's default redirect handler follows 301/302/303/307/308 to any host
    and any scheme, so validating the configured URL alone still left an SSRF
    pivot: a redirect to http://169.254.169.254/ (or to an in-cluster name)
    would be fetched by the pod with the pod's own network position. Every hop
    is re-validated here with _validated_catalog_endpoint — https only, no
    userinfo, default port, loopback/private/link-local/metadata refused — and
    a refused hop raises instead of being followed. max_redirections caps the
    chain (urllib's default is 10).
    """

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        checked, reason = _validated_catalog_endpoint(target)
        if not checked:
            log.warning("refusing catalog redirect %s -> %r: %s", req.full_url, target, reason)
            raise UnsafeCatalogRedirect(f"redirect to {target!r} is not allowed: {reason}")
        return super().redirect_request(req, fp, code, msg, headers, checked)


def _catalog_opener() -> urllib.request.OpenerDirector:
    """Opener for the catalog fetch: validating redirects + the catalog TLS context."""
    return urllib.request.build_opener(
        _CatalogRedirectHandler(),
        urllib.request.HTTPSHandler(context=_catalog_tls_context()),
    )


def _fetch_github_catalog(endpoint: str) -> bytes:
    """Blocking fetch of the catalog JSON from GitHub — the ONE outbound call.

    'endpoint' is the validated CATALOG_GITHUB_URL; it is re-validated here
    immediately before use (https, no userinfo, no loopback/private/metadata
    host) so the SSRF surface is the checked configuration value only and a
    later change to the constant cannot bypass the check. The opener then
    re-validates every redirect hop the same way (see _CatalogRedirectHandler),
    so a 302 cannot pivot the fetch to an internal address either.

    MUST run via asyncio.to_thread: network I/O on the event loop freezes the
    whole app (every endpoint, incl. /api/healthz) for as long as the
    connection hangs — on clusters without direct egress the connect/DNS
    black-holes, probes starve, and kubelet kills the pod. (This exact bug
    restarted the g2 pod on every refresh click before 1.4.1.)
    """
    checked, reason = _validated_catalog_endpoint(endpoint)
    if not checked:
        raise ValueError(f"refusing catalog endpoint: {reason or 'not configured'}")
    opener = _catalog_opener()
    with opener.open(checked, timeout=30) as resp:
        return resp.read()


@app.post("/api/catalog/refresh")
async def refresh_catalog_from_github():
    """Fetch the latest catalog JSON from GitHub and merge it into the PVC catalog.

    The URL comes from CATALOG_GITHUB_URL (Helm: catalog.githubUrl).  Merge
    rules match the on-start seed merge: add new entries, keep user edits,
    don't resurrect removed ones.  Returns per-source counters for the UI.
    """
    if not CATALOG_GITHUB_URL:
        detail = "CATALOG_GITHUB_URL is not configured"
        if CATALOG_GITHUB_URL_ERROR:
            detail = f"CATALOG_GITHUB_URL is invalid: {CATALOG_GITHUB_URL_ERROR}"
        raise HTTPException(503, detail)
    try:
        body = await asyncio.to_thread(_fetch_github_catalog, CATALOG_GITHUB_URL)
        entries = json.loads(body.decode("utf-8"))
        return catalog.merge_entries(entries, source="github")
    except urllib.error.HTTPError as e:
        raise HTTPException(502, f"GitHub returned HTTP {e.code} for {CATALOG_GITHUB_URL}") from e
    except UnsafeCatalogRedirect as e:
        raise HTTPException(502, f"refused an unsafe catalog redirect: {e}") from e
    except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError) as e:
        raise HTTPException(502, f"could not reach GitHub: {e}") from e
    except (ValueError, TypeError, json.JSONDecodeError) as e:
        raise HTTPException(502, f"invalid catalog JSON from GitHub: {e}") from e


# ---- Push to MLIS ----


@app.post("/api/push")
async def push_models(req: Request, project: str = ""):
    """Push a JSON object or a JSON array of model configs into the AIOLI packaged_models table.

    MLIS assigns the version: v1 for a name it has never seen, max(version)+1
    when the name exists with a different configuration, and a skip (not a new
    version) when the configuration is identical.  Any version in the posted
    JSON is ignored.  Returns per-config results, each carrying the version it
    landed as and whether that version was bumped.

    The optional "project" query parameter files the pushed models under that
    project (the UI sends the namespace picked next to the push button; the
    PCAI "project-" namespace prefix is stripped, because MLIS files by project
    name).  It only fills in configs that name no project of their own; a
    config's own project always wins, and the chart default
    (catalog.defaultProject) applies when neither is set.
    """
    try:
        project = normalize_project(project)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    configs = await req.json()
    if isinstance(configs, dict):
        configs = [configs]  # single {MODEL_CONFIGURATION} — same as a 1-element array
    if not isinstance(configs, list):
        raise HTTPException(400, "expected a JSON object or a JSON array of model configs")
    # EVAL: warn (never block) when pushing a quantised variant with no
    # recorded eval block — MLIS will serve it as equivalent to the bf16
    # model whether or not it actually is, and the log line is the only
    # trace that the gap was known.
    for cfg in configs:
        if isinstance(cfg, dict) and entry_unvalidated(cfg):
            log.warning(
                "pushing UNVALIDATED quantised variant %r (%s) to MLIS — no eval block "
                "recorded; MLIS will treat it as equivalent to the bf16 model",
                cfg.get("name") or "<unnamed>",
                entry_quant(cfg),
            )
    # ENGINE: warn (never block) when pushing a config whose image tag floats.
    # Two operators deploying the same catalog row on different days then get
    # different inference engines, and nothing in MLIS records which one ran.
    for cfg in configs:
        if isinstance(cfg, dict) and cfg.get("image") and not entry_pinned(cfg):
            log.warning(
                "pushing UNPINNED image %r for %r to MLIS -- a floating tag can resolve to a "
                "different engine release on the next deploy; pin a version tag (or a digest)",
                cfg.get("image"),
                cfg.get("name") or "<unnamed>",
            )
    results = await aioli_db.push_batch(configs, project=project)
    pushed = sum(1 for r in results if r["status"] == "pushed")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    errors = sum(1 for r in results if r["status"] == "error")
    return {"results": results, "pushed": pushed, "skipped": skipped, "errors": errors}


# ---- MLIS deployment control ------------------------------------------------
#
# Deployments go through the MLIS REST API, never through the AIOLI database.
# The push path (db.py) writes packaged_models because a row there is inert
# until someone deploys it; a deployment row is not inert -- the aioli-master
# controller reconciles it into a KServe InferenceService and writes the
# rollout state back, so a second writer would race the reconciler and would
# have to reimplement canary and rollback bookkeeping.  mlis_api.py documents
# the contract; this block is the HTTP surface the UI drives.

_DEPLOYMENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _caller_token(request: Request) -> str:
    """The bearer token oauth2-proxy attached to this request, or "".

    The same header the verified-OIDC admin gate reads, but here it is
    forwarded to MLIS rather than verified locally: MLIS is the authority on
    who may deploy what, and it must see the caller identity rather than a
    service one.
    """
    header = request.headers.get("Authorization") or ""
    if not header.lower().startswith("bearer "):
        return ""
    return header[7:].strip()


async def _mlis_token(request: Request) -> str:
    """Token for the MLIS call: the caller token, or a configured service one.

    mlis.tokenSource=secret exists for sites whose proxy does not forward a
    token MLIS accepts.  It costs per-user attribution, so it is opt-in and the
    secret is read with the existing Secret RBAC of the app.
    """
    if MLIS.token_source == "secret" and MLIS.token_secret_name:
        namespace = MLIS.token_secret_namespace or APP_NAMESPACE
        try:
            data = await k8s_client.read_secret(namespace, MLIS.token_secret_name)
        except ApiException as exc:
            raise HTTPException(
                502,
                f"could not read mlis.tokenSecret {namespace}/{MLIS.token_secret_name}: {exc.reason}",
            ) from exc
        return (data.get(MLIS.token_secret_key) or "").strip()
    return _caller_token(request)


async def _mlis_read_token() -> str:
    """Token for MLIS READS: the configured read token, or "" for the caller.

    A project-scoped MLIS hides other users' deployments from the caller's
    token, which makes a deployment an operator just created invisible in the
    very table that is supposed to show it.  Only GETs take this token: every
    POST/PUT/DELETE still runs as the caller, so MLIS's audit trail names the
    person who asked.  An unreadable Secret logs and falls back -- a broken
    read token must not take the page down.
    """
    if not MLIS.read_token_configured:
        return ""
    namespace = MLIS.read_token_secret_namespace or APP_NAMESPACE
    try:
        data = await k8s_client.read_secret(namespace, MLIS.read_token_secret_name)
    except ApiException as exc:
        log.warning(
            "could not read mlis.readTokenSecret %s/%s (%s) -- reads fall back to the caller token",
            namespace,
            MLIS.read_token_secret_name,
            exc.reason,
        )
        return ""
    return (data.get(MLIS.read_token_secret_key) or "").strip()


async def _mlis_client(request: Request) -> MlisClient:
    """A client carrying this caller token (or the configured service token)."""
    return MlisClient(MLIS, await _mlis_token(request), read_token=await _mlis_read_token())


async def _mlis_call(request: Request, operation):
    """Run one MLIS operation, mapping MlisError onto the app HTTP contract.

    Every MlisError already carries the status the caller should see (403 for
    the writes gate, 401 for a rejected token, 503 unconfigured, 502 upstream),
    so the mapping stays one line instead of a per-route try/except ladder.
    """
    client = await _mlis_client(request)
    try:
        return await operation(client)
    except MlisError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


async def _mlis_write(request: Request, operation):
    """A write: identity check first, then the MLIS call.

    Only mlis.tokenSource=secret needs the local check.  In the default caller
    mode the token IS the caller token, so a forged header is simply a forged
    JWT that MLIS itself rejects.  In secret mode the call would otherwise run
    as the service identity with no evidence of who asked, so it gets the same
    posture as the admin-deletion gate: when an IdP is configured the caller
    must present a token we can verify.  MLIS still authorizes the call; this
    only establishes WHO is asking.
    """
    await _mlis_write_guard(request)
    return await _mlis_call(request, operation)


async def _mlis_write_guard(request: Request) -> None:
    """Refuse a write the deployment forbids, then establish who is asking.

    Split out from _mlis_write because the packaged-model EDIT path writes the
    AIOLI table rather than the MLIS API: it needs the same two gates without
    needing a client.
    """
    if not MLIS.writes_enabled:
        raise HTTPException(403, str(MlisWritesDisabled()))
    if MLIS.token_source == "secret" and oidc_identity.oidc_enabled() and not await _verified_subject(request):
        raise HTTPException(
            403,
            "MLIS writes require a verified SSO token when mlis.tokenSource=secret",
        )


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(400, "request body must be JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "request body must be a JSON object")
    return body


def _deployment_id(raw: str) -> str:
    """Validate an id before it is interpolated into an upstream URL path."""
    if not _DEPLOYMENT_ID_RE.match(raw or ""):
        raise HTTPException(400, "invalid deployment id")
    return raw


_GPU_QUOTA_KEY = "requests.nvidia.com/gpu"


def _required_gpus(spec: dict) -> int:
    """GPUs the packaged model's catalog entry reserves, or 0 when unknown.

    The deployment's model string is ``<entry name>.v<N>`` and the catalog entry
    is the only place that records the tested recipe, so the count is derivable
    without a database round trip.
    """
    name = model_name(str(spec.get("model") or "").strip())
    if not name:
        return 0
    for entry in catalog.all():
        if str(entry.get("name") or "") == name:
            return entry_gpu_count(entry)
    return 0


async def _deploy_preflight(spec: dict) -> None:
    """Refuse a deploy the target project's GPU quota cannot fit.

    MLIS accepts the deployment, the controller creates the InferenceService and
    then the pod is refused by the namespace quota: no endpoint, no failure text
    in the table, and nothing that says "this project has 0 GPUs".  Both halves
    are known before the call -- the catalog entry says how many GPUs the recipe
    asks for, the namespace ResourceQuota says how many are free.

    Fails OPEN on purpose: a quota this app cannot read must never block a
    deploy, and a model the catalog does not know has nothing to compare.
    """
    required = _required_gpus(spec)
    namespace = str(spec.get("namespace") or "").strip()
    if required <= 0 or not namespace:
        return
    try:
        quotas = await k8s_client.read_resource_quota(namespace)
    except ApiException as exc:
        log.debug("deploy preflight: could not read ResourceQuota in %s: %s", namespace, exc)
        return
    allowance: int | None = None
    for quota in quotas:
        hard = parse_k8s_quantity(quota.get("hard", {}).get(_GPU_QUOTA_KEY))
        if hard is None:
            continue
        used = parse_k8s_quantity(quota.get("used", {}).get(_GPU_QUOTA_KEY)) or 0
        free = max(hard - used, 0)
        allowance = free if allowance is None else min(allowance, free)
    if allowance is None or allowance >= required:
        return
    raise HTTPException(
        400,
        f"the {namespace} project has {allowance} GPU(s) free but this model's configuration "
        f"asks for {required}; raise the project's GPU quota before deploying",
    )


def _catalog_by_model_name() -> dict[str, str]:
    """packaged-model name -> catalog_id, for the join the UI renders.

    The catalog entry is the only place that knows the tested recipe, so the
    deployments table links a live deployment back to the row it came from.
    """
    return {str(entry.get("name") or ""): str(entry.get("catalog_id") or "") for entry in catalog.all()}


def _joined(item: dict, index: dict[str, str]) -> dict:
    """Attach the catalog row a deployment was pushed from, if there is one.

    Takes an already-normalized (and model-resolved) deployment: the join key
    is the packaged-model NAME, which only resolve_models() can produce from
    the id the live API sends.
    """
    item = dict(item)
    item["catalog_id"] = index.get(item["model_name"], "")
    item["catalog_name"] = item["model_name"] if item["catalog_id"] else ""
    return item


@app.get("/api/mlis/status")
async def mlis_status(request: Request):
    """Probe MLIS and report why it is or is not usable.

    Always 200: this is the page banner, and a probe that fails must still
    carry the reason and the value to change.  Never echoes the token.
    """
    payload = {
        "enabled": MLIS.enabled,
        "configured": MLIS.configured,
        "api_url": MLIS.api_url,
        "writes_enabled": MLIS.writes_enabled,
        "token_source": MLIS.token_source,
        "read_token_configured": MLIS.read_token_configured,
        "token_present": False,
        "reachable": False,
        "deployment_count": None,
        "error": "",
        "hint": "",
    }
    try:
        token = await _mlis_token(request)
    except HTTPException as exc:
        payload["error"] = str(exc.detail)
        payload["hint"] = "check mlis.tokenSecret exists and the app may read it"
        return payload
    payload["token_present"] = bool(token)
    if not MLIS.configured:
        payload["error"] = "MLIS deployment control is not configured on this deployment"
        payload["hint"] = "set mlis.enabled=true and mlis.apiUrl"
        return payload
    try:
        deployments = await MlisClient(MLIS, token).list_deployments()
    except MlisError as exc:
        payload["error"] = exc.message
        payload["hint"] = exc.hint
        return payload
    payload["reachable"] = True
    payload["deployment_count"] = len(deployments)
    return payload


@app.get("/api/mlis/priority-classes")
async def mlis_priority_classes():
    """PriorityClass choices for the deploy and priority dialogs.

    Cluster-scoped and admin-owned: the app only lists them. The chart grants
    read-only scheduling.k8s.io/priorityclasses; a denial is shown with the
    API's detail instead of an empty picker that looks like no classes exist.
    """
    try:
        classes = await k8s_client.list_priority_classes()
    except ApiException as exc:
        raise HTTPException(exc.status or 500, _api_error_detail(exc)) from exc
    return {"classes": classes}


# ---- per-endpoint API tokens (PCAI's "Generate API Token", taken over) ----
#
# A token is not an opaque key: it is a Kubernetes ServiceAccount token for a
# dedicated ServiceAccount, authorized against one predictor Service by an
# EzPolicy/EzPolicyBinding pair (see endpoint_tokens.py).  Everything here is
# admin-gated, and the token value is returned exactly once and never logged.


@app.get("/api/endpoint-tokens/config")
async def endpoint_token_settings() -> dict:
    """What the page needs before it offers the action. No auth: no secrets."""
    return {
        "enabled": ENDPOINT_TOKENS.enabled,
        "default_days": ENDPOINT_TOKENS.default_days,
        "max_days": ENDPOINT_TOKENS.max_days,
        "service_account_namespace": ENDPOINT_TOKENS.service_account_namespace,
    }


@app.get("/api/endpoint-tokens")
async def endpoint_token_list(request: Request, deployment_id: str = ""):
    _require_endpoint_tokens()
    await _endpoint_token_actor(request)
    name, namespace = await _endpoint_target(request, deployment_id)
    tokens = await endpoint_tokens.list_for(name, namespace)
    return {
        "deployment": name,
        "namespace": namespace,
        "resource": resource_name(name, namespace),
        "tokens": tokens,
    }


@app.post("/api/endpoint-tokens")
async def endpoint_token_mint(request: Request):
    _require_endpoint_tokens()
    actor = await _endpoint_token_actor(request)
    spec = await _json_body(request)
    name, namespace = await _endpoint_target(request, str(spec.get("deployment_id") or ""))
    try:
        minted = await endpoint_tokens.mint(name, namespace, spec.get("days"))
    except EndpointTokenError as exc:
        raise HTTPException(502, str(exc)) from exc
    # The identity of the credential, never the credential: this line is the
    # audit record, and the token itself must not reach a log.
    log.info(
        "endpoint token minted by %s for %s/%s: sa=%s days=%s expires=%s",
        actor,
        name,
        namespace,
        minted["service_account"],
        minted["days"],
        minted["expires_at"],
    )
    return JSONResponse(status_code=201, content={"token": minted})


@app.delete("/api/endpoint-tokens/{service_account}")
async def endpoint_token_revoke(service_account: str, request: Request):
    _require_endpoint_tokens()
    actor = await _endpoint_token_actor(request)
    try:
        result = await endpoint_tokens.revoke(service_account)
    except EndpointTokenError as exc:
        raise HTTPException(400, str(exc)) from exc
    log.info("endpoint token revoked by %s: %s", actor, service_account)
    return {"ok": True, **result}


@app.post("/api/endpoint-tokens/prune")
async def endpoint_token_prune(request: Request):
    """Delete managed tokens past their expiry. Dry run unless asked otherwise."""
    _require_endpoint_tokens()
    actor = await _endpoint_token_actor(request)
    spec = await _json_body(request)
    dry_run = bool(spec.get("dry_run", True))
    result = await endpoint_tokens.prune_expired(dry_run=dry_run)
    log.info(
        "endpoint token prune by %s: dry_run=%s expired=%d deleted=%d",
        actor,
        dry_run,
        len(result["expired"]),
        len(result["deleted"]),
    )
    return result


@app.get("/api/mlis/deployments")
async def mlis_list_deployments(request: Request):
    deployments = await _mlis_call(request, lambda client: client.list_deployments())
    # MLIS sends the packaged-model ID in the model field, so the table would
    # show a UUID and the catalog join would never match.  Resolve ids through
    # the models list -- and degrade to unresolved rows if that call fails,
    # because a models outage must not empty the deployments table.
    try:
        models = await _mlis_call(request, lambda client: client.list_models())
    except HTTPException:
        models = []
    enriched = resolve_models([normalize_deployment(item) for item in deployments], models)
    index = _catalog_by_model_name()
    return {
        "api_url": MLIS.api_url,
        "deployments": [_joined(item, index) for item in enriched],
    }


@app.get("/api/mlis/models")
async def mlis_list_models(request: Request):
    """Packaged models MLIS knows about -- the deploy target picker.

    Read from MLIS rather than from the local catalog on purpose: the deploy
    body references the MLIS id, and a catalog row that was never pushed has no
    id to reference.
    """
    models = await _mlis_call(request, lambda client: client.list_models())
    return {"models": [normalize_model(item) for item in models]}


@app.post("/api/mlis/deployments")
async def mlis_create_deployment(request: Request):
    spec = await _json_body(request)
    try:
        payload = build_create_payload(spec)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # Cheap local check before spending a round trip on a deploy that cannot
    # start: MLIS accepts it and the controller's pod is refused by quota.
    await _deploy_preflight(spec)
    created = await _mlis_write(request, lambda client: client.create_deployment(payload))
    return JSONResponse(status_code=201, content={"deployment": normalize_deployment(created)})


@app.put("/api/mlis/deployments/{deployment_id}")
async def mlis_update_deployment(deployment_id: str, request: Request):
    """Update a deployment: pause/resume (goalStatus), scale (autoScaling),
    canary (canaryTrafficPercent), priority (priorityClassName), model switch
    (model_id), edit (the rest).

    The body MLIS receives is the CURRENT object with the requested fields
    changed, not just the requested fields: this endpoint is a full-document
    update, and a partial body is read as "set everything else to empty" (it
    answers 400 "Changing the deployment namespace is not supported" for the
    namespace alone).
    """
    deployment_id = _deployment_id(deployment_id)
    spec = await _json_body(request)
    try:
        # Validate the request before spending a round trip on the current
        # object; the same call is rebuilt below with that object merged in.
        build_update_payload(spec)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    async def operation(client: MlisClient):
        current = await _raw_deployment(client, deployment_id)
        payload = build_update_payload(spec, current=current)
        return await client.update_deployment(deployment_id, payload)

    updated = await _mlis_write(request, operation)
    return {"deployment": normalize_deployment(updated or {"id": deployment_id})}


@app.post("/api/mlis/deployments/{deployment_id}/probe")
async def mlis_probe_deployment(deployment_id: str, request: Request):
    """Probe an endpoint with the caller token. Read-only: mints nothing.

    This answers the question the PCAI API-token page exists for -- "will my
    credential get through?" -- by making the request a client would make and
    reporting the status code.  The three outcomes are kept distinct on purpose:
    a token that is refused, an endpoint that answers, and an endpoint we could
    not reach are different facts.
    """
    deployment_id = _deployment_id(deployment_id)
    token = await _mlis_token(request)
    if not token:
        raise HTTPException(401, str(MlisUnauthorized()))
    raw = await _mlis_call(request, lambda client: _raw_deployment(client, deployment_id))
    item = normalize_deployment(raw)
    candidates: list[str] = []
    # In-cluster first: the app pod egresses through the corporate proxy and the
    # serving hostname is not in no_proxy, so the reported URL can fail for
    # reasons that have nothing to do with the token.  The KServe service name
    # is deterministic (<isvc>-predictor) and its sidecar enforces the same
    # Istio authz chain, so the probe still tests auth.
    if item["name"] and item["namespace"]:
        candidates.append(f"http://{item['name']}-predictor.{item['namespace']}.svc.cluster.local")
    if item["endpoint"]:
        candidates.append(item["endpoint"])
    if not candidates:
        raise HTTPException(409, "deployment has no endpoint (it may be paused or not ready)")
    result: dict = {}
    for url in candidates:
        result = await probe_endpoint(url, token, verify_tls=MLIS.verify_tls, timeout=min(MLIS.timeout, 15.0))
        if result.get("verdict") != "unreachable":
            break
    return result


@app.delete("/api/mlis/deployments/{deployment_id}")
async def mlis_delete_deployment(deployment_id: str, request: Request):
    deployment_id = _deployment_id(deployment_id)
    await _mlis_write(request, lambda client: client.delete_deployment(deployment_id))
    return {"ok": True, "id": deployment_id}


# ---- MLIS packaged models -------------------------------------------------
#
# The catalog PUSHES a recipe into MLIS; this block manages the recipes that are
# already there.  Read and edit go through the AIOLI table because a packaged
# model is a plain versioned row (nothing reconciles it, unlike a deployment)
# and because the push path already implements the version rule exactly:
# identical configuration -> skip, different configuration -> max(version)+1.
# Delete goes through the MLIS API so MLIS does its own cleanup, and the caller
# has to prove nothing is serving that version first -- MLIS does not refuse a
# delete for a model in use, it just revokes access to it.  It also CREATES a
# recipe: a brand-new model enters the same table through the push path, so
# authoring runs the version rule above exactly as an edit does.

_PACKAGED_EDITABLE = (
    "description",
    "image",
    "uri",
    "registry",
    "model_format",
    "project",
    "caching_enabled",
    "arguments",
    "environment",
)

# MLIS labels the object it builds "<name>.v<version>", so the name itself has
# to be a legal label value for that label to exist.  The second pattern refuses
# MLIS's own versioned spelling (case-insensitively, so ".V2" cannot slip past):
# "m.v2" would be ambiguous with version 2 of "m".
_PACKAGED_NAME_RE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9._]*[A-Za-z0-9])?$")
_PACKAGED_VERSIONED_NAME_RE = re.compile(r"\.v\d+$", re.IGNORECASE)

_PACKAGED_RESOURCES = {
    "request_cpu": "resource_request_cpu",
    "request_memory": "resource_request_memory",
    "request_gpu": "resource_request_gpu",
    "limit_cpu": "resource_limit_cpu",
    "limit_memory": "resource_limit_memory",
    "limit_gpu": "resource_limit_gpu",
    "gpu_type": "resource_gpu_type",
}


def _deployment_index(deployments: list[dict]) -> dict[str, list[str]]:
    """Packaged-model reference -> names of the deployments using it.

    This release sends the packaged-model ID in the deployment model field, but
    the object model also allows "<name>.v<N>", so both spellings are indexed.
    """
    index: dict[str, list[str]] = {}
    for raw in deployments:
        item = normalize_deployment(raw)
        label = item["name"] or item["id"]
        keys = [str(item["model"] or "")]
        if item["model_name"] and item["model_version"] is not None:
            keys.append(f"{item['model_name']}.v{item['model_version']}")
        for key in keys:
            if not key:
                continue
            index.setdefault(key, []).append(label)
    return index


async def _raw_deployment(client: MlisClient, deployment_id: str) -> dict:
    """The raw MLIS object for one deployment, for a full-document PUT.

    This release documents no GET /deployments/{id}, so the list is read and
    filtered.  The update path needs the RAW object, not the normalized one: it
    is echoed back so fields this app does not model survive the round trip.
    """
    for raw in await client.list_deployments():
        if str(normalize_deployment(raw)["id"]) == deployment_id:
            return raw
    raise HTTPException(404, f"deployment {deployment_id} not found in MLIS")


def _packaged_used_by(row: dict, index: dict[str, list[str]]) -> list[str]:
    """Deployment names that would break if this version were deleted."""
    used: list[str] = []
    for key in (str(row.get("id") or ""), f"{row.get('name')}.v{row.get('version')}"):
        for label in index.get(key, []):
            if label not in used:
                used.append(label)
    return used


def _timestamp(value) -> str | None:
    """A DB timestamp as an ISO string, or None.

    psycopg2 hands back a datetime (naive for timestamp, aware for timestamptz)
    and a driver that returns text hands back a string; an older schema has no
    such column at all.  Normalise once, here, so the page never has to care.
    """
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _packaged_item(row: dict, index: dict[str, list[str]], association_known: bool) -> dict:
    """One packaged_models row -> the shape the tab renders.

    deployed is None when the deployment list could not be read: the tab must
    not render "undeployed" for an unknown, because that flag is the delete
    guard.
    """
    used = _packaged_used_by(row, index) if association_known else []
    return {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or ""),
        "version": int(row.get("version") or 0),
        "description": str(row.get("description") or ""),
        "image": str(row.get("image") or ""),
        "uri": str(row.get("uri") or ""),
        "registry": str(row.get("registry") or ""),
        "model_format": str(row.get("model_format") or ""),
        "project": str(row.get("project") or ""),
        "caching_enabled": bool(row.get("caching_enabled")),
        "arguments": list(row.get("arguments") or []),
        "environment": dict(row.get("environment") or {}),
        "resources": {key: str(row.get(column) or "") for key, column in _PACKAGED_RESOURCES.items()},
        "deployed": bool(used) if association_known else None,
        "deployments": used,
        "created_at": _timestamp(row.get("created_at")),
        # updated_at is what the table's "Last edited" column shows; an older
        # schema has no such column, so the tab falls back to created_at.
        "updated_at": _timestamp(row.get("updated_at")),
    }


def _merge_packaged(row: dict, body: dict) -> dict:
    """Apply an edit to a row and return the config to push as a new version.

    name and version are identity, never editable: a rename would split the
    version history, and the version is MLIS sequence to assign.  Everything
    else is carried from the row first, so a partial body cannot silently blank
    a column the operator never opened.
    """
    cfg = {column: row.get(column) for column in COLUMNS}
    for key in _PACKAGED_EDITABLE:
        if key in body:
            cfg[key] = body[key]
    resources = body.get("resources")
    if isinstance(resources, dict):
        for source, column in _PACKAGED_RESOURCES.items():
            if source in resources:
                cfg[column] = resources[source]
    return cfg


def _new_packaged(body: dict) -> dict:
    """Build the config a NEW recipe is pushed as, validating the request first.

    The column set is the one _merge_packaged produces, so both entry points
    feed versioning.plan_push the same shape: an unseen name lands as v1, an
    existing name with a different recipe as max(version)+1, and an identical
    recipe is reported as skipped.  The version is absent on purpose -- the
    planner assigns it, exactly as it does for a catalog push.

    Every refusal is a 400 naming the field before anything reaches the
    database: the push path would otherwise only discover a bad config after it
    has connected, and a name MLIS cannot label should read as "fix this
    field", not as a failed write.
    """
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name is required")
    if len(name) > 63:
        raise HTTPException(400, "name must be at most 63 characters")
    if not _PACKAGED_NAME_RE.match(name):
        raise HTTPException(
            400,
            "name must be a Kubernetes label value: letters, digits, dashes, dots or underscores, "
            "starting and ending with an alphanumeric",
        )
    if _PACKAGED_VERSIONED_NAME_RE.search(name):
        raise HTTPException(
            400,
            "name must not end in .v<digits>: MLIS spells a versioned model '<name>.v<N>', "
            "so that suffix would be ambiguous with a version number",
        )
    image = str(body.get("image") or "").strip()
    if not image:
        raise HTTPException(400, "image is required")
    try:
        project = normalize_project(str(body.get("project") or ""))
    except ValueError as exc:
        # Its message is already the operator-facing rule; pass it through.
        raise HTTPException(400, str(exc)) from exc
    raw_arguments = body.get("arguments")
    if raw_arguments is None:
        arguments: list[str] = []
    elif isinstance(raw_arguments, str):
        # A curl body may carry the dialog's textarea form: one argument per line.
        arguments = [line.strip() for line in raw_arguments.splitlines() if line.strip()]
    elif isinstance(raw_arguments, list):
        arguments = []
        for raw in raw_arguments:
            if not isinstance(raw, str) or not raw.strip():
                raise HTTPException(400, "arguments must be an array of non-empty strings")
            arguments.append(raw.strip())
    else:
        raise HTTPException(400, "arguments must be an array of non-empty strings, or one newline-separated string")
    raw_environment = body.get("environment")
    environment: dict[str, str] = {}
    if raw_environment is not None:
        if not isinstance(raw_environment, dict):
            raise HTTPException(400, "environment must be an object of KEY: value pairs")
        for key, value in raw_environment.items():
            if not str(key).strip():
                raise HTTPException(400, "environment keys must be non-empty strings")
            if not isinstance(value, str):
                raise HTTPException(400, f"environment value for {key!r} must be a string")
            environment[str(key)] = value
    raw_resources = body.get("resources")
    if raw_resources is None:
        raw_resources = {}
    elif not isinstance(raw_resources, dict):
        raise HTTPException(400, "resources must be an object of resource fields")
    # The DB columns are text and the catalog push stores '' for an unset
    # resource, so a missing or blank key lands as '' here too: a row must not
    # differ depending on which path wrote it.
    resources = {
        column: "" if raw_resources.get(source) is None else str(raw_resources[source]).strip()
        for source, column in _PACKAGED_RESOURCES.items()
    }
    return {
        "name": name,
        "description": str(body.get("description") or "").strip(),
        "image": image,
        "uri": str(body.get("uri") or "").strip(),
        "registry": str(body.get("registry") or "").strip(),
        "project": project,
        "model_format": str(body.get("model_format") or "").strip(),
        "caching_enabled": bool(body.get("caching_enabled")),
        "arguments": arguments,
        "environment": environment,
        **resources,
    }


async def _packaged_rows() -> list[dict]:
    try:
        return await aioli_db.fetch_packaged_models()
    except psycopg2.Error as exc:
        raise HTTPException(502, f"could not read the AIOLI packaged_models table: {exc}") from exc


async def _packaged_context(request: Request) -> tuple[list[dict], dict[str, list[str]], bool]:
    """Rows plus the deployment association, fetched once per request.

    The bulk path must not re-read the table and the deployment list per id:
    both are fetched here and the loop works off the snapshot.
    """
    rows = await _packaged_rows()
    try:
        deployments = await _mlis_call(request, lambda client: client.list_deployments())
    except HTTPException as exc:
        # A rejected token is the caller's problem and must surface as such; an
        # unreachable MLIS is not, and only costs us the association (which the
        # delete guard then treats as unsafe).
        if exc.status_code in (401, 403):
            raise
        return rows, {}, False
    return rows, _deployment_index(deployments), True


async def _packaged_timestamps(request: Request) -> dict[str, str]:
    """packaged-model id -> last modified, from the MLIS API.

    The AIOLI row is written by the push path and MLIS never stamps it, so the
    table has no usable "last edited" value.  The API does: it is the same field
    the MLIS UI renders its Last modified column from.  A failure here is not
    fatal -- the page falls back to the DB columns and shows an em dash, which
    is the honest answer rather than a wrong date.
    """
    try:
        raw_models = await _mlis_call(request, lambda client: client.list_models())
    except HTTPException:
        return {}
    stamps: dict[str, str] = {}
    for raw in raw_models:
        item = normalize_model(raw)
        if item["id"] and item["last_modified"]:
            stamps[item["id"]] = item["last_modified"]
    return stamps


def _packaged_row(rows: list[dict], model_id: str) -> dict:
    row = next((item for item in rows if str(item.get("id") or "") == model_id), None)
    if row is None:
        raise HTTPException(404, "packaged model version not found")
    return row


async def _delete_packaged(request: Request, row: dict, index: dict[str, list[str]], known: bool) -> dict:
    """Delete one version, refusing anything that may still be serving."""
    version = int(row.get("version") or 0)
    if not known:
        raise HTTPException(
            409,
            f"cannot verify whether v{version} is in use: the MLIS deployment list is unavailable",
        )
    used = _packaged_used_by(row, index)
    if used:
        raise HTTPException(
            409,
            f"v{version} is used by deployment {used[0]!r} -- delete or repoint it first",
        )
    await _mlis_call(request, lambda client: client.delete_model(str(row["id"])))
    return {"ok": True, "id": str(row.get("id") or ""), "version": version}


async def _packaged_write_guard(request: Request) -> str:
    """Gates for anything that writes a packaged model; returns the caller token.

    Stricter than the deployment gate, on purpose.  A deployment write is
    authorized by MLIS itself -- the caller token is forwarded and MLIS decides.
    An EDIT here writes the AIOLI row directly: MLIS never sees that call, so
    this app is the only thing between a caller and the table.  Hence the
    verified-subject requirement whenever an IdP is configured, exactly like the
    admin-deletion gate.
    """
    if not MLIS.configured:
        raise HTTPException(503, str(MlisNotConfigured()))
    await _mlis_write_guard(request)
    token = await _mlis_token(request)
    if not token:
        raise HTTPException(401, str(MlisUnauthorized()))
    if oidc_identity.oidc_enabled() and not await _verified_subject(request):
        raise HTTPException(
            403,
            "packaged-model edits require a verified SSO token: this app writes them, MLIS does not authorize them",
        )
    return token


@app.get("/api/mlis/packaged-models")
async def mlis_packaged_models(request: Request):
    rows, index, known = await _packaged_context(request)
    timestamps = await _packaged_timestamps(request)
    items = []
    for row in rows:
        item = _packaged_item(row, index, known)
        api_stamp = timestamps.get(item["id"])
        if api_stamp:
            item["updated_at"] = api_stamp
        items.append(item)
    return {
        "api_url": MLIS.api_url,
        "association_known": known,
        "models": items,
    }


@app.post("/api/mlis/packaged-models")
async def mlis_create_packaged_model(request: Request):
    """Create a new recipe through the catalog push's own version rule.

    Nothing is written to MLIS here: the row goes into the AIOLI packaged_models
    table exactly as a catalog push writes it, and MLIS picks the versions up
    from there.  That is why the same rule answers: an unseen name lands as v1,
    an existing name with a different recipe as max(version)+1, and an identical
    recipe is skipped (200) with the version it already holds -- MLIS already
    has exactly this recipe, which is not an error.
    """
    await _packaged_write_guard(request)
    body = await _json_body(request)
    cfg = _new_packaged(body)
    try:
        # Defaults on purpose: a brand-new row has no project of its own, so the
        # chart default (catalog.defaultProject) must apply exactly as it does
        # for the catalog push.  The edit route passes False for the opposite
        # reason -- its row already carries the project it was filed under.
        results = await aioli_db.push_batch([cfg])
    except psycopg2.Error as exc:
        raise HTTPException(502, f"could not write the AIOLI packaged_models table: {exc}") from exc
    result = results[0] if results else {"status": "error", "detail": "no result", "version": 0}
    if result["status"] == "error":
        raise HTTPException(400, result["detail"])
    return JSONResponse(
        status_code=201 if result["status"] == "pushed" else 200,
        content={
            "status": result["status"],
            "name": result.get("name") or cfg["name"],
            "version": result["version"],
            "detail": result["detail"],
        },
    )


@app.put("/api/mlis/packaged-models/{model_id}")
async def mlis_edit_packaged_model(model_id: str, request: Request):
    """Save an edit as a NEW version (v<latest+1>), never an in-place mutation.

    A packaged model is a versioned pointer: a deployment pinned to v16 must
    keep serving exactly what v16 said, so the edit lands beside it.  An edit
    that changes nothing is reported as skipped rather than minting a version.
    """
    model_id = _deployment_id(model_id)
    await _packaged_write_guard(request)
    body = await _json_body(request)
    row = _packaged_row(await _packaged_rows(), model_id)
    cfg = _merge_packaged(row, body)
    try:
        # apply_default_project=False: the row already carries its project, and
        # letting the chart default rewrite it would change the fingerprint and
        # mint a version even when nothing was edited.
        results = await aioli_db.push_batch([cfg], apply_default_project=False)
    except psycopg2.Error as exc:
        raise HTTPException(502, f"could not write the AIOLI packaged_models table: {exc}") from exc
    result = results[0] if results else {"status": "error", "detail": "no result", "version": 0}
    if result["status"] == "error":
        raise HTTPException(400, result["detail"])
    if result["status"] == "skipped":
        # Nothing that gets deployed changed.  A description edit must still
        # land, though: it is cosmetic, so it is written in place rather than
        # being reported as "no changes" and silently dropped.
        wanted = str(cfg.get("description") or "")
        if wanted != str(row.get("description") or ""):
            try:
                await aioli_db.update_packaged_description(model_id, wanted)
            except psycopg2.Error as exc:
                raise HTTPException(502, f"could not update the packaged model description: {exc}") from exc
            return JSONResponse(
                status_code=200,
                content={
                    "status": "updated",
                    "version": result["version"],
                    "detail": (
                        "description updated in place - it is not part of what gets deployed, "
                        "so it does not mint a version"
                    ),
                },
            )
    return JSONResponse(
        status_code=200 if result["status"] == "skipped" else 201,
        content={
            "status": result["status"],
            "version": result["version"],
            "detail": result["detail"],
        },
    )


@app.delete("/api/mlis/packaged-models/{model_id}")
async def mlis_delete_packaged_model(model_id: str, request: Request):
    model_id = _deployment_id(model_id)
    await _packaged_write_guard(request)
    rows, index, known = await _packaged_context(request)
    return await _delete_packaged(request, _packaged_row(rows, model_id), index, known)


@app.post("/api/mlis/packaged-models/bulk-delete")
async def mlis_bulk_delete_packaged_models(request: Request):
    """Delete several versions in one pass, re-checking each against a snapshot.

    The guard is re-evaluated here rather than trusted from the client: the
    selection was made against a list that may already be stale, and a delete
    cannot be undone.  A 409 means "still in use"; anything else is an error.
    """
    await _packaged_write_guard(request)
    body = await _json_body(request)
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        raise HTTPException(400, "ids must be a non-empty array")
    if len(ids) > 100:
        raise HTTPException(400, "at most 100 versions per request")
    rows, index, known = await _packaged_context(request)
    results: list[dict] = []
    deleted = blocked = errors = 0
    for raw in ids:
        candidate = str(raw or "").strip()
        if not _DEPLOYMENT_ID_RE.match(candidate):
            results.append({"id": candidate, "ok": False, "detail": "invalid id"})
            errors += 1
            continue
        try:
            row = _packaged_row(rows, candidate)
            outcome = await _delete_packaged(request, row, index, known)
            results.append({"id": candidate, "ok": True, "detail": f"deleted v{outcome['version']}"})
            deleted += 1
        except HTTPException as exc:
            results.append({"id": candidate, "ok": False, "detail": str(exc.detail)})
            if exc.status_code == 409:
                blocked += 1
            else:
                errors += 1
    return {"results": results, "deleted": deleted, "blocked": blocked, "errors": errors}


app.mount(
    "/static",
    StaticFiles(directory=str(BASE_DIR / "static")),
    name="static",
)
