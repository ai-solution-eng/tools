"""Client for the AIE APIs the watcher needs, all with one user bearer token:

- MLIS      GET /api/v1/deployments                                   (which models exist)
- UI API    GET /api/v1/inference-services/<ns>/<name>/api-token      (their keys + expiry)
- Platform  GET /api/v1/projects/<project>                            (project owner)
- Platform  GET /api/v1/users                                         (user -> email)

Safety notes:
- MLIS returns each deployment's ``environment`` in clear text, and users do put tokens there
  (e.g. HF_TOKEN). We copy only four fields out of a deployment and never keep the raw payload.
- Error messages carry the HTTP status and the URL *path* only, never headers or bodies.
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from .config import Settings
from .keys import ApiKey

log = logging.getLogger(__name__)


class AieError(Exception):
    pass


class TokenSource(Protocol):
    def get(self, refresh: bool = False) -> str: ...


class SecretTokenSource:
    """The user's MLIS/UI token, kept fresh by AIE's token-service in a Kubernetes Secret."""

    def __init__(self, core_api: Any, namespace: str, name: str, key: str = "AUTH_TOKEN") -> None:
        self._api, self._ns, self._name, self._key = core_api, namespace, name, key

    def get(self, refresh: bool = False) -> str:  # always re-read: the token lives ~30 minutes
        secret = self._api.read_namespaced_secret(self._name, self._ns)
        raw = (secret.data or {}).get(self._key)
        if not raw:
            raise AieError(f"Secret {self._ns}/{self._name} has no key {self._key}")
        return base64.b64decode(raw).decode().strip()


class FileTokenSource:
    def __init__(self, path: str) -> None:
        self._path = Path(path)

    def get(self, refresh: bool = False) -> str:
        try:
            return self._path.read_text().strip()
        except OSError as e:
            raise AieError(f"cannot read token file: {type(e).__name__}") from None


@dataclass(frozen=True)
class Deployment:
    name: str
    namespace: str
    project: str
    status: str


@dataclass(frozen=True)
class Owner:
    kind: str  # "User" or "Group"
    name: str


class AieClient:
    def __init__(self, settings: Settings, tokens: TokenSource, http: httpx.Client) -> None:
        self._s, self._tokens, self._http = settings, tokens, http
        self._users: dict[str, str] | None = None

    def _get(self, base: str, path: str) -> Any:
        for attempt in (0, 1):
            headers = {
                "Authorization": f"Bearer {self._tokens.get(refresh=attempt == 1)}",
                "Accept": "application/json",
            }
            try:
                resp = self._http.get(base + path, headers=headers)
            except httpx.HTTPError as e:
                raise AieError(f"GET {path}: {type(e).__name__}") from None
            if resp.status_code == 401 and attempt == 0:
                continue  # the token may have just been refreshed; re-read it once
            break
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise AieError(f"GET {path}: HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise AieError(f"GET {path}: response is not JSON") from None

    def deployments(self) -> list[Deployment]:
        data = self._get(self._s.mlis_base, "/api/v1/deployments")
        if not isinstance(data, list):
            raise AieError("GET /api/v1/deployments: unexpected response")
        out = []
        for d in data:  # copy four fields only; `environment` (may hold secrets) is never read
            try:
                out.append(
                    Deployment(
                        name=str(d["name"]),
                        namespace=str(d["namespace"]),
                        project=str(
                            d.get("project") or str(d["namespace"]).removeprefix("project-")
                        ),
                        status=str(d.get("status", "unknown")),
                    )
                )
            except (KeyError, TypeError):
                log.warning("skipping a deployment with missing name or namespace")
        return out

    def keys_of(self, dep: Deployment) -> list[ApiKey]:
        path = (
            f"/api/v1/inference-services/{quote(dep.namespace, safe='')}"
            f"/{quote(dep.name, safe='')}/api-token"
        )
        data = self._get(self._s.home_base, path)
        if data is None:
            return []
        if not isinstance(data, list):
            raise AieError(f"GET {path}: unexpected response")
        keys = []
        for k in data:
            try:
                expires = datetime.fromtimestamp(int(k["expiration"]) / 1000, UTC)
                created = k.get("creationTimestamp")
                keys.append(
                    ApiKey(
                        name=str(k["name"]),
                        model=dep.name,
                        project=dep.project,
                        namespace=dep.namespace,
                        status=dep.status,
                        created=datetime.fromisoformat(created.replace("Z", "+00:00"))
                        if created
                        else None,
                        expires=expires,
                    )
                )
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                log.warning("skipping a malformed key entry of %s", dep.name)
        return keys

    def project_owner(self, project: str) -> Owner | None:
        data = self._get(self._s.api_base, f"/api/v1/projects/{quote(project, safe='')}")
        owner = (data or {}).get("owner") if isinstance(data, dict) else None
        if not isinstance(owner, dict) or not owner.get("name"):
            return None
        return Owner(kind=str(owner.get("kind", "User")), name=str(owner["name"]))

    def email_of(self, username: str) -> str | None:
        if self._users is None:
            data = self._get(self._s.api_base, "/api/v1/users")
            users = data.get("users", []) if isinstance(data, dict) else []
            self._users = {
                str(u["username"]): str(u["email"])
                for u in users
                if isinstance(u, dict) and u.get("username") and u.get("email")
            }
        return self._users.get(username)


@dataclass
class Fetched:
    keys: list[ApiKey]
    errors: list[str]


def fetch_keys(client: AieClient) -> Fetched:
    """All keys of all deployments. One failing deployment does not hide the others."""
    keys: list[ApiKey] = []
    errors: list[str] = []
    for dep in client.deployments():
        try:
            keys.extend(client.keys_of(dep))
        except AieError as e:
            errors.append(f"{dep.name}: {e}")
    return Fetched(sorted(keys, key=lambda k: k.expires), errors)
