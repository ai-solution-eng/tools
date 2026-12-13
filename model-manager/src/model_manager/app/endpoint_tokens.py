"""Per-endpoint API tokens: PCAI's "Generate API Token" flow, taken over.

PCAI's Model Endpoints page does not mint an opaque key. It creates a
**dedicated ServiceAccount per endpoint**, mints a Kubernetes ServiceAccount
token for it, and authorizes that ServiceAccount against exactly one predictor
Service through the platform's EzPolicy/EzPolicyBinding pair. The value the
operator copies is a normal Kubernetes JWT, which is what ``ezai-authz``
validates (the ``x-sa-name`` / ``x-sa-ezrn`` headers) before asking OPA.

Four objects, in this order::

    ServiceAccount  <sa-ns>/isvc-ep-<epoch-ms>-<random-suffix>
      labels: api.token/resourceName            <deployment>-predictor-<namespace>
              endpoint.token.expirytimestamp    epoch ms of expiry
              ezpolicy.ezconfig.hpe.ezaf.com/<policy>   linkage marker
              hpe-ezua/workload-authz           "true" = managed token
    token           POST .../serviceaccounts/<sa>/token   (expirationSeconds)
    EzPolicy        <policy-ns>/sa-<sa>       allow READ,WRITE on the ezrn
    EzPolicyBinding <policy-ns>/<policy>-sa-<sa-ns>-<sa>  subject = the SA

Revocation is the mirror image and MUST remove all three objects: a
ServiceAccount without its policy leaves an orphan authorization object, and a
policy without its binding leaves a dangling reference. The platform leaks one
ServiceAccount per token it ever issued (hundreds on a long-lived unit), which
is why :meth:`EndpointTokenService.prune_expired` exists here.

The token value is a credential: returned to the caller once, never logged,
never stored, and never re-readable from the cluster (the ServiceAccount is the
record; the token is re-mintable from it until it is deleted).
"""

from __future__ import annotations

import logging
import secrets
import string
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

SA_NAME_PREFIX = "isvc-ep-"
SA_LABEL_RESOURCE = "api.token/resourceName"
SA_LABEL_EXPIRY = "endpoint.token.expirytimestamp"
SA_LABEL_AUTHZ = "hpe-ezua/workload-authz"
POLICY_LABEL_PREFIX = "ezpolicy.ezconfig.hpe.ezaf.com/"
POLICY_GROUP = "ezconfig.hpe.ezaf.com"
POLICY_VERSION = "v1alpha1"
POLICY_PLURAL = "ezpolicies"
BINDING_PLURAL = "ezpolicybindings"
DEFAULT_SA_NAMESPACE = "ui"
DEFAULT_POLICY_NAMESPACE = "ezuser-system"
DEFAULT_DAYS = 30
MAX_DAYS = 365

log = logging.getLogger(__name__)

_SECONDS_PER_DAY = 86_400
_MS_PER_SECOND = 1_000

# Three different Kubernetes limits apply to the objects minted here, and two of
# them bind on the ServiceAccount name:
#  - ServiceAccount names are DNS-1123 labels: 63 characters at most.
#  - The policy name f"sa-{sa}" is used as the NAME SEGMENT of the linkage label
#    key ("ezpolicy.ezconfig.hpe.ezaf.com/<policy>"), and a label key's name
#    segment is ALSO capped at 63 characters -- so the ServiceAccount name
#    budget is 63 - len("sa-") = 60, inside the ServiceAccount's own 63 limit.
#  - EzPolicy/EzPolicyBinding are CRDs whose metadata.name is a DNS subdomain:
#    253 characters.  The binding embeds the SA name twice plus the namespace,
#    so a long ServiceAccount namespace only makes the BINDING longer.  It never
#    changes the SA name; the mint is refused only when the resulting binding
#    name would itself exceed 253 characters (_check_crd_name, pinned by
#    test_only_a_crd_name_over_253_characters_is_refused -- ~125 chars of
#    namespace, so unreachable for any real one).
SA_NAME_MAX = 63
LABEL_KEY_NAME_MAX = 63
CRD_NAME_MAX = 253
POLICY_NAME_PREFIX = "sa-"
SA_NAME_LIMIT = min(SA_NAME_MAX, LABEL_KEY_NAME_MAX - len(POLICY_NAME_PREFIX))  # 60
# Random alphabet for the suffix: lowercase alphanumerics are the DNS-1123
# subset and base36 packs ~5.2 bits per character.
_RANDOM_ALPHABET = string.ascii_lowercase + string.digits
# The random suffix is sized from the ServiceAccount name budget (see
# _sa_name_suffix_budget): at least 6 characters, and as many as still fit.
# 36**6 is already ~2.2e9 suffixes, so the retry below is belt-and-braces.
MIN_SUFFIX_CHARS = 6
# How many fresh names one mint may try when a name already exists.
_MINT_ATTEMPTS = 3


class EndpointTokenError(RuntimeError):
    """A mint or revoke that could not complete.

    ``partial`` names the objects that already existed when it failed, so the
    route can tell the operator what to clean up instead of claiming nothing
    happened.
    """

    def __init__(self, message: str, *, partial: list[str] | None = None):
        super().__init__(message)
        self.partial = list(partial or [])


@dataclass(frozen=True)
class EndpointTokenConfig:
    """Where the four objects live and how long a token may live.

    Defaults mirror the platform: ServiceAccounts in ``ui``, authorization in
    ``ezuser-system``, 30 days unless the caller picks otherwise (1-365).
    """

    enabled: bool = False
    service_account_namespace: str = DEFAULT_SA_NAMESPACE
    policy_namespace: str = DEFAULT_POLICY_NAMESPACE
    default_days: int = DEFAULT_DAYS
    max_days: int = MAX_DAYS

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> EndpointTokenConfig:
        """Build from the chart-rendered env (contract: endpointTokens.* values)."""
        import os

        from .mlis_api import parse_bool

        source = env if env is not None else os.environ

        def get(name: str, default: str = "") -> str:
            return str(source.get(name, default) or "").strip()

        def positive(name: str, default: int, ceiling: int) -> int:
            try:
                value = int(get(name, str(default)) or default)
            except ValueError:
                return default
            if value <= 0:
                return default
            return min(value, ceiling)

        max_days = positive("ENDPOINT_TOKENS_MAX_DAYS", MAX_DAYS, MAX_DAYS)
        return cls(
            enabled=parse_bool(get("ENDPOINT_TOKENS_ENABLED", "false"), False),
            service_account_namespace=get("ENDPOINT_TOKENS_SA_NAMESPACE", DEFAULT_SA_NAMESPACE) or DEFAULT_SA_NAMESPACE,
            policy_namespace=get("ENDPOINT_TOKENS_POLICY_NAMESPACE", DEFAULT_POLICY_NAMESPACE)
            or DEFAULT_POLICY_NAMESPACE,
            default_days=min(positive("ENDPOINT_TOKENS_DEFAULT_DAYS", DEFAULT_DAYS, max_days), max_days),
            max_days=max_days,
        )


def resource_name(deployment_name: str, namespace: str) -> str:
    """The predictor Service an endpoint token is scoped to.

    Derived, not looked up: it is the KServe Service name for the deployment,
    ``<deployment>-predictor-<namespace>``, and it appears in three places (the
    SA label, the ezrn, and the OPA decision) so it must be one function.
    """
    return f"{deployment_name}-predictor-{namespace}"


def service_account_name(now_ms: int, suffix: str) -> str:
    """isvc-ep-<epoch-ms>-<suffix>, matching the platform's naming.

    suffix is the per-mint random tail: the epoch alone is not unique (two
    mints can land in the same millisecond), and a credential's name should not
    be predictable from the clock either.
    """
    return f"{SA_NAME_PREFIX}{now_ms}-{suffix}"


def random_name_suffix(length: int) -> str:
    """length random lowercase alphanumerics, fresh for every mint."""
    return "".join(secrets.choice(_RANDOM_ALPHABET) for _ in range(length))


def _sa_name_suffix_budget(now_ms: int) -> int:
    """How many random characters fit in the ServiceAccount name.

    The fixed part is the platform prefix, the epoch-ms and one dash.  The bound
    is SA_NAME_LIMIT (60), not the ServiceAccount name's own 63, because the
    policy name f"sa-{sa}" must also stay a valid label-key name segment.  For a
    13-digit epoch-ms that is 60 - (8 + 13 + 1) = 38 random characters.
    """
    fixed = len(SA_NAME_PREFIX) + len(str(now_ms)) + 1  # prefix + epoch-ms + "-"
    return SA_NAME_LIMIT - fixed


def new_service_account_name(now_ms: int) -> str:
    """A collision-resistant ServiceAccount name for one mint.

    The platform prefix and epoch-ms are kept for naming; the random suffix is
    what makes the name unique per mint, sized from the ServiceAccount name
    budget (MIN_SUFFIX_CHARS at least, longer when the timestamp leaves room).
    It does not depend on the ServiceAccount namespace: a long namespace
    lengthens only the CRD names, which may be up to CRD_NAME_MAX characters.
    """
    budget = _sa_name_suffix_budget(now_ms)
    if budget < MIN_SUFFIX_CHARS:
        raise EndpointTokenError(
            f"cannot build a unique ServiceAccount name for epoch-ms {now_ms}: "
            f"the prefix and timestamp already take {SA_NAME_LIMIT - budget} of the "
            f"{SA_NAME_LIMIT} character name budget"
        )
    return service_account_name(now_ms, random_name_suffix(budget))


def _check_crd_name(name: str, kind: str) -> None:
    """Refuse a CRD name over the DNS-subdomain limit (unreachable in practice)."""
    if len(name) > CRD_NAME_MAX:
        raise EndpointTokenError(
            f"{kind} name would be {len(name)} characters, over the {CRD_NAME_MAX}-character "
            "DNS-subdomain limit: shorten endpointTokens.serviceAccountNamespace"
        )


def _is_name_conflict(exc: Exception) -> bool:
    """Whether a create failed because the object name already exists (k8s 409)."""
    return getattr(exc, "status", None) == 409 or "already exists" in str(exc).lower()


def policy_name(sa_name: str) -> str:
    return f"sa-{sa_name}"


def binding_name(sa_name: str, sa_namespace: str) -> str:
    return f"{policy_name(sa_name)}-sa-{sa_namespace}-{sa_name}"


def expiry_ms(now_ms: int, days: int) -> int:
    return now_ms + days * _SECONDS_PER_DAY * _MS_PER_SECOND


def iso_from_ms(value: int | None) -> str:
    if not value:
        return ""
    try:
        return datetime.fromtimestamp(value / _MS_PER_SECOND, tz=UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def build_service_account(sa_name: str, resource: str, expires_at_ms: int, policy: str) -> dict:
    """The ServiceAccount, with the four labels the platform's UI filters on.

    ``hpe-ezua/workload-authz`` is what separates a managed endpoint token from
    a plain ServiceAccount in that namespace (``isvc-ep-manual`` has no labels
    and is correctly invisible to the token list).
    """
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {
            "name": sa_name,
            "labels": {
                SA_LABEL_RESOURCE: resource,
                SA_LABEL_EXPIRY: str(expires_at_ms),
                f"{POLICY_LABEL_PREFIX}{policy}": "",
                SA_LABEL_AUTHZ: "true",
            },
        },
    }


def build_ez_policy(policy: str, resource: str) -> dict:
    """Allow READ+WRITE on exactly one predictor ezrn -- nothing else."""
    return {
        "apiVersion": f"{POLICY_GROUP}/{POLICY_VERSION}",
        "kind": "EzPolicy",
        "metadata": {"name": policy},
        "spec": {
            "policies": [
                {
                    "operations": ["READ", "WRITE"],
                    "permission": "allow",
                    "resource": f"ezrn::solution-accelerator:{resource}:/",
                }
            ]
        },
    }


def build_ez_policy_binding(binding: str, policy: str, sa_name: str, sa_namespace: str) -> dict:
    return {
        "apiVersion": f"{POLICY_GROUP}/{POLICY_VERSION}",
        "kind": "EzPolicyBinding",
        "metadata": {"name": binding},
        "spec": {
            "policyRef": {"apiGroup": POLICY_GROUP, "kind": "EzPolicy", "name": policy},
            "subjects": [{"kind": "ServiceAccount", "name": sa_name, "namespace": sa_namespace}],
        },
    }


class EndpointTokenService:
    """Mint, list, revoke and prune per-endpoint API tokens.

    ``k8s`` is the app's client (duck-typed: the tests pass a fake):

    * ``create_service_account(ns, body)``
    * ``get_service_account(ns, name) -> dict | None``
    * ``list_service_accounts(ns, label_selector) -> list[dict]``
    * ``delete_service_account(ns, name)``
    * ``mint_service_account_token(ns, name, expiration_seconds) -> dict``
    * ``create_custom_object(group, version, ns, plural, body)``
    * ``delete_custom_object(group, version, ns, plural, name)``
    """

    def __init__(self, k8s: Any, config: EndpointTokenConfig | None = None, clock=time.time):
        self.k8s = k8s
        self.config = config or EndpointTokenConfig()
        self._clock = clock

    # -- helpers ----------------------------------------------------------

    @property
    def sa_namespace(self) -> str:
        return self.config.service_account_namespace

    @property
    def policy_namespace(self) -> str:
        return self.config.policy_namespace

    def clamp_days(self, days: int | None) -> int:
        """1..max, defaulting to the configured default (never 0, never > max)."""
        if days is None:
            return self.config.default_days
        try:
            value = int(days)
        except (TypeError, ValueError):
            return self.config.default_days
        if value <= 0:
            return self.config.default_days
        return min(value, self.config.max_days)

    # -- reads ------------------------------------------------------------

    async def list_for(self, deployment_name: str, namespace: str) -> list[dict]:
        """The tokens minted for one endpoint, newest first.

        Filtered by the same label the platform's UI uses, so a unit with
        hundreds of leftover ServiceAccounts still lists a handful.
        """
        resource = resource_name(deployment_name, namespace)
        items = await self.k8s.list_service_accounts(self.sa_namespace, f"{SA_LABEL_RESOURCE}={resource}")
        tokens = [self._normalize(item) for item in items]
        tokens.sort(key=lambda item: item["created_at"], reverse=True)
        return tokens

    @staticmethod
    def _normalize(item: dict) -> dict:
        labels = item.get("labels") or {}
        try:
            expires = int(labels.get(SA_LABEL_EXPIRY) or 0)
        except (TypeError, ValueError):
            expires = 0
        return {
            "service_account": str(item.get("name") or ""),
            "resource": str(labels.get(SA_LABEL_RESOURCE) or ""),
            "expires_at_ms": expires,
            "expires_at": iso_from_ms(expires),
            "created_at": str(item.get("created") or ""),
        }

    # -- writes -----------------------------------------------------------

    async def mint(self, deployment_name: str, namespace: str, days: int | None = None) -> dict:
        """Create the SA + token + policy + binding; return the token ONCE.

        Any failure rolls the created objects back, so a half-minted endpoint
        token never survives: a ServiceAccount with no policy would be an
        orphan nobody lists, and a policy with no binding is a dangling
        authorization reference.

        The ServiceAccount name carries a random suffix, so two mints in the
        same millisecond get different names; if a name does exist anyway (the
        suffix space is finite) the create is retried with a fresh suffix
        instead of overwriting another endpoint's credential.  A long
        serviceAccountNamespace lengthens only the EzPolicy/EzPolicyBinding
        names (253-character CRD limit), never the ServiceAccount name.
        """
        if not deployment_name or not namespace:
            raise EndpointTokenError("a deployment name and namespace are required")
        lifetime = self.clamp_days(days)
        resource = resource_name(deployment_name, namespace)
        now_ms = int(self._clock() * _MS_PER_SECOND)
        expires_at_ms = expiry_ms(now_ms, lifetime)

        last_error: Exception | None = None
        for attempt in range(_MINT_ATTEMPTS):
            sa_name = new_service_account_name(now_ms)
            policy = policy_name(sa_name)
            binding = binding_name(sa_name, self.sa_namespace)
            _check_crd_name(binding, "EzPolicyBinding")
            created: list[str] = []
            try:
                await self.k8s.create_service_account(
                    self.sa_namespace, build_service_account(sa_name, resource, expires_at_ms, policy)
                )
                created.append("serviceaccount")
                minted = await self.k8s.mint_service_account_token(
                    self.sa_namespace, sa_name, lifetime * _SECONDS_PER_DAY
                )
                created.append("token")
                await self.k8s.create_custom_object(
                    POLICY_GROUP,
                    POLICY_VERSION,
                    self.policy_namespace,
                    POLICY_PLURAL,
                    build_ez_policy(policy, resource),
                )
                created.append("ezpolicy")
                await self.k8s.create_custom_object(
                    POLICY_GROUP,
                    POLICY_VERSION,
                    self.policy_namespace,
                    BINDING_PLURAL,
                    build_ez_policy_binding(binding, policy, sa_name, self.sa_namespace),
                )
                created.append("ezpolicybinding")
            except Exception as exc:
                last_error = exc
                leftovers = await self._rollback(sa_name, policy, binding, created) if created else []
                # Only the very first create can fail on a name clash; once
                # anything exists the failure is real, so it is rolled back and
                # raised rather than retried against a half-built authorization.
                if not created and _is_name_conflict(exc) and attempt + 1 < _MINT_ATTEMPTS:
                    log.info("endpoint token name %s already exists; retrying with a fresh suffix", sa_name)
                    continue
                # A leftover ServiceAccount is a live credential nobody lists, so it
                # is named in the error rather than left for the next prune to find.
                stuck = f"; LEFT BEHIND: {', '.join(leftovers)} -- delete by hand" if leftovers else ""
                raise EndpointTokenError(
                    f"could not mint an endpoint token for {resource}: {type(exc).__name__}: {exc}{stuck}",
                    partial=created,
                ) from exc

            return {
                "token": str((minted or {}).get("token") or ""),
                "service_account": sa_name,
                "resource": resource,
                "policy": policy,
                "binding": binding,
                "days": lifetime,
                "expires_at_ms": expires_at_ms,
                "expires_at": iso_from_ms(expires_at_ms),
                "namespace": namespace,
            }

        raise EndpointTokenError(
            f"could not mint an endpoint token for {resource}: no free ServiceAccount name after "
            f"{_MINT_ATTEMPTS} attempts"
        ) from last_error

    async def revoke(self, sa_name: str) -> dict:
        """Delete binding, policy and ServiceAccount, in that order.

        Only managed tokens are deletable: the ServiceAccount must carry
        ``hpe-ezua/workload-authz=true``, so a mistyped name cannot delete an
        unrelated ServiceAccount that happens to live in the same namespace.
        """
        name = str(sa_name or "").strip()
        if not name.startswith(SA_NAME_PREFIX):
            raise EndpointTokenError(f"not an endpoint-token ServiceAccount: {name!r}")
        existing = await self.k8s.get_service_account(self.sa_namespace, name)
        if not existing:
            raise EndpointTokenError(f"no such endpoint token: {name}")
        labels = existing.get("labels") or {}
        if str(labels.get(SA_LABEL_AUTHZ) or "") != "true":
            raise EndpointTokenError(f"{name} is not a managed endpoint token")

        policy = policy_name(name)
        binding = binding_name(name, self.sa_namespace)
        deleted: list[str] = []
        # Binding first: while the binding exists the policy is still in force,
        # so the reverse order would leave a window with a dangling reference.
        for plural, obj in ((BINDING_PLURAL, binding), (POLICY_PLURAL, policy)):
            try:
                await self.k8s.delete_custom_object(POLICY_GROUP, POLICY_VERSION, self.policy_namespace, plural, obj)
                deleted.append(obj)
            except Exception:
                continue
        try:
            await self.k8s.delete_service_account(self.sa_namespace, name)
            deleted.append(name)
        except Exception as exc:
            raise EndpointTokenError(
                f"deleted the authorization for {name} but not the ServiceAccount: {exc}",
                partial=deleted,
            ) from exc
        return {"service_account": name, "deleted": deleted}

    async def prune_expired(self, *, dry_run: bool = True, now_ms: int | None = None) -> dict:
        """Every managed token whose expiry has passed (or has no expiry).

        The platform never cleans these up -- hundreds accumulate on a long-lived
        unit -- so the dry run is the default: it names what it would delete and
        changes nothing until the caller asks for the real pass.
        """
        now = int(now_ms if now_ms is not None else self._clock() * _MS_PER_SECOND)
        items = await self.k8s.list_service_accounts(self.sa_namespace, f"{SA_LABEL_AUTHZ}=true")
        expired: list[dict] = []
        for item in items:
            entry = self._normalize(item)
            if entry["expires_at_ms"] and entry["expires_at_ms"] > now:
                continue
            expired.append(entry)
        result: dict[str, Any] = {"dry_run": dry_run, "expired": expired, "deleted": []}
        if dry_run:
            return result
        for entry in expired:
            try:
                await self.revoke(entry["service_account"])
                result["deleted"].append(entry["service_account"])
            except EndpointTokenError:
                continue
        return result

    async def _rollback(self, sa_name: str, policy: str, binding: str, created: list[str]) -> list[str]:
        """Undo what this mint created, newest first; return what survived.

        Never raises, but never hides either: a failed delete is logged and its
        object is reported back, because the leftover here is a ServiceAccount
        whose token may still be valid -- a credential nobody lists. Swallowing
        that is how a live unit ended up with an orphan after a failed mint.
        """
        leftovers: list[str] = []
        for plural, obj in ((BINDING_PLURAL, binding), (POLICY_PLURAL, policy)):
            try:
                await self.k8s.delete_custom_object(POLICY_GROUP, POLICY_VERSION, self.policy_namespace, plural, obj)
            except Exception as exc:
                # Not-created is the ordinary case (404); only a created object
                # that would not go away is worth reporting.
                if plural in created:
                    log.warning(
                        "endpoint token rollback: %s %s/%s may be left behind: %s",
                        plural,
                        self.policy_namespace,
                        obj,
                        exc,
                    )
                    leftovers.append(obj)
        if "serviceaccount" in created:
            try:
                await self.k8s.delete_service_account(self.sa_namespace, sa_name)
            except Exception as exc:
                if await self._still_exists(sa_name):
                    log.warning(
                        "endpoint token rollback: serviceaccount %s/%s is still there: %s",
                        self.sa_namespace,
                        sa_name,
                        exc,
                    )
                    leftovers.append(sa_name)
        return leftovers

    async def _still_exists(self, sa_name: str) -> bool:
        """Whether a ServiceAccount survived a failed delete (unknown counts as yes)."""
        try:
            return bool(await self.k8s.get_service_account(self.sa_namespace, sa_name))
        except Exception:
            return True
