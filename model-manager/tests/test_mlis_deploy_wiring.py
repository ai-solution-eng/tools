"""Wiring tests for MLIS deployment control (main.py /api/mlis/*).

Why these exist
---------------
The client tests prove the translation; these prove the HTTP surface the UI
drives.  MLIS is stubbed at the module boundary (md.MlisClient -> the REAL
client over an httpx.MockTransport), deliberately not at the route boundary:
the writes gate, the caller-token pass-through and the MlisError->HTTP status
mapping are the code under test, so replacing them would test the mock instead
of the app.

No cluster and no network: psycopg2 is stubbed for the import, the catalog
lives in a temp dir, and every upstream request is answered by the transport.
"""

import logging
import re
import sys
import types

if "psycopg2" not in sys.modules:  # pragma: no cover - environment shim
    _pg = types.ModuleType("psycopg2")
    _pg.__path__ = []  # mark as a package so psycopg2.extras resolves
    _pg.connect = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db in tests"))
    _ext = types.ModuleType("psycopg2.extensions")
    _ext.ISOLATION_LEVEL_AUTOCOMMIT = 0
    _extras = types.ModuleType("psycopg2.extras")
    _extras.Json = lambda value: value
    sys.modules["psycopg2"] = _pg
    sys.modules["psycopg2.extensions"] = _ext
    sys.modules["psycopg2.extras"] = _extras

import json
import os
import tempfile
from dataclasses import replace

_TMP = tempfile.mkdtemp(prefix="mlis-wiring-")
os.environ.setdefault("JOB_TEMPLATE_CONFIGMAP", "test-template")
os.environ.setdefault("JOB_TEMPLATE_CONFIGMAP_NAMESPACE", "test-ns")
# The app seeds its catalog on import; without this it writes to /mnt, which is
# read-only off-cluster.
os.environ["CATALOG_PATH"] = os.path.join(_TMP, "catalog.json")

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from model_manager.app import main as md  # noqa: E402
from model_manager.app.mlis_api import MlisClient as RealMlisClient  # noqa: E402

API = "http://mlis.test:8080"
AUTH = {"Authorization": "Bearer test-token"}
PAGE_TEMPLATE = md.BASE_DIR / "templates" / "deployments.html"

DEPLOYMENTS = [
    {
        "id": "dep-1",
        "name": "qwen3.8-27b",
        "namespace": "project-user-x",
        "project": "user-x",
        "model": "qwen3.8-27b.v16",
        "status": "Ready",
        "goalStatus": "Ready",
        "state": {
            "endpoint": "https://qwen.example/predict",
            "trafficPercentage": 100,
            "nativeAppName": "qwen-predictor-00001",
            "failureInfo": [],
        },
        "autoScaling": {"minReplicas": 1, "maxReplicas": 2},
        "security": {"authenticationRequired": True},
    },
    {"id": "dep-2", "name": "not-in-catalog", "model": "not-in-catalog.v1"},
]

CREATE_BODY = {
    "model_id": "model-uuid",
    "model": "qwen3.8-27b.v16",
    "name": "qwen-38-27b",
    "namespace": "project-user-x",
    "project": "user-x",
    "authentication_required": False,
    "auto_scaling": {"min_replicas": 1, "max_replicas": 2, "metric": "rps", "target": 0},
    "canary_traffic_percent": 100,
    "goal_status": "Ready",
    "environment": {"HF_HOME": "/mnt/hf"},
    "arguments": ["--max-model-len", "8192"],
    "pipeline_parallel_size": 2,
}


class Upstream:
    """A stand-in MLIS that records every request and answers from `handler`.

    Recording is what makes the gate tests real: a 403 that still reached the
    transport is not a refusal.
    """

    def __init__(self):
        self.calls = []
        self.handler = lambda request: httpx.Response(200, json={})

    def __call__(self, request):
        self.calls.append(request)
        return self.handler(request)

    @property
    def bodies(self):
        """Decoded JSON bodies of the recorded requests (None for body-less calls)."""
        return [json.loads(call.content) if call.content else None for call in self.calls]


def _json(payload, status=200):
    return lambda request: httpx.Response(status, json=payload)


def _wire(monkeypatch, upstream, *, writes=True, enabled=True, api_url=API):
    """Point the app at a fake MLIS while keeping the real client in the path.

    Patching md.MlisClient (not the route helpers) leaves the writes gate, the
    caller-token pass-through and the MlisError -> HTTP status mapping under
    test -- those are exactly the parts a unit test of mlis_api.py cannot see.
    """
    monkeypatch.setattr(md, "MLIS", replace(md.MLIS, enabled=enabled, api_url=api_url, writes_enabled=writes))

    def factory(config, token, transport=None, read_token=""):
        return RealMlisClient(config, token, transport=httpx.MockTransport(upstream), read_token=read_token)

    monkeypatch.setattr(md, "MlisClient", factory)
    return upstream


@pytest.fixture()
def client():
    return TestClient(md.app)


@pytest.fixture()
def upstream():
    return Upstream()


@pytest.fixture()
def catalog_entry():
    """One seeded catalog row for the join, removed afterwards.

    The catalog is process-wide and file-backed, so a leaked row would make a
    later "unmatched" assertion pass for the wrong reason.
    """
    entry = md.catalog.add({"name": "qwen3.8-27b"})
    try:
        yield entry
    finally:
        md.catalog.remove(entry["catalog_id"])


# ---------------------------------------------------------------------------
# GET /api/mlis/status -- the page banner, always 200
# ---------------------------------------------------------------------------


def test_status_reports_a_reachable_mlis(client, monkeypatch, upstream):
    upstream.handler = _json({"deployments": [{"id": "dep-1"}, {"id": "dep-2"}, {"id": "dep-3"}]})
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/status", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is True
    assert body["configured"] is True
    assert body["api_url"] == API
    assert body["writes_enabled"] is True
    assert body["token_source"] == "caller"
    assert body["token_present"] is True
    assert body["reachable"] is True
    assert body["deployment_count"] == 3
    assert body["error"] == ""
    assert body["hint"] == ""
    # The banner is visible to anyone who can load the page: it must never
    # echo the bearer token it used.
    assert "test-token" not in response.text
    assert upstream.calls[0].headers["authorization"] == "Bearer test-token"


def test_status_reports_an_unreachable_mlis_without_failing(client, monkeypatch, upstream):
    # The probe is the page banner: an unreachable MLIS must still answer 200
    # with the reason and the value to change, or the page shows nothing.

    def boom(request):
        raise httpx.ConnectError("connection refused")

    upstream.handler = boom
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/status", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["reachable"] is False
    assert API in body["error"]
    assert "mlis.apiUrl" in body["hint"]
    assert body["deployment_count"] is None


@pytest.mark.parametrize("cfg", [{"enabled": False}, {"api_url": ""}], ids=["disabled", "no-url"])
def test_status_explains_why_it_is_not_configured(client, monkeypatch, upstream, cfg):
    # "Configured" is the gate the Deployments tab keys on; a false must come
    # with the two values that turn it true.
    _wire(monkeypatch, upstream, **cfg)
    response = client.get("/api/mlis/status", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is False
    assert body["reachable"] is False
    assert body["error"]
    assert "mlis." in body["hint"]
    assert upstream.calls == []


def test_status_without_a_token_says_so_and_never_calls_mlis(client, monkeypatch, upstream):
    # No caller token means there is nothing to authenticate with; asking MLIS
    # anyway would just trade one 401 for another.
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/status")
    assert response.status_code == 200
    body = response.json()
    assert body["token_present"] is False
    assert body["reachable"] is False
    assert "token" in body["error"].lower()
    assert upstream.calls == []


# ---------------------------------------------------------------------------
# GET /api/mlis/priority-classes -- the picker's options
# ---------------------------------------------------------------------------


def test_priority_classes_are_returned_for_the_picker(client, monkeypatch):
    async def classes():
        # The client sorts; the route returns the list unchanged.
        return [
            {"name": "model-manager-gpu-low-priority", "value": 7000, "description": "low"},
            {"name": "mlis-gpu", "value": 9000, "description": ""},
            {"name": "model-manager-gpu-high-priority", "value": 10000, "description": "high"},
        ]

    monkeypatch.setattr(md.k8s_client, "list_priority_classes", classes)
    response = client.get("/api/mlis/priority-classes")
    assert response.status_code == 200
    assert [c["name"] for c in response.json()["classes"]] == [
        "model-manager-gpu-low-priority",
        "mlis-gpu",
        "model-manager-gpu-high-priority",
    ]


def test_priority_classes_k8s_client_sorts_by_value():
    # The route passes the client's order through; the client is what sorts.
    import asyncio
    from types import SimpleNamespace

    from model_manager.app.k8s import K8sClient

    def item(name, value, description=""):
        return SimpleNamespace(metadata=SimpleNamespace(name=name), value=value, description=description)

    k8s = K8sClient("", "")
    k8s._scheduling = SimpleNamespace(
        list_priority_class=lambda: SimpleNamespace(
            items=[
                item("model-manager-gpu-high-priority", 10000),
                item("model-manager-gpu-low-priority", 7000),
                item("mlis-gpu", 9000),
            ]
        )
    )
    classes = asyncio.run(k8s.list_priority_classes())
    assert [c["name"] for c in classes] == [
        "model-manager-gpu-low-priority",
        "mlis-gpu",
        "model-manager-gpu-high-priority",
    ]
    assert classes[0] == {"name": "model-manager-gpu-low-priority", "value": 7000, "description": ""}


def test_priority_classes_reports_a_denied_list(client, monkeypatch):
    from kubernetes.client.rest import ApiException

    async def denied():
        raise ApiException(status=403, reason="Forbidden")

    monkeypatch.setattr(md.k8s_client, "list_priority_classes", denied)
    response = client.get("/api/mlis/priority-classes")
    assert response.status_code == 403
    assert "Forbidden" in response.json()["detail"]


# ---------------------------------------------------------------------------
# GET /api/mlis/deployments -- inventory + catalog join
# ---------------------------------------------------------------------------


def test_deployments_list_is_normalized_for_the_table(client, monkeypatch, upstream):
    upstream.handler = _json({"deployments": DEPLOYMENTS})
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/deployments", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["api_url"] == API
    assert [item["id"] for item in body["deployments"]] == ["dep-1", "dep-2"]
    first = body["deployments"][0]
    assert first["model_name"] == "qwen3.8-27b"
    assert first["endpoint"] == "https://qwen.example/predict"
    assert first["traffic_percentage"] == 100.0
    assert first["min_replicas"] == 1
    assert first["max_replicas"] == 2
    assert first["authentication_required"] is True
    assert first["goal_status"] == "Ready"


def test_deployments_join_the_catalog_by_packaged_model_name(client, monkeypatch, upstream, catalog_entry):
    # The catalog row is the only place that knows the tested recipe, so the
    # table links a live deployment back to it.  The join strips the .v<N>
    # suffix because the catalog keys on the name, not the MLIS version.
    upstream.handler = _json({"deployments": DEPLOYMENTS})
    _wire(monkeypatch, upstream)
    deployments = client.get("/api/mlis/deployments", headers=AUTH).json()["deployments"]
    matched, unmatched = deployments
    assert matched["catalog_id"] == catalog_entry["catalog_id"]
    assert matched["catalog_name"] == "qwen3.8-27b"
    # Unmatched stays empty rather than rendering a dangling link.
    assert unmatched["catalog_id"] == ""
    assert unmatched["catalog_name"] == ""


def test_deployments_resolve_the_packaged_model_id_to_a_name(client, monkeypatch, upstream, catalog_entry):
    """The live API sends the packaged-model ID; the table must show the name.

    On G2 the deployment model field came back as a UUID, which made the Model
    column unreadable and left every catalog join unmatched. The models list is
    the only id -> name mapping available, so the list route resolves through it.
    """
    uuid = "fec15c63-fdf0-41dd-a518-b650d2d2ed1a"
    deployment = dict(DEPLOYMENTS[0], model=uuid)

    def handler(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": [{"id": uuid, "name": "qwen3.8-27b", "version": 16}]})
        return httpx.Response(200, json={"deployments": [deployment]})

    upstream.handler = handler
    _wire(monkeypatch, upstream)
    [item] = client.get("/api/mlis/deployments", headers=AUTH).json()["deployments"]
    assert item["model_id"] == uuid
    assert item["model_name"] == "qwen3.8-27b"
    assert item["model_version"] == 16
    assert item["catalog_id"] == catalog_entry["catalog_id"]


def test_deployments_survive_a_models_list_failure(client, monkeypatch, upstream):
    """A models outage must degrade the names, not empty the deployments table.

    The models list is an enrichment: if it fails the page still has to show
    what is running, because that is what an operator opens the page to see.
    """

    def handler(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(500, json={"detail": "models are down"})
        return httpx.Response(200, json={"deployments": DEPLOYMENTS})

    upstream.handler = handler
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/deployments", headers=AUTH)
    assert response.status_code == 200
    assert len(response.json()["deployments"]) == 2


def test_update_can_switch_the_packaged_model(client, monkeypatch, upstream):
    # The edit dialog sends model_id; MLIS takes it in the model field.
    _update_upstream(upstream, result={"id": "dep-1", "model": "pm-2"})
    _wire(monkeypatch, upstream)
    response = client.put("/api/mlis/deployments/dep-1", json={"model_id": "pm-2"}, headers=AUTH)
    assert response.status_code == 200
    body = upstream.bodies[-1]
    assert body["model"] == "pm-2"
    assert body["namespace"] == "project-user-x"


def test_edit_dialog_can_send_environment_and_arguments(client, monkeypatch, upstream):
    # The edit dialog diffs against what it opened with, so only the changed
    # keys are asked for; the rest of the body is the current object echoed back.
    _update_upstream(upstream)
    _wire(monkeypatch, upstream)
    response = client.put(
        "/api/mlis/deployments/dep-1",
        json={"environment": {"A": "1"}, "arguments": ["--x"]},
        headers=AUTH,
    )
    assert response.status_code == 200
    body = upstream.bodies[-1]
    assert body["environment"] == {"A": "1"}
    assert body["arguments"] == ["--x"]
    assert body["namespace"] == "project-user-x"


def test_deployment_without_a_state_block_still_renders(client, monkeypatch, upstream):
    # A deployment that has not reconciled yet has no state row; a KeyError
    # here would 500 the whole table instead of showing one row with blanks.
    upstream.handler = _json({"deployments": [{"id": "dep-3", "name": "new", "model": "new.v1"}]})
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/deployments", headers=AUTH)
    assert response.status_code == 200
    item = response.json()["deployments"][0]
    assert item["endpoint"] == ""
    assert item["traffic_percentage"] is None
    assert item["failure_info"] == []


def test_deployments_are_503_when_mlis_is_not_configured(client, monkeypatch, upstream):
    _wire(monkeypatch, upstream, enabled=False)
    response = client.get("/api/mlis/deployments", headers=AUTH)
    assert response.status_code == 503
    assert "not configured" in response.json()["detail"]
    assert upstream.calls == []


def test_deployments_are_401_without_a_token(client, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/deployments")
    assert response.status_code == 401
    assert "token" in response.json()["detail"].lower()
    assert upstream.calls == []


def test_an_upstream_failure_maps_to_502(client, monkeypatch, upstream):
    # An MLIS 500 is not an app 500: the status must say "upstream", and the
    # detail must carry MLIS own explanation.
    upstream.handler = _json({"detail": "controller unavailable"}, status=500)
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/deployments", headers=AUTH)
    assert response.status_code == 502
    assert "controller unavailable" in response.json()["detail"]


# ---------------------------------------------------------------------------
# GET /api/mlis/models -- the deploy dialog target picker
# ---------------------------------------------------------------------------


def test_models_are_normalized_for_the_deploy_dialog(client, monkeypatch, upstream):
    upstream.handler = _json(
        [
            {
                "id": "m1",
                "name": "qwen3.8-27b",
                "version": 16,
                "image": "registry.example/qwen:16",
                "project": "user-x",
            }
        ]
    )
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/models", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {
        "models": [
            {
                "id": "m1",
                "name": "qwen3.8-27b",
                "version": 16,
                "image": "registry.example/qwen:16",
                "project": "user-x",
                "description": "",
                "last_modified": None,
            }
        ]
    }
    assert str(upstream.calls[0].url) == f"{API}/api/v1/models"


# ---------------------------------------------------------------------------
# POST /api/mlis/deployments -- create (writes gate)
# ---------------------------------------------------------------------------


def test_create_sends_the_camel_case_body_upstream(client, monkeypatch, upstream):
    # The app speaks snake_case, MLIS speaks camelCase; this is the one place
    # that translation is observable end to end.
    upstream.handler = _json({"id": "dep-9", "name": "qwen3.8-27b", "model": "model-uuid"}, status=201)
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/deployments", json=CREATE_BODY, headers=AUTH)
    assert response.status_code == 201
    assert response.json()["deployment"]["id"] == "dep-9"
    request = upstream.calls[0]
    assert request.method == "POST"
    assert str(request.url) == f"{API}/api/v1/deployments"
    sent = upstream.bodies[0]
    assert sent["name"] == "qwen-38-27b"
    assert sent["namespace"] == "project-user-x"
    # PCAI 1.10 MLIS rejects an explicit project on create ("assigning a
    # resource to project ... is not supported. Omit the project
    # specification"), and it derives the project from the namespace anyway,
    # so a project that only restates the namespace never reaches the wire.
    assert "project" not in sent
    # model_id wins over the name: only the id pins WHICH version deploys.
    assert sent["model"] == "model-uuid"
    assert sent["security"] == {"authenticationRequired": False}
    assert sent["autoScaling"] == {"minReplicas": 1, "maxReplicas": 2, "metric": "rps", "target": 0}
    assert sent["canaryTrafficPercent"] == 100
    # MLIS's reader parses integer literals only, so the raw bytes must carry
    # no float literal for either number: 0.0 there is a parse error, not a
    # bad value, and it reads as 'expected comma after object element'.
    assert b'"target":0.0' not in request.content
    assert b'"canaryTrafficPercent":100.0' not in request.content
    assert sent["goalStatus"] == "Ready"
    assert sent["environment"] == {"HF_HOME": "/mnt/hf"}
    assert sent["arguments"] == ["--max-model-len", "8192"]
    assert sent["pipelineParallelSize"] == 2
    # The internal spelling must not leak upstream.
    assert "auto_scaling" not in sent
    assert "goal_status" not in sent


def test_create_passes_the_priority_class_name_upstream(client, monkeypatch, upstream):
    upstream.handler = _json({"id": "dep-9", "name": "qwen-38-27b", "model": "model-uuid"}, status=201)
    _wire(monkeypatch, upstream)
    body = {**CREATE_BODY, "priority_class_name": "model-manager-gpu-high-priority"}
    response = client.post("/api/mlis/deployments", json=body, headers=AUTH)
    assert response.status_code == 201
    assert upstream.bodies[0]["priorityClassName"] == "model-manager-gpu-high-priority"


def test_create_rejects_a_missing_name(client, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/deployments", json={"model_id": "m1", "namespace": "ns"}, headers=AUTH)
    assert response.status_code == 400
    assert "name is required" in response.json()["detail"]
    assert upstream.calls == []


def test_create_rejects_a_fractional_target(client, monkeypatch, upstream):
    # MLIS cannot parse a fractional number at all, so the app refuses it with
    # the field named instead of sending a body MLIS reads as malformed JSON.
    _wire(monkeypatch, upstream)
    body = {**CREATE_BODY, "auto_scaling": {"min_replicas": 1, "max_replicas": 2, "target": 0.5}}
    response = client.post("/api/mlis/deployments", json=body, headers=AUTH)
    assert response.status_code == 400
    assert "autoscaling target must be a whole number" in response.json()["detail"]
    assert upstream.calls == []


def test_required_gpus_reads_the_catalog_entry():
    # The catalog entry is the only place that records how many GPUs the recipe
    # reserves; the deployment's model string is "<entry name>.v<N>".
    entry = md.catalog.add({"name": "preflight-model", "resource_request_gpu": "4"})
    try:
        assert md._required_gpus({"model": "preflight-model.v7"}) == 4
        assert md._required_gpus({"model": "unknown-model.v1"}) == 0
    finally:
        md.catalog.remove(entry["catalog_id"])


def test_create_refuses_a_project_with_no_gpus_free(client, monkeypatch, upstream):
    # MLIS accepts the deployment and the controller's pod is refused by the
    # namespace quota: empty namespace, no failure text in the table.  Both
    # halves are known before the call, so the deploy is refused here.
    _wire(monkeypatch, upstream)
    monkeypatch.setattr(md, "_required_gpus", lambda spec: 4)

    async def quota(namespace):
        return [{"name": "project-quotas", "hard": {"requests.nvidia.com/gpu": "0"}, "used": {}}]

    monkeypatch.setattr(md.k8s_client, "read_resource_quota", quota)
    response = client.post("/api/mlis/deployments", json=CREATE_BODY, headers=AUTH)
    assert response.status_code == 400
    assert "0 GPU(s) free" in response.json()["detail"]
    assert upstream.calls == []


def test_create_allows_a_project_with_enough_gpus(client, monkeypatch, upstream):
    upstream.handler = _json({"id": "dep-9"}, status=201)
    _wire(monkeypatch, upstream)
    monkeypatch.setattr(md, "_required_gpus", lambda spec: 4)

    async def quota(namespace):
        return [
            {
                "name": "project-quotas",
                "hard": {"requests.nvidia.com/gpu": "8"},
                "used": {"requests.nvidia.com/gpu": "4"},
            }
        ]

    monkeypatch.setattr(md.k8s_client, "read_resource_quota", quota)
    response = client.post("/api/mlis/deployments", json=CREATE_BODY, headers=AUTH)
    assert response.status_code == 201
    assert upstream.calls != []


def test_create_fails_open_when_the_quota_cannot_be_read(client, monkeypatch, upstream):
    # A quota this app cannot read must never block a deploy.
    upstream.handler = _json({"id": "dep-9"}, status=201)
    _wire(monkeypatch, upstream)
    monkeypatch.setattr(md, "_required_gpus", lambda spec: 4)

    async def quota(namespace):
        raise md.ApiException(status=403)

    monkeypatch.setattr(md.k8s_client, "read_resource_quota", quota)
    response = client.post("/api/mlis/deployments", json=CREATE_BODY, headers=AUTH)
    assert response.status_code == 201


def test_create_rejects_a_name_that_is_not_a_dns_label(client, monkeypatch, upstream):
    # A trailing dash is the mistake that produced a deployment MLIS accepted
    # and the controller could never create; it is a 400 here, before the call.
    _wire(monkeypatch, upstream)
    body = {**CREATE_BODY, "name": "deepseek-v41-flash-"}
    response = client.post("/api/mlis/deployments", json=body, headers=AUTH)
    assert response.status_code == 400
    assert "lowercase letters, digits and dashes" in response.json()["detail"]
    assert upstream.calls == []


def test_create_rejects_a_non_object_body(client, monkeypatch, upstream):
    # A JSON array would blow up inside the payload builder as an AttributeError
    # (a 500); the route must answer 400 with what the body has to be.
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/deployments", json=[1, 2], headers=AUTH)
    assert response.status_code == 400
    assert "JSON object" in response.json()["detail"]
    malformed = client.post("/api/mlis/deployments", content=b"{", headers={**AUTH, "Content-Type": "application/json"})
    assert malformed.status_code == 400
    assert "JSON" in malformed.json()["detail"]
    assert upstream.calls == []


def test_create_is_403_when_writes_are_disabled(client, monkeypatch, upstream):
    # The writes gate is the destructive-action gate: it must refuse before
    # any request is made and name the value that opens it.
    _wire(monkeypatch, upstream, writes=False)
    response = client.post("/api/mlis/deployments", json=CREATE_BODY, headers=AUTH)
    assert response.status_code == 403
    assert "writes are disabled" in response.json()["detail"]
    assert "mlis.writes.enabled" in response.json()["detail"]
    assert upstream.calls == []


def test_create_is_401_without_a_token(client, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/deployments", json=CREATE_BODY)
    assert response.status_code == 401
    assert "token" in response.json()["detail"].lower()
    assert upstream.calls == []


# ---------------------------------------------------------------------------
# PUT /api/mlis/deployments/{id} -- partial update (pause/scale/canary)
# ---------------------------------------------------------------------------


def _update_upstream(upstream, *, current=None, result=None):
    """Serve the list GET and the update PUT from one handler.

    The update path reads the current object first (it echoes it back to MLIS,
    which treats this PUT as a full document), so a handler that answers every
    request with the same JSON would 404 on that lookup.
    """
    current = dict(current or DEPLOYMENTS[0])
    result = dict(result or {"id": current["id"]})

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"deployments": [current]})
        return httpx.Response(200, json=result)

    upstream.handler = handler
    return upstream


def test_update_pause_echoes_the_current_object(client, monkeypatch, upstream):
    # This PUT is a full-document update on the server side: a body that omits
    # the namespace is rejected with "Changing the deployment namespace is not
    # supported".  So the current object is echoed back and only goalStatus
    # differs -- which is also what keeps the autoscaling policy intact.
    _update_upstream(upstream, result={"id": "dep-1", "goalStatus": "Paused"})
    _wire(monkeypatch, upstream)
    response = client.put("/api/mlis/deployments/dep-1", json={"goal_status": "Paused"}, headers=AUTH)
    assert response.status_code == 200
    assert response.json()["deployment"]["goal_status"] == "Paused"
    request = upstream.calls[-1]
    assert request.method == "PUT"
    assert str(request.url) == f"{API}/api/v1/deployments/dep-1"
    body = upstream.bodies[-1]
    assert body["goalStatus"] == "Paused"
    # The identity fields must be present and equal, or the server reads them as
    # a change; everything the caller did not touch is echoed verbatim.
    assert body["name"] == "qwen3.8-27b"
    assert body["namespace"] == "project-user-x"
    assert body["model"] == "qwen3.8-27b.v16"
    assert body["autoScaling"] == {"minReplicas": 1, "maxReplicas": 2}
    assert body["security"] == {"authenticationRequired": True}


def test_update_keeps_a_zero_canary(client, monkeypatch, upstream):
    # 0 is falsy: an `if canary` in the payload builder makes it impossible to
    # drain a canary back to zero traffic, which is the whole point of canary.
    _update_upstream(upstream)
    _wire(monkeypatch, upstream)
    response = client.put("/api/mlis/deployments/dep-1", json={"canary_traffic_percent": 0}, headers=AUTH)
    assert response.status_code == 200
    body = upstream.bodies[-1]
    assert body["canaryTrafficPercent"] == 0
    assert body["namespace"] == "project-user-x"


def test_update_sets_priority_and_echoes_the_rest_of_the_document(client, monkeypatch, upstream):
    current = {**DEPLOYMENTS[0], "priorityClassName": "", "nodeSelectors": {}}
    _update_upstream(upstream, current=current, result={**current, "priorityClassName": "model-manager-gpu-low-priority"})
    _wire(monkeypatch, upstream)
    response = client.put(
        "/api/mlis/deployments/dep-1",
        json={"priority_class_name": "model-manager-gpu-low-priority"},
        headers=AUTH,
    )
    assert response.status_code == 200
    assert response.json()["deployment"]["priority_class_name"] == "model-manager-gpu-low-priority"
    body = upstream.bodies[-1]
    assert body["priorityClassName"] == "model-manager-gpu-low-priority"
    assert body["namespace"] == "project-user-x"
    assert body["autoScaling"] == {"minReplicas": 1, "maxReplicas": 2}


def test_update_rejects_an_empty_body(client, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.put("/api/mlis/deployments/dep-1", json={}, headers=AUTH)
    assert response.status_code == 400
    assert "no supported fields" in response.json()["detail"]
    assert upstream.calls == []


@pytest.mark.parametrize("deployment_id", ["bad*id", "-leading-dash", "with space"])
def test_update_rejects_an_invalid_deployment_id(client, monkeypatch, upstream, deployment_id):
    # The id is interpolated into an upstream URL path; anything outside the
    # safe alphabet is refused before it can become a traversal.
    _wire(monkeypatch, upstream)
    response = client.put(f"/api/mlis/deployments/{deployment_id}", json={"goal_status": "Ready"}, headers=AUTH)
    assert response.status_code == 400
    assert "invalid deployment id" in response.json()["detail"]
    assert upstream.calls == []


def test_update_is_403_when_writes_are_disabled(client, monkeypatch, upstream):
    _wire(monkeypatch, upstream, writes=False)
    response = client.put("/api/mlis/deployments/dep-1", json={"goal_status": "Paused"}, headers=AUTH)
    assert response.status_code == 403
    assert upstream.calls == []


# ---------------------------------------------------------------------------
# DELETE /api/mlis/deployments/{id}
# ---------------------------------------------------------------------------


def test_delete_returns_the_id(client, monkeypatch, upstream):
    upstream.handler = lambda request: httpx.Response(204)
    _wire(monkeypatch, upstream)
    response = client.delete("/api/mlis/deployments/dep-1", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "id": "dep-1"}
    assert upstream.calls[0].method == "DELETE"
    assert str(upstream.calls[0].url) == f"{API}/api/v1/deployments/dep-1"


def test_delete_is_403_when_writes_are_disabled(client, monkeypatch, upstream):
    _wire(monkeypatch, upstream, writes=False)
    response = client.delete("/api/mlis/deployments/dep-1", headers=AUTH)
    assert response.status_code == 403
    assert "mlis.writes.enabled" in response.json()["detail"]
    assert upstream.calls == []


def test_delete_rejects_an_invalid_deployment_id(client, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.delete("/api/mlis/deployments/bad*id", headers=AUTH)
    assert response.status_code == 400
    assert upstream.calls == []


# ---------------------------------------------------------------------------
# GET /deployments -- the page the UI zone builds
# ---------------------------------------------------------------------------


def test_deployments_page_renders_the_inventory_hooks(client, monkeypatch):
    # The page is the seam between this zone and the ui zone: the nav link plus
    # the element ids its script binds to.  The template is ui-owned and may not
    # exist while the feature is being built, so guard on it rather than fail on
    # a missing file.
    if not PAGE_TEMPLATE.is_file():
        pytest.skip("templates/deployments.html not written yet (ui zone)")
    monkeypatch.setattr(md, "MLIS", replace(md.MLIS, enabled=True, api_url=API))
    response = client.get("/deployments")
    assert response.status_code == 200, response.text
    body = response.text
    assert 'href="/deployments"' in body
    for element_id in (
        "mlis-banner",
        "mlis-table",
        "mlis-readonly",
        "deploy-btn",
        "deploy-priority",
        "priority-modal",
        "priority-class",
    ):
        assert f'id="{element_id}"' in body, element_id
    assert "deployments.js" in body


def test_catalog_prefill_does_not_copy_the_model_recipe_into_the_deployment():
    # The entry's arguments/environment already travelled into the packaged
    # model at push time.  The deployment's own fields are ADDITIONS to that
    # recipe (MLIS's Advanced tab appends them to the service command line),
    # so prefilling them from the entry would send every flag twice.
    if not PAGE_TEMPLATE.is_file():
        pytest.skip("templates/deployments.html not written yet (ui zone)")
    script = (md.BASE_DIR / "static" / "deployments.js").read_text(encoding="utf-8")
    prefill = script[script.index("function prefillFromEntry") :]
    prefill = prefill[: prefill.index("\n}")]
    assert "deployArgs" not in prefill
    assert "deployEnv" not in prefill


def test_deploy_dialog_never_derives_the_project_from_the_namespace():
    """The Project field is a pass-through, and empty means "omit it".

    MLIS files a deployment under the project of its namespace, and PCAI 1.10
    rejects an explicit project on create ("assigning a resource to project
    <name> is not supported. Omit the project specification").  The dialog used
    to prefill Project from the namespace AND re-derive it on submit, so clearing
    the field changed nothing -- the deployment still failed.  Pin that the field
    is only ever sent as typed (the server drops a value that merely restates the
    namespace, so a stale cached script cannot break the deploy either).
    """
    if not PAGE_TEMPLATE.is_file():
        pytest.skip("templates/deployments.html not written yet (ui zone)")
    script = (md.BASE_DIR / "static" / "deployments.js").read_text(encoding="utf-8")
    assert "const project = deployProject.value.trim();" in script
    assert "derivedProject" not in script
    assert "deployNamespace.addEventListener" not in script
    page = PAGE_TEMPLATE.read_text(encoding="utf-8")
    assert "defaults to the namespace minus project-" not in page
    assert 'placeholder="leave empty"' in page
    # The fields themselves stay: they mirror MLIS's Advanced tab, as additions.
    page = PAGE_TEMPLATE.read_text(encoding="utf-8")
    assert "Arguments to add (one per line)" in page
    assert "Environment to add (KEY=VALUE per line)" in page


def test_deployments_table_columns_are_sortable(client, monkeypatch):
    """Nine sortable headers, and Actions deliberately is not one.

    deployments.js binds on data-sort and writes aria-sort back onto the th, so
    renaming a key here silently disables that column: the click handler skips
    keys it does not know. Actions has nothing to order by, so it stays a plain
    header.
    """
    monkeypatch.setattr(md, "MLIS", replace(md.MLIS, enabled=True, api_url=API))
    body = client.get("/deployments").text
    assert re.findall(r'data-sort="([a-z]+)"', body) == [
        "name",
        "model",
        "project",
        "status",
        "auth",
        "endpoint",
        "replicas",
        "canary",
        "priority",
    ]
    # aria-sort starts at "none" in the markup; deployments.js flips the active
    # column on load and on every click.
    assert body.count('aria-sort="none"') == 9
    assert "<th>Actions</th>" in body


def test_priority_controls_are_wired_into_the_deploy_and_row_dialogs():
    # Both entry points carry priority: the deploy form (initial class) and the
    # per-row Priority dialog (change/clear); the server payload uses the
    # snake_case spelling and only the client knows the input ids.
    script = (md.BASE_DIR / "static" / "deployments.js").read_text(encoding="utf-8")
    assert "PRIORITY_CLASSES_URL" in script
    assert "MLIS_DEFAULT_PRIORITY_CLASS = 'mlis-gpu'" in script
    assert "priority_class_name: deployPriority.value" in script
    assert "priority_class_name: value" in script
    assert "openPriority(dep)" in script
    page = PAGE_TEMPLATE.read_text(encoding="utf-8")
    assert 'id="deploy-priority"' in page
    assert 'id="priority-class"' in page
    assert 'id="priority-modal"' in page


# ---------------------------------------------------------------------------
# POST /api/mlis/deployments/{id}/probe -- "will my token get through?"
#
# The probe is read-only: it mints nothing, stores nothing, and reports the
# status code it got.  These tests stub the probe itself (its own behaviour is
# covered in test_mlis_api.py) and check the routing, the candidate order and
# the gates.
# ---------------------------------------------------------------------------


@pytest.fixture()
def probed(monkeypatch):
    """Capture every probe call instead of making a network request."""
    calls = []

    async def fake_probe(url, token, **kwargs):
        calls.append({"url": url, "token": token, "kwargs": kwargs})
        return {"url": url, "attempts": [], "verdict": "authenticated", "detail": "ok"}

    monkeypatch.setattr(md, "probe_endpoint", fake_probe)
    return calls


def test_probe_uses_the_in_cluster_service_first(client, monkeypatch, upstream, probed):
    # The app pod egresses through the corporate proxy and the serving hostname
    # is not in no_proxy, so the reported URL can fail for reasons unrelated to
    # the token.  The deterministic KServe service name is tried first.
    _update_upstream(upstream)
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/deployments/dep-1/probe", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["verdict"] == "authenticated"
    assert probed[0]["url"] == "http://qwen3.8-27b-predictor.project-user-x.svc.cluster.local"
    assert probed[0]["token"] == "test-token"


def test_probe_falls_back_to_the_reported_endpoint(client, monkeypatch, upstream, probed):
    # An in-cluster miss must not end the probe: the MLIS-reported URL is the
    # second candidate.
    async def fake_probe(url, token, **kwargs):
        probed.append({"url": url})
        if "svc.cluster.local" in url:
            return {"url": url, "attempts": [], "verdict": "unreachable", "detail": "no route"}
        return {"url": url, "attempts": [], "verdict": "authenticated", "detail": "ok"}

    monkeypatch.setattr(md, "probe_endpoint", fake_probe)
    _update_upstream(upstream)
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/deployments/dep-1/probe", headers=AUTH)
    assert response.status_code == 200
    assert [call["url"] for call in probed] == [
        "http://qwen3.8-27b-predictor.project-user-x.svc.cluster.local",
        "https://qwen.example/predict",
    ]


def test_probe_is_401_without_a_token(client, monkeypatch, upstream, probed):
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/deployments/dep-1/probe")
    assert response.status_code == 401
    assert probed == []


def test_probe_is_409_when_there_is_nothing_to_call(client, monkeypatch, upstream, probed):
    # A paused deployment has no endpoint, and the probe must say so rather than
    # reporting a connection failure.
    current = {"id": "dep-9", "name": "", "namespace": "", "status": "Paused"}
    _update_upstream(upstream, current=current)
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/deployments/dep-9/probe", headers=AUTH)
    assert response.status_code == 409
    assert "no endpoint" in response.json()["detail"]
    assert probed == []


def test_deployments_script_is_cache_busted(client, monkeypatch):
    """The ?v= query string must carry a real content hash, not an empty one.

    A blank hash is exactly the pre-1.x bug the hashing exists to prevent: the
    browser keeps the old deployments.js after an upgrade and the page silently
    binds to element ids that no longer exist.  ASSET_NAMES is the only place
    that decides, so this test fails the moment a new static file is referenced
    by a template but forgotten there.
    """
    monkeypatch.setattr(md, "MLIS", replace(md.MLIS, enabled=True, api_url=API))
    body = client.get("/deployments").text
    match = re.search(r"deployments\.js\?v=([0-9a-f]+)", body)
    assert match, "deployments.js is referenced without a cache-busting hash"
    assert match.group(1) != "0" * len(match.group(1)), "the hash is the missing-file placeholder"


# ---------------------------------------------------------------------------
# Per-endpoint API tokens
# ---------------------------------------------------------------------------
#
# The mint itself is unit-tested in tests/test_endpoint_tokens.py; these cover
# the HTTP contract: the gate, the admin check, resolving the deployment, and
# the one rule that matters most -- the token comes back once and never reaches
# a log line.


class FakeEndpointTokens:
    """The token service's surface, so these tests never touch Kubernetes."""

    def __init__(self):
        self.minted: list[tuple] = []
        self.revoked: list[str] = []
        self.listed: list[tuple] = []
        self.pruned: list[bool] = []

    async def mint(self, name, namespace, days=None):
        self.minted.append((name, namespace, days))
        return {
            "token": "tok-secret-value",
            "service_account": "isvc-ep-123",
            "resource": f"{name}-predictor-{namespace}",
            "policy": "sa-isvc-ep-123",
            "binding": "sa-isvc-ep-123-sa-ui-isvc-ep-123",
            "days": 30,
            "expires_at_ms": 1798983203000,
            "expires_at": "2027-01-03T13:33:23+00:00",
            "namespace": namespace,
        }

    async def list_for(self, name, namespace):
        self.listed.append((name, namespace))
        return [{"service_account": "isvc-ep-123", "expires_at": "2027-01-03T13:33:23+00:00"}]

    async def revoke(self, sa_name):
        self.revoked.append(sa_name)
        return {"service_account": sa_name, "deleted": [sa_name]}

    async def prune_expired(self, *, dry_run=True):
        self.pruned.append(dry_run)
        return {"dry_run": dry_run, "expired": [], "deleted": []}


ADMIN = {"X-Auth-Request-Preferred-Username": "andrew-bydlon"}


@pytest.fixture()
def token_service(monkeypatch):
    """Enable endpoint tokens with one admin, and swap in the fake service."""
    monkeypatch.setattr(md, "ENDPOINT_TOKENS", replace(md.ENDPOINT_TOKENS, enabled=True))
    monkeypatch.setattr(md, "ENDPOINT_TOKEN_ADMINS", ["andrew-bydlon"])
    monkeypatch.setattr(md, "ENDPOINT_TOKEN_ADMIN_GROUPS", [])
    fake = FakeEndpointTokens()
    monkeypatch.setattr(md, "endpoint_tokens", fake)
    return fake


def test_endpoint_token_config_reports_the_gate_without_auth(client):
    # The page has to know whether to offer the action before it asks for
    # anything else, and the answer carries no secret.
    body = client.get("/api/endpoint-tokens/config").json()
    assert body["enabled"] is False
    assert body["default_days"] == 30
    assert body["max_days"] == 365
    assert body["service_account_namespace"] == "ui"


def test_endpoint_token_routes_are_503_when_the_feature_is_off(client):
    response = client.get("/api/endpoint-tokens?deployment_id=dep-1", headers={**AUTH, **ADMIN})
    assert response.status_code == 503
    assert "endpointTokens.enabled" in response.json()["detail"]


def test_endpoint_token_mint_requires_an_admin(client, token_service, monkeypatch, upstream):
    _update_upstream(upstream)
    _wire(monkeypatch, upstream)
    response = client.post("/api/endpoint-tokens", json={"deployment_id": "dep-1"}, headers=AUTH)
    assert response.status_code == 403
    assert token_service.minted == []


def test_endpoint_token_mint_refuses_when_no_admins_are_configured(client, token_service, monkeypatch, upstream):
    monkeypatch.setattr(md, "ENDPOINT_TOKEN_ADMINS", [])
    _update_upstream(upstream)
    _wire(monkeypatch, upstream)
    response = client.post("/api/endpoint-tokens", json={"deployment_id": "dep-1"}, headers={**AUTH, **ADMIN})
    assert response.status_code == 403
    assert "endpointTokens.admins" in response.json()["detail"]
    assert token_service.minted == []


def test_endpoint_token_mint_returns_the_token_once_and_never_logs_it(
    client, token_service, monkeypatch, upstream, caplog
):
    caplog.set_level(logging.INFO)
    _update_upstream(upstream)
    _wire(monkeypatch, upstream)
    response = client.post(
        "/api/endpoint-tokens",
        json={"deployment_id": "dep-1", "days": 7},
        headers={**AUTH, **ADMIN},
    )
    assert response.status_code == 201
    body = response.json()["token"]
    assert body["token"] == "tok-secret-value"
    assert body["service_account"] == "isvc-ep-123"
    # The audit line names the credential, never its value.
    assert "isvc-ep-123" in caplog.text
    assert "tok-secret-value" not in caplog.text
    assert token_service.minted == [("qwen3.8-27b", "project-user-x", 7)]


def test_endpoint_token_list_resolves_the_deployment_from_mlis(client, token_service, monkeypatch, upstream):
    # The caller names a deployment, never a predictor Service: the target is
    # resolved from MLIS so a request cannot address an endpoint we cannot see.
    _update_upstream(upstream)
    _wire(monkeypatch, upstream)
    response = client.get("/api/endpoint-tokens?deployment_id=dep-1", headers={**AUTH, **ADMIN})
    assert response.status_code == 200
    body = response.json()
    assert body["deployment"] == "qwen3.8-27b"
    assert body["resource"] == "qwen3.8-27b-predictor-project-user-x"
    assert body["tokens"][0]["service_account"] == "isvc-ep-123"
    assert token_service.listed == [("qwen3.8-27b", "project-user-x")]


def test_endpoint_token_revoke_passes_the_name_through(client, token_service):
    response = client.delete("/api/endpoint-tokens/isvc-ep-123", headers={**AUTH, **ADMIN})
    assert response.status_code == 200
    assert response.json()["deleted"] == ["isvc-ep-123"]
    assert token_service.revoked == ["isvc-ep-123"]


def test_endpoint_token_prune_defaults_to_a_dry_run(client, token_service):
    response = client.post("/api/endpoint-tokens/prune", json={}, headers={**AUTH, **ADMIN})
    assert response.status_code == 200
    assert response.json()["dry_run"] is True
    assert token_service.pruned == [True]


def test_endpoint_token_prune_can_be_asked_to_delete(client, token_service):
    response = client.post("/api/endpoint-tokens/prune", json={"dry_run": False}, headers={**AUTH, **ADMIN})
    assert response.json()["dry_run"] is False
    assert token_service.pruned == [False]
