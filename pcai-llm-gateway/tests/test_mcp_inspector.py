"""POST /admin/mcp-servers/{name}/tools/{tool}/invoke — the console inspector.

This is a NEW privileged capability: an admin can execute any tool a
registered server offers, with arguments of their choosing. The tests pin the
BOUNDARY rather than the plumbing:

* a tool the server does not OFFER is refused before any call — otherwise the
  route is an arbitrary-name proxy into an in-cluster upstream;
* a tool the server offers but its allowlist does not admit still EXECUTES
  (the operator surface sits above tenant policy) and reports admitted=false;
* an upstream tool-error is a 200 with ok=false — the tool ran and refused.
  Only a transport/protocol failure is a 502;
* every call writes exactly one mcp.invoke audit row naming the tool, with
  the arguments size-capped;
* the result is passed through UNSCREENED (that screen defends a MODEL; these
  bytes go to the operator's browser, which escapes them).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_admin as ra
from pcai_llm.config import settings

ADMIN_H = {"Authorization": "Bearer admin-secret"}


# ---------------------------------------------------------------------------
# fakes: the upstream session, the catalog, the registry, the audit writer
# ---------------------------------------------------------------------------


class Block:
    """One MCP content block, with the SDK model's model_dump contract."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def model_dump(self, mode: str = "json", exclude_none: bool = True) -> dict[str, Any]:
        return dict(self._payload)


class Result:
    """CallToolResult stand-in (snake_case structured_content, as the SDK has it)."""

    def __init__(
        self,
        content: list[Block] | None = None,
        *,
        is_error: bool = False,
        structured: Any = None,
    ) -> None:
        self.content = content if content is not None else []
        self.is_error = is_error
        self.structured_content = structured


class Session:
    """The ClientSession the route's `do` closure is handed."""

    def __init__(self, result: Result) -> None:
        self.result = result
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, tool: str, arguments: dict[str, Any]) -> Result:
        self.calls.append((tool, arguments))
        return self.result


class FakeRegistry:
    def __init__(self, servers: list[dict[str, Any]]) -> None:
        self.servers = servers
        self.fresh = 0

    async def ensure_fresh(self) -> None:
        self.fresh += 1

    async def mcp_servers(self) -> list[dict[str, Any]]:
        return list(self.servers)


def _server(**over: Any) -> dict[str, Any]:
    server = {
        "name": "k8s-ops",
        "url": "http://k8s-ops.svc:9000/mcp",
        "headers": {},
        "auth_secret": None,
        "auth_token_enc": None,
        "tool_policy": "allowlist",
        "allowed_tools": ["list_pods"],
    }
    server.update(over)
    return server


class Env:
    """Everything one test may want to steer or assert on."""

    def __init__(self) -> None:
        self.registry = FakeRegistry([_server()])
        self.catalog: Any = [{"tool": "list_pods", "description": "list pods"}]
        self.fetch_calls: list[tuple[str, dict[str, str], float | None]] = []
        self.session = Session(Result([Block({"type": "text", "text": "pod-a\npod-b"})]))
        self.upstream_calls: list[tuple[str, dict[str, str], float | None]] = []
        self.upstream_error: Exception | None = None
        self.audit: list[dict[str, Any]] = []
        self.client: TestClient


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Env:
    """TestClient plus the four seams this route touches: registry freshness,
    the live catalog, the upstream session, and the audit writer.

    The audit seam is patched at routes_admin.audit_action — _audit()'s own
    writer — so a call that skips _audit entirely records nothing and the
    trail tests cannot pass vacuously.
    """
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret")
    import pcai_llm.api.routes_mcp as routes_mcp_mod

    state = Env()

    async def _fetch_tools(url: str, headers: dict[str, str], timeout_s: float | None = None) -> Any:
        state.fetch_calls.append((url, headers, timeout_s))
        if isinstance(state.catalog, Exception):
            raise state.catalog
        return list(state.catalog)

    async def _upstream_session(
        url: str, headers: dict[str, str], operation: Any, timeout_s: float | None = None
    ) -> Any:
        state.upstream_calls.append((url, headers, timeout_s))
        if state.upstream_error is not None:
            raise state.upstream_error
        return await operation(state.session)

    async def _audit(conn: Any, **kwargs: Any) -> None:
        state.audit.append(kwargs)

    monkeypatch.setattr(routes_mcp_mod, "_fetch_tools", _fetch_tools)
    monkeypatch.setattr(routes_mcp_mod, "_upstream_session", _upstream_session)
    monkeypatch.setattr(ra, "registry", state.registry)
    monkeypatch.setattr(ra, "audit_action", _audit)
    app = FastAPI()
    app.include_router(ra.router)
    state.client = TestClient(app, raise_server_exceptions=False)
    return state


def _invoke(env_: Env, body: Any = None, *, name: str = "k8s-ops", tool: str = "list_pods"):
    payload = {"arguments": {}} if body is None else body
    return env_.client.post(f"/admin/mcp-servers/{name}/tools/{tool}/invoke", json=payload, headers=ADMIN_H)


# ---------------------------------------------------------------------------
# happy path: the call is bounded, the arguments ride verbatim, the result is
# passed through untouched
# ---------------------------------------------------------------------------


def test_invoke_returns_the_raw_result(env: Env) -> None:
    r = _invoke(env, {"arguments": {"namespace": "kube-system"}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["is_error"] is False
    assert body["server"] == "k8s-ops" and body["tool"] == "list_pods"
    # passthrough, NOT screened: the operator debugs these exact bytes
    assert body["content"] == [{"type": "text", "text": "pod-a\npod-b"}]
    assert body["structured"] is None
    assert isinstance(body["elapsed_ms"], int) and body["elapsed_ms"] >= 0
    assert body["admitted"] is True
    # the operator's arguments reached the upstream call verbatim
    assert env.session.calls == [("list_pods", {"namespace": "kube-system"})]
    # ... bounded by the INTERACTIVE timeout, not the 600s model-paced one
    assert env.upstream_calls[0][2] == ra._INSPECT_TIMEOUT_S == 120.0
    # cross-replica freshness ran first, exactly as list_server_tools does
    assert env.registry.fresh == 1


def test_structured_content_rides_along(env: Env) -> None:
    env.session.result = Result(structured={"rows": [{"pod": "a"}]})
    r = _invoke(env)
    assert r.status_code == 200, r.text
    assert r.json()["structured"] == {"rows": [{"pod": "a"}]}


# ---------------------------------------------------------------------------
# the gate: unknown server, unoffered tool, dead upstream
# ---------------------------------------------------------------------------


def test_unknown_server_is_a_404(env: Env) -> None:
    r = _invoke(env, name="nope")
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "MCP server 'nope' is not in the enabled registry"
    assert env.fetch_calls == [] and env.upstream_calls == []


def test_a_tool_the_server_does_not_offer_is_a_404(env: Env) -> None:
    # THE arbitrary-name gate: without it this route fires any string at an
    # in-cluster upstream and reports whatever comes back.
    r = _invoke(env, tool="rm_rf")
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "tool 'rm_rf' is not offered by 'k8s-ops'"
    assert env.upstream_calls == []  # refused BEFORE any call was attempted
    assert env.audit == []


def test_a_dead_list_tools_is_a_502(env: Env) -> None:
    env.catalog = TimeoutError("upstream wedged")
    r = _invoke(env)
    assert r.status_code == 502, r.text
    assert r.json()["detail"] == "server 'k8s-ops' did not answer list_tools"
    assert env.upstream_calls == []


def test_a_failed_upstream_call_is_a_502_not_a_500(env: Env) -> None:
    # A transport failure is a real fault, so it is an HTTP error — but one
    # that names the type, never a traceback on the console.
    env.upstream_error = TimeoutError("wedged")
    r = _invoke(env)
    assert r.status_code == 502, r.text
    assert r.json()["detail"] == "upstream call to 'k8s-ops'/'list_pods' failed: TimeoutError"
    assert env.audit == []  # nothing ran, so there is nothing to audit


# ---------------------------------------------------------------------------
# tool-error results, validation, the allowlist, the audit trail
# ---------------------------------------------------------------------------


def test_an_upstream_tool_error_is_a_200_with_ok_false(env: Env) -> None:
    # The tool RAN and refused/failed: that is a real answer, not a transport
    # fault (routes_mcp settles the same way on the tenant path).
    env.session.result = Result([Block({"type": "text", "text": "Error: no such pod"})], is_error=True)
    r = _invoke(env)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False and body["is_error"] is True
    assert body["content"] == [{"type": "text", "text": "Error: no such pod"}]
    assert env.audit[0]["details"]["ok"] is False


def test_non_object_arguments_is_a_422(env: Env) -> None:
    # The pydantic model is the contract: a non-object `arguments` is
    # FastAPI's own 422, not a hand-rolled 400 with a bespoke shape.
    r = _invoke(env, {"arguments": "not-an-object"})
    assert r.status_code == 422, r.text
    assert env.fetch_calls == [] and env.upstream_calls == [] and env.audit == []


def test_a_tool_outside_the_allowlist_still_runs_but_is_not_admitted(env: Env) -> None:
    # The operator surface sits ABOVE tenant policy: inspecting a server must
    # not be blocked by the allowlist that bounds tenants. The response says
    # admitted=false so the console can flag it.
    env.catalog = [{"tool": "list_pods"}, {"tool": "delete_pod"}]
    r = _invoke(env, tool="delete_pod")
    assert r.status_code == 200, r.text
    assert r.json()["admitted"] is False
    assert env.session.calls == [("delete_pod", {})]  # it DID execute


def test_policy_all_admits_every_offered_tool(env: Env) -> None:
    env.registry.servers = [_server(tool_policy="all", allowed_tools=[])]
    r = _invoke(env)
    assert r.status_code == 200, r.text
    assert r.json()["admitted"] is True


def test_every_call_writes_one_audit_row(env: Env) -> None:
    """The only proof the trail exists: an inspector that can run a
    destructive tool must leave a row naming server, tool and arguments."""
    r = _invoke(env, {"arguments": {"namespace": "default"}})
    assert r.status_code == 200, r.text
    assert len(env.audit) == 1
    row = env.audit[0]
    assert row["action"] == "mcp.invoke"
    assert row["resource_type"] == "mcp_server"
    assert row["resource_id"] == "k8s-ops"
    details = row["details"]
    assert details["server"] == "k8s-ops"
    assert details["tool"] == "list_pods"
    assert details["ok"] is True
    assert isinstance(details["elapsed_ms"], int)
    # the arguments are recorded (as JSON) — details_redact runs at the
    # writer, so a credential-shaped key inside them is already handled there
    assert json.loads(details["arguments"]) == {"namespace": "default"}


def test_audit_arguments_are_size_capped() -> None:
    # admin_audit is append-only and never pruned: one 10 MB argument must
    # not become 10 MB of trail per invocation.
    preview = ra._audit_arguments_preview({"document": "x" * 10_000})
    assert preview.startswith('{"document": "')
    assert preview.endswith("...[truncated]")
    assert len(preview) == 2000 + len("...[truncated]")
    assert ra._audit_arguments_preview({"a": 1}) == '{"a": 1}'
