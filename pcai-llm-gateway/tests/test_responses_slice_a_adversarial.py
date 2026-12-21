"""Adversarial tests for the /v1/responses Slice A routing contract.

Each test attacks ONE claim around ``responses_passthrough`` and its Slice A
helpers (``_responses_messages``, ``_clamp_responses_output``,
``_responses_pin_after_serve``): the claims a subtle regression would quietly
break -- an alias that 404s at the pool lookup instead of resolving through the
key's profile ordering, a group refused as "not registered" instead of
resolving to a member, the ACL that stopped being enforced when
``resolve_cascade`` took it over, a context-fit refusal arriving after the
upstream call or the ledger row, a clamp that never reaches the wire, a cache
that engages for a request whose model was rewritten, a streamed answer that
leaks into the exact-match cache.

Every assertion is BEHAVIOURAL (status, upstream wire body / call count, ledger
row, response header) -- never "it did not raise".

Harness: the tests/test_responses_proxy.py pattern -- an in-process
httpx2.MockTransport upstream, fake DB handles monkeypatched onto every core
module the route touches, no live Postgres. The Slice A seams (agent registry,
model-group map, response-cache store, model_stickiness) get their own
in-memory fakes so the REAL routing helpers run against controlled facts.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_proxy as rp
from pcai_llm.api.auth import KeyRecord
from pcai_llm.config import settings
from pcai_llm.core import agents as agents_mod
from pcai_llm.core import budgets as budgets_mod
from pcai_llm.core import cascade as cascade_mod
from pcai_llm.core import context_window, load_snapshot, model_groups, response_cache, stickiness
from pcai_llm.core import costs as costs_mod
from pcai_llm.routing.router import Endpoint, Router

MODEL = "test-model"
ALPHA = "alpha-model"
BETA = "beta-model"
GROUP = "grp-chat"
BASE = "http://fake-upstream/v1"
BASE_A = "http://fake-a/v1"
BASE_B = "http://fake-b/v1"
AUTH = {"Authorization": "Bearer hllm-x"}

# settle()'s INSERT parameter order (core.budgets.settle) -- the ledger row is
# indexed positionally here, exactly as the route's own tests do.
LEDGER_MODEL = 1
LEDGER_ENDPOINT = 2
LEDGER_PROMPT = 3
LEDGER_COMPLETION = 4
LEDGER_STATUS = 8


class LedgerDB:
    """budgets/costs/cascade handle: budget stubs, profile ordering, ledger rows."""

    def __init__(self, model_order: list[str] | None = None) -> None:
        self.model_order = list(model_order or [])
        self.settled: list[tuple] = []

    async def fetch(self, sql: str, *args: Any):
        return []

    async def fetchrow(self, sql: str, *args: Any):
        # core.cascade.profile_order_for_key -- the key's profile model_order.
        if "model_order" in sql:
            return {"model_order": list(self.model_order)} if self.model_order else None
        if "profiles" in sql:
            return None
        return {"requests": 1, "tokens": 10}

    async def execute(self, sql: str, *args: Any):
        self.settled.append(args)
        return "INSERT 0 1"


class AgentsDB:
    """core.agents registry read: the rows for_key() turns into Agent objects."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = list(rows or [])

    async def fetch(self, sql: str, *args: Any):
        return list(self.rows)

    async def fetchrow(self, sql: str, *args: Any):
        return None

    async def execute(self, sql: str, *args: Any):
        return "OK"


class StickyDB:
    """In-memory model_stickiness: the ep: and grp: pins ride on it."""

    def __init__(self) -> None:
        self.rows: dict[tuple[Any, str], tuple[str, float]] = {}
        self.reads = 0
        self.writes = 0

    async def fetch(self, sql: str, *args: Any):
        return []

    async def fetchrow(self, sql: str, *args: Any):
        if "FROM model_stickiness" in sql:
            self.reads += 1
            row = self.rows.get((args[0], args[1]))
            return None if row is None else {"model": row[0], "age_s": row[1]}
        return None

    async def execute(self, sql: str, *args: Any):
        if "INSERT INTO model_stickiness" in sql:
            self.writes += 1
            self.rows[(args[0], args[1])] = (str(args[2]), 0.0)
        elif "DELETE FROM model_stickiness" in sql:
            self.writes += 1
            self.rows.pop((args[0], args[1]), None)
        return "OK"


class CacheDB:
    """In-memory response_cache table (core.response_cache's own store)."""

    def __init__(self) -> None:
        self.rows: dict[tuple[Any, str, str], bytes] = {}
        self.lookups = 0
        self.stores: list[tuple[Any, ...]] = []

    async def fetch(self, sql: str, *args: Any):
        return []

    async def fetchrow(self, sql: str, *args: Any):
        if "FROM response_cache" in sql:
            self.lookups += 1
            return {"response_body": self.rows.get((args[0], args[1], args[2]))}
        return None

    async def execute(self, sql: str, *args: Any):
        if "INSERT INTO response_cache" in sql:
            self.stores.append(args)
            self.rows[(args[0], args[1], args[2])] = bytes(args[3])
        return "INSERT 0 1"


@dataclass
class Upstream:
    """The mock upstream: every call it saw, plus hosts that must fail."""

    calls: list[dict[str, Any]] = field(default_factory=list)
    fail_hosts: set[str] = field(default_factory=set)
    status_hosts: dict[str, int] = field(default_factory=dict)


@dataclass
class Env:
    client: TestClient
    db: LedgerDB
    sticky: StickyDB
    cache: CacheDB
    agents: AgentsDB
    router: Router
    upstream: Upstream
    key: KeyRecord


def _key(allowed_models: list[str] | None = None) -> KeyRecord:
    return KeyRecord(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="k",
        key_prefix="hllm-XX",
        scopes=["proxy"],
        allowed_models=allowed_models or [],
        rate_limit_rpm=1000,
        rate_limit_tpm=1_000_000,
        max_concurrent=0,
        expires_at=None,
    )


def _agent_row(name: str, *, model: str = "", offered: bool = True) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "name": name,
        "description": "",
        "servers": (),
        "tools": None,
        "model": model,
        "system_prompt": "",
        "enabled": True,
        "offered": offered,
    }


def _group(name: str, members: tuple[str, ...]) -> model_groups.ModelGroup:
    return model_groups.ModelGroup(name=name, model_type="chat", policy="load", members=members)


def _eps(model: str, base_url: str, *, priority: int = 0) -> list[Endpoint]:
    return [Endpoint(id="ep-" + model, model_name=model, base_url=base_url, priority=priority)]


def _responses_json(model: str, prompt: int = 11, completion: int = 5, cached: int = 2) -> dict[str, Any]:
    return {
        "id": "resp_1",
        "object": "response",
        "model": model,
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}],
        "usage": {
            "input_tokens": prompt,
            "output_tokens": completion,
            "input_tokens_details": {"cached_tokens": cached},
        },
    }


_SSE_STREAM = (
    b'data: {"type": "response.created", "response": {"id": "resp_1"}}\n\n'
    b'data: {"type": "response.completed", "response": {"id": "resp_1", "usage": '
    b'{"input_tokens": 12, "output_tokens": 9, "input_tokens_details": {"cached_tokens": 3}}}}\n\n'
)


def _upstream_handler(up: Upstream):
    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content or b"{}")
        up.calls.append({"url": str(request.url), "body": body})
        if request.url.host in up.fail_hosts:
            raise httpx2.ConnectError("upstream down")
        forced = up.status_hosts.get(request.url.host)
        if forced is not None:
            return httpx2.Response(forced, json={"error": {"message": "boom"}})
        if body.get("stream"):
            return httpx2.Response(200, content=_SSE_STREAM, headers={"content-type": "text/event-stream"})
        return httpx2.Response(200, json=_responses_json(str(body.get("model") or MODEL)))

    return handler


def _install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    allowed_models: list[str] | None = None,
    endpoints: dict[str, list[Endpoint]] | None = None,
    model_order: list[str] | None = None,
    agents: list[dict[str, Any]] | None = None,
    groups: dict[str, Any] | None = None,
    scores: dict[str, float] | None = None,
    group_enabled: bool = False,
    affinity_enabled: bool = False,
    cache_mode: str = "off",
    ceiling: dict[str, int] | None = None,
) -> Env:
    """Wire fake auth + every fake DB + the mock upstream; return the env."""
    key = _key(allowed_models)

    import pcai_llm.api.auth as auth_mod

    async def fake_authenticate(plaintext: str) -> KeyRecord:
        return key

    monkeypatch.setattr(auth_mod, "authenticate", fake_authenticate)

    db = LedgerDB(model_order)
    agents_db = AgentsDB(agents)
    sticky = StickyDB()
    cache = CacheDB()
    monkeypatch.setattr(budgets_mod, "db", db)
    monkeypatch.setattr(cascade_mod, "db", db)
    monkeypatch.setattr(costs_mod, "db", db)
    monkeypatch.setattr(agents_mod, "db", agents_db)
    monkeypatch.setattr(stickiness, "db", sticky)
    monkeypatch.setattr(response_cache, "db", cache)

    # The group MAP and the load SCORES are the two facts core.model_groups owns
    # and a test must control; load()/snapshot()/group_for() are the seams
    # tests/test_model_groups_proxy.py uses.
    group_map: dict[str, Any] = dict(groups or {})

    async def fake_load(force: bool = False) -> dict[str, Any]:
        return dict(group_map)

    monkeypatch.setattr(model_groups, "load", fake_load)
    monkeypatch.setattr(model_groups, "snapshot", lambda: dict(group_map))
    monkeypatch.setattr(model_groups, "group_for", lambda name: group_map.get(name))
    score_map: dict[str, float] = dict(scores or {})
    monkeypatch.setattr(load_snapshot, "member_score", lambda member: score_map.get(member))

    monkeypatch.setattr(settings, "model_groups_enabled", group_enabled)
    monkeypatch.setattr(settings, "session_affinity_enabled", affinity_enabled)
    monkeypatch.setattr(settings, "session_affinity_ttl_s", 3600)
    monkeypatch.setattr(settings, "response_cache_mode", cache_mode)
    monkeypatch.setattr(settings, "max_tokens_ceiling", dict(ceiling or {}))

    upstream = Upstream()
    mock_router = Router.with_mock(_upstream_handler(upstream))
    for model, pool_endpoints in (endpoints or {MODEL: _eps(MODEL, BASE)}).items():
        mock_router.set_endpoints(model, list(pool_endpoints))
    monkeypatch.setattr(rp, "model_router", mock_router)

    app = FastAPI()
    app.include_router(rp.router)
    client = TestClient(app, raise_server_exceptions=False)
    return Env(
        client=client,
        db=db,
        sticky=sticky,
        cache=cache,
        agents=agents_db,
        router=mock_router,
        upstream=upstream,
        key=key,
    )


@pytest.fixture(autouse=True)
def _fresh_learned_state():
    """Every test starts with no learned windows / served ids (process globals)."""
    context_window.forget_all()
    rp._SERVED_ID_WARNED.clear()
    yield
    context_window.forget_all()
    rp._SERVED_ID_WARNED.clear()


def _post(env: Env, body: dict[str, Any], headers: dict[str, str] | None = None):
    return env.client.post("/v1/responses", json=body, headers={**AUTH, **(headers or {})})


def _ledger_rows(db: LedgerDB) -> list[tuple]:
    """The settle() INSERTs only (rate-limit/window writes carry fewer args)."""
    return [row for row in db.settled if len(row) > 8]


def _row(db: LedgerDB, status: str = "ok") -> tuple:
    rows = [row for row in _ledger_rows(db) if row[LEDGER_STATUS] == status]
    assert rows, f"no settled row with status={status!r}: {db.settled!r}"
    return rows[-1]


def _wire(env: Env) -> dict[str, Any]:
    assert env.upstream.calls, "the upstream was never called"
    return env.upstream.calls[-1]["body"]


# ---------------------------------------------------------------------------
# 1. cascade/alias resolution (claim: auto + unregistered aliases resolve
#    through the key profile ordering instead of 404ing at the pool lookup)
# ---------------------------------------------------------------------------


def test_auto_and_an_unregistered_alias_resolve_through_the_profile_ordering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _install(
        monkeypatch,
        model_order=[ALPHA, BETA],
        endpoints={
            MODEL: _eps(MODEL, BASE),
            ALPHA: _eps(ALPHA, "http://fake-alpha/v1"),
            BETA: _eps(BETA, "http://fake-beta/v1"),
        },
    )

    r = _post(env, {"model": "auto", "input": "hi"})
    assert r.status_code == 200, r.text
    assert _wire(env)["model"] == ALPHA, "auto must resolve through the ordering head"
    assert _row(env.db)[LEDGER_MODEL] == ALPHA, "the ledger names the model that served"

    r2 = _post(env, {"model": "my-fast-alias", "input": "hi"})
    assert r2.status_code == 200, r2.text
    assert _wire(env)["model"] == ALPHA, "an unregistered alias resolves like auto"
    assert _row(env.db)[LEDGER_MODEL] == ALPHA

    # The boundary is still a 404 (never a 500/503): an alias with no ordering
    # to resolve through is not a registered model. In production an admin
    # profile write invalidates this pod's ordering cache; simulate that after
    # mutating the fake DB in place.
    env.db.model_order = []
    cascade_mod.invalidate_profile_order_cache()
    r3 = _post(env, {"model": "another-alias", "input": "hi"})
    assert r3.status_code == 404, r3.text
    assert "no profile ordering" in r3.json()["detail"]["error"]
    assert len(env.upstream.calls) == 2, "a refused alias must never reach the upstream"


# ---------------------------------------------------------------------------
# 2. agents (claim: agent -> pinned model; not-offered -> 403; case-only
#    near miss -> 404, never a silent fallback to the profile surface)
# ---------------------------------------------------------------------------


def test_an_agent_name_resolves_to_the_agents_pinned_model(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _install(
        monkeypatch,
        agents=[_agent_row("support-agent", model=ALPHA)],
        endpoints={MODEL: _eps(MODEL, BASE), ALPHA: _eps(ALPHA, "http://fake-alpha/v1")},
    )
    r = _post(env, {"model": "support-agent", "input": "hi"})
    assert r.status_code == 200, r.text
    assert _wire(env)["model"] == ALPHA, "the agent pins the serving model"
    assert r.headers["x-pcai-served-model"] == ALPHA
    row = _row(env.db)
    assert (row[LEDGER_MODEL], row[LEDGER_STATUS]) == (ALPHA, "ok")


def test_an_agent_the_profile_does_not_offer_is_403(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _install(monkeypatch, agents=[_agent_row("support-agent", model=ALPHA, offered=False)])
    r = _post(env, {"model": "support-agent", "input": "hi"})
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert detail["type"] == "agent_not_offered"
    assert detail["agent"] == "support-agent"
    assert env.upstream.calls == [], "a refused agent must never reach the upstream"
    assert _ledger_rows(env.db) == [], "a pre-admission refusal writes no ledger row"


def test_an_agent_case_only_near_miss_is_404_and_never_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    # A profile ordering is configured on purpose: if the 404 were dropped the
    # near-miss would silently be served the profile surface, and this test
    # would see a 200 instead.
    env = _install(
        monkeypatch,
        model_order=[ALPHA],
        agents=[_agent_row("support-agent", model=ALPHA)],
        endpoints={MODEL: _eps(MODEL, BASE), ALPHA: _eps(ALPHA, "http://fake-alpha/v1")},
    )
    r = _post(env, {"model": "Support-Agent", "input": "hi"})
    assert r.status_code == 404, r.text
    detail = r.json()["detail"]
    assert detail["type"] == "agent_name_case"
    assert detail["did_you_mean"] == "support-agent"
    assert env.upstream.calls == [], "a case-only miss must not be served the profile surface"
    assert _ledger_rows(env.db) == []


# ---------------------------------------------------------------------------
# 3. model groups (claim: a group resolves to a member BEFORE the type gate;
#    a group with no eligible member is 503, not 404)
# ---------------------------------------------------------------------------


def test_a_group_name_resolves_to_a_member_before_the_type_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _install(
        monkeypatch,
        groups={GROUP: _group(GROUP, (ALPHA, BETA))},
        group_enabled=True,
        scores={ALPHA: 5.0, BETA: 0.0},
        endpoints={
            MODEL: _eps(MODEL, BASE),
            ALPHA: _eps(ALPHA, "http://fake-alpha/v1"),
            BETA: _eps(BETA, "http://fake-beta/v1"),
        },
    )
    # The GROUP name itself is not a chat model: only a member-resolved request
    # can pass. If resolution ran after the pool lookup / type gate this is a
    # 404/400, never a 200.
    monkeypatch.setattr(rp, "serves_chat", lambda model: model != GROUP)

    r = _post(env, {"model": GROUP, "input": "hi"})
    assert r.status_code == 200, r.text
    assert _wire(env)["model"] == BETA, "the least-loaded eligible member must serve"
    assert r.headers["x-pcai-served-model"] == BETA
    assert _row(env.db)[LEDGER_MODEL] == BETA, "the MEMBER bills, not the group name"


def test_a_group_with_no_eligible_member_is_503_not_404(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _install(
        monkeypatch,
        groups={GROUP: _group(GROUP, (ALPHA, BETA))},
        group_enabled=True,
        endpoints={
            MODEL: _eps(MODEL, BASE),
            ALPHA: _eps(ALPHA, "http://fake-alpha/v1"),
            BETA: _eps(BETA, "http://fake-beta/v1"),
        },
    )
    # Both members exist but neither pool can serve right now.
    for member in (ALPHA, BETA):
        for endpoint in env.router.pool(member).endpoints:
            endpoint.cooldown_until = time.monotonic() + 60

    r = _post(env, {"model": GROUP, "input": "hi"})
    assert r.status_code == 503, r.text
    assert "no member of model group" in r.text
    assert env.upstream.calls == []
    assert _ledger_rows(env.db) == [], "the group refusal is pre-admission"


# ---------------------------------------------------------------------------
# 4. the ACL, now owned by resolve_cascade
# ---------------------------------------------------------------------------


def test_the_acl_still_refuses_a_registered_model_outside_allowed_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _install(
        monkeypatch,
        allowed_models=[ALPHA],
        endpoints={MODEL: _eps(MODEL, BASE), ALPHA: _eps(ALPHA, "http://fake-alpha/v1")},
    )
    r = _post(env, {"model": MODEL, "input": "hi"})
    assert r.status_code == 403, r.text
    assert "not allowed" in r.json()["detail"]["error"]
    assert env.upstream.calls == [], "an ACL denial must never reach the upstream"
    assert _ledger_rows(env.db) == []


def test_the_acl_refuses_a_group_whose_members_are_all_outside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _install(
        monkeypatch,
        allowed_models=["some-other-model"],
        groups={GROUP: _group(GROUP, (ALPHA, BETA))},
        group_enabled=True,
        endpoints={
            MODEL: _eps(MODEL, BASE),
            ALPHA: _eps(ALPHA, "http://fake-alpha/v1"),
            BETA: _eps(BETA, "http://fake-beta/v1"),
        },
    )
    r = _post(env, {"model": GROUP, "input": "hi"})
    assert r.status_code == 403, f"a group never widens the key ACL: {r.text}"
    assert env.upstream.calls == []
    assert _ledger_rows(env.db) == []


def test_naming_a_member_in_the_acl_lets_the_group_name_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _install(
        monkeypatch,
        allowed_models=[ALPHA],
        groups={GROUP: _group(GROUP, (ALPHA, BETA))},
        group_enabled=True,
        endpoints={
            MODEL: _eps(MODEL, BASE),
            ALPHA: _eps(ALPHA, "http://fake-alpha/v1"),
            BETA: _eps(BETA, "http://fake-beta/v1"),
        },
    )
    r = _post(env, {"model": GROUP, "input": "hi"})
    assert r.status_code == 200, r.text
    assert _wire(env)["model"] == ALPHA, "only the ACL-granted member may serve"
    assert _row(env.db)[LEDGER_MODEL] == ALPHA


# ---------------------------------------------------------------------------
# 5. context fit (claim: an input that cannot fit is 400 BEFORE the upstream
#    and BEFORE the ledger; an unlearned window is no opinion)
# ---------------------------------------------------------------------------


def test_an_input_that_cannot_fit_the_window_is_400_before_upstream_and_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _install(monkeypatch)
    context_window.remember(BASE, 4096)

    r = _post(env, {"model": MODEL, "input": "x" * 40000})  # ~10000 prompt tokens
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "context_length_exceeded"
    assert "4096" in detail["message"]
    assert env.upstream.calls == [], "the fit gate must run before the upstream call"
    assert _ledger_rows(env.db) == [], "the fit gate must run before the ledger row"

    # Fail-open: an UNLEARNED window is no opinion, never a refusal.
    context_window.forget_all()
    r2 = _post(env, {"model": MODEL, "input": "x" * 40000})
    assert r2.status_code == 200, r2.text
    assert len(env.upstream.calls) == 1


# ---------------------------------------------------------------------------
# 6. the output clamp (claim: lowered to fit the window, and what reaches the
#    upstream is the CLAMPED value; a value already inside it is untouched)
# ---------------------------------------------------------------------------


def test_max_output_tokens_is_clamped_to_the_window_on_the_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _install(monkeypatch)
    context_window.remember(BASE, 4096)
    prompt = "x" * 8000  # est_prompt = 2000 tokens

    r = _post(env, {"model": MODEL, "input": prompt, "max_output_tokens": 4000})
    assert r.status_code == 200, r.text
    wire = _wire(env)
    assert wire["max_output_tokens"] != 4000, "the clamp never reached the upstream"
    assert wire["max_output_tokens"] == 4096 - 2000 - context_window.SAFETY_MARGIN_TOKENS
    assert wire["input"] == prompt, "only the cap may be rewritten"

    # Already inside the ceiling: untouched (the same value goes on the wire).
    r2 = _post(env, {"model": MODEL, "input": prompt, "max_output_tokens": 500})
    assert r2.status_code == 200, r2.text
    assert _wire(env)["max_output_tokens"] == 500


# ---------------------------------------------------------------------------
# 7. exact-match response cache
# ---------------------------------------------------------------------------


def test_a_cache_hit_serves_bytes_without_upstream_and_ledgers_cache_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _install(monkeypatch, cache_mode="active")
    body = {"model": MODEL, "input": "hi", "temperature": 0}
    cached = json.dumps({"id": "resp_cached", "object": "response", "output": []}).encode()
    env.cache.rows[(env.key.id, MODEL, response_cache.request_hash(body))] = cached

    r = _post(env, body)
    assert r.status_code == 200, r.text
    assert r.content == cached, "a hit replays the stored bytes verbatim"
    assert r.headers["x-cache"] == "HIT"
    assert r.headers["x-pcai-served-model"] == MODEL
    assert env.upstream.calls == [], "a cache hit must not spend an upstream call"
    statuses = [row[LEDGER_STATUS] for row in _ledger_rows(env.db)]
    assert statuses == ["cache_hit"], f"a hit writes exactly one free cache_hit row, got {statuses!r}"
    row = _row(env.db, "cache_hit")
    assert (row[LEDGER_MODEL], row[LEDGER_ENDPOINT]) == (MODEL, "responses")
    assert row[LEDGER_COMPLETION] == 0, "a hit bills no completion tokens"
    assert row[LEDGER_PROMPT] > 0, "the hit records the estimate it replaced"

    # Only temperature == 0 is cacheable: a SAMPLING request must miss even
    # with a row pre-seeded under its own hash.
    sampled = {"model": MODEL, "input": "hi", "temperature": 1}
    env.cache.rows[(env.key.id, MODEL, response_cache.request_hash(sampled))] = cached
    r2 = _post(env, sampled)
    assert r2.status_code == 200, r2.text
    assert "x-cache" not in {key.lower() for key in r2.headers}
    assert len(env.upstream.calls) == 1, "temperature 1 must never be served from the cache"


def test_a_streamed_answer_is_never_stored_in_the_response_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _install(monkeypatch, cache_mode="active")
    r = _post(env, {"model": MODEL, "input": "hi", "temperature": 0, "stream": True})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/event-stream")
    assert env.cache.stores == [], "a streamed answer must never be cached"
    assert env.cache.lookups == 0, "streaming is not cache-eligible: no lookup either"

    # `stream` is a VOLATILE field in the request hash, so the non-streaming
    # twin has the SAME hash: if the stream had been stored, this would hit.
    r2 = _post(env, {"model": MODEL, "input": "hi", "temperature": 0})
    assert r2.status_code == 200, r2.text
    assert "x-cache" not in {key.lower() for key in r2.headers}
    assert len(env.upstream.calls) == 2, "the streamed answer leaked into the cache"
    assert _row(env.db)[LEDGER_STATUS] == "ok"


def test_the_cache_does_not_engage_when_the_model_name_was_rewritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _install(
        monkeypatch,
        model_order=[ALPHA],
        cache_mode="active",
        endpoints={MODEL: _eps(MODEL, BASE), ALPHA: _eps(ALPHA, "http://fake-alpha/v1")},
    )
    body = {"model": "my-alias", "input": "hi", "temperature": 0}
    # A row keyed by the model that WOULD serve, under the hash of the body the
    # client sent: exactly what a cache that forgot the rewrite would hit.
    env.cache.rows[(env.key.id, ALPHA, response_cache.request_hash(body))] = b'{"id": "resp_cached"}'

    r = _post(env, body)
    assert r.status_code == 200, r.text
    assert "x-cache" not in {key.lower() for key in r.headers}
    assert env.cache.lookups == 0, "a rewritten model must not consult the cache"
    assert len(env.upstream.calls) == 1
    assert _wire(env)["model"] == ALPHA
    assert _row(env.db)[LEDGER_STATUS] == "ok"


# ---------------------------------------------------------------------------
# 8. session affinity (claim: the pin is preferred, refreshed on 2xx, dropped
#    on a transport failure)
# ---------------------------------------------------------------------------


def test_affinity_prefers_the_pinned_endpoint_refreshes_on_2xx_and_drops_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _install(
        monkeypatch,
        affinity_enabled=True,
        endpoints={
            MODEL: [
                Endpoint(id="ep1", model_name=MODEL, base_url=BASE_A, priority=0),
                Endpoint(id="ep2", model_name=MODEL, base_url=BASE_B, priority=1),
            ]
        },
    )
    session = stickiness.affinity_key("sess-1")
    assert session, "the fixture session id must be a valid affinity key"
    pin_key = (env.key.id, stickiness.SCOPE_ENDPOINT + session)
    env.sticky.rows[pin_key] = ("ep2", 10.0)  # an OLD pin: a serve must refresh it

    r = _post(env, {"model": MODEL, "input": "hi"}, headers={"x-pcai-session": "sess-1"})
    assert r.status_code == 200, r.text
    assert env.upstream.calls[-1]["url"].startswith("http://fake-b"), "the pin must beat priority order"
    assert env.sticky.rows[pin_key] == ("ep2", 0.0), "a 2xx must refresh the pin lease"

    # A transport failure proves the pin cannot serve: it is DROPPED (and with
    # ep1 cooled there is no retry target, so the failure is final).
    env.upstream.fail_hosts.add("fake-b")
    for endpoint in env.router.pool(MODEL).endpoints:
        if endpoint.id == "ep1":
            endpoint.cooldown_until = time.monotonic() + 60
    r2 = _post(env, {"model": MODEL, "input": "hi"}, headers={"x-pcai-session": "sess-1"})
    assert r2.status_code == 502, r2.text
    assert pin_key not in env.sticky.rows, "a transport failure must drop the endpoint pin"

    # An upstream ERROR answer (not a transport fault) drops it too: the pin
    # names an endpoint that just failed to serve.
    env.upstream.fail_hosts.clear()
    env.upstream.status_hosts["fake-b"] = 500
    env.sticky.rows[pin_key] = ("ep2", 0.0)
    r3 = _post(env, {"model": MODEL, "input": "hi"}, headers={"x-pcai-session": "sess-1"})
    assert r3.status_code == 500, r3.text
    assert pin_key not in env.sticky.rows, "an upstream 5xx must drop the endpoint pin"


# ---------------------------------------------------------------------------
# 9. all features OFF: the plain request is byte-for-byte the old behaviour
# ---------------------------------------------------------------------------


def test_a_plain_request_with_every_slice_a_feature_off_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _install(monkeypatch)  # groups, affinity and the cache are all off
    body = {"model": MODEL, "input": "hi", "temperature": 0}
    # Even a row that WOULD match must be invisible while the cache is off.
    env.cache.rows[(env.key.id, MODEL, response_cache.request_hash(body))] = b'{"cached": true}'

    r = _post(env, body)
    assert r.status_code == 200, r.text
    assert len(env.upstream.calls) == 1, "exactly one upstream call"
    rows = _ledger_rows(env.db)
    assert len(rows) == 1, f"exactly one ledger row, got {rows!r}"
    assert (rows[0][LEDGER_MODEL], rows[0][LEDGER_STATUS]) == (MODEL, "ok")
    assert "x-cache" not in {key.lower() for key in r.headers}
    assert env.cache.lookups == 0 and env.cache.stores == []
    assert env.sticky.reads == 0 and env.sticky.writes == 0
