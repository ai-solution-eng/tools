"""Wiring tests for the Packaged Models tab (main.py /api/mlis/packaged-models).

Why these exist
---------------
The catalog PUSHES a recipe into MLIS; this tab manages the recipes that are
already there, and it does so on two deliberately different paths: read and
edit go through the AIOLI packaged_models table (the row IS the object), while
delete goes through the MLIS REST API (MLIS owns its own cleanup/cascade).  That
split is the risk surface these tests pin:

* the deployment association is the DELETE GUARD, so "unknown" must never render
  as "undeployed" -- a wrong false there offers a version that is currently
  serving for deletion;
* an edit is a NEW VERSION (v<latest+1>), never an in-place mutation, and an
  edit that changes nothing must not mint one;
* a delete must refuse BEFORE it reaches the upstream API, because MLIS does
  not refuse a delete for a model in use -- it just revokes access to it;
* a create lands through the same push path, so a new name is v1, an existing
  name with a different recipe is the next version, and an identical recipe is
  a reported skip -- the tab must not invent a second version rule.

MLIS is stubbed the way test_mlis_deploy_wiring.py does it: md.MlisClient is
replaced by a factory that keeps the REAL client over an httpx.MockTransport,
so the writes gate, the caller-token pass-through and the MlisError -> HTTP
status mapping stay in the path.  The database is replaced at md.aioli_db, the
module boundary the routes call, and its push_batch runs the REAL
versioning.plan_push against in-memory rows: a canned "pushed" answer would let
a merge that silently dropped a column look like a happy edit, whereas the real
planner turns the merged configuration itself into the assertion.

No cluster, no network, no database.
"""

import sys
import types

if "psycopg2" not in sys.modules:  # pragma: no cover - environment shim
    _pg = types.ModuleType("psycopg2")
    _pg.__path__ = []  # mark as a package so psycopg2.extras resolves
    _pg.connect = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db in tests"))
    # The packaged-model routes catch psycopg2.Error to answer 502; a shim
    # without it turns that handler into an AttributeError when it fires.
    _pg.Error = type("Error", (Exception,), {})
    _ext = types.ModuleType("psycopg2.extensions")
    _ext.ISOLATION_LEVEL_AUTOCOMMIT = 0
    _extras = types.ModuleType("psycopg2.extras")
    _extras.Json = lambda value: value
    sys.modules["psycopg2"] = _pg
    sys.modules["psycopg2.extensions"] = _ext
    sys.modules["psycopg2.extras"] = _extras

import psycopg2

if not hasattr(psycopg2, "Error"):  # pragma: no cover - a sibling test's older shim
    psycopg2.Error = type("Error", (Exception,), {})

import copy
import os
import re
import tempfile
from dataclasses import replace
from datetime import datetime

_TMP = tempfile.mkdtemp(prefix="packaged-models-")
os.environ.setdefault("JOB_TEMPLATE_CONFIGMAP", "test-template")
os.environ.setdefault("JOB_TEMPLATE_CONFIGMAP_NAMESPACE", "test-ns")
# The app seeds its catalog on import; without this it writes to /mnt, which is
# read-only off-cluster.
os.environ.setdefault("CATALOG_PATH", os.path.join(_TMP, "catalog.json"))

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from model_manager.app import main as md  # noqa: E402
from model_manager.app.db import EXISTING_COLUMNS  # noqa: E402
from model_manager.app.mlis_api import MlisClient as RealMlisClient  # noqa: E402
from model_manager.app.versioning import plan_push  # noqa: E402

API = "http://mlis.test:8080"
AUTH = {"Authorization": "Bearer test-token"}
TEMPLATE = md.BASE_DIR / "templates" / "packaged_models.html"
SCRIPT = md.BASE_DIR / "static" / "packaged_models.js"

# The item shape is the tab's API contract (CONTRACT.md); an added or renamed
# key is a UI break, so the whole set is pinned rather than spot-checked.
CONTRACT_ITEM_KEYS = {
    "id",
    "name",
    "version",
    "description",
    "image",
    "uri",
    "registry",
    "model_format",
    "project",
    "caching_enabled",
    "arguments",
    "environment",
    "resources",
    "deployed",
    "deployments",
    "created_at",
    "updated_at",
}
RESOURCE_KEYS = {
    "request_cpu",
    "request_memory",
    "request_gpu",
    "limit_cpu",
    "limit_memory",
    "limit_gpu",
    "gpu_type",
}

# The element ids the page script binds to, minus the ones derived from the
# script itself below.  These are the contract's numbered features: banner,
# read-only notice, search, table, select-all-undeployed, bulk delete, and the
# four dialogs (create, edit, delete, bulk).
PAGE_HOOKS = (
    "mlis-banner",
    "mlis-readonly",
    "pm-search",
    "pm-table",
    "pm-select-undeployed",
    "pm-delete-selected",
    "pm-new-btn",
    "pm-new-modal",
    "pm-new-catalog",
    "pm-new-name",
    "pm-new-name-hint",
    "pm-new-image",
    "pm-new-go",
    "pm-new-error",
    "pm-edit-modal",
    "pm-edit-name",
    "pm-edit-version",
    "pm-edit-go",
    "pm-delete-modal",
    "pm-delete-confirm",
    "pm-delete-go",
    "pm-bulk-modal",
    "pm-bulk-go",
    "pm-bulk-results",
)


def _row(model_id, version, **overrides):
    """One packaged_models row as psycopg2 would hand it back (SELECT *)."""
    row = {
        "id": model_id,
        "name": "qwen3.8-27b",
        "version": version,
        "description": "Qwen3.8 27B",
        "uri": "pvc://models/qwen3.8-27b",
        "image": f"registry.example/qwen3.8-27b:{version}",
        "registry": "",
        "arguments": ["--tensor-parallel-size", "4"],
        "environment": {"HF_HOME": "/mnt/hf"},
        "resource_request_cpu": "2",
        "resource_request_memory": "16Gi",
        "resource_request_gpu": "4",
        "resource_limit_cpu": "4",
        "resource_limit_memory": "32Gi",
        "resource_limit_gpu": "4",
        "resource_gpu_type": "h200",
        "model_format": "vllm",
        "caching_enabled": False,
        "project": "user-andrew-bydlon",
        "metadata": {},
        # Naive on purpose: psycopg2 returns a naive datetime for a plain
        # "timestamp" column, and the route's normalisation is what is under test.
        "created_at": datetime(2026, 11, 8, 12, 0, 0),  # noqa: DTZ001
    }
    row.update(overrides)
    return row


ROWS = [
    _row("pm-v16", 16),
    _row("pm-v15", 15),
    _row("pm-v3", 3, name="llama-x", description="Llama X", image="registry.example/llama-x:3"),
]

# dep-1 references the packaged-model ID (what the live API sends today).
DEPLOYMENTS = [{"id": "dep-1", "name": "qwen-serving", "model": "pm-v16"}]


class Upstream:
    """A stand-in MLIS that records every request and answers from `handler`.

    Recording is what makes the guard tests real: a 409 that still reached the
    upstream DELETE is not a refusal.
    """

    def __init__(self):
        self.calls = []
        self.handler = lambda request: httpx.Response(200, json={})

    def __call__(self, request):
        self.calls.append(request)
        return self.handler(request)


def _json(payload, status=200):
    return lambda request: httpx.Response(status, json=payload)


def _mlis(deployments, *, delete_status=204):
    """Answer the deployment list from `deployments` and every DELETE with 204."""

    def handler(request):
        if request.method == "DELETE":
            return httpx.Response(delete_status)
        return httpx.Response(200, json={"deployments": deployments})

    return handler


def _wire(monkeypatch, upstream, *, writes=True, enabled=True, api_url=API):
    """Point the app at a fake MLIS while keeping the real client in the path.

    Patching md.MlisClient (not the route helpers) leaves the writes gate, the
    caller-token pass-through and the MlisError -> HTTP status mapping under
    test.  token_source is pinned to caller: a sibling test that leaves it on
    secret would send these requests through the k8s secret reader.
    """
    monkeypatch.setattr(
        md,
        "MLIS",
        replace(
            md.MLIS,
            enabled=enabled,
            api_url=api_url,
            writes_enabled=writes,
            token_source="caller",
        ),
    )

    def factory(config, token, transport=None, read_token=""):
        return RealMlisClient(config, token, transport=httpx.MockTransport(upstream), read_token=read_token)

    monkeypatch.setattr(md, "MlisClient", factory)
    return upstream


class FakeAioliDB:
    """The two AioliDB methods the packaged-model routes use, backed by memory.

    push_batch() runs the REAL versioning.plan_push against the in-memory rows,
    so "identical configuration -> skipped" and "different -> max(version)+1"
    are decided by the same rule the production path uses.  Returning a canned
    result would let a merge that dropped a column pass as "no changes".
    """

    def __init__(self, rows):
        self.rows = copy.deepcopy(rows)
        self.push_calls = []
        self.description_updates = []
        self.fetch_error = None
        self.push_error = None
        self.push_result = None
        self.description_error = None

    async def fetch_packaged_models(self):
        if self.fetch_error is not None:
            raise self.fetch_error
        return copy.deepcopy(self.rows)

    async def push_batch(self, configs, project="", apply_default_project=True):
        self.push_calls.append(
            {
                "configs": [copy.deepcopy(cfg) for cfg in configs],
                "project": project,
                "apply_default_project": apply_default_project,
            }
        )
        if self.push_error is not None:
            raise self.push_error
        if self.push_result is not None:
            return list(self.push_result)
        results = []
        for cfg in configs:
            existing = [
                {column: row.get(column) for column in EXISTING_COLUMNS}
                for row in self.rows
                if row.get("name") == cfg.get("name")
            ]
            plan = plan_push(existing, cfg)
            results.append(
                {
                    "name": str(cfg.get("name") or ""),
                    "version": plan["version"],
                    "status": plan["status"],
                    "detail": plan["detail"],
                    "bumped": plan["bumped"],
                }
            )
        return results

    async def update_packaged_description(self, model_id, description):
        """The in-place description write; description is not versioned."""
        self.description_updates.append((model_id, description))
        if self.description_error is not None:
            raise self.description_error
        return 1


@pytest.fixture()
def client():
    return TestClient(md.app)


@pytest.fixture()
def upstream():
    return Upstream()


@pytest.fixture()
def db(monkeypatch):
    """A fake AIOLI table at the module boundary the routes actually call."""
    fake = FakeAioliDB(ROWS)
    monkeypatch.setattr(md, "aioli_db", fake)
    return fake


# ---------------------------------------------------------------------------
# GET /api/mlis/packaged-models -- the table the tab renders
# ---------------------------------------------------------------------------


def test_list_returns_one_item_with_every_contract_key(client, db, monkeypatch, upstream):
    """The item shape is the UI contract; pin all of it in one equality.

    A spot-check per field would keep passing while a column the edit dialog
    needs (resources.*, arguments, environment) silently disappeared.
    """
    upstream.handler = _json({"deployments": []})
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/packaged-models", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["api_url"] == API
    assert body["association_known"] is True
    assert [item["id"] for item in body["models"]] == ["pm-v16", "pm-v15", "pm-v3"]
    item = body["models"][0]
    assert set(item) == CONTRACT_ITEM_KEYS
    assert set(item["resources"]) == RESOURCE_KEYS
    assert item == {
        "id": "pm-v16",
        "name": "qwen3.8-27b",
        "version": 16,
        "description": "Qwen3.8 27B",
        "image": "registry.example/qwen3.8-27b:16",
        "uri": "pvc://models/qwen3.8-27b",
        "registry": "",
        "model_format": "vllm",
        "project": "user-andrew-bydlon",
        "caching_enabled": False,
        "arguments": ["--tensor-parallel-size", "4"],
        "environment": {"HF_HOME": "/mnt/hf"},
        "resources": {
            "request_cpu": "2",
            "request_memory": "16Gi",
            "request_gpu": "4",
            "limit_cpu": "4",
            "limit_memory": "32Gi",
            "limit_gpu": "4",
            "gpu_type": "h200",
        },
        "deployed": False,
        "deployments": [],
        "created_at": "2026-11-08T12:00:00",
        "updated_at": None,
    }


def test_last_edited_is_inherited_from_the_mlis_api(client, db, monkeypatch, upstream):
    """The AIOLI row has no usable timestamp; the MLIS API does.

    MLIS renders a "Last modified" column from its own models payload, so the
    page inherits that value instead of showing an em dash on every row.
    """

    def handler(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "id": "pm-v16",
                            "name": "qwen3.8-27b",
                            "version": 16,
                            "updatedAt": "2026-12-02T14:00:00Z",
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"deployments": []})

    upstream.handler = handler
    _wire(monkeypatch, upstream)
    models = client.get("/api/mlis/packaged-models", headers=AUTH).json()["models"]
    by_id = {item["id"]: item for item in models}
    assert by_id["pm-v16"]["updated_at"] == "2026-12-02T14:00:00Z"
    # A version the API did not report keeps the DB value (absent here), so the
    # page renders an em dash rather than inventing a date.
    assert by_id["pm-v15"]["updated_at"] is None


def test_last_edited_survives_a_models_api_failure(client, db, monkeypatch, upstream):
    """A models-list outage must not fail the table: the timestamp is cosmetic."""

    def handler(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(500, json={"detail": "models are down"})
        return httpx.Response(200, json={"deployments": []})

    upstream.handler = handler
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/packaged-models", headers=AUTH)
    assert response.status_code == 200
    assert all(item["updated_at"] is None for item in response.json()["models"])


def test_deployment_association_matches_the_packaged_model_id(client, db, monkeypatch, upstream):
    """The live API puts the packaged-model ID in the deployment model field.

    That is the primary join: the id names exactly one version, so v16 is
    deployed and its sibling v15 -- same name, different row -- is not.
    """
    upstream.handler = _json({"deployments": DEPLOYMENTS})
    _wire(monkeypatch, upstream)
    models = client.get("/api/mlis/packaged-models", headers=AUTH).json()["models"]
    by_id = {item["id"]: item for item in models}
    assert by_id["pm-v16"]["deployed"] is True
    assert by_id["pm-v16"]["deployments"] == ["qwen-serving"]
    assert by_id["pm-v15"]["deployed"] is False
    assert by_id["pm-v15"]["deployments"] == []
    assert by_id["pm-v3"]["deployed"] is False


def test_deployment_association_falls_back_to_the_name_version_spelling(client, db, monkeypatch, upstream):
    """The object model also allows "<name>.v<N>"; both spellings are indexed.

    A deployment pushed before the API switched to ids still references its
    version that way, and missing it would let the guard delete a live version.
    """
    upstream.handler = _json({"deployments": [{"id": "dep-2", "name": "llama-serving", "model": "llama-x.v3"}]})
    _wire(monkeypatch, upstream)
    models = client.get("/api/mlis/packaged-models", headers=AUTH).json()["models"]
    by_id = {item["id"]: item for item in models}
    assert by_id["pm-v3"]["deployed"] is True
    assert by_id["pm-v3"]["deployments"] == ["llama-serving"]
    # The other versions of that model are NOT associated: the suffix is the
    # version, and a match on the name alone would block every sibling.
    assert by_id["pm-v15"]["deployed"] is False
    assert by_id["pm-v16"]["deployed"] is False


def test_list_marks_the_association_unknown_when_the_deployment_list_fails(client, db, monkeypatch, upstream):
    """An unreadable deployment list is UNKNOWN, never "undeployed".

    deployed=false is the delete guard's "safe to remove" answer, so a failed
    list must degrade to null plus association_known=false -- rendering false
    here would offer a serving version for deletion.
    """
    upstream.handler = _json({"detail": "controller unavailable"}, status=500)
    _wire(monkeypatch, upstream)
    response = client.get("/api/mlis/packaged-models", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["association_known"] is False
    assert len(body["models"]) == 3
    for item in body["models"]:
        assert item["deployed"] is None
        assert item["deployments"] == []


def test_created_at_is_normalised_for_json(client, db, monkeypatch, upstream):
    """psycopg2 hands back a datetime; JSON needs a string, and NULL stays null.

    The column is optional (an older schema has no created_at), so a missing
    value must not become the epoch or crash the whole table.
    """
    upstream.handler = _json({"deployments": []})
    _wire(monkeypatch, upstream)

    def created_at_for(row_id):
        models = client.get("/api/mlis/packaged-models", headers=AUTH).json()["models"]
        return next(item["created_at"] for item in models if item["id"] == row_id)

    assert created_at_for("pm-v16") == "2026-11-08T12:00:00"
    db.rows[0]["created_at"] = None
    assert created_at_for("pm-v16") is None
    # A driver that returns the column as text passes it through unchanged.
    db.rows[0]["created_at"] = "2026-11-08T12:00:00Z"
    assert created_at_for("pm-v16") == "2026-11-08T12:00:00Z"
    db.rows[0].pop("created_at")
    assert created_at_for("pm-v16") is None


def test_list_is_502_when_the_db_read_fails(client, db, monkeypatch, upstream):
    """The DB is the primary source: its failure is a 502, not an empty table.

    An empty list would read as "no packaged models exist" and invite a push;
    the caller has to see that the read itself failed.
    """
    _wire(monkeypatch, upstream)
    db.fetch_error = psycopg2.Error("connection refused")
    response = client.get("/api/mlis/packaged-models", headers=AUTH)
    assert response.status_code == 502
    detail = response.json()["detail"]
    assert "packaged_models" in detail
    assert "connection refused" in detail
    assert upstream.calls == []


# ---------------------------------------------------------------------------
# PUT /api/mlis/packaged-models/{id} -- an edit is a NEW version
# ---------------------------------------------------------------------------


def test_edit_pushes_the_merged_row_as_the_next_version(client, db, monkeypatch, upstream):
    """Happy path: the row is carried forward, the edit applied, version + 1.

    The config the planner sees is the assertion: a partial body must not blank
    the columns the operator never opened, because the fingerprint covers them
    and every blanked column would read as a change.
    """
    _wire(monkeypatch, upstream)
    response = client.put(
        "/api/mlis/packaged-models/pm-v16",
        json={"description": "edited", "resources": {"request_gpu": "8"}},
        headers=AUTH,
    )
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "pushed"
    assert body["version"] == 17
    [call] = db.push_calls
    cfg = call["configs"][0]
    # Identity comes from the row.
    assert cfg["name"] == "qwen3.8-27b"
    assert cfg["version"] == 16
    # The edit landed, including the nested resources.<field> form.
    assert cfg["description"] == "edited"
    assert cfg["resource_request_gpu"] == "8"
    # Everything untouched is carried from the row.
    assert cfg["image"] == "registry.example/qwen3.8-27b:16"
    assert cfg["uri"] == "pvc://models/qwen3.8-27b"
    assert cfg["registry"] == ""
    assert cfg["arguments"] == ["--tensor-parallel-size", "4"]
    assert cfg["environment"] == {"HF_HOME": "/mnt/hf"}
    assert cfg["resource_request_cpu"] == "2"
    assert cfg["resource_request_memory"] == "16Gi"
    assert cfg["resource_limit_cpu"] == "4"
    assert cfg["resource_limit_memory"] == "32Gi"
    assert cfg["resource_limit_gpu"] == "4"
    assert cfg["resource_gpu_type"] == "h200"
    assert cfg["model_format"] == "vllm"
    assert cfg["caching_enabled"] is False
    assert cfg["project"] == "user-andrew-bydlon"
    assert cfg["metadata"] == {}
    # db.py documents this flag for exactly this caller: letting the chart
    # default rewrite the project column would change the fingerprint and mint
    # a version for an edit that changed nothing.
    assert call["apply_default_project"] is False
    # The new row already carries the edited description, so it must NOT also be
    # rewritten in place: that path is only for a description that mints nothing.
    assert db.description_updates == []
    # The edit writes the table; it never talks to MLIS.
    assert upstream.calls == []


def test_edit_cannot_rename_the_model_or_choose_the_version(client, db, monkeypatch, upstream):
    """name and version are identity, not fields: a body may not set them.

    A rename would split the version history, and the version is the sequence
    MLIS assigns -- accepting either from the browser would let an edit rewrite
    what a deployment is already running.
    """
    _wire(monkeypatch, upstream)
    response = client.put(
        "/api/mlis/packaged-models/pm-v16",
        json={"name": "hijacked", "version": 99, "image": "registry.example/new:1"},
        headers=AUTH,
    )
    assert response.status_code == 201
    assert response.json()["version"] == 17
    cfg = db.push_calls[0]["configs"][0]
    assert cfg["name"] == "qwen3.8-27b"
    assert cfg["version"] == 16
    assert cfg["image"] == "registry.example/new:1"


def test_edit_with_no_changes_is_skipped_and_keeps_the_version(client, db, monkeypatch, upstream):
    """An unchanged save is a no-op, not a version.

    Re-saving the dialog is the most common accidental edit; minting v17 for it
    would grow the version list on every open-and-save.
    """
    _wire(monkeypatch, upstream)
    response = client.put("/api/mlis/packaged-models/pm-v16", json={}, headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "skipped"
    assert body["version"] == 16
    [call] = db.push_calls
    assert call["configs"][0]["description"] == "Qwen3.8 27B"


def test_edit_unknown_version_is_404(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.put(
        "/api/mlis/packaged-models/pm-nope",
        json={"description": "x"},
        headers=AUTH,
    )
    assert response.status_code == 404
    assert "not found" in response.json()["detail"]
    assert db.push_calls == []


def test_edit_rejects_a_non_object_body(client, db, monkeypatch, upstream):
    """A JSON array would reach the merge as an AttributeError (a 500).

    The body is request validation, so it answers 400 with what it has to be.
    """
    _wire(monkeypatch, upstream)
    response = client.put("/api/mlis/packaged-models/pm-v16", json=[1, 2], headers=AUTH)
    assert response.status_code == 400
    assert "JSON object" in response.json()["detail"]
    malformed = client.put(
        "/api/mlis/packaged-models/pm-v16",
        content=b"{",
        headers={**AUTH, "Content-Type": "application/json"},
    )
    assert malformed.status_code == 400
    assert "JSON" in malformed.json()["detail"]
    assert db.push_calls == []


def test_edit_rejects_an_invalid_id(client, db, monkeypatch, upstream):
    """The same id becomes a URL path segment on the delete path; validate it.

    Same rule as the deployments routes, so an id that could never exist is
    refused as a request error before any table lookup or upstream call.
    """
    _wire(monkeypatch, upstream)
    response = client.put(
        "/api/mlis/packaged-models/bad*id",
        json={"description": "x"},
        headers=AUTH,
    )
    assert response.status_code == 400
    assert "invalid deployment id" in response.json()["detail"]
    assert db.push_calls == []


def test_edit_is_403_when_writes_are_disabled(client, db, monkeypatch, upstream):
    """The writes gate is the destructive-action gate: refuse before any write.

    It must name the value that opens it, because a read-only site is a
    deliberate deployment choice, not a broken page.
    """
    _wire(monkeypatch, upstream, writes=False)
    response = client.put(
        "/api/mlis/packaged-models/pm-v16",
        json={"description": "x"},
        headers=AUTH,
    )
    assert response.status_code == 403
    assert "writes are disabled" in response.json()["detail"]
    assert "mlis.writes.enabled" in response.json()["detail"]
    assert db.push_calls == []
    assert upstream.calls == []


def test_edit_reports_a_db_write_failure_as_502(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    db.push_error = psycopg2.Error("connection lost")
    response = client.put(
        "/api/mlis/packaged-models/pm-v16",
        json={"description": "x"},
        headers=AUTH,
    )
    assert response.status_code == 502
    assert "packaged_models" in response.json()["detail"]


def test_edit_reports_a_planner_error_as_400(client, db, monkeypatch, upstream):
    """push_batch answers "error" for a config it refuses (e.g. a blank image).

    That is the operator's input, not an upstream outage, so it is a 400
    carrying the planner's own explanation.
    """
    _wire(monkeypatch, upstream)
    db.push_result = [
        {
            "name": "qwen3.8-27b",
            "version": 0,
            "status": "error",
            "detail": "missing required fields: name and image are required",
            "bumped": False,
        }
    ]
    response = client.put(
        "/api/mlis/packaged-models/pm-v16",
        json={"image": ""},
        headers=AUTH,
    )
    assert response.status_code == 400
    assert "image are required" in response.json()["detail"]


def test_edit_of_only_the_description_is_saved_in_place(client, db, monkeypatch, upstream):
    """A description typo fix must land without minting a version.

    versioning.py leaves description out of the configuration fingerprint, so the
    planner answers "skipped" -- but reporting "no changes" would silently drop
    the edit.  The route rewrites the column in place instead, the only write
    that satisfies both rules.
    """
    _wire(monkeypatch, upstream)
    response = client.put(
        "/api/mlis/packaged-models/pm-v16",
        json={"description": "corrected typo"},
        headers=AUTH,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "updated"
    assert body["version"] == 16
    assert db.description_updates == [("pm-v16", "corrected typo")]
    # The push still ran -- that is how "identical" is decided -- and no new
    # version was inserted: the version stays 16.
    assert len(db.push_calls) == 1
    assert upstream.calls == []


def test_edit_reports_a_description_write_failure_as_502(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    db.description_error = psycopg2.Error("deadlock detected")
    response = client.put(
        "/api/mlis/packaged-models/pm-v16",
        json={"description": "corrected typo"},
        headers=AUTH,
    )
    assert response.status_code == 502
    assert "description" in response.json()["detail"]


# ---------------------------------------------------------------------------
# POST /api/mlis/packaged-models -- creating a recipe through the push path
# ---------------------------------------------------------------------------

# The config a create hands the push planner: the recipe columns plus the
# resource block, and nothing else.  name and image are required, and version is
# absent on purpose -- versioning.plan_push assigns it (a new name is v1), which
# is the rule the catalog push already implements and this tab must reuse.
CREATE_CFG_KEYS = {
    "name",
    "description",
    "image",
    "uri",
    "registry",
    "project",
    "model_format",
    "caching_enabled",
    "arguments",
    "environment",
    "resource_request_cpu",
    "resource_request_memory",
    "resource_request_gpu",
    "resource_limit_cpu",
    "resource_limit_memory",
    "resource_limit_gpu",
    "resource_gpu_type",
}


def _create_body(**overrides):
    """A complete create body; overrides replace one field at a time."""
    body = {
        "name": "qwen4-35b-a3b",
        "description": "new recipe",
        "image": "lmsysorg/sglang:qwen4",
        "uri": "pvc://models-pvc/large-models/Qwen4-35B-A3B?containerPath=/mnt/models",
        "registry": "",
        "project": "",
        "model_format": "custom",
        "caching_enabled": True,
        "arguments": ["sglang", "serve", "--tp-size", "4"],
        "environment": {"HF_HUB_OFFLINE": "1"},
        "resources": {
            "request_cpu": "8",
            "request_memory": "25Gi",
            "request_gpu": "4",
            "limit_cpu": "32",
            "limit_memory": "50Gi",
            "limit_gpu": "4",
            "gpu_type": "h200",
        },
    }
    body.update(overrides)
    return body


def test_create_pushes_a_new_name_as_version_one(client, db, monkeypatch, upstream):
    """A name MLIS has never seen lands as v1 through the catalog push path.

    The row is inserted by the same planner the catalog uses, so the config that
    reaches push_batch is the contract: every recipe column, no version (the
    planner assigns it), and the default project left ON because a brand-new row
    has no project of its own.
    """
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/packaged-models", json=_create_body(), headers=AUTH)
    assert response.status_code == 201
    assert response.json() == {
        "status": "pushed",
        "name": "qwen4-35b-a3b",
        "version": 1,
        "detail": "",
    }
    [call] = db.push_calls
    cfg = call["configs"][0]
    assert set(cfg) == CREATE_CFG_KEYS
    assert cfg == {
        "name": "qwen4-35b-a3b",
        "description": "new recipe",
        "image": "lmsysorg/sglang:qwen4",
        "uri": "pvc://models-pvc/large-models/Qwen4-35B-A3B?containerPath=/mnt/models",
        "registry": "",
        "project": "",
        "model_format": "custom",
        "caching_enabled": True,
        "arguments": ["sglang", "serve", "--tp-size", "4"],
        "environment": {"HF_HUB_OFFLINE": "1"},
        "resource_request_cpu": "8",
        "resource_request_memory": "25Gi",
        "resource_request_gpu": "4",
        "resource_limit_cpu": "32",
        "resource_limit_memory": "50Gi",
        "resource_limit_gpu": "4",
        "resource_gpu_type": "h200",
    }
    # Apply catalog.defaultProject: an EDIT must not (that would version an edit
    # nobody made), a CREATE must, because the row names no project of its own.
    assert call["apply_default_project"] is True
    # Creating a recipe writes the table; MLIS never sees the call.
    assert upstream.calls == []


def test_create_of_an_existing_name_mints_the_next_version(client, db, monkeypatch, upstream):
    """The tab does not invent a second version rule: an existing name goes on.

    The catalog carries one recipe per GPU class under the same model name, so
    adding a variant has to mean max(version)+1 -- and the response names the
    version it landed on, so the operator is not left guessing.
    """
    _wire(monkeypatch, upstream)
    response = client.post(
        "/api/mlis/packaged-models",
        json=_create_body(name="qwen3.8-27b"),
        headers=AUTH,
    )
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "pushed"
    assert body["version"] == 17
    assert "v16" in body["detail"]
    [call] = db.push_calls
    assert call["configs"][0]["name"] == "qwen3.8-27b"


def test_create_of_an_identical_recipe_is_skipped(client, db, monkeypatch, upstream):
    """Re-creating exactly what MLIS holds is a no-op, not v17.

    The push planner owns that rule (the fingerprint ignores description), and
    the route reports the skip instead of minting a version that differs only in
    a description nobody deploys.
    """
    _wire(monkeypatch, upstream)
    body = _create_body(
        name="qwen3.8-27b",
        description="a description that is not fingerprinted",
        image="registry.example/qwen3.8-27b:16",
        uri="pvc://models/qwen3.8-27b",
        registry="",
        project="user-andrew-bydlon",
        model_format="vllm",
        caching_enabled=False,
        arguments=["--tensor-parallel-size", "4"],
        environment={"HF_HOME": "/mnt/hf"},
        resources={
            "request_cpu": "2",
            "request_memory": "16Gi",
            "request_gpu": "4",
            "limit_cpu": "4",
            "limit_memory": "32Gi",
            "limit_gpu": "4",
            "gpu_type": "h200",
        },
    )
    response = client.post("/api/mlis/packaged-models", json=body, headers=AUTH)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "skipped"
    assert payload["version"] == 16
    assert "identical" in payload["detail"]
    assert len(db.rows) == 3


def test_create_accepts_text_arguments_and_numeric_resources(client, db, monkeypatch, upstream):
    """A curl body may carry the textarea form, and JSON numbers for limits.

    Both are coerced at this boundary rather than left to psycopg2: the DB
    columns are text, and a 4 stored as an int would compare differently from the
    catalogue string "4" -- a fingerprint mismatch that mints a version on the
    next push of the same recipe.
    """
    _wire(monkeypatch, upstream)
    body = _create_body(
        arguments="--tp-size\n4\n",
        resources={"request_gpu": 4, "limit_gpu": "4", "gpu_type": ""},
    )
    response = client.post("/api/mlis/packaged-models", json=body, headers=AUTH)
    assert response.status_code == 201
    cfg = db.push_calls[0]["configs"][0]
    assert cfg["arguments"] == ["--tp-size", "4"]
    assert cfg["resource_request_gpu"] == "4"
    assert cfg["resource_limit_gpu"] == "4"
    # A resource the body does not name is "" -- what the catalog push stores --
    # so the stored row and every later push of the same recipe agree.
    assert cfg["resource_request_cpu"] == ""
    assert cfg["resource_gpu_type"] == ""


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({"image": "registry.example/x:1"}, "name is required"),
        ({"name": "qwen4-35b-a3b"}, "image is required"),
        ({}, "name is required"),
        ({"name": "   ", "image": "registry.example/x:1"}, "name is required"),
    ],
    ids=["no-name", "no-image", "empty-body", "blank-name"],
)
def test_create_requires_a_name_and_an_image(client, db, monkeypatch, upstream, body, detail):
    """name and image are the planner's own required fields; refuse them here.

    Letting push_batch answer would still be a 400, but only after a database
    round trip -- and the message would be about the planner's rule rather than
    the field the operator is looking at.
    """
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/packaged-models", json=body, headers=AUTH)
    assert response.status_code == 400
    assert detail in response.json()["detail"]
    assert db.push_calls == []


@pytest.mark.parametrize(
    ("name", "detail"),
    [
        ("qwen4 35b", "letters, digits, dashes, dots or underscores"),
        ("qwen4/35b", "letters, digits, dashes, dots or underscores"),
        ("-qwen4", "letters, digits, dashes, dots or underscores"),
        ("qwen4-", "letters, digits, dashes, dots or underscores"),
        ("q" * 64, "63"),
        ("qwen4.v2", ".v"),
    ],
    ids=["space", "slash", "leading-dash", "trailing-dash", "too-long", "version-suffix"],
)
def test_create_rejects_a_name_mlis_cannot_label(client, db, monkeypatch, upstream, name, detail):
    """MLIS labels the object it builds "<name>.v<version>", so the name is a
    Kubernetes label value -- and a name that already ends in .v<N> would be
    ambiguous with that label (qwen.v2 vs qwen, version 2).
    """
    _wire(monkeypatch, upstream)
    response = client.post(
        "/api/mlis/packaged-models",
        json=_create_body(name=name),
        headers=AUTH,
    )
    assert response.status_code == 400
    assert detail in response.json()["detail"]
    assert db.push_calls == []


def test_create_accepts_the_mixed_case_names_the_catalog_uses(client, db, monkeypatch, upstream):
    """Label values allow uppercase, and the catalog names models that way.

    A lowercase-only rule here would refuse "Qwen3.8-27B-vllm-FP8" -- a name the
    catalog already ships and MLIS already labels.
    """
    _wire(monkeypatch, upstream)
    response = client.post(
        "/api/mlis/packaged-models",
        json=_create_body(name="Qwen3.8-27B-vllm-FP8"),
        headers=AUTH,
    )
    assert response.status_code == 201
    assert db.push_calls[0]["configs"][0]["name"] == "Qwen3.8-27B-vllm-FP8"


def test_create_rejects_an_invalid_project(client, db, monkeypatch, upstream):
    """The project lands in a column MLIS joins on, so it is validated, not stored.

    versioning.normalize_project is the same rule the catalog push applies, so a
    project that passes here is a project that would have passed there.
    """
    _wire(monkeypatch, upstream)
    response = client.post(
        "/api/mlis/packaged-models",
        json=_create_body(project="Bad Project"),
        headers=AUTH,
    )
    assert response.status_code == 400
    assert "project must be" in response.json()["detail"]
    assert db.push_calls == []


def test_create_strips_the_project_namespace_prefix(client, db, monkeypatch, upstream):
    """PCAI files projects as project-<name>; the packaged-model column wants the
    bare name (a prefixed value would fingerprint differently from every push of
    the same recipe and mint a version each time).
    """
    _wire(monkeypatch, upstream)
    response = client.post(
        "/api/mlis/packaged-models",
        json=_create_body(project="project-user-andrew-bydlon"),
        headers=AUTH,
    )
    assert response.status_code == 201
    assert db.push_calls[0]["configs"][0]["project"] == "user-andrew-bydlon"


def test_create_is_403_when_writes_are_disabled(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream, writes=False)
    response = client.post("/api/mlis/packaged-models", json=_create_body(), headers=AUTH)
    assert response.status_code == 403
    assert "mlis.writes.enabled" in response.json()["detail"]
    assert db.push_calls == []


def test_create_reports_a_db_write_failure_as_502(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    db.push_error = psycopg2.Error("connection lost")
    response = client.post("/api/mlis/packaged-models", json=_create_body(), headers=AUTH)
    assert response.status_code == 502
    assert "packaged_models" in response.json()["detail"]


def test_create_reports_a_planner_error_as_400(client, db, monkeypatch, upstream):
    """push_batch answers "error" for a config it refuses; that is caller input.

    So it is a 400 carrying the planner's own sentence, not a 502 that would send
    an operator looking for an upstream outage.
    """
    _wire(monkeypatch, upstream)
    db.push_result = [
        {
            "name": "qwen4-35b-a3b",
            "version": 0,
            "status": "error",
            "detail": "missing required fields: name and image are required",
            "bumped": False,
        }
    ]
    response = client.post("/api/mlis/packaged-models", json=_create_body(), headers=AUTH)
    assert response.status_code == 400
    assert "image are required" in response.json()["detail"]


# ---------------------------------------------------------------------------
# DELETE /api/mlis/packaged-models/{id} -- guarded, through the MLIS API
# ---------------------------------------------------------------------------


def test_delete_calls_the_mlis_api_for_the_version(client, db, monkeypatch, upstream):
    """Delete goes through MLIS so it can run its own cleanup/cascade.

    A DELETE on the table behind its back would leave whatever MLIS points at
    the row dangling, so the upstream URL is the assertion.
    """
    upstream.handler = _mlis(DEPLOYMENTS)
    _wire(monkeypatch, upstream)
    response = client.delete("/api/mlis/packaged-models/pm-v3", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "id": "pm-v3", "version": 3}
    assert [(call.method, str(call.url)) for call in upstream.calls] == [
        ("GET", f"{API}/api/v1/deployments"),
        ("DELETE", f"{API}/api/v1/models/pm-v3"),
    ]


@pytest.mark.parametrize("model_ref", ["pm-v16", "qwen3.8-27b.v16"], ids=["by-id", "by-name-version"])
def test_delete_is_409_when_a_deployment_uses_the_version(client, db, monkeypatch, upstream, model_ref):
    """The guard is the whole reason delete is not a plain MLIS call.

    MLIS does not refuse a delete for a model in use, it just revokes access,
    so the refusal has to happen here -- and before the upstream DELETE, or the
    damage is already done.
    """
    upstream.handler = _mlis([{"id": "dep-1", "name": "qwen-serving", "model": model_ref}])
    _wire(monkeypatch, upstream)
    response = client.delete("/api/mlis/packaged-models/pm-v16", headers=AUTH)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "v16 is used by deployment 'qwen-serving'" in detail
    assert "delete or repoint it first" in detail
    # A refusal that still reached the upstream DELETE would be data loss.
    assert [call.method for call in upstream.calls] == ["GET"]


def test_delete_is_409_when_the_deployment_list_is_unavailable(client, db, monkeypatch, upstream):
    """Unknown is not unused: no list means no proof, so no delete.

    This is the same safety property as the list route's deployed=null, seen
    from the write side: a 502 on the list must not degrade into a delete.
    """
    upstream.handler = _json({"detail": "controller unavailable"}, status=500)
    _wire(monkeypatch, upstream)
    response = client.delete("/api/mlis/packaged-models/pm-v3", headers=AUTH)
    assert response.status_code == 409
    assert "cannot verify whether v3 is in use" in response.json()["detail"]
    assert [call.method for call in upstream.calls] == ["GET"]


def test_delete_unknown_version_is_404(client, db, monkeypatch, upstream):
    upstream.handler = _mlis(DEPLOYMENTS)
    _wire(monkeypatch, upstream)
    response = client.delete("/api/mlis/packaged-models/pm-nope", headers=AUTH)
    assert response.status_code == 404
    assert "not found" in response.json()["detail"]
    assert [call.method for call in upstream.calls] == ["GET"]


def test_delete_is_403_when_writes_are_disabled(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream, writes=False)
    response = client.delete("/api/mlis/packaged-models/pm-v3", headers=AUTH)
    assert response.status_code == 403
    assert "mlis.writes.enabled" in response.json()["detail"]
    assert upstream.calls == []


def test_delete_rejects_an_invalid_id(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.delete("/api/mlis/packaged-models/bad*id", headers=AUTH)
    assert response.status_code == 400
    assert "invalid deployment id" in response.json()["detail"]
    assert upstream.calls == []


# ---------------------------------------------------------------------------
# POST /api/mlis/packaged-models/bulk-delete -- per-id verdicts and counts
# ---------------------------------------------------------------------------


def test_bulk_delete_reports_each_id_and_the_counts(client, db, monkeypatch, upstream):
    """One pass, one verdict per id: a blocked or invalid id must not abort it.

    The UI renders the per-id list, so the counters have to add up to the same
    batch the operator selected -- a silent skip would look like a success.
    """
    upstream.handler = _mlis(DEPLOYMENTS)
    _wire(monkeypatch, upstream)
    response = client.post(
        "/api/mlis/packaged-models/bulk-delete",
        json={"ids": ["pm-v3", "pm-v16", "bad id"]},
        headers=AUTH,
    )
    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body["results"]] == ["pm-v3", "pm-v16", "bad id"]
    assert body["results"][0]["ok"] is True
    assert body["results"][0]["detail"] == "deleted v3"
    assert body["results"][1]["ok"] is False
    assert "v16 is used by deployment 'qwen-serving'" in body["results"][1]["detail"]
    assert body["results"][2] == {"id": "bad id", "ok": False, "detail": "invalid id"}
    assert (body["deleted"], body["blocked"], body["errors"]) == (1, 1, 1)
    # Exactly one DELETE left the app, for the one id that was safe.
    assert [(call.method, str(call.url)) for call in upstream.calls] == [
        ("GET", f"{API}/api/v1/deployments"),
        ("DELETE", f"{API}/api/v1/models/pm-v3"),
    ]


def test_bulk_delete_rechecks_the_guard_against_the_snapshot(client, db, monkeypatch, upstream):
    """The client's selection is not evidence: the server re-evaluates it.

    The list the operator ticked against may be stale by the time the request
    lands, and a delete cannot be undone, so the association is checked again.
    """
    upstream.handler = _mlis(DEPLOYMENTS)
    _wire(monkeypatch, upstream)
    body = client.post(
        "/api/mlis/packaged-models/bulk-delete",
        json={"ids": ["pm-v16"]},
        headers=AUTH,
    ).json()
    assert body["deleted"] == 0
    assert body["blocked"] == 1
    assert body["errors"] == 0
    assert [call.method for call in upstream.calls] == ["GET"]


def test_bulk_delete_blocks_every_id_when_the_deployment_list_is_unavailable(client, db, monkeypatch, upstream):
    """No deployment list means no proof for ANY id: the batch must not delete.

    This is the failure mode the per-id guard exists for: an outage must not
    turn into a bulk delete of every version the operator ticked.
    """
    upstream.handler = _json({"detail": "controller unavailable"}, status=500)
    _wire(monkeypatch, upstream)
    body = client.post(
        "/api/mlis/packaged-models/bulk-delete",
        json={"ids": ["pm-v3", "pm-v15"]},
        headers=AUTH,
    ).json()
    assert (body["deleted"], body["blocked"], body["errors"]) == (0, 2, 0)
    for item in body["results"]:
        assert item["ok"] is False
        assert "cannot verify" in item["detail"]
    assert [call.method for call in upstream.calls] == ["GET"]


def test_bulk_delete_counts_an_unknown_version_as_an_error(client, db, monkeypatch, upstream):
    """A well-formed id that no longer exists is an error, not a blocked delete.

    "Blocked" tells the operator to repoint a deployment; "not found" means
    the row is already gone, and conflating the two sends them hunting.
    """
    upstream.handler = _mlis(DEPLOYMENTS)
    _wire(monkeypatch, upstream)
    body = client.post(
        "/api/mlis/packaged-models/bulk-delete",
        json={"ids": ["pm-nope"]},
        headers=AUTH,
    ).json()
    assert (body["deleted"], body["blocked"], body["errors"]) == (0, 0, 1)
    assert "not found" in body["results"][0]["detail"]
    assert [call.method for call in upstream.calls] == ["GET"]


@pytest.mark.parametrize(
    "payload",
    [{"ids": []}, {}, {"ids": "pm-v3"}],
    ids=["empty", "missing", "not-a-list"],
)
def test_bulk_delete_rejects_a_bad_ids_list(client, db, monkeypatch, upstream, payload):
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/packaged-models/bulk-delete", json=payload, headers=AUTH)
    assert response.status_code == 400
    assert "ids must be a non-empty array" in response.json()["detail"]
    assert upstream.calls == []


def test_bulk_delete_rejects_more_than_100_ids(client, db, monkeypatch, upstream):
    """A cap keeps one request from becoming an unbounded write burst.

    The UI can only select what it rendered, so a bigger list is a client bug
    or a hand-written request; either way it is refused before any lookup.
    """
    _wire(monkeypatch, upstream)
    response = client.post(
        "/api/mlis/packaged-models/bulk-delete",
        json={"ids": [f"pm-{index}" for index in range(101)]},
        headers=AUTH,
    )
    assert response.status_code == 400
    assert "at most 100" in response.json()["detail"]
    assert upstream.calls == []


def test_bulk_delete_is_403_when_writes_are_disabled(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream, writes=False)
    response = client.post(
        "/api/mlis/packaged-models/bulk-delete",
        json={"ids": ["pm-v3"]},
        headers=AUTH,
    )
    assert response.status_code == 403
    assert "mlis.writes.enabled" in response.json()["detail"]
    assert upstream.calls == []


# ---------------------------------------------------------------------------
# The write gates -- configured, token, and who is asking
# ---------------------------------------------------------------------------


def test_edit_is_401_without_a_token(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.put(
        "/api/mlis/packaged-models/pm-v16",
        json={"description": "x"},
    )
    assert response.status_code == 401
    assert "token" in response.json()["detail"].lower()
    assert db.push_calls == []


def test_create_is_401_without_a_token(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/packaged-models", json=_create_body())
    assert response.status_code == 401
    assert "token" in response.json()["detail"].lower()
    assert db.push_calls == []


def test_delete_is_401_without_a_token(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.delete("/api/mlis/packaged-models/pm-v3")
    assert response.status_code == 401
    assert upstream.calls == []


def test_bulk_delete_is_401_without_a_token(client, db, monkeypatch, upstream):
    _wire(monkeypatch, upstream)
    response = client.post("/api/mlis/packaged-models/bulk-delete", json={"ids": ["pm-v3"]})
    assert response.status_code == 401
    assert upstream.calls == []


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("put", "/api/mlis/packaged-models/pm-v16", {"description": "x"}),
        ("delete", "/api/mlis/packaged-models/pm-v3", None),
        ("post", "/api/mlis/packaged-models/bulk-delete", {"ids": ["pm-v3"]}),
        ("post", "/api/mlis/packaged-models", {"name": "qwen4-35b-a3b", "image": "lmsysorg/sglang:qwen4"}),
    ],
    ids=["edit", "delete", "bulk-delete", "create"],
)
def test_write_routes_are_503_when_mlis_is_not_configured(client, db, monkeypatch, upstream, method, path, payload):
    """An unconfigured MLIS is a deployment state, not a request error.

    The write paths are defined in terms of the API URL (the delete calls it,
    the edit gate refuses without it), so the answer names the two values that
    fix it -- and nothing is written on the way to that answer.
    """
    _wire(monkeypatch, upstream, enabled=False)
    response = client.request(method.upper(), path, json=payload, headers=AUTH)
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "not configured" in detail
    assert "mlis.apiUrl" in detail
    assert upstream.calls == []
    assert db.push_calls == []


def test_edit_requires_a_verified_subject_when_an_idp_is_configured(client, db, monkeypatch, upstream):
    """The app writes this row itself, so MLIS is not the authorizer.

    When an IdP is configured, a bare Authorization header is forgeable by
    anything that can reach the Service, and the edit path never asks MLIS --
    so the token has to be verified here.
    """
    _wire(monkeypatch, upstream)
    monkeypatch.setattr(md.oidc_identity, "oidc_enabled", lambda: True)
    monkeypatch.setattr(md.oidc_identity, "verify_and_decode", lambda token: {})
    response = client.put(
        "/api/mlis/packaged-models/pm-v16",
        json={"description": "x"},
        headers=AUTH,
    )
    assert response.status_code == 403
    assert "verified SSO token" in response.json()["detail"]
    assert db.push_calls == []


def test_edit_passes_the_gate_with_a_verified_subject(client, db, monkeypatch, upstream):
    # The refusal above must be about the token, not about the IdP being on:
    # a verifiable token is exactly the caller the gate wants.
    _wire(monkeypatch, upstream)
    monkeypatch.setattr(md.oidc_identity, "oidc_enabled", lambda: True)
    monkeypatch.setattr(md.oidc_identity, "verify_and_decode", lambda token: {"sub": "andrew"})
    response = client.put(
        "/api/mlis/packaged-models/pm-v16",
        json={"image": "registry.example/qwen3.8-27b:17"},
        headers=AUTH,
    )
    assert response.status_code == 201
    assert response.json()["version"] == 17


def test_create_requires_a_verified_subject_when_an_idp_is_configured(client, db, monkeypatch, upstream):
    """A create writes the AIOLI row itself, so it needs the same gate as an edit.

    MLIS never authorizes this call; the app is the only authorizer, which is why
    the create route goes through _packaged_write_guard instead of the lighter
    deployment gate.
    """
    _wire(monkeypatch, upstream)
    monkeypatch.setattr(md.oidc_identity, "oidc_enabled", lambda: True)
    monkeypatch.setattr(md.oidc_identity, "verify_and_decode", lambda token: {})
    response = client.post("/api/mlis/packaged-models", json=_create_body(), headers=AUTH)
    assert response.status_code == 403
    assert "verified SSO token" in response.json()["detail"]
    assert db.push_calls == []


# ---------------------------------------------------------------------------
# GET /packaged-models -- the page the ui zone builds
# ---------------------------------------------------------------------------


def _script_ids():
    """Every element id static/packaged_models.js binds to.

    Read from the script rather than duplicated here: a rename on one side only
    leaves the tab dead in the browser and no server-side test would see it.
    """
    source = SCRIPT.read_text(encoding="utf-8")
    ids = set(re.findall(r"getElementById\('([^']+)'\)", source))
    ids |= set(re.findall(r"querySelector\('#([A-Za-z0-9_-]+)", source))
    return sorted(ids)


def test_packaged_models_page_renders_the_tab_and_the_script_hooks(client, monkeypatch):
    """The page is the seam between this zone and the ui zone.

    The nav link is how the tab is reachable at all; the element ids are how the
    script finds anything.  The template is ui-owned and may not exist while the
    feature is being built, so guard on it rather than fail on a missing file.
    """
    if not TEMPLATE.is_file():
        pytest.skip("templates/packaged_models.html not written yet (ui zone)")
    if not SCRIPT.is_file():
        pytest.skip("static/packaged_models.js not written yet (ui zone)")
    monkeypatch.setattr(md, "MLIS", replace(md.MLIS, enabled=True, api_url=API))
    response = client.get("/packaged-models")
    assert response.status_code == 200, response.text
    body = response.text
    assert 'href="/packaged-models"' in body
    for element_id in PAGE_HOOKS:
        assert f'id="{element_id}"' in body, element_id
    assert "packaged_models.js" in body
    bound = _script_ids()
    assert len(bound) >= 20, "the script binds almost nothing -- is it the real file?"
    for element_id in bound:
        assert f'id="{element_id}"' in body, element_id


def test_packaged_models_columns_are_sortable(client, monkeypatch):
    """Three sortable headers, and Actions deliberately is not one.

    packaged_models.js binds on data-sort and writes aria-sort back onto the th,
    so renaming a key here silently disables that column.
    """
    monkeypatch.setattr(md, "MLIS", replace(md.MLIS, enabled=True, api_url=API))
    body = client.get("/packaged-models").text
    assert re.findall(r'data-sort="([a-z]+)"', body) == ["model", "version", "edited", "image"]
    assert body.count('aria-sort="none"') == 4
    assert "<th>Actions</th>" in body


def test_packaged_models_script_is_cache_busted(client, monkeypatch):
    """The ?v= query string must carry a real content hash, not an empty one.

    Without it the browser keeps the old packaged_models.js after an upgrade and
    the page silently binds to element ids that no longer exist.
    """
    if not TEMPLATE.is_file():
        pytest.skip("templates/packaged_models.html not written yet (ui zone)")
    monkeypatch.setattr(md, "MLIS", replace(md.MLIS, enabled=True, api_url=API))
    body = client.get("/packaged-models").text
    match = re.search(r"packaged_models\.js\?v=([0-9a-f]+)", body)
    assert match, "packaged_models.js is referenced without a cache-busting hash"
    assert match.group(1) != "0" * len(match.group(1)), "the hash is the missing-file placeholder"
