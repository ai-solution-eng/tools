from __future__ import annotations

import base64
from types import SimpleNamespace as NS

import httpx
import pytest

from aie_keywatch.aie import AieClient, AieError, Deployment, SecretTokenSource, fetch_keys
from aie_keywatch.config import Settings

HF_SECRET = "hf_SUPERSECRETVALUE"  # noqa: S105

DEPLOYMENTS = [
    {
        "id": "1",
        "name": "jaro-flux",
        "namespace": "project-user-jaro",
        "project": "user-jaro",
        "status": "Paused",
        "environment": {"HF_TOKEN": HF_SECRET},
    },
    {"name": "ministral", "namespace": "project-models", "project": "models", "status": "Ready"},
    {"nope": "no name or namespace"},
]
KEYS = [
    {
        "name": "isvc-ep-2",
        "creationTimestamp": "2026-12-21T07:31:26Z",
        "expiration": "1800430286000",
    },
    {
        "name": "isvc-ep-1",
        "creationTimestamp": "2026-12-18T11:37:51Z",
        "expiration": "1800185871000",
    },
    {"name": "bad", "expiration": "not-a-number"},
]


class Tokens:
    def __init__(self) -> None:
        self.refreshes = 0

    def get(self, refresh: bool = False) -> str:
        self.refreshes += refresh
        return "tok-2" if refresh else "tok-1"


def make(handler, tokens=None) -> AieClient:
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return AieClient(Settings(), tokens or Tokens(), http)


def router(request: httpx.Request) -> httpx.Response:
    p = request.url.path
    if p == "/api/v1/deployments":
        return httpx.Response(200, json=DEPLOYMENTS)
    if p.endswith("/ministral/api-token"):
        return httpx.Response(200, json=KEYS)
    if p.endswith("/jaro-flux/api-token"):
        return httpx.Response(500)
    if p == "/api/v1/projects/models":
        return httpx.Response(
            200, json={"name": "models", "owner": {"kind": "User", "name": "nchanduka"}}
        )
    if p.startswith("/api/v1/projects/"):
        return httpx.Response(404)
    if p == "/api/v1/users":
        return httpx.Response(
            200,
            json={
                "users": [
                    {"username": "nchanduka", "email": "n@example.com"},
                    {"username": "noemail", "email": ""},
                ]
            },
        )
    return httpx.Response(404)


def test_urls_come_from_the_domain() -> None:
    s = Settings()
    assert (s.mlis_base, s.home_base, s.api_base) == (
        "https://mlis.aie.example.com",
        "https://home.aie.example.com",
        "https://api.aie.example.com",
    )


def test_missing_domain_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KEYWATCH_DOMAIN")
    with pytest.raises(ValueError, match="domain"):
        Settings()


def test_deployments_never_keep_the_environment() -> None:
    deps = make(router).deployments()
    assert [d.name for d in deps] == ["jaro-flux", "ministral"]  # malformed entry skipped
    assert HF_SECRET not in repr(deps)
    assert set(vars(deps[0])) == {"name", "namespace", "project", "status"}


def test_keys_are_parsed_sorted_and_malformed_ones_skipped() -> None:
    client = make(router)
    keys = client.keys_of(Deployment("ministral", "project-models", "models", "Ready"))
    assert [k.name for k in keys] == ["isvc-ep-2", "isvc-ep-1"]
    assert keys[1].expires.isoformat() == "2027-01-17T11:37:51+00:00"
    assert (keys[1].project, keys[1].status) == ("models", "Ready")


def test_one_failing_deployment_does_not_hide_the_others() -> None:
    fetched = fetch_keys(make(router))
    assert [k.name for k in fetched.keys] == ["isvc-ep-1", "isvc-ep-2"]
    assert fetched.errors == [
        "jaro-flux: GET /api/v1/inference-services/project-user-jaro/jaro-flux/api-token: HTTP 500"
    ]


def test_token_is_refreshed_once_on_401() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(401 if len(seen) == 1 else 200, json=[])

    tokens = Tokens()
    assert make(handler, tokens).deployments() == []
    assert seen == ["Bearer tok-1", "Bearer tok-2"] and tokens.refreshes == 1


def test_persistent_401_raises_without_leaking_the_token() -> None:
    with pytest.raises(AieError) as e:
        make(lambda r: httpx.Response(401)).deployments()
    assert str(e.value) == "GET /api/v1/deployments: HTTP 401" and "tok-" not in str(e.value)


def test_network_errors_do_not_leak_urls_or_tokens() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"boom {request.url} {request.headers['authorization']}")

    with pytest.raises(AieError) as e:
        make(handler).deployments()
    assert str(e.value) == "GET /api/v1/deployments: ConnectError" and e.value.__cause__ is None


def test_owner_and_email_lookup() -> None:
    c = make(router)
    owner = c.project_owner("models")
    assert owner is not None and (owner.kind, owner.name) == ("User", "nchanduka")
    assert c.project_owner("ghost") is None
    assert c.email_of("nchanduka") == "n@example.com"
    assert c.email_of("noemail") is None and c.email_of("unknown") is None


def test_secret_token_source_decodes_and_rereads() -> None:
    reads = []

    class Api:
        def read_namespaced_secret(self, name: str, ns: str) -> NS:
            reads.append((name, ns))
            return NS(data={"AUTH_TOKEN": base64.b64encode(b" abc \n").decode()})

    src = SecretTokenSource(Api(), "project-user-x", "access-token")
    assert src.get() == "abc" and src.get(refresh=True) == "abc"
    assert reads == [("access-token", "project-user-x")] * 2
    with pytest.raises(AieError):
        SecretTokenSource(NS(read_namespaced_secret=lambda n, ns: NS(data={})), "a", "b").get()
