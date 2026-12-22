"""MLIS deployment API client (aioli-master ``/api/v1``).

Why this module exists
----------------------
The catalog pushes packaged models into MLIS by writing the AIOLI
``packaged_models`` table directly (see db.py).  Deployments are a different
proposition: **MLIS owns them**.  Its controller reconciles a ``deployments``
row into a KServe InferenceService in the target project namespace and writes
the rollout state back (``deployment_states``: endpoint, status, traffic
percentage, failure info).  A second writer that inserted deployment rows
itself would race that reconciler and would have to reimplement rollout and
canary bookkeeping, so the deployment lifecycle goes through the REST API that
the MLIS UI, the ``aioli`` CLI and the PCAI Model Catalog page all drive.

This module is that client: pure request/response translation, no state, no
database.  Everything here is testable without a cluster -- the tests inject an
``httpx.MockTransport`` through ``MlisClient(transport=...)``.

Auth is pass-through by design.  MLIS authorizes with the Keycloak token of the
caller (realm UA), so forwarding the token the app already receives keeps MLIS
RBAC in charge of who may deploy where, and the audit trail names the real
user.  ``tokenSource=secret`` is the escape hatch for sites whose proxy does
not forward an API-usable token; it trades that attribution for a service
identity.

API shape (PCAI 2026.07, "Create a Deployment Via the API"):

  GET    /api/v1/deployments            list
  POST   /api/v1/deployments            create
  PUT    /api/v1/deployments/{id}       update (scale / canary / pause / model)
  DELETE /api/v1/deployments/{id}       delete
  GET    /api/v1/models                 packaged models (the deploy target)

The request body is camelCase (``autoScaling``, ``canaryTrafficPercent``,
``goalStatus``); the app speaks snake_case internally and converts at this
boundary.  Responses are read tolerantly: the API has been seen emitting both
camelCase and snake_case keys, and a missing field must degrade to "unknown"
rather than raising inside a page render.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx

log = logging.getLogger(__name__)

# The in-cluster service, NOT the https://mlis.${DOMAIN_NAME} ingress.  The app
# pod is deliberately outside the Istio mesh (sidecar.istio.io/inject: "false")
# and this site routes egress through a MITM proxy, so an external URL would
# need the corporate proxy to resolve the ingress and a disabled TLS check.
# The plain-HTTP service URL has neither problem, and it matches the existing
# aioli.dbHost dependency and the oidc.jwksUrl in-cluster Keycloak precedent.
# Override with mlis.apiUrl for a different topology.
DEFAULT_API_URL = "http://aioli-master-service-hpe-mlis.mlis.svc.cluster.local:8080"
API_PREFIX = "/api/v1"

# MLIS identity defaults.  "caller" forwards the caller's own bearer token;
# the second is the KEY NAME inside the configured Secret ("AUTH_TOKEN").
# Both are configuration names, never credential material.
DEFAULT_IDENTITY = "caller"
DEFAULT_AUTH_KEY = "AUTH_TOKEN"

# Cap on the upstream error text we echo back.  MLIS returns JSON error bodies
# and a stack-trace-ish message can be long; the UI shows it verbatim, so it
# must stay readable and must never become an amplification vector.
_DETAIL_MAX = 400

_VERSION_SUFFIX = re.compile(r"\.v\d+$", re.IGNORECASE)
_VERSION_NUMBER = re.compile(r"\.v(\d+)$", re.IGNORECASE)


def parse_bool(raw: str | None, default: bool) -> bool:
    """Env-var boolean.  Anything unrecognised falls back to the default so a
    typo in values cannot silently flip a safety gate."""
    if raw is None:
        return default
    value = str(raw).strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return default


def resolve_api_url(raw: str) -> str:
    """Normalise the configured API base URL.

    An empty value disables the feature; a still-unsubstituted chart
    placeholder (``${DOMAIN_NAME}``) means PCAI never rendered the values, and
    a request to it would fail with a DNS error that looks like a cluster
    problem -- treat it as "not configured" instead.
    """
    url = (raw or "").strip()
    if not url or "${" in url:
        return ""
    return url.rstrip("/")


def model_version(raw: str) -> int | None:
    """The version inside a "<name>.v<N>" packaged-model reference, or None.

    The live API usually sends the packaged-model ID instead, which has no
    version in it; callers resolve that through resolve_models().
    """
    match = _VERSION_NUMBER.search((raw or "").strip())
    return int(match.group(1)) if match else None


def model_name(raw: str) -> str:
    """The packaged-model NAME behind the ``model`` field of a deployment.

    MLIS identifies a packaged model as ``<name>.v<version>`` (the form its
    InferenceService labels carry, e.g. ``inference/packaged-model:
    qwen3.8-27b.v16``).  The catalog join keys on the name, so the version
    suffix is stripped here rather than in three call sites."""
    return _VERSION_SUFFIX.sub("", (raw or "").strip())


@dataclass(frozen=True)
class MlisConfig:
    """Everything the client needs, parsed once at import time.

    Frozen and env-free by construction so tests can build any variant
    without touching os.environ."""

    enabled: bool = True
    api_url: str = DEFAULT_API_URL
    verify_tls: bool = True
    timeout: float = 15.0
    writes_enabled: bool = False
    token_source: str = DEFAULT_IDENTITY
    token_secret_name: str = ""
    token_secret_namespace: str = ""
    token_secret_key: str = DEFAULT_AUTH_KEY
    # Optional SECOND identity, used for reads only.  A unit whose MLIS scopes
    # GET /deployments to the caller's project membership shows an operator
    # nothing outside their own projects; a service token here fixes the view
    # while writes keep forwarding the caller token, so MLIS's audit trail
    # still names the person who asked for the change.
    read_token_secret_name: str = ""
    read_token_secret_namespace: str = ""
    read_token_secret_key: str = DEFAULT_AUTH_KEY

    @property
    def read_token_configured(self) -> bool:
        return bool(self.read_token_secret_name)

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self.api_url)

    def with_token_source(self, source: str) -> MlisConfig:
        return replace(self, token_source=source)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> MlisConfig:
        """Build from the chart-rendered env (contract: mlis.* values).

        Read at import time like every other setting in main.py: a values
        change is a pod restart, and a per-request read would let a bad
        rollout half-apply."""
        source = env if env is not None else os.environ

        def get(name: str, default: str = "") -> str:
            return str(source.get(name, default) or "").strip()

        try:
            timeout = float(get("MLIS_TIMEOUT_SECONDS", "15") or 15)
        except ValueError:
            timeout = 15.0
        if timeout <= 0:
            timeout = 15.0
        token_source = get("MLIS_TOKEN_SOURCE", DEFAULT_IDENTITY).lower()
        if token_source not in ("caller", "secret"):
            token_source = DEFAULT_IDENTITY
        return cls(
            enabled=parse_bool(get("MLIS_ENABLED", "true"), True),
            api_url=resolve_api_url(get("MLIS_API_URL", DEFAULT_API_URL)),
            verify_tls=parse_bool(get("MLIS_VERIFY_TLS", "true"), True),
            timeout=timeout,
            writes_enabled=parse_bool(get("MLIS_WRITES_ENABLED", "false"), False),
            token_source=token_source,
            token_secret_name=get("MLIS_TOKEN_SECRET_NAME"),
            token_secret_namespace=get("MLIS_TOKEN_SECRET_NAMESPACE"),
            token_secret_key=get("MLIS_TOKEN_SECRET_KEY", DEFAULT_AUTH_KEY) or DEFAULT_AUTH_KEY,
            read_token_secret_name=get("MLIS_READ_TOKEN_SECRET_NAME"),
            read_token_secret_namespace=get("MLIS_READ_TOKEN_SECRET_NAMESPACE"),
            read_token_secret_key=get("MLIS_READ_TOKEN_SECRET_KEY", DEFAULT_AUTH_KEY) or DEFAULT_AUTH_KEY,
        )


# Paths that answer "did my token get past authz?" without needing a real
# inference request.  /v1/models is the OpenAI-compatible listing every vLLM and
# SGLang build exposes; /health covers the rest.
PROBE_PATHS = ("/v1/models", "/health")


async def probe_endpoint(
    url: str,
    token: str,
    *,
    verify_tls: bool = True,
    timeout: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    """Ask an inference endpoint whether it accepts this token.

    The point is the STATUS CODE, not the body: a 200 means the request cleared
    Istio RequestAuthentication and the ezai-authz ext_authz provider, a 401/403
    means it did not, and a transport error means we never got an answer at all.
    Those are three different answers and the UI must not blur them -- a probe
    that could not connect must never read as "your token is bad".

    404 is deliberately not a rejection: the endpoint answered, so auth passed,
    and the path simply does not exist on that server.
    """
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    attempts: list[dict] = []
    verdict = "unknown"
    detail = ""
    reached = False
    for path in PROBE_PATHS:
        try:
            async with httpx.AsyncClient(
                base_url=url.rstrip("/"),
                timeout=timeout,
                verify=verify_tls,
                transport=transport,
                headers=headers,
            ) as client:
                response = await client.get(path)
        except httpx.HTTPError as exc:
            attempts.append({"path": path, "status": None, "error": f"{type(exc).__name__}: {exc}"})
            # Only the FIRST attempt failing means we never reached the
            # endpoint; a later failure must not overwrite a real answer.
            if not reached:
                verdict = "unreachable"
                detail = f"could not reach {url}: {type(exc).__name__}: {exc}"
            break
        reached = True
        status = response.status_code
        attempts.append({"path": path, "status": status, "error": ""})
        if status in (401, 403):
            verdict = "rejected"
            detail = f"{path} answered {status}: the endpoint did not accept this token"
            break
        if status < 400:
            verdict = "authenticated"
            detail = f"{path} answered {status}: the token was accepted"
            break
        # 404 and friends: the request got through auth, the path is just not
        # there.  Try the next probe path before concluding anything.
        verdict = "authenticated"
        detail = f"{path} answered {status}: the token was accepted (no such path)"
    return {"url": url, "attempts": attempts, "verdict": verdict, "detail": detail}


class MlisError(Exception):
    """An MLIS API call failed, with the HTTP status the app should return.

    The message is shown to the operator verbatim, so it names what failed and
    what to change; ``hint`` is the actionable half and is folded into
    ``str()`` because the UI renders a single ``detail`` string."""

    def __init__(self, message: str, status: int = 502, hint: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.hint = hint

    def __str__(self) -> str:
        return f"{self.message} ({self.hint})" if self.hint else self.message


class MlisNotConfigured(MlisError):
    """MLIS control is off or has no API URL on this deployment."""

    def __init__(self, message: str = "MLIS deployment control is not configured on this deployment"):
        super().__init__(message, status=503, hint="set mlis.enabled=true and mlis.apiUrl")


class MlisWritesDisabled(MlisError):
    """Read is allowed, but this deployment forbids write actions."""

    def __init__(self):
        super().__init__(
            "MLIS writes are disabled on this deployment",
            status=403,
            hint="set mlis.writes.enabled=true",
        )


class MlisUnauthorized(MlisError):
    """MLIS refused the token (missing, expired, or not one it accepts)."""

    def __init__(self, detail: str = ""):
        # Two distinct causes share this class: we had no token to send at all
        # (the local case, fixed by signing in) and MLIS refused the one we
        # sent (fixed by the token source).  The message has to say which.
        message = "MLIS rejected the request token"
        if not detail:
            message = "MLIS needs a bearer token"
        else:
            message = f"{message}: {detail}"
        super().__init__(
            message,
            status=401,
            hint="sign in through the PCAI gateway, or configure mlis.tokenSecret",
        )


def _pick(raw: dict, *names: str, default: Any = None) -> Any:
    """First present, non-None value among camelCase/snake_case spellings."""
    for name in names:
        if name in raw and raw[name] is not None:
            return raw[name]
    return default


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_whole_number(value: Any, field: str) -> int | None:
    """A whole number, or None when the value is absent.

    MLIS's request reader accepts integer literals only.  A float literal such
    as 0.0 is a JSON *parse* failure there -- 'expected comma after object
    element', reported at the fractional number -- so the body never reaches
    MLIS's own field validation and the 400 blames the syntax instead of the
    value.  json.dumps writes every Python float with a mandatory .0, so the
    coercion has to happen before encoding.

    Fractional input is refused rather than rounded: rounding would silently
    change a policy the operator asked for.
    """
    number = _as_float(value)
    if number is None:
        return None
    if not number.is_integer():
        raise ValueError(f"{field} must be a whole number: MLIS cannot parse a fractional one")
    return int(number)


def normalize_deployment(raw: dict) -> dict:
    """One API deployment object -> the flat shape the UI renders.

    Deliberately total: every key is always present (``None``/``[]``/``""``
    when MLIS did not send it).  A page render must not 500 because one
    deployment in the list is mid-rollout and missing its state block."""
    raw = raw if isinstance(raw, dict) else {}
    state = _pick(raw, "state", "stateDetails", default={}) or {}
    if not isinstance(state, dict):
        state = {}
    secondary = _pick(raw, "secondaryState", default={}) or {}
    if not isinstance(secondary, dict):
        secondary = {}
    security = _pick(raw, "security", default={}) or {}
    if not isinstance(security, dict):
        security = {}
    scaling = _pick(raw, "autoScaling", "autoscaling", default={}) or {}
    if not isinstance(scaling, dict):
        scaling = {}

    model = _pick(raw, "model", default="") or ""
    if isinstance(model, dict):
        model = _pick(model, "name", "id", default="") or ""
    failures = _pick(state, "failureInfo", "failure_info", default=[]) or []
    if not isinstance(failures, list):
        failures = [failures]

    # The live traffic split is authoritative in state; canaryTrafficPercent is
    # the REQUESTED percentage and is only a fallback for an object that has
    # not reconciled yet.
    traffic = _as_float(_pick(state, "trafficPercentage", "traffic_percentage"))
    if traffic is None:
        traffic = _as_float(_pick(raw, "canaryTrafficPercent", "canary_traffic_percent"))

    # The edit dialog needs the whole editable surface, not just what the table
    # shows: without environment/arguments/metric/target a PUT could only ever
    # re-send guesses, and the scale dialog had to admit it did exactly that.
    environment = _pick(raw, "environment", default={}) or {}
    if not isinstance(environment, dict):
        environment = {}
    arguments = _pick(raw, "arguments", default=[]) or []
    if isinstance(arguments, str):
        arguments = arguments.split()
    if not isinstance(arguments, list):
        arguments = []
    model_text = str(model)

    return {
        "id": str(_pick(raw, "id", default="") or ""),
        "name": str(_pick(raw, "name", default="") or ""),
        "namespace": str(_pick(raw, "namespace", default="") or ""),
        "project": str(_pick(raw, "project", default="") or ""),
        "model": model_text,
        # Filled by resolve_models() from the packaged-model list; an id here
        # (what the live API sends) is not something a table can show.
        "model_id": "",
        "model_name": model_name(model_text),
        "model_version": model_version(model_text),
        "status": str(_pick(raw, "status", default="") or ""),
        "goal_status": str(_pick(raw, "goalStatus", "goal_status", default="") or ""),
        "endpoint": str(_pick(state, "endpoint", default=_pick(raw, "endpoint", default="")) or ""),
        "traffic_percentage": traffic,
        "failure_info": [str(item) for item in failures],
        "native_app_name": str(_pick(state, "nativeAppName", "native_app_name", default="") or ""),
        "min_replicas": _as_int(_pick(scaling, "minReplicas", "min_replicas")),
        "max_replicas": _as_int(_pick(scaling, "maxReplicas", "max_replicas")),
        "metric": str(_pick(scaling, "metric", default="") or ""),
        "target": _as_float(_pick(scaling, "target")),
        "pipeline_parallel_size": _as_int(_pick(raw, "pipelineParallelSize", "pipeline_parallel_size")),
        "priority_class_name": str(_pick(raw, "priorityClassName", "priority_class_name", default="") or ""),
        "canary_traffic_percent": _as_float(_pick(raw, "canaryTrafficPercent", "canary_traffic_percent")),
        "environment": {str(k): str(v) for k, v in environment.items()},
        "arguments": [str(item) for item in arguments],
        "authentication_required": _pick(security, "authenticationRequired", "authentication_required"),
        "secondary_status": str(_pick(secondary, "status", default="") or ""),
    }


# Where the "last modified" of a packaged model hides in the API payload.  The
# MLIS UI renders this column, so the value is definitely sent; the field name
# is not in the documented object model, hence the tolerant lookup.  Modification
# keys come before creation ones: the column is "last edited", not "added".
_TIMESTAMP_KEYS = (
    "updatedAt",
    "updated_at",
    "lastModified",
    "last_modified",
    "modifiedAt",
    "modified_at",
    "createdAt",
    "created_at",
    "timestamp",
    "time",
)


def timestamp_text(value: object) -> str | None:
    """A timestamp as ISO text, whatever shape the API used.

    MLIS sends an RFC3339 string; an epoch number is also possible, and the
    browser needs one consistent shape to parse.  Epoch values are seconds or
    milliseconds depending on magnitude -- 1e11 ms is 1973, so anything larger
    than that cannot be seconds.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        seconds = value / 1000.0 if value > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=UTC).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    return text or None


def normalize_model(raw: dict) -> dict:
    """One packaged-model object -> the shape the deploy dialog needs.

    The deployment body takes a packaged model id (or name); the dialog shows
    the name, the version and the image so the operator can tell two
    configurations of the same model apart before deploying one.
    """
    raw = raw if isinstance(raw, dict) else {}
    image = _pick(raw, "image", default="") or ""
    if isinstance(image, dict):
        image = _pick(image, "name", "repository", default="") or ""
    return {
        "id": str(_pick(raw, "id", default="") or ""),
        "name": str(_pick(raw, "name", default="") or ""),
        "version": _as_int(_pick(raw, "version")),
        "image": str(image),
        "project": str(_pick(raw, "project", default="") or ""),
        "description": str(_pick(raw, "description", default="") or ""),
        "last_modified": timestamp_text(_pick(raw, *_TIMESTAMP_KEYS)),
    }


def resolve_models(deployments: list[dict], models: list[dict]) -> list[dict]:
    """Point each normalized deployment at the packaged model it serves.

    The live API returns the deployment `model` field as the packaged-model ID
    (the object model allows "name or id", and this release sends the id).  An
    id is unusable in a table and cannot be joined to the catalog, so the models
    list -- which carries id -> name/version -- resolves it here, once per list
    call, instead of leaving every row to guess in the browser.

    A deployment whose id is not in the models list keeps its parsed
    "<name>.v<N>" values, so a row always renders even when the two calls
    disagree about what exists.
    """
    index: dict[str, dict] = {}
    for raw in models:
        item = normalize_model(raw)
        if item["id"]:
            index[item["id"]] = item
    resolved: list[dict] = []
    for dep in deployments:
        entry = index.get(str(dep.get("model") or ""))
        if entry:
            resolved.append(
                {
                    **dep,
                    "model_id": entry["id"],
                    "model_name": entry["name"] or dep.get("model_name", ""),
                    "model_version": (entry["version"] if entry["version"] is not None else dep.get("model_version")),
                }
            )
        else:
            resolved.append(dep)
    return resolved


# DNS-1123 label: what a Kubernetes object name and a hostname label may be.
_DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?\Z")


def _require(spec: dict, key: str) -> str:
    value = str(spec.get(key) or "").strip()
    if not value:
        raise ValueError(f"{key} is required")
    return value


def _dns_label(spec: dict, key: str) -> str:
    """A required field that must also be a legal DNS-1123 label.

    MLIS names the InferenceService after the deployment and puts the namespace
    in the endpoint hostname, so a value outside this alphabet is accepted by the
    API and then fails in the controller with nothing in the UI to explain it --
    a trailing dash is the easy mistake.  Refusing it here turns that into a 400
    that names the field and the rule, before MLIS is called at all.
    """
    value = _require(spec, key)
    if len(value) > 63 or not _DNS_LABEL.match(value):
        raise ValueError(
            f"{key} must be lowercase letters, digits and dashes, starting and ending "
            f"with a letter or digit (max 63 characters): {value!r}"
        )
    return value


def _scaling(spec: dict) -> dict:
    """autoScaling block from the snake_case request, or {} when absent.

    MLIS defaults are fixed-1 (min=max=1, metric rps, target 0); sending a
    partial block would make the server pick its own defaults for the rest, so
    every field is filled from those defaults."""
    raw = spec.get("auto_scaling") or spec.get("autoScaling") or {}
    if not isinstance(raw, dict):
        return {}
    block = {
        "minReplicas": _as_int(_pick(raw, "min_replicas", "minReplicas")),
        "maxReplicas": _as_int(_pick(raw, "max_replicas", "maxReplicas")),
        "metric": str(_pick(raw, "metric", default="") or "").strip(),
        # Integer literal: MLIS's reader stops at a fractional number here.
        "target": _as_whole_number(_pick(raw, "target"), "autoscaling target"),
    }
    if (
        block["minReplicas"] is None
        and block["maxReplicas"] is None
        and not block["metric"]
        and block["target"] is None
    ):
        return {}
    block["minReplicas"] = 1 if block["minReplicas"] is None else block["minReplicas"]
    block["maxReplicas"] = block["minReplicas"] if block["maxReplicas"] is None else block["maxReplicas"]
    block["metric"] = block["metric"] or "rps"
    block["target"] = 0 if block["target"] is None else block["target"]
    return block


def _environment(spec: dict) -> dict:
    raw = spec.get("environment") or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(k).strip()}


def _arguments(spec: dict) -> list[str]:
    raw = spec.get("arguments") or []
    if isinstance(raw, str):
        raw = raw.split()
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if str(item).strip()]


def _project_name(value) -> str:
    """Canonical MLIS project name: ``project-user-x`` and ``user-x`` both give ``user-x``.

    PCAI files every project as a ``project-<name>`` namespace, so this is the
    project MLIS derives for itself when a create body carries none.  Same rule
    as ``versioning.strip_project_prefix``, kept local so this API boundary stays
    dependency-free.
    """
    return str(value or "").strip().removeprefix("project-")


def build_create_payload(spec: dict) -> dict:
    """App request body -> the camelCase POST /api/v1/deployments body.

    ``model_id`` (the packaged model UUID) wins over ``model`` (the name):
    names are unique per project but a name alone cannot say WHICH version to
    deploy, and the object model explicitly allows the id."""
    if not isinstance(spec, dict):
        # ValueError, not TypeError: the route maps it to a 400 and the caller
        # is a JSON body, so this is request validation rather than a bug.
        raise ValueError("request body must be a JSON object")  # noqa: TRY004
    target = str(spec.get("model_id") or "").strip() or str(spec.get("model") or "").strip()
    if not target:
        raise ValueError("model_id (or model) is required")
    payload: dict[str, Any] = {
        "name": _dns_label(spec, "name"),
        "namespace": _dns_label(spec, "namespace"),
        "model": target,
    }
    # PCAI 1.10 MLIS does not accept a project on create: it answers
    # "assigning a resource to project '<name>' is not supported. Omit the
    # project specification", and newer builds derive the project from the
    # namespace anyway. So a project that only restates the namespace is
    # dropped rather than sent -- redundant everywhere, fatal on 1.10, and
    # exactly what the dialog used to prefill from the namespace. A project
    # that genuinely differs is still passed through: that is the explicit
    # caller choice, and only a build that supports project assignment can
    # honour it.
    project = _project_name(spec.get("project"))
    if project and project != _project_name(payload["namespace"]):
        payload["project"] = project
    payload["security"] = {"authenticationRequired": bool(spec.get("authentication_required", True))}
    scaling = _scaling(spec)
    if scaling:
        payload["autoScaling"] = scaling
    canary = _as_whole_number(spec.get("canary_traffic_percent"), "canary traffic percent")
    payload["canaryTrafficPercent"] = 100 if canary is None else canary
    payload["goalStatus"] = str(spec.get("goal_status") or "Ready").strip() or "Ready"
    environment = _environment(spec)
    if environment:
        payload["environment"] = environment
    arguments = _arguments(spec)
    if arguments:
        payload["arguments"] = arguments
    # Multi-node inference is opt-in and only meaningful above 1: sending 1
    # would tell MLIS to run the multi-node path for a single-pod deployment.
    pipeline = _as_int(spec.get("pipeline_parallel_size"))
    if pipeline and pipeline > 1:
        payload["pipelineParallelSize"] = pipeline
    priority = str(spec.get("priority_class_name") or "").strip()
    if priority:
        payload["priorityClassName"] = priority
    return payload


def build_update_payload(spec: dict, current: dict | None = None) -> dict:
    """App request body -> the PUT body for /api/v1/deployments/{id}.

    MLIS does NOT treat this PUT as a patch.  A body that omits the namespace is
    rejected with "Changing the deployment namespace is not supported", because
    the server compares every field it receives against the stored object and an
    absent field reads as a change to empty.  So when the current object is
    supplied, the whole mutable surface is echoed back unchanged and only the
    requested fields differ: that is a no-op for everything the caller did not
    touch, whichever way the server interprets a missing key.

    ``current`` is the RAW deployment object from GET /api/v1/deployments -- not
    the normalized shape.  MLIS reads an omitted key as empty, so every update
    echoes the fields the caller did not change, including the ones the dialogs
    never send: ``priorityClassName`` (a pause or scale would otherwise clear
    the class) and ``nodeSelectors``."""
    if not isinstance(spec, dict):
        raise ValueError("request body must be a JSON object")  # noqa: TRY004 - 400, not a bug
    payload: dict[str, Any] = {}
    target = str(spec.get("model_id") or "").strip() or str(spec.get("model") or "").strip()
    if target:
        payload["model"] = target
    project = str(spec.get("project") or "").strip()
    if project:
        payload["project"] = project
    if "authentication_required" in spec:
        payload["security"] = {"authenticationRequired": bool(spec.get("authentication_required"))}
    scaling = _scaling(spec)
    if scaling:
        payload["autoScaling"] = scaling
    canary = _as_whole_number(spec.get("canary_traffic_percent"), "canary traffic percent")
    if canary is not None:
        payload["canaryTrafficPercent"] = canary
    goal = str(spec.get("goal_status") or "").strip()
    if goal:
        payload["goalStatus"] = goal
    if "environment" in spec:
        payload["environment"] = _environment(spec)
    if "arguments" in spec:
        payload["arguments"] = _arguments(spec)
    pipeline = _as_int(spec.get("pipeline_parallel_size"))
    if pipeline and pipeline > 1:
        payload["pipelineParallelSize"] = pipeline
    if "priority_class_name" in spec:
        # ``""`` is the API's value for "no override"; the key must be present so
        # an explicit clear is sent, unlike an absent key which the echo fills.
        payload["priorityClassName"] = str(spec.get("priority_class_name") or "").strip()
    if not payload:
        raise ValueError("no supported fields to update")
    if current:
        # Identity fields first: they cannot change, but the server requires
        # them to be present and equal to what it already holds.
        for key in ("name", "namespace", "project", "model"):
            if key not in payload:
                value = current.get(key)
                if value not in (None, ""):
                    payload[key] = value
        # Everything else the caller did not touch, echoed verbatim.  Omitting
        # these is what would reset them if the server does a full replace.
        for key in (
            "security",
            "autoScaling",
            "canaryTrafficPercent",
            "goalStatus",
            "environment",
            "arguments",
            "pipelineParallelSize",
            "priorityClassName",
            "nodeSelectors",
        ):
            if key not in payload and current.get(key) is not None:
                payload[key] = current[key]
    return payload


def _write_identity(body: Any) -> str:
    """Identity fields of a write response, for the log.

    The access log records only the status code, so a deployment MLIS accepts
    but never lists is undiagnosable from the pod log without this: the id and
    the namespace/project it was filed under are the only things that say
    WHERE it went.  Never includes the token or the body itself.
    """
    if not isinstance(body, dict):
        return ""
    inner = body.get("deployment")
    item = inner if isinstance(inner, dict) else body
    parts = [f"{key}={item[key]}" for key in ("id", "name", "namespace", "project", "status") if item.get(key)]
    return " ".join(parts)


def _error_detail(response: httpx.Response) -> str:
    """The explanation MLIS returns, flattened and truncated for the UI."""
    try:
        body = response.json()
    except ValueError:
        return (response.text or "").strip()[:_DETAIL_MAX]
    if isinstance(body, dict):
        for key in ("detail", "message", "error", "title"):
            value = body.get(key)
            if value:
                return str(value)[:_DETAIL_MAX]
        return str(body)[:_DETAIL_MAX]
    return str(body)[:_DETAIL_MAX]


class MlisClient:
    """One MLIS API call per method, all of them async and side-effect free.

    A client is cheap and per-request: it carries the caller token, and a
    shared client would leak one identity into another call."""

    def __init__(
        self,
        config: MlisConfig,
        token: str,
        transport: httpx.AsyncBaseTransport | None = None,
        read_token: str = "",
    ):
        self.config = config
        self.token = (token or "").strip()
        # Empty means reads use the caller token like every other call.
        self.read_token = (read_token or "").strip()
        self._transport = transport

    def _token_for(self, method: str) -> str:
        """The bearer for this call: reads may use the configured read token.

        Writes never do: MLIS authorizes them against the caller, and its audit
        trail has to name the person who asked."""
        if method == "GET" and self.read_token:
            return self.read_token
        return self.token

    # -- plumbing ---------------------------------------------------------

    def _require_writes(self) -> None:
        if not self.config.writes_enabled:
            raise MlisWritesDisabled()

    def _client(self) -> httpx.AsyncClient:
        if not self.config.configured:
            raise MlisNotConfigured()
        return httpx.AsyncClient(
            base_url=self.config.api_url,
            timeout=self.config.timeout,
            verify=self.config.verify_tls,
            transport=self._transport,
            headers={"Accept": "application/json"},
        )

    async def _request(self, method: str, path: str, body: dict | None = None) -> Any:
        if not self.config.configured:
            raise MlisNotConfigured()
        token = self._token_for(method)
        if not token:
            raise MlisUnauthorized("no token was forwarded to the app")
        url = f"{self.config.api_url}{API_PREFIX}{path}"
        try:
            async with self._client() as client:
                response = await client.request(
                    method,
                    f"{API_PREFIX}{path}",
                    json=body,
                    headers={"Authorization": f"Bearer {token}"},
                )
        except httpx.HTTPError as exc:
            # Connection, DNS, TLS and timeout failures all land here.  The
            # hint names the two values that actually fix it, because the raw
            # exception ("[SSL: CERTIFICATE_VERIFY_FAILED]") sends people to
            # the wrong place.
            raise MlisError(
                f"could not reach the MLIS API at {url}: {type(exc).__name__}: {exc}",
                status=502,
                hint="check mlis.apiUrl is reachable from the app pod; for an https URL behind the platform CA set mlis.verifyTls=false",
            ) from exc
        if response.status_code in (401, 403):
            raise MlisUnauthorized(_error_detail(response))
        if response.status_code >= 400:
            detail = _error_detail(response)
            if method != "GET":
                log.warning("MLIS %s %s -> %s: %s", method, path, response.status_code, detail)
            raise MlisError(
                f"MLIS returned HTTP {response.status_code} for {method} {API_PREFIX}{path}: {detail}",
                status=response.status_code if 400 <= response.status_code < 500 else 502,
            )
        if response.status_code == 204 or not (response.content or b"").strip():
            return {}
        try:
            body = response.json()
        except ValueError as exc:
            raise MlisError(
                f"MLIS returned a non-JSON body for {method} {API_PREFIX}{path}",
                status=502,
            ) from exc
        if method != "GET":
            log.info("MLIS %s %s -> %s %s", method, path, response.status_code, _write_identity(body))
        return body

    @staticmethod
    def _list(body: Any, *keys: str) -> list[dict]:
        """Pull the list out of whichever envelope the API used.

        The deployments endpoint has been observed returning a bare array and
        an object wrapper depending on version, so both are accepted rather
        than pinned to one."""
        if isinstance(body, list):
            return [item for item in body if isinstance(item, dict)]
        if isinstance(body, dict):
            for key in (*keys, "items", "data", "results"):
                value = body.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        return []

    # -- reads ------------------------------------------------------------

    async def list_deployments(self) -> list[dict]:
        return self._list(await self._request("GET", "/deployments"), "deployments")

    async def list_models(self) -> list[dict]:
        return self._list(await self._request("GET", "/models"), "models")

    # -- writes -----------------------------------------------------------

    async def create_deployment(self, payload: dict) -> dict:
        self._require_writes()
        body = await self._request("POST", "/deployments", payload)
        return body if isinstance(body, dict) else {}

    async def update_deployment(self, deployment_id: str, payload: dict) -> dict:
        self._require_writes()
        body = await self._request("PUT", f"/deployments/{deployment_id}", payload)
        return body if isinstance(body, dict) else {}

    async def delete_deployment(self, deployment_id: str) -> dict:
        self._require_writes()
        body = await self._request("DELETE", f"/deployments/{deployment_id}")
        return body if isinstance(body, dict) else {}

    async def delete_model(self, model_id: str) -> dict:
        """Delete ONE packaged-model version (MLIS keys the delete by version id).

        Deletion goes through MLIS rather than a DELETE on the table so MLIS can
        do its own cleanup: it is the only party that knows what else points at
        the row.  The caller is responsible for the "nothing is serving it"
        guard -- MLIS does not refuse a delete for a model that is in use, it
        just revokes access.
        """
        self._require_writes()
        body = await self._request("DELETE", f"/models/{model_id}")
        return body if isinstance(body, dict) else {}
